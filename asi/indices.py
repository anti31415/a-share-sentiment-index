# -*- coding: utf-8 -*-
"""
The ASI read through seven major indices.

Each index gets its own daily ASI, 5-day smoothing, overheating score, signal
state, and ten-year rarity / odds -- but only part of the model can actually
be index-specific with free data:

  per index    vol_temp, rsi14, bias60, drawdown (price and volume of the
               index itself) and the whole of heat.py (RSI, BIAS60, index
               volume; the financing-buy input is market-wide)
  market-wide  below-book rate, ERP, QVIX, margin balance / buy ratio, limit
               pools -- there is no free per-index source for these, so every
               index shares the same valuation, leverage and speculation
               backdrop (~83% of the score's weight)

So the seven ASI lines move together; what separates them is the
index-specific price action, the overheating trim, and above all the rarity
and odds, which are measured on each index's own history and forward
returns. The satellite-sleeve signal the strategy was backtested on is the
Shanghai Composite line (sh000001), which is all check_signal.py reports.

    python asi/indices.py [--record] [--reserve AMOUNT --funds N [--invested AMOUNT]] > out.json

Days after data/asi_history.csv come from the data branch (live_store.py):
inputs as they were recorded, and the states already published. A run only
steps the state machine over the days since the last recorded one, so
`triggered` means "differs from the state last published" -- a run that was
missed is caught up with, and running twice on one trading day (or on a
market holiday) triggers nothing. --record writes the new days to data/live/;
`python asi/live_store.py push` then publishes them. Without --record this is
read-only.

A live day with too many inputs missing (compute.MIN_MEMBER_COVERAGE) holds
every state: `signal_ok` is false and no order should be placed on it.

With --reserve, the primary index's entry also carries `sleeve_plan`, the
money view of its target weight. An order size needs --invested, what is
actually held; without it only the target amount is given.
"""
import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor

import actionable as A
import fetch
import guidance as G
import heat as heat_mod
import history
import iv
import live_store
import net
import run_daily
import series
from compute import compute, member_coverage, InsufficientData, MIN_MEMBER_COVERAGE

INDICES = [
    ("sh000001", "SSE Composite"),
    ("sz399001", "SZSE Component"),
    ("sz399006", "ChiNext"),
    ("sh000300", "CSI 300"),
    ("sh000680", "STAR Composite"),
    ("sh000016", "SSE 50"),
    ("sz399005", "SME 100"),
]
PRIMARY = "sh000001"
INDEX_KEYS = ("vol_temp", "rsi14", "bias60", "drawdown")
MARKET_KEYS = tuple(k for k in history.V2_KEYS if k not in INDEX_KEYS)
SMOOTH_N = 5
MAX_WINDOW = 90


def fetch_window(dates, stored, through):
    """How many of the latest trading days to fetch: back to the oldest live
    day that isn't stored, or is stored without an input the signal can't do
    without -- so the hole an outage leaves is filled once the source is back."""
    def incomplete(d):
        row = stored.get(d)
        return row is None or member_coverage(dict(dict.fromkeys(INDEX_KEYS, 0), **row)) < MIN_MEMBER_COVERAGE
    live = [d for d in dates if d > through]
    first = next((i for i, d in enumerate(live) if incomplete(d)), len(live))
    return min(max(15, len(live) - first + SMOOTH_N + 1), MAX_WINDOW)


def fetch_inputs(stored, through):
    """Freshly fetched market-wide inputs for the days that still need them."""
    window = fetch_window([r[0] for r in fetch.index_daily()], stored, through)
    _d, _vals, _ip, _bb, recent = run_daily.today_values(recent_n=window)
    fresh = {r["date"]: dict({k: r.get(k) for k in MARKET_KEYS}, estimated=set())
             for r in recent if r["date"] > through}
    need = [d for d, r in fresh.items()
            if r["iv_temp"] is None and (stored.get(d) or {}).get("iv_temp") is None]
    for d, v in iv.estimates(need).items():
        fresh[d]["iv_temp"] = v
        fresh[d]["estimated"].add("iv_temp")
    return fresh


def trailing_mean(vals, n=SMOOTH_N):
    out, buf = [], []
    for v in vals:
        if v is not None:
            buf.append(v)
            if len(buf) > n:
                buf.pop(0)
        out.append(sum(buf) / len(buf) if buf and v is not None else None)
    return out


def build_index(sym, history_inputs, live_inputs, published):
    """Every trading day of one index, oldest first. `published` is
    {date: ledger row}: those days keep the state they were published with,
    and the state machine continues from the last of them."""
    idx = fetch.index_daily(sym)
    panel = series.index_panel(idx)
    heat = heat_mod.series_by_date(idx)
    first, through = min(history_inputs), max(history_inputs)
    days = []
    for rec in panel:
        d = rec["date"]
        if d < first or (d <= through and d not in history_inputs):
            continue
        live = d > through
        # A live day nobody recorded has no market-wide inputs at all: it
        # stays in the series as a day the signal is held, not a silent skip.
        m = live_inputs.get(d, {}) if live else history_inputs[d]
        vals = {k: m.get(k) for k in MARKET_KEYS}
        vals.update({k: rec.get(k) for k in INDEX_KEYS})
        try:
            score = compute(vals, require_valuation=False)["score"]
        except InsufficientData:
            score = None
        cov = member_coverage(vals)
        # History predates some inputs (ERP before 2021-09), which is what the
        # thresholds were tuned on; the gate is for live days losing them.
        ok = score is not None and (not live or cov >= MIN_MEMBER_COVERAGE)
        days.append({"date": d, "close": rec["close"], "asi": score, "coverage": cov, "signal_ok": ok,
                     "heat": heat.get(d), "missing": [k for k in history.V2_KEYS if vals.get(k) is None],
                     "estimated": sorted(m.get("estimated", ()))})
    sm = trailing_mean([d["asi"] if d["signal_ok"] else None for d in days])
    last_pub = max(published) if published else ""
    machine, last_sm = A.StateMachine(), None
    for d, s in zip(days, sm):
        d["prior_state"] = machine.state
        row = published.get(d["date"])
        if row:
            machine = A.StateMachine.restore(row)
            d["reason"] = machine.trim_by if row["state"] != d["prior_state"] else None
            d["signal_ok"], s = row["signal_ok"], row["asi_sm"]
        elif d["date"] > last_pub or not published or d["date"] < min(published):
            _st, _w, d["reason"] = machine.step(s, d["heat"], d["close"])
        else:                       # a hole inside the ledger: state unknown, hold
            d["reason"], d["signal_ok"] = None, False
        last_sm = s if s is not None else last_sm
        d["sm"] = last_sm           # held days show the last valid reading
        d["snap"] = machine.snapshot()
        d["state"] = machine.state
        d["weight"] = A.STATE_WEIGHT[machine.state]
        d["trim_by"] = d["snap"]["trim_by"]
    return days


def summarize(sym, name, days, ytd_from, published):
    last = days[-1]
    prev = days[-2] if len(days) > 1 else last
    before = [d for d in days if d["date"] in published] or [prev]
    new_session = last["date"] not in published
    # What the user was last told; on a day already published, nothing is new.
    prior = before[-1]
    changed = [d for d in days if d["date"] > prior["date"] and d["state"] != d["prior_state"]]
    triggered = new_session and last["state"] != prior["state"]
    g_series = [(d["date"], d["close"], d["sm"]) for d in days if d["sm"] is not None]
    side = G.side_of(last["sm"], g_series)
    return {
        "symbol": sym, "name": name, "primary": sym == PRIMARY,
        "date": last["date"], "close": round(last["close"], 2),
        "change_pct": round((last["close"] / prev["close"] - 1) * 100, 2),
        "asi_today": last["asi"], "asi_smoothed_5d": round(last["sm"], 2),
        "coverage": last["coverage"], "missing_inputs": last["missing"], "estimated_inputs": last["estimated"],
        "signal_ok": last["signal_ok"], "new_session": new_session,
        "outage_started": new_session and not last["signal_ok"] and prior["signal_ok"],
        "outage_ended": new_session and last["signal_ok"] and not prior["signal_ok"],
        "heat": round(last["heat"], 3) if last["heat"] is not None else None,
        "prior_state": prior["state"] if new_session else last["state"], "state": last["state"],
        "satellite_target_weight": last["weight"],
        "triggered": triggered,
        "trigger_reason": changed[-1]["reason"] if triggered and changed else None,
        "trigger_date": changed[-1]["date"] if triggered and changed else None,
        "trim_by": last["trim_by"],
        "history_start": days[0]["date"],
        "rarity": G.rarity(last["sm"], g_series, side),
        "odds": G.odds(last["sm"], g_series, side),
        "ytd": [{"date": d["date"], "close": round(d["close"], 2), "asi_sm": round(d["sm"], 2),
                 "heat": round(d["heat"], 3) if d["heat"] is not None else None, "state": d["state"]}
                for d in days if d["date"] >= ytd_from and d["sm"] is not None],
        "transitions_ytd": [{"date": d["date"], "from": d["prior_state"], "to": d["state"], "reason": d["reason"]}
                            for d in days if d["date"] >= ytd_from and d["state"] != d["prior_state"]],
    }


def ledger_row(sym, d):
    r = lambda x, n: None if x is None else round(x, n)              # noqa: E731
    return dict({"date": d["date"], "symbol": sym, "close": d["close"], "asi": d["asi"],
                 "asi_sm": r(d["sm"], 4), "heat": r(d["heat"], 4), "signal_ok": d["signal_ok"]}, **d["snap"])


def run(reserve=None, funds=1, invested=None, record=False, symbols=None):
    try:
        live_store.pull()
        ledger = "synced"
    except Exception as e:                           # noqa: BLE001
        net.note("data branch", e)
        ledger = "unavailable"
    history_inputs = {r["date"]: {k: r.get(k) for k in MARKET_KEYS} for r in history.load()}
    through = max(history_inputs)
    stored, signals = live_store.load_inputs(), live_store.load_signals()
    live = live_store.merge_inputs(stored, fetch_inputs(stored, through))
    wanted = [(sym, name) for sym, name in INDICES if not symbols or sym in symbols]
    with ThreadPoolExecutor(max_workers=3) as ex:    # warms the cache build_index reads
        list(ex.map(fetch.index_daily, [sym for sym, _name in wanted]))
    out = []
    for sym, name in wanted:
        published = signals.get(sym, {})
        days = build_index(sym, history_inputs, live, published)
        if not days:
            continue
        out.append(summarize(sym, name, days, days[-1]["date"][:4] + "-01-01", published))
        if record:
            # The first recorded run starts the ledger at its own day.
            start = max(published) if published else days[-2]["date"]
            signals.setdefault(sym, {}).update(
                {d["date"]: ledger_row(sym, d) for d in days if d["date"] > start})
    if record and ledger != "synced":
        # Without the ledger there is no telling what was already published.
        for s in out:
            s.update(signal_ok=False, triggered=False, trigger_reason=None, trigger_date=None)
    elif record:
        live_store.save_inputs(live)
        live_store.save_signals(signals)
    for s in out:
        if reserve and s["primary"]:
            s["sleeve_plan"] = G.sleeve_plan(s["satellite_target_weight"], reserve, funds, invested, s["triggered"])
    return {"as_of": max(s["date"] for s in out), "ledger": ledger, "source_notes": list(net.NOTES), "indices": out}


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Seven-index ASI.")
    p.add_argument("--reserve", type=float)
    p.add_argument("--funds", type=int, default=1)
    p.add_argument("--invested", type=float)
    p.add_argument("--record", action="store_true", help="write the new days to data/live/")
    a = p.parse_args()
    json.dump(run(a.reserve, a.funds, a.invested, a.record), sys.stdout, ensure_ascii=False)
