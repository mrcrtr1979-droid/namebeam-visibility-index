"""Offline tests for the LLM worker boundary [J1201-70]. Stdlib only, no network, no provider call.
Fixed provider response bodies are fed through the real parser (llm_worker.parse_response) and the
real run_job boundary; the HTTP layer is a fake that returns bytes or raises.

    python3 scripts/test_llm_worker.py
    python3 -m pytest scripts/test_llm_worker.py -q

The tariff below is a TEST FIXTURE with made-up rates. The shipped scripts/llm_worker_tariff.json is
unreviewed on purpose: until a reviewer reads the provider's price page and pins the rates, every
job refuses (tested last).
"""
import copy
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import llm_worker as w  # noqa: E402

FIXTURE_TARIFF = {
    "version": "fixture-1",
    "models": {
        "gemini-3.6-flash": {
            "rail": "fixture-rail", "meter": "usd_per_million_tokens", "read_date": "2026-01-01",
            "reviewed_by": "fixture-reviewer",
            "input_per_million": 1.0, "output_per_million": 4.0,
            "thinking_cap_tokens": 0, "max_output_tokens": 256,
            "thinking_config": {"thinkingBudget": 0},
        }
    },
}
KEYVAR = "GEMINI_API" + "_KEY"
KEYVAL = "test-dummy-value-0123456789"


def ok_body(text="a clean answer", model="gemini-3.6-flash", usage=None, finish="STOP"):
    return json.dumps({
        "candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": finish}],
        "modelVersion": model, "responseId": "r1",
        "usageMetadata": usage or {"promptTokenCount": 10, "candidatesTokenCount": 20},
    }).encode()


class Net:
    """Fake HTTP layer: returns scripted bytes or raises; records every call."""
    def __init__(self, *script):
        self.script, self.calls = list(script), []

    def __call__(self, url, headers, body, timeout):
        self.calls.append((url, dict(headers), body, timeout))
        out = self.script.pop(0)
        if isinstance(out, Exception):
            raise out
        return out


def env(**kw):
    e = {KEYVAR: KEYVAL, "LLM_WORKER_PROMPT": "Summarize: the cat sat.", "LLM_WORKER_JOB": "job-one",
         "LLM_WORKER_MODEL": "gemini-3.6-flash", "LLM_WORKER_MAX_USD": "0.05"}
    e.update(kw)
    return {k: v for k, v in e.items() if v is not None}


def run(e, net, tariff=FIXTURE_TARIFF, jobs=None):
    jobs = jobs or tempfile.mkdtemp()
    res = w.run_job(e, tariff, net, jobs)
    return res, jobs


def files(jobs):
    out = []
    for r, _, fs in os.walk(jobs):
        out += [os.path.join(r, f) for f in fs]
    return out


# ---- accepted path: input, schema, provenance, destination -------------------------------------
def test_accepts_clean_answer_and_writes_two_files():
    net = Net(ok_body())
    res, jobs = run(env(), net)
    assert res["ok"] is True, res
    names = sorted(os.path.basename(p) for p in files(jobs))
    assert names == ["job-one.md", "job-one.meta.json"], names
    assert open(os.path.join(jobs, "job-one.md")).read() == "a clean answer"
    meta = json.load(open(os.path.join(jobs, "job-one.meta.json")))
    for k in ("model", "served_model", "tariff_version", "rail", "meter", "reserved_usd", "actual_usd",
              "prompt_sha256", "input_chars", "usage"):
        assert k in meta, k
    assert meta["tariff_version"] == "fixture-1" and meta["served_model"] == "gemini-3.6-flash"
    assert "the cat sat" not in json.dumps(meta)          # prompt text is never stored, only its hash
    assert KEYVAL not in json.dumps(meta)


def test_request_shape_key_in_header_caps_in_body_one_call():
    net = Net(ok_body())
    run(env(), net)
    assert len(net.calls) == 1                              # never a retry: a retry multiplies spend
    url, headers, body, timeout = net.calls[0]
    assert "gemini-3.6-flash:generateContent" in url and KEYVAL not in url and "key=" not in url
    assert headers.get("x-goog-api-key") == KEYVAL
    sent = json.loads(body)
    assert sent["contents"][0]["parts"][0]["text"] == "Summarize: the cat sat."
    assert sent["generationConfig"]["maxOutputTokens"] == 256
    assert sent["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}
    assert timeout <= 120


# ---- no accepted artifact on any bad call ------------------------------------------------------
def assert_refused(res, jobs, code, net=None, calls=None):
    assert res["ok"] is False and res["code"] == code, res
    assert files(jobs) == [], files(jobs)                   # NO artifact of any kind
    if calls is not None:
        assert len(net.calls) == calls, len(net.calls)


def test_transport_error_makes_no_artifact():
    net = Net(OSError("connection reset " + KEYVAL))
    res, jobs = run(env(), net)
    assert_refused(res, jobs, "transport")
    assert KEYVAL not in json.dumps(res)                    # redacted even in the refusal record


def test_empty_answer_makes_no_artifact():
    for text in ("", "   \n"):
        res, jobs = run(env(), Net(ok_body(text)))
        assert_refused(res, jobs, "empty")


def test_missing_candidates_makes_no_artifact():
    res, jobs = run(env(), Net(json.dumps({"candidates": [], "usageMetadata": {}}).encode()))
    assert_refused(res, jobs, "empty")


def test_malformed_json_makes_no_artifact():
    for raw in (b"not json", b"", b'{"candidates": [', b"[]", b'"string"'):
        res, jobs = run(env(), Net(raw))
        assert_refused(res, jobs, "malformed")


def test_wrong_schema_makes_no_artifact():
    for body in ({"candidates": [{"content": {"parts": [{"nope": 1}]}, "finishReason": "STOP"}],
                  "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1}},
                 {"candidates": [{"content": {"parts": [{"text": 5}]}, "finishReason": "STOP"}],
                  "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1}}):
        res, jobs = run(env(), Net(json.dumps(body).encode()))
        assert_refused(res, jobs, "malformed")


def test_truncated_or_blocked_answer_makes_no_artifact():
    for finish in ("MAX_TOKENS", "SAFETY", "RECITATION", "OTHER", None):
        res, jobs = run(env(), Net(ok_body(finish=finish)))
        assert_refused(res, jobs, "unfinished")
    blocked = json.dumps({"promptFeedback": {"blockReason": "SAFETY"}, "usageMetadata": {}}).encode()
    res, jobs = run(env(), Net(blocked))
    assert_refused(res, jobs, "empty")


def test_abstention_makes_no_artifact():
    res, jobs = run(env(), Net(ok_body("ABSTAIN: I cannot answer from the data given")))
    assert_refused(res, jobs, "abstained")


def test_served_model_mismatch_makes_no_artifact():
    res, jobs = run(env(), Net(ok_body(model="some-other-model")))
    assert_refused(res, jobs, "provenance")
    res, jobs = run(env(), Net(ok_body(model="")))
    assert_refused(res, jobs, "provenance")


def test_missing_usage_makes_no_artifact():
    raw = json.dumps({"candidates": [{"content": {"parts": [{"text": "x"}]}, "finishReason": "STOP"}],
                      "modelVersion": "gemini-3.6-flash"}).encode()
    res, jobs = run(env(), Net(raw))
    assert_refused(res, jobs, "usage")


def test_output_over_cap_or_usage_over_reservation_makes_no_artifact():
    big = ok_body("x" * (w.MAX_OUTPUT_CHARS + 1))
    res, jobs = run(env(), Net(big))
    assert_refused(res, jobs, "output_cap")
    over = ok_body(usage={"promptTokenCount": 10, "candidatesTokenCount": 9999})    # reconcile after
    res, jobs = run(env(), Net(over))
    assert_refused(res, jobs, "overrun")
    assert res["actual_usd"] > res["reserved_usd"]


def test_collision_refuses_without_a_call_and_keeps_existing():
    jobs = tempfile.mkdtemp()
    first, _ = run(env(), Net(ok_body("first")), jobs=jobs)
    assert first["ok"]
    net = Net(ok_body("second"))
    res = w.run_job(env(), FIXTURE_TARIFF, net, jobs)
    assert res["ok"] is False and res["code"] == "collision" and len(net.calls) == 0
    assert open(os.path.join(jobs, "job-one.md")).read() == "first"
    lone = tempfile.mkdtemp()                                # a stray half-artifact also collides
    open(os.path.join(lone, "job-one.meta.json"), "w").write("{}")
    res = w.run_job(env(), FIXTURE_TARIFF, Net(ok_body()), lone)
    assert res["code"] == "collision"


# ---- refusals BEFORE any provider call (zero calls) ---------------------------------------------
def test_zero_call_refusals():
    cases = [
        (env(**{KEYVAR: ""}), "no_key"),
        (env(LLM_WORKER_PROMPT=""), "no_prompt"),
        (env(LLM_WORKER_PROMPT="x" * (w.MAX_PROMPT_CHARS + 1)), "input_limit"),
        (env(LLM_WORKER_MODEL="gemini-9-ultra"), "unsupported_model"),
        (env(LLM_WORKER_MODEL="gemini-3.6-flash:evil/../x"), "unsupported_model"),
        (env(LLM_WORKER_MAX_USD=None), "no_budget"),
        (env(LLM_WORKER_MAX_USD=""), "no_budget"),
        (env(LLM_WORKER_MAX_USD="abc"), "no_budget"),
        (env(LLM_WORKER_MAX_USD="0"), "no_budget"),
        (env(LLM_WORKER_MAX_USD="-1"), "no_budget"),
        (env(LLM_WORKER_MAX_USD="nan"), "no_budget"),
        (env(LLM_WORKER_MAX_USD="inf"), "no_budget"),
        (env(LLM_WORKER_MAX_USD=str(w.HARD_MAX_USD + 0.01)), "budget_over_hard_cap"),
        (env(LLM_WORKER_MAX_USD="0.0000001"), "reservation_over_budget"),
    ]
    for e, code in cases:
        net = Net(ok_body())
        res, jobs = run(e, net)
        assert res["ok"] is False and res["code"] == code, (code, res)
        assert len(net.calls) == 0, code                      # refused with ZERO provider calls
        assert files(jobs) == [], code


def test_default_model_when_unset_is_still_allowlisted():
    net = Net(ok_body())
    res, jobs = run(env(LLM_WORKER_MODEL=""), net)
    assert res["ok"] and w.DEFAULT_MODEL in FIXTURE_TARIFF["models"]


def test_tariff_missing_unknown_or_unreviewed_refuses_with_zero_calls():
    bad = []
    bad.append(None)
    bad.append({})
    bad.append({"version": "v", "models": {}})
    t = copy.deepcopy(FIXTURE_TARIFF); t["models"]["gemini-3.6-flash"]["reviewed_by"] = None; bad.append(t)
    t = copy.deepcopy(FIXTURE_TARIFF); t["models"]["gemini-3.6-flash"]["read_date"] = ""; bad.append(t)
    t = copy.deepcopy(FIXTURE_TARIFF); t["models"]["gemini-3.6-flash"]["input_per_million"] = None; bad.append(t)
    t = copy.deepcopy(FIXTURE_TARIFF); t["models"]["gemini-3.6-flash"]["output_per_million"] = -1; bad.append(t)
    t = copy.deepcopy(FIXTURE_TARIFF); del t["version"]; bad.append(t)
    t = copy.deepcopy(FIXTURE_TARIFF); t["models"]["gemini-3.6-flash"]["max_output_tokens"] = 10 ** 6; bad.append(t)
    t = copy.deepcopy(FIXTURE_TARIFF); del t["models"]["gemini-3.6-flash"]["meter"]; bad.append(t)
    for tariff in bad:
        net = Net(ok_body())
        res, jobs = run(env(), net, tariff=tariff)
        assert res["ok"] is False and res["code"] in ("no_tariff", "unsupported_model"), (tariff, res)
        assert len(net.calls) == 0 and files(jobs) == []


def test_shipped_tariff_is_fail_closed_until_a_reviewer_pins_it():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "llm_worker_tariff.json")
    shipped = json.load(open(path))
    assert shipped["models"][w.DEFAULT_MODEL]["reviewed_by"] in (None, "")
    net = Net(ok_body())
    res, jobs = run(env(), net, tariff=shipped)
    assert res["ok"] is False and res["code"] == "no_tariff" and len(net.calls) == 0


# ---- reservation arithmetic ---------------------------------------------------------------------
def test_reservation_is_an_upper_bound_of_input_bytes_and_output_plus_thinking_cap():
    t = copy.deepcopy(FIXTURE_TARIFF)
    t["models"]["gemini-3.6-flash"]["thinking_cap_tokens"] = 100
    prompt = "é" * 50                                        # 100 bytes: bytes bound tokens from above
    cost = w.reserve_usd(prompt, t["models"]["gemini-3.6-flash"])
    want = (len(prompt.encode()) * 1.0 + (256 + 100) * 4.0) / 1e6
    assert abs(cost - want) < 1e-12, (cost, want)


# ---- untrusted inputs are data, names constrained, private data refused -----------------------
def test_job_names_are_constrained_and_never_leave_the_jobs_dir():
    for bad in ("../escape", "a/b", "a\\b", "", "UPPER", ".hidden", "x" * 65, "a b", "a..b", "con:", "a\nb",
                "-lead", "job;rm", "$(x)"):
        net = Net(ok_body())
        res, jobs = run(env(LLM_WORKER_JOB=bad), net)
        assert res["ok"] is False and res["code"] == "bad_job_name", (bad, res)
        assert len(net.calls) == 0 and files(jobs) == []
    parent = tempfile.mkdtemp()
    jobs = os.path.join(parent, "jobs")
    res = w.run_job(env(LLM_WORKER_JOB="ok-name_1"), FIXTURE_TARIFF, Net(ok_body()), jobs)
    assert res["ok"] and os.listdir(parent) == ["jobs"]


def test_prompt_with_secret_or_private_data_is_refused_before_any_call():
    samples = [
        "use AIza" + "A" * 35,
        "token sk-" + "a" * 30,
        "ghp_" + "a" * 36,
        "-----BEGIN PRIVATE " + "KEY-----",
        "Authorization: Bearer abcdefghijklmnop",
        "mail jane.doe@example.com about it",
        "ssn 123-45-6789",
        "my value is " + KEYVAL,
    ]
    for s in samples:
        net = Net(ok_body())
        res, jobs = run(env(LLM_WORKER_PROMPT=s), net)
        assert res["ok"] is False and res["code"] == "private_data", (s, res)
        assert len(net.calls) == 0 and files(jobs) == []


def test_logs_carry_no_prompt_text_and_no_secret():
    import io
    from contextlib import redirect_stdout
    buf = io.StringIO()
    with redirect_stdout(buf):
        res, _ = run(env(LLM_WORKER_PROMPT="Summarize: the zebra-secret-phrase."), Net(OSError(KEYVAL)))
        w.report(res)
    out = buf.getvalue() + json.dumps(res)
    assert "zebra-secret-phrase" not in out and KEYVAL not in out


# ---- dispatch contract: the workflow file --------------------------------------------------------
def test_workflow_passes_inputs_as_env_never_inline_in_shell():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".github", "workflows", "llm-worker.yml")
    text = open(path).read()
    lines = text.splitlines()
    in_run = False
    for ln in lines:
        s = ln.strip()
        if s.startswith("run:"):
            in_run = s.endswith("|") or s.endswith(">")
            body = s[4:].strip()
            assert "${{" not in body, ln                     # single-line run
            continue
        if in_run:
            if ln.startswith(" " * 10) or s == "":
                assert "${{" not in ln, "expression inside a shell block: " + ln
            else:
                in_run = False
    assert "LLM_WORKER_MAX_USD" in text and "max_usd" in text
    assert "timeout-minutes" in text and "concurrency" in text
    assert "contents: write" in text
    assert "git add jobs/" in text
    assert "continue-on-error" not in text


def main_selfrun():
    fails = 0
    for name, f in sorted(globals().items()):
        if name.startswith("test_"):
            try:
                f()
                print("PASS", name)
            except Exception as exc:  # noqa
                fails += 1
                print("FAIL", name, repr(exc))
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main_selfrun()
