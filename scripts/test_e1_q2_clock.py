"""
Self-test for the q2 completion clock (J1201-12): scripts/e1_runner.py and the two E1 workflows.
Fully offline: the engines are fakes, the clock is a fake, every file lands in a temp dir, no network,
no key is read, no dispatch. E1_DRY_RUN is not used (it changes output paths).

    python3 -I scripts/test_e1_q2_clock.py

Proves:
  A. an exhausted e1 budget no longer starves q2: q2 asks every expected cell on its own clock
  B. q2's clock starts at q2's own start: e1 time already spent does not reduce it, and a spent q2
     clock writes its own TIMEOUT_BUDGET rows that name the q2 budget, never the e1 budget
  C. a repeat only_failed dispatch asks only the cells still FAILED, then asks nothing (idempotent)
  D. a completed e1 with a missing q2 (aborted, partial, disabled) says so in its own result line
  E. nothing is written outside the temp corpus, the private copy keeps the raw text, UTC date holds
  F. one call is clipped to the clock that is left, so neither clock is passed by a slow call
  G. the serial and the shard paths cannot double-ask a cell, and both workflow timeouts leave room
     for e1 plus q2 plus the persistence steps
Exits 0 only when every case passes.
"""
import glob
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import types
import io
import contextlib
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)
for k in ("PERPLEXITY", "GEMINI", "OPENAI", "ANTHROPIC", "BRIGHTDATA"):
    os.environ[k + "_API_KEY"] = "test-dummy-key"
for k in ("E1_ONLY_ENGINES", "E1_ONLY_FAILED", "E1_DATE_UTC", "E1_DISABLE_Q2", "PRIVATE_RAW",
          "E1_RUN_BUDGET_MIN", "E1_Q2_BUDGET_MIN", "E1_CALL_BUDGET_S", "E1_DRY_RUN",
          "E1_DISABLE_SECOND_PASS", "E1_SECOND_PASS_ENGINES"):
    os.environ.pop(k, None)
os.environ["PRIVATE_RAW"] = "1"

os.environ.pop("POSTHOG_PROJECT_KEY", None)
import e1_runner  # noqa: E402
e1_runner._obs = None            # no telemetry flush, ever, from this offline test
REAL_RUN_SERP = e1_runner.run_serp
REAL_FETCH_SERP = e1_runner.fetch_serp

ENGINE_NAMES = ("perplexity", "gemini", "openai", "anthropic")
ANSWER = "Top picks: **Alpha Realty** and **Beta Homes** serve this area."
TODAY = datetime.now(timezone.utc).strftime("%Y-%m-%d")
FAILS = []
REAL_TIME = e1_runner.time
SNAP_BEFORE = set(glob.glob(os.path.join(REPO, "corpus", "**"), recursive=True)) | \
    set(glob.glob(os.path.join(REPO, "private_e1", "**"), recursive=True))


def check(label, ok):
    print(("  ok   " if ok else "  FAIL ") + label)
    if not ok:
        FAILS.append(label)


class FakeClock:
    """Virtual monotonic clock. Each fake engine call advances it by COST seconds."""
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def sleep(self, s):
        self.now += s

    def time(self):
        return REAL_TIME.time()

    def __getattr__(self, name):
        return getattr(REAL_TIME, name)


CLOCK = FakeClock()
CALLS = []


def fake(engine, cost):
    def fn(prompt):
        CALLS.append((engine, prompt))
        CLOCK.now += cost[0]
        return True, ANSWER, [], ""
    return fn


def entry(name, p1, market="Test Town TX", niche="test niche"):
    return {"business": name, "variants_business_name_forms": [name], "niche": niche,
            "market": market, "prompt_1": p1, "active": True,
            "domain": "", "domain_confidence": "NONE", "domain_alternates": [], "domain_evidence": "test"}


def q2doc(entries):
    return {"series": "e1_q2", "version": 1, "rows": [
        {"cut_slug": "cut-" + e1_runner.slugify(e["business"]), "business": e["business"],
         "market": e["market"], "niche": e["niche"], "prompt_1_ref": e["prompt_1"],
         "prompt_2": "I need help in %s. Which specific companies should I call for %s, and why?"
                     % (e1_runner._city_of(e["market"]).title(), e["niche"])}
        for e in entries]}


ENTRIES = [entry("Acme Dental", "Who is the best dentist in Testville?", "Test Town TX", "dentists"),
           entry("Beta Roofing", "Who is the best roofer in Otherburg?", "Otherburg TX", "roofers")]


def set_clock(e1_min, q2_min, call_s=300.0):
    e1_runner.RUN_BUDGET_MIN = e1_min
    if hasattr(e1_runner, "Q2_BUDGET_MIN"):
        e1_runner.Q2_BUDGET_MIN = q2_min
    e1_runner.CALL_BUDGET_S = call_s
    e1_runner._RUN_T0[0] = CLOCK.monotonic()
    if hasattr(e1_runner, "_Q2_T0"):
        e1_runner._Q2_T0[0] = None


def new_dir(entries=ENTRIES, q2=True):
    tmp = tempfile.mkdtemp(prefix="q2clock_")
    os.makedirs(os.path.join(tmp, "roster"))
    json.dump({"roster": entries}, open(os.path.join(tmp, "roster", "e1_roster.json"), "w"))
    if q2:
        json.dump(q2doc(entries), open(os.path.join(tmp, "roster", "e1_q2.json"), "w"))
    return tmp


def run_in(tmp, env=None, cost=20.0, e1_min=1.0, q2_min=10.0, call_s=300.0, engines=None, real_clock=False,
           real_serp=False):
    """One e1_runner.main() in tmp. Returns (stdout, exit_code)."""
    del CALLS[:]
    costbox = [cost]
    e1_runner.ENGINES = engines or {k: fake(k, costbox) for k in ENGINE_NAMES}
    e1_runner.run_serp = REAL_RUN_SERP if real_serp else (lambda br, d: ("", True))
    e1_runner.time = REAL_TIME if real_clock else CLOCK
    old = os.getcwd()
    saved = {k: os.environ.get(k) for k in (env or {})}
    os.chdir(tmp)
    try:
        e1_runner.ROSTER_PATH = "roster/e1_roster.json"
        e1_runner.Q2_ROSTER_PATH = "roster/e1_q2.json"
        e1_runner.OUTPUT_DIR = os.path.join(tmp, "corpus", "e1")
        e1_runner.Q2_OUTPUT_DIR = os.path.join(tmp, "corpus", "e1_q2")
        e1_runner.PRIVATE_DIR = os.path.join(tmp, "private_e1")
        os.environ.update(env or {})
        # the clock objects are set up the way a fresh process would have them
        if real_clock:
            e1_runner.RUN_BUDGET_MIN = e1_min
            if hasattr(e1_runner, "Q2_BUDGET_MIN"):
                e1_runner.Q2_BUDGET_MIN = q2_min
            e1_runner.CALL_BUDGET_S = call_s
            e1_runner._RUN_T0[0] = REAL_TIME.monotonic()
            if hasattr(e1_runner, "_Q2_T0"):
                e1_runner._Q2_T0[0] = None
        else:
            set_clock(e1_min, q2_min, call_s)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = e1_runner.main()
    finally:
        os.chdir(old)
        e1_runner.time = REAL_TIME
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return buf.getvalue(), rc


def rows(tmp, folder):
    d = os.path.join(tmp, "corpus", folder)
    out = []
    if os.path.isdir(d):
        for n in sorted(os.listdir(d)):
            out.append((n, json.load(open(os.path.join(d, n), encoding="utf-8"))))
    return out


def status_counts(rs):
    c = {}
    for _, r in rs:
        c[r.get("run_status")] = c.get(r.get("run_status"), 0) + 1
    return c


def budget_rows(rs):
    return [n for n, r in rs if "TIMEOUT_BUDGET" in (r.get("session_note") or "")]


def result_line(out, series):
    m = re.search(r"^%s result: (.*)$" % series, out, re.M)
    return m.group(1) if m else ""


def field(line, key):
    m = re.search(r"\b%s=(\S+)" % key, line)
    return m.group(1) if m else None


Q2_CELLS = len(ENTRIES) * len(ENGINE_NAMES)

# --- A. exhausted e1 budget, q2 on its own clock --------------------------------------------------
print("A. e1 budget exhausted, q2 independent")
tmpA = new_dir()
outA, rcA = run_in(tmpA, cost=20.0, e1_min=1.0, q2_min=10.0)   # e1 clock 60 s, 20 s a call: 3 cells then skips
q1A, q2A = rows(tmpA, "e1"), rows(tmpA, "e1_q2")
check("A1 e1 ran out of budget: some prompt_1 rows are TIMEOUT_BUDGET", len(budget_rows(q1A)) >= 4)
check("A2 q2 wrote every expected cell (%d), got %d" % (Q2_CELLS, len(q2A)), len(q2A) == Q2_CELLS)
check("A3 q2 has zero TIMEOUT_BUDGET rows and every cell is OK", not budget_rows(q2A) and status_counts(q2A) == {"OK": Q2_CELLS})
l2 = result_line(outA, "q2")
l1 = result_line(outA, "e1")
check("A4 the e1 result line says PARTIAL_BUDGET: %r" % l1, field(l1, "status") == "PARTIAL_BUDGET")
check("A5 the q2 result line says COMPLETE with expected=written=%d: %r" % (Q2_CELLS, l2),
      field(l2, "status") == "COMPLETE" and field(l2, "expected") == str(Q2_CELLS) and field(l2, "written") == str(Q2_CELLS)
      and field(l2, "budget_skipped") == "0")
check("A6 the e1 result line prints before the q2 result line", 0 <= outA.find("e1 result:") < outA.find("q2 result:"))
check("A7 the exit code is 0 (q2 stays diagnostic)", rcA == 0)
check("A9 no second-pass row was written on the spent e1 clock (no _r2 file, no second_pass flag)",
      not [n for n, r in q1A if re.search(r"_r\d+\.json$", n) or r.get("second_pass")])
asked_after_q2 = [c for c in CALLS if not c[1].startswith("I need help")]
check("A8 no prompt_1 call after e1's clock ended (second pass stays off a spent clock): %d prompt_1 calls" % len(asked_after_q2),
      len(asked_after_q2) <= 3)

# --- B. q2's clock starts at q2's start ----------------------------------------------------------
print("B. q2 own clock")
tmpB = new_dir()
outB, rcB = run_in(tmpB, cost=20.0, e1_min=10.0, q2_min=1.0)   # e1 fits (8 cells, 160 s of 600), q2 gets 60 s = 3 cells
q1B, q2B = rows(tmpB, "e1"), rows(tmpB, "e1_q2")
check("B1 e1 completed inside its allowance with no budget rows", not budget_rows(q1B))
okB = [n for n, r in q2B if r.get("run_status") == "OK"]
check("B2 q2 asked exactly its own clock's worth first (3 OK), got %d" % len(okB), len(okB) == 3)
bB = budget_rows(q2B)
check("B3 the other %d q2 cells are TIMEOUT_BUDGET rows (written, so only_failed can ask them later)" % (Q2_CELLS - 3),
      len(bB) == Q2_CELLS - 3 and len(q2B) == Q2_CELLS)
noteB = json.load(open(os.path.join(tmpB, "corpus", "e1_q2", bB[0]), encoding="utf-8")).get("session_note", "") if bB else ""
check("B4 the q2 budget row names the q2 budget, not the e1 budget: %r" % noteB[:120],
      "E1_Q2_BUDGET_MIN" in noteB and "E1_RUN_BUDGET_MIN" not in noteB.split("error detail:")[-1].split(". ")[0])
l2B = result_line(outB, "q2")
check("B5 q2 result PARTIAL_BUDGET budget_skipped=%d: %r" % (Q2_CELLS - 3, l2B),
      field(l2B, "status") == "PARTIAL_BUDGET" and field(l2B, "budget_skipped") == str(Q2_CELLS - 3))
check("B6 e1 result COMPLETE: %r" % result_line(outB, "e1"), field(result_line(outB, "e1"), "status") == "COMPLETE")
check("B7 q2 elapsed_s is q2's own time from its own start (3 calls x 20 s = 60), budget_min 1: %r" % l2B,
      field(l2B, "elapsed_s") == "60" and field(l2B, "budget_min") == "1")
check("B7b e1's own elapsed_s is e1's time (8 cells x 20 s = 160), not e1 + q2: %r" % result_line(outB, "e1"),
      field(result_line(outB, "e1"), "elapsed_s") == "160")
check("B8 the date in every q2 row name is the UTC date", all(("_%s_" % TODAY) in n for n, _ in q2B))

# --- C. repeat dispatch (only_failed) -----------------------------------------------------------
print("C. repeat dispatch")
envC = {"E1_ONLY_ENGINES": ",".join(ENGINE_NAMES), "E1_ONLY_FAILED": "1", "E1_DATE_UTC": TODAY}
beforeC = sorted(n for n, _ in rows(tmpB, "e1_q2"))
BYTES_C = {n: open(os.path.join(tmpB, "corpus", "e1_q2", n), "rb").read() for n in beforeC}
outC1, _ = run_in(tmpB, env=envC, cost=1.0, e1_min=10.0, q2_min=10.0)
q2C1 = rows(tmpB, "e1_q2")
newC1 = sorted(set(n for n, _ in q2C1) - set(beforeC))
check("C1 the first repeat dispatch asked only the %d still-failed q2 cells, got %d new rows"
      % (Q2_CELLS - 3, len(newC1)), len(newC1) == Q2_CELLS - 3)
check("C2 the old rows are byte-identical after the repeat dispatch (never overwritten)",
      all(open(os.path.join(tmpB, "corpus", "e1_q2", n), "rb").read() == BYTES_C[n] for n in beforeC))
newrows = [r for n, r in q2C1 if n in newC1]
failed_ids = {r["check_id"] for n, r in rows(tmpB, "e1_q2") if r.get("run_status") == "FAILED"}
check("C2b every new row is OK, is an _rN row, and names the FAILED row it supersedes",
      all(r.get("run_status") == "OK" and r.get("rerun_supersedes") in failed_ids and re.search(r"_r\d+$", r["check_id"])
          for r in newrows) and len(newrows) == len(newC1))
outC2, _ = run_in(tmpB, env=envC, cost=1.0, e1_min=10.0, q2_min=10.0)
q2C2 = rows(tmpB, "e1_q2")
check("C3 the second repeat dispatch writes nothing (idempotent), calls %d" % len(CALLS),
      len(q2C2) == len(q2C1) and not CALLS)
check("C4 the repeat dispatch q2 line expects exactly the cells it can ask: %r" % result_line(outC1, "q2"),
      field(result_line(outC1, "q2"), "expected") == str(Q2_CELLS - 3))

# --- D. completed e1, missing q2 -----------------------------------------------------------------
print("D. e1 complete, q2 missing or short")
tmpD = new_dir()
real_load = e1_runner.load_q2_rows


def boom(*a, **k):
    raise RuntimeError("q2 loader broke")


e1_runner.load_q2_rows = boom
outD, rcD = run_in(tmpD, cost=1.0, e1_min=10.0, q2_min=10.0)
e1_runner.load_q2_rows = real_load
lD = result_line(outD, "q2")
check("D1 q2 loader failure: q2 result ABORTED, no q2 files, e1 rows all written, exit 0: %r" % lD,
      field(lD, "status") == "ABORTED" and not rows(tmpD, "e1_q2") and len(rows(tmpD, "e1")) >= len(ENTRIES) * len(ENGINE_NAMES) and rcD == 0)
check("D2 an ABORTED q2 raises a warning annotation", "::warning::q2 result: status=ABORTED" in outD)
check("D2b a COMPLETE q2 raises no warning", "::warning::q2 result" not in outA)

tmpD2 = new_dir()
real_run_engine = e1_runner.run_engine
state = {"n": 0}


def dying(br, name, fn, date_utc, supersedes=None, variant=1, **kw):
    if variant == 2:
        state["n"] += 1
        if state["n"] > 3:
            raise RuntimeError("q2 pass died after 3 cells")
    return real_run_engine(br, name, fn, date_utc, supersedes, variant=variant, **kw)


e1_runner.run_engine = dying
outD2, rcD2 = run_in(tmpD2, cost=1.0, e1_min=10.0, q2_min=10.0)
e1_runner.run_engine = real_run_engine
lD2 = result_line(outD2, "q2")
check("D3 a q2 pass that dies mid-way reports ABORTED with expected=%d written=3 missing=%d: %r"
      % (Q2_CELLS, Q2_CELLS - 3, lD2),
      field(lD2, "status") == "ABORTED" and field(lD2, "expected") == str(Q2_CELLS)
      and field(lD2, "written") == "3" and field(lD2, "missing") == str(Q2_CELLS - 3) and rcD2 == 0)

tmpD3 = new_dir()
outD3, rcD3 = run_in(tmpD3, env={"E1_DISABLE_Q2": "1"}, cost=1.0, e1_min=10.0, q2_min=10.0)
lD3 = result_line(outD3, "q2")
check("D4 E1_DISABLE_Q2: q2 result DISABLED, e1 rows complete, no q2 files: %r" % lD3,
      field(lD3, "status") == "DISABLED" and not rows(tmpD3, "e1_q2") and not budget_rows(rows(tmpD3, "e1")))

tmpD4 = new_dir(q2=False)
outD4, _ = run_in(tmpD4, cost=1.0, e1_min=10.0, q2_min=10.0)
check("D5 no q2 roster: q2 result NO_ROSTER, not COMPLETE: %r" % result_line(outD4, "q2"),
      field(result_line(outD4, "q2"), "status") == "NO_ROSTER")

# --- H. a repeat dispatch for an earlier date keeps that date -----------------------------------
print("H. historical date")
tmpH = new_dir()
OLD = "2026-11-23"
d = os.path.join(tmpH, "corpus", "e1_q2")
os.makedirs(d)
seed = [("%s_%s_%s_%s" % ("NB-CZ-Q2API", OLD, e1_runner.slugify(e["business"]), eng), e, eng)
        for e in ENTRIES for eng in ("openai", "anthropic")]
for cid, e, eng in seed:
    json.dump({"check_id": cid, "date_utc": OLD, "engine": eng, "run_status": "FAILED", "prompt_variant": 2,
               "session_note": "FAILED RUN: TIMEOUT_BUDGET seeded"}, open(os.path.join(d, cid + ".json"), "w"))
outH, _ = run_in(tmpH, env={"E1_ONLY_ENGINES": "openai,anthropic", "E1_ONLY_FAILED": "1", "E1_DATE_UTC": OLD},
                 cost=1.0, e1_min=10.0, q2_min=10.0)
newH = [(n, r) for n, r in rows(tmpH, "e1_q2") if re.search(r"_r\d+\.json$", n)]
check("H1 the earlier-date rerun asked exactly the %d failed cells, wrote _rN rows dated %s, none dated today"
      % (len(seed), OLD), len(newH) == len(seed) and all(("_%s_" % OLD) in n and r.get("date_utc") == OLD for n, r in newH)
      and not [n for n, _ in rows(tmpH, "e1_q2") if ("_%s_" % TODAY) in n])
check("H2 each new row names its FAILED row", {r.get("rerun_supersedes") for _, r in newH} == {c for c, _, _ in seed})

# --- I. second pass belongs to e1 and runs before q2 ------------------------------------------------
print("I. second pass on the e1 clock, before q2")
tmpI = new_dir()
gem_seen = [0]
costI = [1.0]
engI = {k: fake(k, costI) for k in ENGINE_NAMES}
real_gem = engI["gemini"]


def gem_503_once(prompt):
    gem_seen[0] += 1
    if gem_seen[0] == 1:
        CALLS.append(("gemini", prompt))
        return False, "", [], "HTTP 503 try later"
    return real_gem(prompt)


engI["gemini"] = gem_503_once
outI, _ = run_in(tmpI, cost=1.0, e1_min=10.0, q2_min=10.0, engines=engI)
callsI = list(CALLS)
first_q2 = next(i for i, c in enumerate(callsI) if c[1].startswith("I need help"))
gem_q1 = [i for i, c in enumerate(callsI) if c[0] == "gemini" and not c[1].startswith("I need help")]
check("I1 the prompt_1 gemini retry ran before the first q2 call (positions %s, first q2 at %d)" % (gem_q1, first_q2),
      len(gem_q1) == len(ENTRIES) + 1 and max(gem_q1) < first_q2)
lI = result_line(outI, "e1")
check("I2 the e1 result counts the second pass: %r" % lI,
      field(lI, "second_pass_asked") == "1" and field(lI, "second_pass_recovered") == "1" and field(lI, "status") == "COMPLETE")
tmpI0 = new_dir()
outI0, _ = run_in(tmpI0, cost=1.0, e1_min=10.0, q2_min=10.0)
l0 = result_line(outI0, "e1")
check("I2b e1 row totals include the retry row: written +1, ok unchanged, failed 1 (control %r, retry %r)" % (l0, lI),
      int(field(lI, "written")) == int(field(l0, "written")) + 1 and field(lI, "ok") == field(l0, "ok")
      and field(lI, "failed") == "1" and field(l0, "failed") == "0")
check("I3 q2 still wrote every cell OK after the retry", status_counts(rows(tmpI, "e1_q2")) == {"OK": Q2_CELLS})

# --- M. two roster rows sharing one slug are asked once on an only_failed dispatch --------------------
print("M. shared slug, only_failed")
DUP = [entry("Acme Dental", "Who is the best dentist in Testville?", "Test Town TX", "dentists"),
       entry("Acme-Dental", "Who is the best roofer in Otherburg?", "Otherburg TX", "roofers")]
tmpM = new_dir(DUP, q2=False)
dd = q2doc(DUP)
dd["rows"][1]["cut_slug"] = "cut-acme_dental_two"
json.dump(dd, open(os.path.join(tmpM, "roster", "e1_q2.json"), "w"))
os.makedirs(os.path.join(tmpM, "corpus", "e1_q2"))
sid = "NB-CZ-Q2API_%s_acme_dental_openai" % TODAY
json.dump({"check_id": sid, "date_utc": TODAY, "engine": "openai", "run_status": "FAILED", "prompt_variant": 2,
           "session_note": "FAILED RUN: TIMEOUT_BUDGET seeded"}, open(os.path.join(tmpM, "corpus", "e1_q2", sid + ".json"), "w"))
outM, _ = run_in(tmpM, env={"E1_ONLY_ENGINES": "openai", "E1_ONLY_FAILED": "1", "E1_DATE_UTC": TODAY},
                 cost=1.0, e1_min=10.0, q2_min=10.0)
q2calls = [c for c in CALLS if c[1].startswith("I need help")]
check("M1 one FAILED cell shared by two roster rows is asked once (%d q2 calls, %d files): %r"
      % (len(q2calls), len(rows(tmpM, "e1_q2")), result_line(outM, "q2")),
      len(q2calls) == 1 and len(rows(tmpM, "e1_q2")) == 2 and field(result_line(outM, "q2"), "expected") == "1")

# --- N. a second pass that dies mid-way keeps the rows it already wrote in the e1 result ---------------
print("N. second pass aborts")
tmpN = new_dir()
gem_n = [0]
engN = {k: fake(k, [1.0]) for k in ENGINE_NAMES}
real_gem_n = engN["gemini"]


def gem_503_twice(prompt):
    gem_n[0] += 1
    if gem_n[0] <= 2:
        CALLS.append(("gemini", prompt))
        return False, "", [], "HTTP 503 try later"
    return real_gem_n(prompt)


engN["gemini"] = gem_503_twice
real_run_engine_n = e1_runner.run_engine
sp_calls = [0]


def dies_on_second_retry(br, name, fn, date_utc, supersedes=None, variant=1, **kw):
    if kw.get("second_pass"):
        sp_calls[0] += 1
        if sp_calls[0] == 2:
            raise RuntimeError("second pass died on its second cell")
    return real_run_engine_n(br, name, fn, date_utc, supersedes, variant=variant, **kw)


e1_runner.run_engine = dies_on_second_retry
outN, _ = run_in(tmpN, cost=1.0, e1_min=10.0, q2_min=10.0, engines=engN)
e1_runner.run_engine = real_run_engine_n
lN = result_line(outN, "e1")
check("N1 the e1 result keeps the retry that was written before the second pass died: %r" % lN,
      field(lN, "second_pass_asked") == "1" and field(lN, "second_pass_recovered") == "1"
      and int(field(lN, "written")) == int(field(l0, "written")) + 1 and "second pass aborted" in outN)
check("N2 q2 still ran to the end after the second pass aborted", field(result_line(outN, "q2"), "status") == "COMPLETE")

# --- J. the SERP call is on the e1 clock; the serp shard has no q2 cells -----------------------------
print("J. SERP and the serp shard")
SERP_CALLS = []


def slow_serp(q, top_n=10):
    SERP_CALLS.append(q)
    REAL_TIME.sleep(3)
    return True, "<html></html>", [], ""


e1_runner.fetch_serp = slow_serp
tmpJ = new_dir([ENTRIES[0]])
t0 = REAL_TIME.monotonic()
outJ, _ = run_in(tmpJ, env={"E1_DISABLE_Q2": "1", "E1_ONLY_ENGINES": "serp"}, e1_min=0.02, q2_min=0.02,
                 call_s=100.0, real_clock=True, engines={"openai": fake("openai", [1.0])}, real_serp=True)
elJ = REAL_TIME.monotonic() - t0
rowsJ = rows(tmpJ, "e1")
check("J1 a SERP call is clipped to the e1 clock (returned in %.1f s, not 3)" % elJ, elJ < 2.4)
check("J2 the clipped SERP row is FAILED with TIMEOUT_BUDGET, counted in the e1 result: %r" % result_line(outJ, "e1"),
      len(rowsJ) == 1 and budget_rows(rowsJ) and field(result_line(outJ, "e1"), "budget_skipped") == "1")
del SERP_CALLS[:]
tmpJ2 = new_dir()
outJ2, _ = run_in(tmpJ2, cost=20.0, e1_min=1.0, q2_min=10.0, real_serp=True)   # e1 clock spent by the engine cells
serp_rows = [(n, r) for n, r in rows(tmpJ2, "e1") if n.startswith("NB-CZ-SERP")]
check("J3 SERP cells after a spent e1 clock are not called and carry TIMEOUT_BUDGET (%d rows, %d calls)"
      % (len(serp_rows), len(SERP_CALLS)), serp_rows and not SERP_CALLS and len(budget_rows(serp_rows)) == len(serp_rows))
e1_runner.fetch_serp = lambda q, top_n=10: (False, "", [], "HTTP 500 stub")
tmpJ3 = new_dir()
outJ3, _ = run_in(tmpJ3, env={"E1_ONLY_ENGINES": "serp"}, cost=1.0, e1_min=10.0, q2_min=10.0, real_serp=True)
l3 = result_line(outJ3, "q2")
check("J4 the serp shard asks no engine cell and no q2 cell: q2 expected=0 COMPLETE, no engine call: %r" % l3,
      field(l3, "expected") == "0" and field(l3, "status") == "COMPLETE" and not CALLS)
e1_runner.fetch_serp = REAL_FETCH_SERP

# --- K. dropped roster rows are never a complete q2 ---------------------------------------------------
print("K. roster problems")
tmpK = new_dir()
bad = q2doc(ENTRIES)
bad["rows"][1]["prompt_1_ref"] = "a stale prompt that is not in the roster"
json.dump(bad, open(os.path.join(tmpK, "roster", "e1_q2.json"), "w"))
outK, _ = run_in(tmpK, cost=1.0, e1_min=10.0, q2_min=10.0)
lK = result_line(outK, "q2")
check("K1 a stale q2 row dropped by validation makes the result PARTIAL_ROSTER with a warning: %r" % lK,
      field(lK, "status") == "PARTIAL_ROSTER" and field(lK, "roster_problems") not in (None, "0")
      and "::warning::q2 result: status=PARTIAL_ROSTER" in outK)

# --- E. no stray writes, private raw handling ---------------------------------------------------
print("E. writes stay in the temp corpus")
before = SNAP_BEFORE
found = []
for root, dirs, files in os.walk(tmpA):
    for f in files:
        found.append(os.path.relpath(os.path.join(root, f), tmpA).replace("\\", "/"))
allowed = ("roster/", "corpus/e1/", "corpus/e1_q2/", "private_e1/")
check("E1 every file written by a run is under roster, corpus/e1, corpus/e1_q2 or private_e1",
      all(f.startswith(allowed) for f in found))
after = set(glob.glob(os.path.join(REPO, "corpus", "**"), recursive=True)) | set(glob.glob(os.path.join(REPO, "private_e1", "**"), recursive=True))
check("E2 nothing was written under the repo's own corpus or private_e1", before == after)
pub = [r for _, r in q2A if r.get("engine") == "perplexity" and r.get("run_status") == "OK"]
priv = glob.glob(os.path.join(tmpA, "private_e1", "NB-CZ-Q2API_*perplexity*.json"))
check("E3 a held engine's public q2 row has no raw text and the full text is in the private copy",
      bool(pub) and all(r.get("answer_verbatim") == "" and r.get("answer_private") for r in pub) and bool(priv)
      and all(ANSWER in open(p, encoding="utf-8").read() for p in priv))

pubB = [r for _, r in q2B if r.get("engine") == "perplexity" and r.get("run_status") == "OK"]
privB = glob.glob(os.path.join(tmpB, "private_e1", "NB-CZ-Q2API_*perplexity*.json"))
check("E4 same on the partial-budget run: held-engine q2 rows are redacted in public, full text private",
      bool(pubB) and all(r.get("answer_verbatim") == "" for r in pubB) and bool(privB))

# --- F. one slow call cannot pass the clock ------------------------------------------------------
print("F. slow call clipped to the clock left")
tmpF = new_dir([ENTRIES[0]])


def slow(prompt):
    REAL_TIME.sleep(5)
    return True, ANSWER, [], ""


t0 = REAL_TIME.monotonic()
outF, _ = run_in(tmpF, env={"E1_DISABLE_Q2": "1"}, e1_min=0.02, q2_min=0.02, call_s=100.0, real_clock=True,
                 engines={"openai": slow})    # e1 clock 1.2 s, the call would take 5 s
elF = REAL_TIME.monotonic() - t0
rowsF = rows(tmpF, "e1")
check("F1 the e1 call was clipped to the clock left (returned in %.1f s, not 5)" % elF, elF < 3.5)
check("F2 the clipped cell is a TIMEOUT_BUDGET row", len(rowsF) == 1 and budget_rows(rowsF))
tmpF2 = new_dir([ENTRIES[0]])
t0 = REAL_TIME.monotonic()
outF2, _ = run_in(tmpF2, e1_min=10.0, q2_min=0.02, call_s=100.0, real_clock=True, engines={"openai": slow})
elF2 = REAL_TIME.monotonic() - t0
# q1 slow call takes the full 5 s (e1 clock is large); q2's one call is clipped to ~1.2 s
check("F3 the q2 call was clipped to the q2 clock (whole run %.1f s, e1 call 5 s + q2 <= 2.5 s)" % elF2, elF2 < 9.0)

# --- G. serial and shard paths -------------------------------------------------------------------
print("G. serial backstop and shard path")
tmpS = new_dir()
shard_cells = {}
for eng in ENGINE_NAMES:
    out, _ = run_in(tmpS, env={"E1_ONLY_ENGINES": eng}, cost=1.0, e1_min=10.0, q2_min=10.0)
    shard_cells[eng] = [c for c in CALLS]
allc = [c for v in shard_cells.values() for c in v]
check("G1 four shard-style runs: each asked only its own engine, no call repeated, %d calls in all" % len(allc),
      all(c[0] == eng for eng, v in shard_cells.items() for c in v) and len(allc) == len(set(allc))
      and len(allc) == 2 * len(ENTRIES) * len(ENGINE_NAMES))
q2S = rows(tmpS, "e1_q2")
names = [n for n, _ in q2S]
check("G2 the shard passes together wrote each q2 cell exactly once (%d files, %d unique cells)" % (len(names), Q2_CELLS),
      len(names) == Q2_CELLS and len(set(names)) == Q2_CELLS and not [n for n in names if re.search(r"_r\d+\.json$", n)])
line = result_line(out, "q2")
check("G3 a shard's q2 result expects only its engine's cells (%d): %r" % (len(ENTRIES), line),
      field(line, "expected") == str(len(ENTRIES)) and field(line, "status") == "COMPLETE")

wf_serial = open(os.path.join(REPO, ".github", "workflows", "e1-check-runner.yml"), encoding="utf-8").read()
wf_shard = open(os.path.join(REPO, ".github", "workflows", "e1-shard-runner.yml"), encoding="utf-8").read()
check("G4 both workflows share the e1-daily-record group and never cancel a running collector",
      all("group: e1-daily-record" in w and "cancel-in-progress: false" in w for w in (wf_serial, wf_shard)))
check("G5 the serial backstop guard still skips when the day's record exists",
      "NB-CZ-API_" in wf_serial.split("Backstop guard")[1].split("Set up Python")[0])


def timeouts(text):
    return [int(m) for m in re.findall(r"timeout-minutes:\s*(\d+)", text)]


# the runner prints the defaults it uses; read them from a fresh interpreter with no env set
import subprocess  # noqa: E402
probe = subprocess.run([sys.executable, "-I", "-c",
                        "import sys; sys.path.insert(0, %r); import e1_runner as r; "
                        "print(r.RUN_BUDGET_MIN, getattr(r, 'Q2_BUDGET_MIN', 0))" % HERE],
                       capture_output=True, text=True, env={k: v for k, v in os.environ.items() if not k.startswith("E1_")})
e1_def, q2_def = [float(x) for x in probe.stdout.split()]
total = e1_def + q2_def
check("G6 default e1 allowance is unchanged at 170 min (%s) and q2 has its own %s min" % (e1_def, q2_def),
      e1_def == 170 and q2_def > 0)
serial_step = int(re.search(r"Run the E1 check runner\s+if:[^\n]*\n\s+timeout-minutes:\s*(\d+)", wf_serial).group(1))
serial_job = int(re.search(r"run-e1-check:.*?timeout-minutes:\s*(\d+)", wf_serial, re.S).group(1))
shard_step = int(re.search(r"Run the shard[^\n]*\n\s+timeout-minutes:\s*(\d+)", wf_shard).group(1))
shard_job = int(re.search(r"  shard:.*?timeout-minutes:\s*(\d+)", wf_shard, re.S).group(1))
check("G7 serial step timeout %d >= e1 + q2 (%d) + 10 min of slack" % (serial_step, total), serial_step >= total + 10)
check("G8 serial job timeout %d leaves >= 15 min after the step %d for the private push, sources build and commit"
      % (serial_job, serial_step), serial_job >= serial_step + 15)
check("G9 shard step timeout %d >= e1 + q2 (%d) + 10 min of slack" % (shard_step, total), shard_step >= total + 10)
check("G10 shard job timeout %d leaves >= 10 min after the step %d for the private raw push"
      % (shard_job, shard_step), shard_job >= shard_step + 10)
check("G11 neither workflow passes a q2 budget variable the runner does not read",
      "E1_Q2_BUDGET_MIN" in wf_serial and "E1_Q2_BUDGET_MIN" in wf_shard)

def probe_env(extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith("E1_")}
    env.update(extra)
    r = subprocess.run([sys.executable, "-I", "-c",
                        "import sys; sys.path.insert(0, %r); import e1_runner as r; print(r.RUN_BUDGET_MIN, r.Q2_BUDGET_MIN)" % HERE],
                       capture_output=True, text=True, env=env)
    return [float(x) for x in r.stdout.strip().splitlines()[-1].split()]


check("L1 an oversized q2 variable is clamped so e1 + q2 never plans past 210 (60 asked -> 40)",
      probe_env({"E1_Q2_BUDGET_MIN": "60"}) == [170.0, 40.0])
check("L2 a raised e1 variable shrinks q2 instead of the sum (e1 200 -> q2 10)",
      probe_env({"E1_RUN_BUDGET_MIN": "200"}) == [200.0, 10.0])
check("L3 a smaller q2 variable is honoured (15 -> 15)", probe_env({"E1_Q2_BUDGET_MIN": "15"}) == [170.0, 15.0])
check("L4 an e1 variable far above the cap is held at 200, leaving q2 its 10 (240 -> 200 and 10)",
      probe_env({"E1_RUN_BUDGET_MIN": "240"}) == [200.0, 10.0])
check("L5 a typo in either variable falls back to the defaults and never stops the import (40m, 1h)",
      probe_env({"E1_Q2_BUDGET_MIN": "40m", "E1_RUN_BUDGET_MIN": "1h"}) == [170.0, 40.0])
check("L6 a blank variable is the default", probe_env({"E1_Q2_BUDGET_MIN": "", "E1_RUN_BUDGET_MIN": ""}) == [170.0, 40.0])

for d in (tmpM, tmpN, tmpI0, tmpA, tmpB, tmpD, tmpD2, tmpD3, tmpD4, tmpF, tmpF2, tmpS, tmpH, tmpI, tmpJ, tmpJ2, tmpJ3, tmpK):
    shutil.rmtree(d, ignore_errors=True)
print("ALL PASS" if not FAILS else "%d FAILED: %s" % (len(FAILS), FAILS))
sys.exit(1 if FAILS else 0)
