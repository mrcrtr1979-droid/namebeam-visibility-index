"""Offline self-test for the default-off Vertex AI rail wiring (J1201-13). No network, no real credentials.
Fakes stand in for requests.post and for the Vertex bearer minting. Every check is wrapped so a missing
function counts as a FAIL, not a crash (the same file is run on the unpatched base to prove it RED).
Run from the repo root: python3 scripts/test_vertex_rail_default_off.py"""
import contextlib
import io
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
for _k in ("GEMINI_API_KEY", "GEMINI_API_KEY_FREE", "GCP_SA_KEY", "GCP_PROJECT", "GCP_LOCATION", "E1_VERTEX_RAIL"):
    os.environ.pop(_k, None)

import engines  # noqa: E402

MODEL = "gemini-3.5-flash-lite"
FREE = "FREE-dummy-key-0001"
PAID = "PAID-dummy-key-0002"
SA = '{"type":"service_account","dummy":"SA-dummy-0003"}'
TOKEN = "BEARER-dummy-0004"
ON = {"E1_VERTEX_RAIL": "on"}

fails = []


def check(name, fn):
    try:
        ok = bool(fn())
    except Exception as exc:  # a missing function or a crash is a FAIL
        print("FAIL %s (%s: %s)" % (name, type(exc).__name__, str(exc)[:80]))
        fails.append(name)
        return
    print(("PASS " if ok else "FAIL ") + name)
    if not ok:
        fails.append(name)


class Resp:
    def __init__(self, status, text="", body=None):
        self.status_code = status
        self.text = text
        self._body = body

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


OK_BODY = {"candidates": [{"content": {"parts": [{"text": "answer text"}]}}],
           "modelVersion": "v-test", "responseId": "r-1", "usageMetadata": {}}
DOWN = engines.requests.exceptions.ConnectionError("down")
CAP = Resp(429, '{"error":{"message":"Your project has exceeded its monthly spending cap."}}')
BUSY = Resp(503, '{"error":{"message":"high demand"}}')
TRIES = engines.GEMINI_MAX_TRIES


def scripted(responses):
    calls = []

    def post(url, headers=None, json=None, timeout=None):
        key = "vertex" if "aiplatform" in url else ("free" if FREE in url else ("paid" if PAID in url else "?"))
        calls.append(key)
        # an unscripted call is recorded in `calls` (so the check fails on it) and answered 400, never a crash
        out = responses[key].pop(0) if responses.get(key) else Resp(400, "UNSCRIPTED call to " + key)
        if isinstance(out, Exception):
            raise out
        return out

    return post, calls


def run(env, responses, bearer=lambda sa: TOKEN):
    engines._gemini_slept[0] = 0
    rails = engines._gemini_rails(MODEL, env=env, vertex_bearer=bearer)
    post, calls = scripted(responses)
    res = engines.call_gemini("q", _post=post, _sleep=lambda s: None, _now=lambda: 1000.0, _rails=rails)
    return res, calls


def names(env, bearer=lambda sa: TOKEN):
    return [r[0] for r in engines._gemini_rails(MODEL, env=env, vertex_bearer=bearer)]


BASE = {"GEMINI_API_KEY_FREE": FREE, "GCP_SA_KEY": SA, "GCP_PROJECT": "proj-1",
        "GCP_LOCATION": "global", "GEMINI_API_KEY": PAID}
LIVE = {**BASE, **ON}

# 1. DEFAULT OFF: the credentials alone never switch the rail on
check("default off: credentials without the switch give no vertex rail", lambda: names(BASE) == ["studio_free", "studio_paid"])
check("switch on: free, vertex, paid in order", lambda: names(LIVE) == ["studio_free", "vertex", "studio_paid"])
check("switch value off keeps it off", lambda: "vertex" not in names({**BASE, "E1_VERTEX_RAIL": "off"}))
check("switch value 1 turns it on", lambda: "vertex" in names({**BASE, "E1_VERTEX_RAIL": "1"}))

# 2. NO CREDENTIALS
check("no credentials, switch on: no rails", lambda: names(ON) == [])
check("no credentials: clean not-set error", lambda: run({}, {"free": [], "paid": [], "vertex": []})[0][0] is False
      and "not set" in run({}, {"free": [], "paid": [], "vertex": []})[0][3])
check("switch on, project missing: no vertex rail", lambda: "vertex" not in names({**LIVE, "GCP_PROJECT": ""}))
check("switch on, service account missing: no vertex rail", lambda: "vertex" not in names({**LIVE, "GCP_SA_KEY": ""}))

# 3. READINESS: a Vertex-only configuration counts as available
VONLY = {"GCP_SA_KEY": SA, "GCP_PROJECT": "proj-1", **ON}
check("vertex-only, switch on: configured", lambda: engines.gemini_configured(VONLY) is True)
check("vertex-only, switch off: not configured", lambda: engines.gemini_configured({**VONLY, "E1_VERTEX_RAIL": ""}) is False)
check("vertex-only without project: not configured", lambda: engines.gemini_configured({**VONLY, "GCP_PROJECT": ""}) is False)
check("free key only: configured", lambda: engines.gemini_configured({"GEMINI_API_KEY_FREE": FREE}) is True)
check("paid key only: configured", lambda: engines.gemini_configured({"GEMINI_API_KEY": PAID}) is True)
check("nothing set: not configured", lambda: engines.gemini_configured({}) is False)

import e1_runner  # noqa: E402

check("runner availability list: vertex-only run lists gemini",
      lambda: "gemini" in e1_runner.available_engines(["perplexity", "gemini"], VONLY))
check("runner availability list: no gemini without any configuration",
      lambda: "gemini" not in e1_runner.available_engines(["perplexity", "gemini"], {}))
check("runner availability list: perplexity key unchanged",
      lambda: e1_runner.available_engines(["perplexity", "gemini"], {"PERPLEXITY_API_KEY": "x"}) == ["perplexity"])
check("runner availability list: free key still lists gemini (old behavior)",
      lambda: e1_runner.available_engines(["gemini"], {"GEMINI_API_KEY_FREE": FREE}) == ["gemini"])

# 4. MISSING AUTH LIBRARY: loud, not silent
_saved = sys.modules.get("google.auth.transport.requests", "ABSENT")
sys.modules["google.auth.transport.requests"] = None   # makes the import raise ImportError
try:
    buf = io.StringIO()
    with contextlib.redirect_stderr(buf):
        engines._gemini_slept[0] = 0
        rails_real = engines._gemini_rails(MODEL, env={**VONLY})   # real _vertex_bearer, library blocked
        r2 = engines._gemini_rails(MODEL, env={**VONLY})
        res_nolib = engines.call_gemini("q", _sleep=lambda s: None, _rails=rails_real)
    warn = buf.getvalue()
finally:
    if _saved == "ABSENT":
        sys.modules.pop("google.auth.transport.requests", None)
    else:
        sys.modules["google.auth.transport.requests"] = _saved
check("auth library missing: no vertex rail", lambda: rails_real == [] and r2 == [])
check("auth library missing: a warning names google-auth", lambda: "google-auth" in warn and "Vertex" in warn)
check("auth library missing: the warning prints once per process", lambda: warn.count("WARNING") == 1)
check("auth library missing: the error says the vertex rail was skipped and why",
      lambda: res_nolib[0] is False and "vertex" in res_nolib[3].lower() and "google-auth" in res_nolib[3])
check("auth library missing: the warning carries no credential text", lambda: SA not in warn and "SA-dummy" not in warn)

# 5. FALLTHROUGH on 503 to a configured vertex rail
res, calls = run(LIVE, {"free": [BUSY] * TRIES, "vertex": [Resp(200, body=OK_BODY)], "paid": []})
check("free 503 on every try falls to vertex, which answers", lambda: res[0] is True and calls == ["free"] * TRIES + ["vertex"])
check("rail recorded as vertex after a 503", lambda: engines.LAST_CALL_META["gemini"].get("rail") == "vertex")
res, calls = run(BASE, {"free": [BUSY] * TRIES, "vertex": [], "paid": []})
check("503 with the rail off never falls to the paid key", lambda: res[0] is False and set(calls) == {"free"})
res, calls = run({**LIVE, "GCP_PROJECT": ""}, {"free": [BUSY] * TRIES, "vertex": [], "paid": []})
check("503 with the rail unconfigured never falls to the paid key", lambda: res[0] is False and set(calls) == {"free"})
res, calls = run(LIVE, {"free": [Resp(403, "denied")], "vertex": [BUSY] * TRIES, "paid": []})
check("a 503 on vertex itself does not fall to the paid key", lambda: res[0] is False and "paid" not in calls)
res, calls = run(LIVE, {"free": [Resp(400, "bad")], "vertex": [], "paid": []})
check("400 still stops the chain", lambda: res[0] is False and calls == ["free"])

# 6. FALLTHROUGH on connection failure to a configured vertex rail
res, calls = run(LIVE, {"free": [DOWN] * TRIES, "vertex": [Resp(200, body=OK_BODY)], "paid": []})
check("connection failure falls to vertex", lambda: res[0] is True and calls == ["free"] * TRIES + ["vertex"])
res, calls = run(BASE, {"free": [DOWN] * TRIES, "vertex": [], "paid": []})
check("connection failure with the rail off never falls to the paid key",
      lambda: res[0] is False and calls == ["free"] * TRIES)

# 7. SPENDING-CAP REFUSAL
res, calls = run(LIVE, {"free": [CAP], "vertex": [Resp(200, body=OK_BODY)], "paid": []})
check("studio spending cap falls to vertex (separate billing), never waited out",
      lambda: res[0] is True and calls == ["free", "vertex"])
res, calls = run(BASE, {"free": [CAP], "vertex": [], "paid": []})
check("studio spending cap with the rail off stops the chain, paid key untouched",
      lambda: res[0] is False and calls == ["free"])
res, calls = run(LIVE, {"free": [Resp(403, "denied")], "vertex": [CAP], "paid": []})
check("a spending cap on vertex stops the chain, paid key untouched",
      lambda: res[0] is False and calls == ["free", "vertex"])
check("the spending-cap refusal is reported as QUOTA", lambda: res[3].startswith("QUOTA"))

# 8. THE MODEL AND LOCATION PAIR, named
check("vertex model is gemini-3.6-flash for the panel", lambda: engines.GEMINI_MODEL == "gemini-3.6-flash")
check("default location is global (the SKU seen in billing is Gemini 3.6 Flash Global)",
      lambda: "locations/global" in engines._gemini_rails("gemini-3.6-flash", env={**VONLY},
                                                         vertex_bearer=lambda s: TOKEN)[0][1])
gl = engines._gemini_rails("gemini-3.6-flash", env={**VONLY, "GCP_LOCATION": "global"}, vertex_bearer=lambda s: TOKEN)
check("global location uses the bare host, not global-aiplatform",
      lambda: gl[0][1].startswith("https://aiplatform.googleapis.com/") and "global-aiplatform" not in gl[0][1])
us = engines._gemini_rails("gemini-3.6-flash", env={**VONLY, "GCP_LOCATION": "us-central1"}, vertex_bearer=lambda s: TOKEN)
check("a regional location keeps the regional host",
      lambda: us[0][1].startswith("https://us-central1-aiplatform.googleapis.com/") and "locations/us-central1" in us[0][1])

# 9. NO SECRET VALUE IN RESULT OR META
res, calls = run(LIVE, {"free": [BUSY] * TRIES, "vertex": [Resp(500, "echo of BEARER-dummy-0004 in a server error")] * TRIES, "paid": []})
blob = repr(res) + repr(engines.LAST_CALL_META.get("gemini", {}))
check("no key value or minted bearer in the result or meta", lambda: not any(s in blob for s in (FREE, PAID, TOKEN, SA)))


# 9b. COUNTER ROUND 1 (J1201-13): restricted entry, full-body cap, names, no provider text, no mint when off
res, calls = run(LIVE, {"free": [BUSY] * TRIES, "vertex": [Resp(403, "no")], "paid": [Resp(200, body=OK_BODY)]})
check("503 into vertex, then a vertex 403: the paid key is never asked", lambda: res[0] is False and "paid" not in calls)
res, calls = run(LIVE, {"free": [DOWN] * TRIES, "vertex": [Resp(429, '{"error":{"message":"per day quota"}}')],
                        "paid": [Resp(200, body=OK_BODY)]})
check("connection failure into vertex, then a vertex quota 429: the paid key is never asked",
      lambda: res[0] is False and "paid" not in calls)
res, calls = run(LIVE, {"free": [CAP], "vertex": [Resp(402, "billing")], "paid": [Resp(200, body=OK_BODY)]})
check("studio cap into vertex, then a vertex 402: the paid key is never asked",
      lambda: res[0] is False and "paid" not in calls)
res, calls = run(LIVE, {"free": [Resp(403, "denied")], "vertex": [Resp(402, "billing")], "paid": [Resp(200, body=OK_BODY)]})
check("ordinary 403 then 402 still reaches the paid key (old chain kept)",
      lambda: res[0] is True and calls == ["free", "vertex", "paid"])
LONGCAP = Resp(429, '{"error":{"message":"' + "x" * 400 + ' monthly spending cap"}}')
res, calls = run(BASE, {"free": [LONGCAP], "vertex": [], "paid": [Resp(200, body=OK_BODY)]})
check("a spending cap named after the 300th character still stops the chain (rail off)",
      lambda: res[0] is False and calls == ["free"])
res, calls = run(LIVE, {"free": [LONGCAP], "vertex": [Resp(200, body=OK_BODY)], "paid": []})
check("a spending cap named after the 300th character goes to vertex", lambda: res[0] is True and calls == ["free", "vertex"])
TIMEOUT_ERR = engines.requests.exceptions.Timeout("slow")
res, calls = run(LIVE, {"free": [TIMEOUT_ERR] * TRIES, "vertex": [Resp(200, body=OK_BODY)], "paid": []})
check("a timeout on the studio rail falls to vertex", lambda: res[0] is True and calls == ["free"] * TRIES + ["vertex"])

_mints = []


def counting_bearer(sa):
    _mints.append(1)
    return TOKEN


check("switch off: the bearer is never minted", lambda: names(BASE, bearer=counting_bearer) == ["studio_free", "studio_paid"]
      and _mints == [])
for bad_loc in ("evil.example/x#", "us-central1.evil.example", "US-CENTRAL1", "a b", "-x", "../x"):
    _mints.clear()
    check("location %r is refused before any bearer is minted" % bad_loc,
          lambda: "vertex" not in names({**LIVE, "GCP_LOCATION": bad_loc}, bearer=counting_bearer) and _mints == [])
for bad_proj in ("a/b", "proj?x=1", "UPPER-case-1", "x", "has space"):
    _mints.clear()
    check("project %r is refused before any bearer is minted" % bad_proj,
          lambda: "vertex" not in names({**LIVE, "GCP_PROJECT": bad_proj}, bearer=counting_bearer) and _mints == [])
check("a blank (whitespace) location defaults to global after trimming",
      lambda: "locations/global" in [r for r in engines._gemini_rails(MODEL, env={**LIVE, "GCP_LOCATION": "   "},
                                                                   vertex_bearer=lambda s: TOKEN) if r[0] == "vertex"][0][1])
check("europe-west4 is accepted", lambda: "vertex" in names({**LIVE, "GCP_LOCATION": "europe-west4"}))

# a vertex error copies no provider text, only the status word
GOOGLE_ERR = Resp(403, '{"error":{"code":403,"status":"PERMISSION_DENIED","message":"SA-dummy-0003 private text"}}')
res, calls = run(LIVE, {"free": [Resp(403, "denied")], "vertex": [GOOGLE_ERR], "paid": [Resp(400, "stop")]})
res_v, calls_v = run({**LIVE, "GEMINI_API_KEY": ""}, {"free": [Resp(403, "denied")], "vertex": [GOOGLE_ERR], "paid": []})
check("vertex error carries the status word", lambda: "PERMISSION_DENIED" in res_v[3])
check("vertex error carries no provider message text", lambda: "SA-dummy" not in res_v[3] and "private text" not in res_v[3])

ODD = Resp(403, '{"error":{"status":"EVIL_TEXT_FROM_ANYWHERE","message":"SA-dummy-0003"}}')
res_o, _c = run({**LIVE, "GEMINI_API_KEY": ""}, {"free": [Resp(403, "denied")], "vertex": [ODD], "paid": []})
check("an unlisted status word is not copied", lambda: "unrecognized-status" in res_o[3] and "EVIL_TEXT" not in res_o[3])
LEAKY = engines.requests.exceptions.ConnectionError("SA-dummy-0003 inside the exception text")
res_x, calls_x = run({**LIVE, "GEMINI_API_KEY": ""}, {"free": [Resp(403, "denied")], "vertex": [LEAKY] * TRIES, "paid": []})
check("a vertex connection failure shows the class name, not the exception text",
      lambda: res_x[0] is False and "ConnectionError" in res_x[3] and "SA-dummy" not in res_x[3])
OTHER = engines.requests.exceptions.TooManyRedirects("loop")
res, calls = run(LIVE, {"free": [OTHER], "vertex": [Resp(200, body=OK_BODY)], "paid": [Resp(200, body=OK_BODY)]})
check("a non-transport request error on studio does not fall through to vertex or paid",
      lambda: res[0] is False and calls == ["free"])
PERDAY = Resp(429, '{"error":{"details":[{"quotaId":"Weird Id PerDay!","retryDelay":"5s"}]}}')
res, calls = run(VONLY, {"free": [], "vertex": [PERDAY] * TRIES, "paid": []})
check("a per-day quota on vertex is classified on the raw id: one call, no retry",
      lambda: res[0] is False and calls == ["vertex"] and "[perday]" in res[3])

# a bearer refresh that raises with credential text in the exception: the reason holds the class name only
import types  # noqa: E402

_names = ["google", "google.auth", "google.auth.transport", "google.auth.transport.requests", "google.oauth2",
          "google.oauth2.service_account"]
_old = {n: sys.modules.get(n, "ABSENT") for n in _names}


def _boom(*a, **k):
    raise ValueError("SA-dummy-0003 inside the exception text")


try:
    for n in _names:
        sys.modules[n] = types.ModuleType(n)
    sys.modules["google.auth.transport.requests"].Request = object
    _cls = type("Credentials", (), {"from_service_account_info": staticmethod(_boom)})
    sys.modules["google.oauth2.service_account"].Credentials = _cls
    sys.modules["google.oauth2"].service_account = sys.modules["google.oauth2.service_account"]
    buf2 = io.StringIO()
    with contextlib.redirect_stderr(buf2):
        engines._vertex_skip_warned[0] = False
        got = engines._gemini_rails(MODEL, env={**VONLY})
    reason = engines.VERTEX_SKIP[0]
finally:
    for n, v in _old.items():
        if v == "ABSENT":
            sys.modules.pop(n, None)
        else:
            sys.modules[n] = v
check("a failing bearer mint skips the rail", lambda: got == [])
check("the skip reason names the exception class, not its text",
      lambda: reason == "bearer not minted (ValueError)" and "SA-dummy" not in reason and "SA-dummy" not in buf2.getvalue())

# 10. THE WORKFLOWS (static read of the two files)
def read(rel):
    with open(os.path.join(ROOT, rel), "r", encoding="utf-8") as f:
        return f.read()


for wf in (".github/workflows/e1-check-runner.yml", ".github/workflows/e1-shard-runner.yml"):
    text = read(wf)
    pip_lines = [l for l in text.splitlines() if "pip install" in l]
    check(wf + " installs google-auth beside requests and boto3",
          lambda: any("google-auth" in l and "requests" in l and "boto3" in l for l in pip_lines))
    check(wf + " reads GCP_SA_KEY from repository secrets",
          lambda: "secrets.GCP_SA_KEY" in text)
    check(wf + " reads GCP_PROJECT and GCP_LOCATION from repository variables",
          lambda: "vars.GCP_PROJECT" in text and "vars.GCP_LOCATION" in text)
    check(wf + " reads the switch from a repository variable", lambda: "vars.E1_VERTEX_RAIL" in text)
    check(wf + " sets no GCP value inline",
          lambda: all(("secrets." in l or "vars." in l) for l in text.splitlines()
                      if l.strip().startswith(("GCP_SA_KEY:", "GCP_PROJECT:", "GCP_LOCATION:", "E1_VERTEX_RAIL:"))))
chk = read(".github/workflows/e1-check-runner.yml")
check("check-runner guard accepts the switch only as 1, on, true or yes (lowercased)",
      lambda: "1|on|true|yes)" in chk and "tr '[:upper:]' '[:lower:]'" in chk)
import re as _re  # noqa: E402
import shutil  # noqa: E402
import subprocess  # noqa: E402

_m = _re.search(r'(          VERTEX_READY=""\n.*?\n          esac\n)', chk, _re.S)
check("check-runner guard snippet found in the workflow", lambda: _m is not None)
_bash = shutil.which("bash")


def guard_ready(value):
    """Run the guard's own shell lines (copied out of the workflow) with fake credentials and the switch value."""
    snippet = "\n".join(l.strip() for l in _m.group(1).splitlines())
    out = subprocess.run([_bash, "-c", snippet + '\nprintf "%s" "$VERTEX_READY"'], capture_output=True, text=True,
                         env={**os.environ, "GCP_SA_KEY": "x", "GCP_PROJECT": "proj-1", "E1_VERTEX_RAIL": value})
    return out.stdout if out.returncode == 0 else "BASH-FAILED-%s" % out.returncode


if _bash and _m:
    for val, want in ((" TrUe ", "1"), ("on", "1"), ("YES", "1"), ("1", "1"), ("t rue", ""), ("off", ""), ("0", ""),
                      ("false", ""), ("", ""), ("   ", "")):
        # the Python predicate and the shell guard must give the same answer on every value
        check("guard and runner agree on switch %r" % val,
              lambda: guard_ready(val) == want and engines.vertex_enabled({"E1_VERTEX_RAIL": val}) == bool(want))
else:
    print("NOTE: bash not found, the guard snippet was not executed")
check("check-runner guard no longer treats any non-empty switch as on",
      lambda: '[ -n "$E1_VERTEX_RAIL" ]' not in chk)
check("check-runner guard counts the free Studio key as an engine key",
      lambda: '[ -z "$GEMINI_API_KEY_FREE" ]' in chk)
shard = read(".github/workflows/e1-shard-runner.yml")
check("shard workflow hands the Vertex credential to the gemini shard only",
      lambda: "matrix.engine == 'gemini' && secrets.GCP_SA_KEY || ''" in shard)

print("ALL PASS" if not fails else "FAILED %d: %s" % (len(fails), fails))
sys.exit(1 if fails else 0)
