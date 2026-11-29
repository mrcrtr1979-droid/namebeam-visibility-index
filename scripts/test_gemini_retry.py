"""Offline tests for the Gemini retry, backoff and end-of-run second pass [GEMINI-FAIL-1129].
HTTP layer is a fake; no network, no sleeping.

    python3 scripts/test_gemini_retry.py
    python3 -m pytest scripts/test_gemini_retry.py -q
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
for k in ("PERPLEXITY", "GEMINI", "OPENAI", "ANTHROPIC", "BRIGHTDATA"):
    os.environ[k + "_API_KEY"] = "test-dummy-key"

import engines  # noqa: E402
import e1_runner  # noqa: E402

OK_BODY = {"candidates": [{"content": {"parts": [{"text": "answer text"}]}}],
           "modelVersion": "v", "responseId": "r", "usageMetadata": {}}
MINUTE_429 = ('{"error":{"code":429,"details":[{"retryDelay":"5s"}],"message":"slow down",'
              '"status":"RESOURCE_EXHAUSTED"}}')
CAP_429 = '{"error":{"code":429,"message":"Your billing account has exceeded its monthly spending cap."}}'


class Resp:
    def __init__(self, status, text="", body=None):
        self.status_code, self.text, self._body = status, text, body

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


def attempt(script):
    """Run _gemini_attempts against a scripted list of responses. Returns (result, calls, sleeps)."""
    engines._gemini_slept[0] = 0.0
    engines._gemini_last_call.clear()
    script = list(script)
    calls, sleeps = [], []

    def post(url, headers=None, json=None, timeout=None):
        calls.append(url)
        out = script.pop(0)
        if isinstance(out, Exception):
            raise out
        return out

    res = engines._gemini_attempts("https://x/m?key=K", {}, "q", "gemini-3.5-flash-lite", post,
                                   sleeps.append, lambda: 1000.0, rand=lambda: 0.5)
    return res, calls, sleeps


def test_429_then_200_is_ok():
    res, calls, sleeps = attempt([Resp(429, MINUTE_429), Resp(200, body=OK_BODY)])
    assert res[0] is True and res[1] == "answer text"
    assert len(calls) == 2
    assert any(s >= 7.0 for s in sleeps)          # waited the named delay plus margin before retry


def test_four_429_is_quota_blocked():
    res, calls, _ = attempt([Resp(429, MINUTE_429)] * 4)
    assert res[0] is False and res[3].startswith("QUOTA: ") and "tries=4" in res[3]
    assert len(calls) == 4                         # bounded: exactly four tries


def test_spending_cap_429_is_not_hammered():
    res, calls, _ = attempt([Resp(429, CAP_429)] * 4)
    assert res[0] is False and res[3].startswith("QUOTA: ")
    assert len(calls) == 1                         # a billing refusal cannot be waited out


def test_503_backoff_is_exponential_with_jitter_and_recovers():
    res, calls, sleeps = attempt([Resp(503, "busy"), Resp(503, "busy"), Resp(200, body=OK_BODY)])
    assert res[0] is True and len(calls) == 3
    waits = [s for s in sleeps if s >= 5]
    assert len(waits) == 2 and waits[1] > waits[0] * 1.5      # grows, not linear
    assert waits[0] > engines.GEMINI_BACKOFF_BASE_S           # jitter added on top


def test_four_503_fail_with_status_in_error():
    res, calls, _ = attempt([Resp(503, "busy")] * 4)
    assert res[0] is False and "HTTP 503" in res[3] and not res[3].startswith("QUOTA")
    assert len(calls) == 4


def test_read_timeout_is_retried():
    t = engines.requests.exceptions.ReadTimeout("Read timed out")
    res, calls, _ = attempt([t, Resp(200, body=OK_BODY)])
    assert res[0] is True and len(calls) == 2


def test_400_is_not_retried():
    res, calls, _ = attempt([Resp(400, "bad")])
    assert res[0] is False and len(calls) == 1


# ---- second pass ----------------------------------------------------------------------------
DATE = "2026-11-28"


def entry(name):
    return {"business": name, "variants_business_name_forms": [name], "niche": "n", "market": "m",
            "prompt_1": "prompt for " + name, "active": True, "domain": "",
            "domain_confidence": "NONE", "domain_alternates": [], "domain_evidence": "t"}


def setup(tmp):
    e1_runner.OUTPUT_DIR = os.path.join(tmp, "e1")
    os.makedirs(e1_runner.OUTPUT_DIR, exist_ok=True)
    e1_runner.DRY_RUN = False
    e1_runner._obs = None


def test_second_pass_reasks_only_failures_and_keeps_first_row():
    with tempfile.TemporaryDirectory() as tmp:
        setup(tmp)
        asked = []
        answers = {"Alpha": [(True, "Top: **Alpha**", [], "")],
                   "Beta": [(False, "", [], "gemini HTTP 503 tries=4: busy"),
                            (True, "Top: **Beta**", [], "")],
                   "Gamma": [(False, "", [], "gemini HTTP 503 tries=4: busy"),
                             (False, "", [], "gemini HTTP 503 tries=4: busy")],
                   "Delta": [(False, "", [], "QUOTA: gemini HTTP 429 [x] tries=1: Your billing "
                                              "account has exceeded its monthly spending cap.")]}

        def fn(prompt):
            name = prompt.split()[-1]
            asked.append(name)
            return answers[name].pop(0)

        roster = [entry(n) for n in answers]
        for br in roster:                                   # first pass
            e1_runner.run_engine(br, "gemini", fn, DATE)
        assert sorted(asked) == ["Alpha", "Beta", "Delta", "Gamma"]
        asked.clear()
        n, rec = e1_runner.run_second_pass(roster, {"gemini": fn}, DATE, ["gemini"])
        assert sorted(asked) == ["Beta", "Gamma"]           # Alpha OK, Delta hard-capped: not re-asked
        assert (n, rec) == (2, 1)
        d = e1_runner.OUTPUT_DIR
        first = json.load(open(os.path.join(d, "NB-CZ-API_%s_beta_gemini.json" % DATE)))
        assert first["run_status"] == "FAILED"              # first failure kept, not overwritten
        second = json.load(open(os.path.join(d, "NB-CZ-API_%s_beta_gemini_r2.json" % DATE)))
        assert second["run_status"] == "OK" and second["second_pass"] is True
        assert second["rerun_supersedes"] == first["check_id"]
        g2 = json.load(open(os.path.join(d, "NB-CZ-API_%s_gamma_gemini_r2.json" % DATE)))
        assert g2["run_status"] == "FAILED" and g2["answer_verbatim"] == ""   # labeled failure, no fabrication
        assert not os.path.exists(os.path.join(d, "NB-CZ-API_%s_alpha_gemini_r2.json" % DATE))
        assert not os.path.exists(os.path.join(d, "NB-CZ-API_%s_delta_gemini_r2.json" % DATE))
        # a second invocation does not loop: Gamma already had its second pass
        asked.clear()
        assert e1_runner.run_second_pass(roster, {"gemini": fn}, DATE, ["gemini"]) == (0, 0)
        assert asked == []


def test_second_pass_reasks_minute_quota_that_outlasted_all_tries_only():
    with tempfile.TemporaryDirectory() as tmp:
        setup(tmp)
        asked = []
        res = {"Minute": [(False, "", [], "QUOTA: gemini HTTP 429 [PerMinute] tries=4: slow"),
                          (True, "Top: **Minute**", [], "")],
               "Nodelay": [(False, "", [], "QUOTA: gemini HTTP 429 [quotaId-not-in-body] tries=1: x")]}

        def fn(prompt):
            asked.append(prompt.split()[-1])
            return res[prompt.split()[-1]].pop(0)

        roster = [entry(n) for n in res]
        for br in roster:
            e1_runner.run_engine(br, "gemini", fn, DATE)
        asked.clear()
        assert e1_runner.run_second_pass(roster, {"gemini": fn}, DATE, ["gemini"]) == (1, 1)
        assert asked == ["Minute"]


def test_second_pass_skips_non_transient_failures():
    with tempfile.TemporaryDirectory() as tmp:
        setup(tmp)
        asked = []

        def fn(prompt):
            asked.append(prompt)
            return False, "", [], "gemini HTTP 400: bad request"

        br = entry("Zed")
        e1_runner.run_engine(br, "gemini", fn, DATE)
        asked.clear()
        assert e1_runner.run_second_pass([br], {"gemini": fn}, DATE, ["gemini"]) == (0, 0)
        assert asked == []


def test_spending_cap_does_not_fall_through_to_another_rail():
    calls = []
    def post(url, headers=None, json=None, timeout=None):
        calls.append(url)
        return Resp(429, CAP_429)
    engines._gemini_slept[0] = 0.0
    engines._gemini_last_call.clear()
    rails = [("studio_free", "https://free/m?key=A", {}), ("studio_paid", "https://paid/m?key=B", {})]
    ok, text, sources, err = engines.call_gemini("q", _post=post, _sleep=lambda s: None, _now=lambda: 1000.0, _rails=rails)
    assert ok is False and "spending cap" in err.casefold()
    assert all("paid" not in u for u in calls)     # the cap stops the chain; no second rail is billed


if __name__ == "__main__":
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
