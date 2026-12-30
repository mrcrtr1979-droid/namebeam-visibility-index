"""
LLM WORKER: run one mechanical text job on Gemini, off the Claude cap, FAIL CLOSED [J1201-70].

Contract (tests: scripts/test_llm_worker.py, offline, stdlib only):
  - A job is accepted only if EVERY gate passes. A transport error, empty answer, malformed JSON,
    unsupported model, unfinished or abstaining answer, provenance mismatch, missing usage, output
    over cap, spend over reservation, or a name collision produces NO file under jobs/ and a nonzero
    exit. The old behavior (write "WORKER_FAILED: ..." to jobs/<name>.md and exit 0) is gone.
  - Before the request: the model must be in the pinned tariff (scripts/llm_worker_tariff.json:
    model, rail, meter, read_date, reviewed_by, rates, caps). The tariff is read from the repo,
    never fetched at runtime, and an unreviewed or missing entry refuses every job. The worker
    reserves an UPPER BOUND (input bytes at the input rate plus max output and thinking tokens at
    the output rate) and refuses if it exceeds LLM_WORKER_MAX_USD or HARD_MAX_USD. After the call
    it reconciles the provider's reported usage against the reservation.
  - Untrusted dispatch inputs are data: the job name is a constrained id, the model is an allowlist
    key, the prompt is refused if it looks like a secret or private data, and the prompt text is
    never logged or stored (only its sha256 and length).
  - One call per run, no retry (a retry multiplies spend).

Limit still open (job text "maintained"): the reservation is per run. Before running more than one
job at a time, add a shared atomic daily reservation and an idempotent job ledger.

Secret safety: the key travels in the x-goog-api-key HEADER, never the URL, so no exception string
can carry it (the URL-leak failure of 2026-08-05, doctrine 118). Errors are key-scrubbed and cut.
"""
import hashlib
import json
import math
import os
import re
import sys
import urllib.request

DEFAULT_MODEL = "gemini-3.6-flash"
API = "https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent"
KEY_ENV = "GEMINI_API" + "_KEY"
SCRUB_ENVS = (KEY_ENV, "PERPLEXITY_API" + "_KEY", "BRIGHTDATA_API" + "_KEY")

MAX_PROMPT_CHARS = 8000
MAX_OUTPUT_CHARS = 32000
HARD_MAX_USD = 0.25            # per-run ceiling no dispatch input can raise
HARD_MAX_OUTPUT_TOKENS = 8192  # tariff caps above this are refused as malformed
TIMEOUT_S = 120
JOB_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
TARIFF_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "llm_worker_tariff.json")

PRIVATE_PATTERNS = [
    re.compile(r"AIza[0-9A-Za-z_\-]{30,}"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{10,}"),
    re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+\.[A-Za-z]{2,}"),
    re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
    re.compile(r"\b(?:\d[ -]?){13,16}\b"),
]


class Refusal(Exception):
    def __init__(self, code, detail=""):
        Exception.__init__(self, code)
        self.code, self.detail = code, detail


def redact(text, env=None):
    env = os.environ if env is None else env
    text = str(text)
    for var in SCRUB_ENVS:
        val = (env.get(var) or "").strip()
        if val:
            text = text.replace(val, "[REDACTED_%s]" % var)
    return text


def _num(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


# ---- tariff ----------------------------------------------------------------------------------
def load_tariff(path=TARIFF_PATH):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:  # noqa: BLE001 - unreadable tariff is the same as no tariff
        return None


def tariff_entry(tariff, model):
    """Return the validated entry for model or raise Refusal. Missing, unknown or unreviewed refuses."""
    if not isinstance(tariff, dict) or not tariff.get("version") or not isinstance(tariff.get("models"), dict):
        raise Refusal("no_tariff", "tariff missing or has no version")
    if model not in tariff["models"]:
        raise Refusal("unsupported_model", "model not in the pinned tariff")
    e = tariff["models"][model]
    if not isinstance(e, dict):
        raise Refusal("no_tariff", "entry malformed")
    for k in ("rail", "meter", "read_date", "reviewed_by"):
        if not isinstance(e.get(k), str) or not e[k].strip():
            raise Refusal("no_tariff", "entry not reviewed: %s empty" % k)
    for k in ("input_per_million", "output_per_million"):
        if not _num(e.get(k)) or e[k] < 0:
            raise Refusal("no_tariff", "entry has no rate: %s" % k)
    for k in ("max_output_tokens", "thinking_cap_tokens"):
        if not isinstance(e.get(k), int) or isinstance(e.get(k), bool) or e[k] < 0 or e[k] > HARD_MAX_OUTPUT_TOKENS:
            raise Refusal("no_tariff", "entry cap invalid: %s" % k)
    if e["max_output_tokens"] < 1:
        raise Refusal("no_tariff", "entry cap invalid: max_output_tokens")
    if not isinstance(e.get("thinking_config", {}), dict):
        raise Refusal("no_tariff", "thinking_config must be an object")
    return e


def reserve_usd(prompt, entry):
    """Upper bound: a token is at least one byte, so input bytes bound input tokens from above."""
    in_ub = len(prompt.encode("utf-8"))
    out_ub = entry["max_output_tokens"] + entry["thinking_cap_tokens"]
    return (in_ub * entry["input_per_million"] + out_ub * entry["output_per_million"]) / 1e6


# ---- request gates (all run BEFORE any provider call) --------------------------------------------
def validate_request(env, tariff, jobs_dir):
    key = (env.get(KEY_ENV) or "").strip()
    if not key:
        raise Refusal("no_key", "provider key not set")
    prompt = (env.get("LLM_WORKER_PROMPT") or "").strip()
    if not prompt:
        raise Refusal("no_prompt", "prompt empty")
    if len(prompt) > MAX_PROMPT_CHARS:
        raise Refusal("input_limit", "prompt over %d chars" % MAX_PROMPT_CHARS)
    job = (env.get("LLM_WORKER_JOB") or "")
    if not JOB_RE.match(job):
        raise Refusal("bad_job_name", "job name must match %s" % JOB_RE.pattern)
    model = (env.get("LLM_WORKER_MODEL") or "").strip() or DEFAULT_MODEL
    entry = tariff_entry(tariff, model)
    raw = (env.get("LLM_WORKER_MAX_USD") or "").strip()
    try:
        budget = float(raw)
    except ValueError:
        budget = None
    if budget is None or not math.isfinite(budget) or budget <= 0:
        raise Refusal("no_budget", "a positive dollar cap is required")
    if budget > HARD_MAX_USD:
        raise Refusal("budget_over_hard_cap", "cap above %.2f" % HARD_MAX_USD)
    secrets = [(env.get(v) or "").strip() for v in SCRUB_ENVS]
    if any(s and s in prompt for s in secrets) or any(p.search(prompt) for p in PRIVATE_PATTERNS):
        raise Refusal("private_data", "prompt looks like a secret or private data")
    reserved = reserve_usd(prompt, entry)
    if reserved > budget:
        raise Refusal("reservation_over_budget", "reserved %.6f over cap %.6f" % (reserved, budget))
    md, meta = _paths(jobs_dir, job)
    if os.path.lexists(md) or os.path.lexists(meta):
        raise Refusal("collision", "an artifact for this job name already exists")
    return {"key": key, "prompt": prompt, "job": job, "model": model, "entry": entry,
            "budget": budget, "reserved": reserved, "tariff_version": tariff["version"]}


def _paths(jobs_dir, job):
    base = os.path.realpath(jobs_dir)
    md = os.path.join(base, job + ".md")
    meta = os.path.join(base, job + ".meta.json")
    for p in (md, meta):
        if os.path.dirname(os.path.realpath(p)) != base:
            raise Refusal("bad_job_name", "path leaves the jobs directory")
    return md, meta


def build_body(req):
    cfg = {"maxOutputTokens": req["entry"]["max_output_tokens"]}
    if req["entry"].get("thinking_config"):
        cfg["thinkingConfig"] = req["entry"]["thinking_config"]
    return json.dumps({"contents": [{"parts": [{"text": req["prompt"]}]}], "generationConfig": cfg}).encode()


# ---- the real parser (fixed provider bodies are fed through this in the tests) -------------------
def parse_response(raw, req):
    """Return (text, usage, served_model) or raise Refusal. Nothing here touches the disk."""
    try:
        data = json.loads(raw)
    except Exception:  # noqa: BLE001
        raise Refusal("malformed", "response is not JSON")
    if not isinstance(data, dict):
        raise Refusal("malformed", "response is not an object")
    cands = data.get("candidates")
    if not isinstance(cands, list) or not cands:
        raise Refusal("empty", "no candidates" + (" (blocked)" if data.get("promptFeedback") else ""))
    cand = cands[0]
    if not isinstance(cand, dict):
        raise Refusal("malformed", "candidate is not an object")
    parts = (cand.get("content") or {}).get("parts") if isinstance(cand.get("content"), dict) else None
    if not isinstance(parts, list) or not parts:
        raise Refusal("empty", "no parts")
    texts = []
    for p in parts:
        if not isinstance(p, dict) or not isinstance(p.get("text"), str):
            raise Refusal("malformed", "part without text")
        if not p.get("thought"):
            texts.append(p["text"])
    text = "".join(texts)
    if cand.get("finishReason") != "STOP":
        raise Refusal("unfinished", "finishReason is %r" % cand.get("finishReason"))
    if not text.strip():
        raise Refusal("empty", "answer is blank")
    if text.strip().upper().startswith("ABSTAIN"):
        raise Refusal("abstained", "model abstained")
    if len(text) > MAX_OUTPUT_CHARS:
        raise Refusal("output_cap", "answer over %d chars" % MAX_OUTPUT_CHARS)
    served = data.get("modelVersion")
    if not isinstance(served, str) or not served.startswith(req["model"]):
        raise Refusal("provenance", "served model does not match the requested model")
    usage = data.get("usageMetadata")
    if not isinstance(usage, dict):
        raise Refusal("usage", "no usageMetadata")
    pt, ct = usage.get("promptTokenCount"), usage.get("candidatesTokenCount")
    th = usage.get("thoughtsTokenCount", 0)
    for v in (pt, ct, th):
        if not isinstance(v, int) or isinstance(v, bool) or v < 0:
            raise Refusal("usage", "usage counts missing or invalid")
    return text, {"promptTokenCount": pt, "candidatesTokenCount": ct, "thoughtsTokenCount": th}, served


def actual_usd(usage, entry):
    return (usage["promptTokenCount"] * entry["input_per_million"]
            + (usage["candidatesTokenCount"] + usage["thoughtsTokenCount"]) * entry["output_per_million"]) / 1e6


# ---- transport and the boundary -------------------------------------------------------------------
def http_post(url, headers, body, timeout):
    req = urllib.request.Request(url, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def run_job(env, tariff, post, jobs_dir):
    """The whole boundary. Returns a record dict; ok is True only when both files were written."""
    rec = {"ok": False, "code": "", "detail": "", "job": env.get("LLM_WORKER_JOB", "")[:64]}
    try:
        req = validate_request(env, tariff, jobs_dir)
        rec["job"] = req["job"]
        rec["reserved_usd"] = req["reserved"]
        headers = {"Content-Type": "application/json", "x-goog-api-key": req["key"]}
        try:
            raw = post(API % req["model"], headers, build_body(req), TIMEOUT_S)
        except Exception as e:  # noqa: BLE001
            raise Refusal("transport", redact(e, env)[:300])
        text, usage, served = parse_response(raw, req)
        actual = actual_usd(usage, req["entry"])
        rec["actual_usd"] = actual
        if actual > req["reserved"] or actual > req["budget"]:
            raise Refusal("overrun", "actual %.6f over reservation %.6f" % (actual, req["reserved"]))
        meta = {"job": req["job"], "model": req["model"], "served_model": served,
                "tariff_version": req["tariff_version"], "rail": req["entry"]["rail"],
                "meter": req["entry"]["meter"], "reserved_usd": req["reserved"], "actual_usd": actual,
                "budget_usd": req["budget"], "usage": usage,
                "prompt_sha256": hashlib.sha256(req["prompt"].encode("utf-8")).hexdigest(),
                "input_chars": len(req["prompt"]), "output_chars": len(text)}
        _write_both(jobs_dir, req["job"], text, meta)
        rec.update(ok=True, code="accepted", detail="%d chars" % len(text))
    except Refusal as r:
        rec.update(ok=False, code=r.code, detail=redact(r.detail, env)[:300])
    return rec


def _write_both(jobs_dir, job, text, meta):
    os.makedirs(jobs_dir, exist_ok=True)
    md, meta_path = _paths(jobs_dir, job)
    written = []
    try:
        for path, payload in ((md, text), (meta_path, json.dumps(meta, indent=2, sort_keys=True))):
            with open(path, "x", encoding="utf-8") as f:     # "x": never overwrite, collision stays a refusal
                f.write(payload)
            written.append(path)
    except FileExistsError:
        for p in written:
            os.remove(p)
        raise Refusal("collision", "artifact appeared during the run")
    except Exception:
        for p in written:
            os.remove(p)
        raise


def report(rec):
    """One log line: code, job id and counts only. Never the prompt, never a secret."""
    print("llm-worker %s code=%s job=%s reserved_usd=%s actual_usd=%s %s" % (
        "ACCEPTED" if rec["ok"] else "REFUSED", rec["code"], rec["job"],
        "%.6f" % rec["reserved_usd"] if "reserved_usd" in rec else "n/a",
        "%.6f" % rec["actual_usd"] if "actual_usd" in rec else "n/a", rec["detail"]))


def main():
    rec = run_job(os.environ, load_tariff(), http_post, "jobs")
    report(rec)
    return 0 if rec["ok"] else 2


if __name__ == "__main__":
    sys.exit(main())
