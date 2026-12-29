# -*- coding: utf-8 -*-
"""Unit tests for the live-signal safeguards: input coverage gate, buy-tier
ladder, ledger continuity, frozen inputs, option-IV estimate. No network.
Run: python tests/test_live_signal.py"""
import datetime as dt
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "asi"))
import actionable as A  # noqa: E402
import compute as C  # noqa: E402
import erp  # noqa: E402
import fetch  # noqa: E402
import guidance as G  # noqa: E402
import indices as I  # noqa: E402
import iv  # noqa: E402
import live_store as LS  # noqa: E402

PASS = FAIL = 0
ICE, ADD = "Ice-cold (full)", "Pessimistic (add)"


def ok(cond, msg):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  [PASS] " + msg)
    else:
        FAIL += 1
        print("  [FAIL] " + msg)


print("Member coverage")
FULL = {k: 1.0 for k in I.history.V2_KEYS}
cov = lambda *drop: C.member_coverage({k: (None if k in drop else v) for k, v in FULL.items()})  # noqa: E731
ok(cov() == 1.0, "all inputs present -> 1.0")
ok(cov("erp") == 0.725 and cov("broken_net_rate") == 0.725, "each valuation input is worth 27.5%")
ok(max(cov("erp"), cov("iv_temp"), cov("margin_chg5", "margin_buy_ratio")) < C.MIN_MEMBER_COVERAGE,
   "losing ERP, implied volatility, or both margin series stops the signal")
ok(min(cov("limit_up_rate", "limit_down_rate", "max_consec_limit"), cov("margin_chg5")) >= C.MIN_MEMBER_COVERAGE,
   "losing the limit pools or one margin series does not")

print("\nBuy-tier ladder")
states = lambda scores, start=A.NEUTRAL: [s for m in [A.StateMachine(start)] for s in  # noqa: E731
                                         [m.step(x, 0.1, 100.0)[0] for x in scores]]
ok(states([30, 27, 14, 10]) == [A.NEUTRAL, ADD, ICE, ICE], "a slide through 28 and then 15 reaches ice-cold")
ok(states([24, 25, 27, 39, 40], ICE) == [ICE, ADD, ADD, ADD, A.NEUTRAL], "it steps back to add at 25, to neutral at 40")
ok(states([41], ICE) == [A.NEUTRAL], "a jump straight past 40 goes to neutral")

print("\nState machine snapshot")
scores = [40, 41, 42, 43, 60, 58, 50, 45, 30, 27, 14, 26, 41, 40, 40]
heats = [0.2, 0.95] + [0.3] * 13
closes = [100, 100, 99, 97, 96, 95, 93, 91, 89, 88, 80, 85, 90, 91, 92]
for cut in range(1, len(scores)):
    whole, a = A.StateMachine(), A.StateMachine()
    w = [whole.step(*x) for x in zip(scores, heats, closes)]
    for x in list(zip(scores, heats, closes))[:cut]:
        a.step(*x)
    b = A.StateMachine.restore(a.snapshot())
    if [b.step(*x) for x in list(zip(scores, heats, closes))[cut:]] != w[cut:]:
        ok(False, "restoring after day %d diverges" % cut)
        break
else:
    ok(True, "a machine restored after any day continues exactly like the uninterrupted one")
m = A.StateMachine()
m.step(40, 0.95, 100.0)
for _ in range(A.HEAT_TRIM_MAX_DAYS):
    m = A.StateMachine.restore(m.snapshot())
    last = m.step(40, 0.3, 100.0)[0]
ok(last == A.NEUTRAL, "the 120-day limit of a heat trim survives a restart every day")

print("\nRecorded inputs")
row = lambda est=(), **kw: dict({k: kw.get(k) for k in LS.INPUT_KEYS}, estimated=set(est))  # noqa: E731
stored = {"2026-01-0%d" % d: row(erp=5.0, limit_up_rate=(None if d == 1 else 1.0)) for d in range(1, 7)}
fresh = {"2026-01-0%d" % d: row(erp=6.0, limit_up_rate=(2.0 if d == 1 else None)) for d in range(1, 8)}
m = LS.merge_inputs(stored, fresh)
ok([m["2026-01-0%d" % d]["erp"] for d in (1, 4, 5, 7)] == [5.0, 5.0, 6.0, 6.0], "only the newest days can be revised")
ok(m["2026-01-06"]["limit_up_rate"] == 1.0, "a value the source no longer serves is kept")
ok(m["2026-01-01"]["limit_up_rate"] == 2.0, "a blank on an old day can still be filled")
m = LS.merge_inputs({"d": row(iv_temp=15.0)}, {"d": row(("iv_temp",), iv_temp=16.0)})
ok(m["d"]["iv_temp"] == 15.0, "an estimate never replaces an official value")
m = LS.merge_inputs({"d": row(("iv_temp",), iv_temp=16.0)}, {"d": row(iv_temp=15.0)})
ok(m["d"]["iv_temp"] == 15.0 and not m["d"]["estimated"], "an official value replaces an estimate and clears the flag")

print("\nLedger continuity (synthetic index, no network)")
days = [(dt.date(2026, 1, 1) + dt.timedelta(i)).isoformat() for i in range(40)]
CLOSES = {d: 100.0 for d in days}
RAW = {}


def world(score_of, upto):
    """build_index on fake data where each day's score is score_of(date)."""
    use = [d for d in days if d <= upto]
    I.fetch.index_daily = lambda sym="x": [[d, CLOSES[d], 1.0] for d in use]
    I.series.index_panel = lambda idx: [{"date": d, "close": c, **{k: 1.0 for k in I.INDEX_KEYS}} for d, c, _v in idx]
    I.heat_mod.series_by_date = lambda idx: {d: 0.2 for d, _c, _v in idx}
    hist = {d: {k: 1.0 for k in I.MARKET_KEYS} for d in use if d <= days[9]}
    live = {d: dict({k: 1.0 for k in I.MARKET_KEYS}, estimated=set()) for d in use if d > days[9]}
    for d, drop in RAW.items():
        if d in live:
            for k in drop:
                live[d][k] = None
    it = iter(use)
    I.compute = lambda vals, require_valuation: {"score": score_of(next(it))}
    return hist, live


def daily_run(score_of, today, published):
    hist, live = world(score_of, today)
    ds = I.build_index("x", hist, live, published)
    s = I.summarize("x", "x", ds, "2026-01-01", published)
    start = max(published) if published else ds[-2]["date"]
    return s, dict(published, **{d["date"]: I.ledger_row("x", d) for d in ds if d["date"] > start})


cold = lambda d: 50.0 if d < days[20] else 20.0  # noqa: E731   smoothed crosses 28 on days[23]
led, fired = {}, []
for d in days[15:30]:
    s, led = daily_run(cold, d, led)
    if s["triggered"]:
        fired.append((d, s["prior_state"], s["state"]))
ok(fired == [(days[23], A.NEUTRAL, ADD)], "daily runs fire exactly once, on the crossing day")
s, _ = daily_run(cold, days[29], led)
ok(not s["new_session"] and not s["triggered"], "a second run on the same trading day (or a holiday) fires nothing")

led = {}
for d in days[15:30]:
    if d in (days[23], days[24]):
        continue                                   # the scheduled run failed on the crossing day
    s, led = daily_run(cold, d, led)
    if d == days[25]:
        ok(s["triggered"] and s["trigger_date"] == days[23] and s["state"] == ADD,
           "a crossing missed by failed runs fires on the next run, with its own date")
ok(set(days[23:26]) <= set(led), "the missed days are written to the ledger too")

warmer = lambda d: 50.0 if d < days[20] else 35.0  # noqa: E731   the past is revised: never crossed
s, _ = daily_run(warmer, days[30], led)
ok(s["state"] == ADD and s["transitions_ytd"][-1]["date"] == days[23] and not s["triggered"],
   "revised inputs cannot rewrite a published state change")

RAW = {d: ("erp",) for d in days[20:]}
led, seen = {}, []
for d in days[15:30]:
    s, led = daily_run(cold, d, led)
    seen.append((s["signal_ok"], s["outage_started"], s["triggered"], s["state"]))
ok(all(x[3] == A.NEUTRAL and not x[2] for x in seen), "readings with ERP missing never move the state")
ok(sum(x[1] for x in seen) == 1 and seen[5][1], "the outage is announced once, on its first day")
ok(s["asi_smoothed_5d"] == 50.0 and s["asi_today"] == 20.0, "the smoothed score shown is the last valid one")
RAW = {}
s, _ = daily_run(cold, days[30], led)
ok(s["outage_ended"], "recovery is reported")

print("\nHow far back to fetch")
through, tail = days[9], days[10:]
full = {d: row(**{k: 1.0 for k in LS.INPUT_KEYS}) for d in tail}
ok(I.fetch_window(days, full, through) == 15, "everything stored -> just the newest days")
ok(I.fetch_window(days, dict(full, **{days[12]: row(**{k: 1.0 for k in LS.INPUT_KEYS if k != "erp"})}), through) == 34,
   "a stored day without ERP is fetched again")
ok(I.fetch_window(days, dict(full, **{days[12]: row(**{k: 1.0 for k in LS.INPUT_KEYS if "limit" not in k})}), through) == 15,
   "a stored day without limit pools is not (the source no longer has it)")

print("\nSleeve plan without a known position")
p = G.sleeve_plan(0.75, 1_000_000, 5, triggered=True)
ok(p["target_invested"] == 750_000 and p["order_total"] is None and p["action"] == "adjust_to_target",
   "only the target is given, no guessed order size")
ok(G.sleeve_plan(0.75, 1_000_000, 5, invested=0, triggered=True)["order_total"] == 750_000,
   "nothing invested -> the whole target is the order")

print("\nSources")
ok(fetch.drop_open_session([["2026-12-28", 1, 1]], dt.datetime(2026, 12, 28, 6, 0)) == [], "14:00 Beijing: today's bar dropped")
ok(len(fetch.drop_open_session([["2026-12-28", 1, 1]], dt.datetime(2026, 12, 28, 11, 30))) == 1, "19:30 Beijing: kept")
ok(erp.complete_months({"2026-11-30": 1, "2026-12-28": 2}, "2026-12-29") == {"2026-11-30": 1},
   "the running month's provisional PE is not used")
ok(iv._expiry("2701") == dt.date(2027, 1, 27), "contracts expire on the fourth Wednesday")
flat = [("510050%s%sM02500" % (cp, ym), sgn * d, 0.2) for ym in ("2701", "2702") for cp, sgn in (("C", 1), ("P", -1))
        for d in (0.3, 0.45, 0.6)]
ok(abs(iv.atm30("2027-01-04", flat) - 20.0) < 1e-9, "a flat 20% surface gives 20")
ok(iv.atm30("2027-01-04", []) is None, "no contracts -> missing, not zero")

print("\nData branch round trip (local repositories)")
with tempfile.TemporaryDirectory() as tmp:
    git = lambda *a, cwd=None: subprocess.run(  # noqa: E731
        ("git", "-c", "user.name=t", "-c", "user.email=t@example.com") + a, cwd=cwd or os.path.join(tmp, "a"),
        check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.decode()
    git("init", "-q", "--bare", "o.git", cwd=tmp)
    git("init", "-q", "a", cwd=tmp)
    for n in LS.FILES:
        open(os.path.join(tmp, "a", n), "w").write("date\n")
    open(os.path.join(tmp, "a", "README.md"), "w").write("x\n")
    git("add", ".")
    git("commit", "-qm", "seed")
    git("remote", "add", "origin", os.path.join(tmp, "o.git"))
    git("push", "-q", "origin", "HEAD:refs/heads/" + LS.BRANCH)
    LS.HERE = os.path.join(tmp, "a", "asi")         # a subdirectory, as in the real repository
    os.makedirs(LS.HERE)
    LS.LIVE_DIR = os.path.join(LS.HERE, "live")
    LS.TIP = os.path.join(LS.LIVE_DIR, "branch_tip.txt")
    LS.pull()
    ok(LS.push("same") is False, "nothing changed -> no commit")
    LS.save_inputs({"2026-01-05": row(("iv_temp",), iv_temp=12.5, erp=6.0)})
    LS.save_signals({"x": led})
    ok(LS.push("day 1") is True, "new rows are pushed")
    LS.pull()
    back = LS.load_inputs()["2026-01-05"]
    ok(back["iv_temp"] == 12.5 and back["estimated"] == {"iv_temp"} and back["margin_chg5"] is None, "inputs round-trip")
    ok(LS.load_signals()["x"][days[29]]["state"] == led[days[29]]["state"], "signals round-trip")
    ok("README.md" in git("ls-tree", "--name-only", "refs/asi/live"), "other files on the branch are kept")
    stale = open(LS.TIP).read()
    LS.save_inputs({"2026-01-06": row(erp=6.1)})
    LS.push("day 2")
    open(LS.TIP, "w").write(stale)
    LS.save_inputs({"2026-01-07": row(erp=6.2)})
    try:
        LS.push("from a stale tip")
        ok(False, "a stale push must be refused")
    except RuntimeError:
        ok(True, "a push from a stale tip is refused, not forced")

print("\n" + "=" * 46)
print("%d passed, %d failed" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
