# -*- coding: utf-8 -*-
"""
Daily live signal check for the ASI tactical satellite-sleeve strategy: the
Shanghai Composite line of indices.py, as one JSON object on stdout. Same
inputs, same ledger of published states, same answer -- this file only
reshapes the output for the asi-signal-check skill. It is read-only: only the
scheduled run records days (indices.py --record).

If the state differs from the last published one, `triggered` is true, an
alert goes to stderr, and `satellite_target_weight` is what to move the
sleeve to. If `signal_ok` is false too many inputs are missing: states are
held and nothing should be traded on the reading.

Exit code is 0 on a quiet day too (it is not an error); callers inspect the JSON.

Usage:
    python asi/check_signal.py [--reserve AMOUNT --funds N [--invested AMOUNT]]

--reserve   the flexible cash sleeve the strategy manages (core holdings are
            never part of it and never sold)
--funds     how many funds the sleeve is spread over, evenly
--invested  how much of the sleeve is in the funds right now; without it only
            the target amount is given, not an order size
"""
import argparse
import json
import sys

import actionable as A
import indices

ALERT = (
    "ASI ACTION SIGNAL -- %s\n"
    "5-day smoothed ASI = %.1f (raw today = %.1f, input coverage %.0f%%)\n"
    "State change: %s -> %s%s\n"
    "Action: place an order to move your tactical satellite sleeve to %.0f%% "
    "invested (the rest stays in cash/money-market).\n"
    "This is a FIRST-CROSSING trigger -- do not repeat the order if the state "
    "is unchanged tomorrow."
)


def reshape(res):
    s = res["indices"][0]
    out = {
        "date": s["date"], "close": s["close"],
        "asi_today": s["asi_today"], "asi_smoothed_5d": s["asi_smoothed_5d"],
        "coverage": s["coverage"], "missing_inputs": s["missing_inputs"],
        "estimated_inputs": s["estimated_inputs"], "signal_ok": s["signal_ok"],
        "prior_state": s["prior_state"], "new_state": s["state"],
        "satellite_target_weight": s["satellite_target_weight"],
        "triggered": s["triggered"], "trigger_reason": s["trigger_reason"], "trigger_date": s["trigger_date"],
        "heat": s["heat"], "heat_trim_threshold": A.HEAT_TRIM_ENTER,
        "ledger": res["ledger"], "source_notes": res["source_notes"],
        "guidance": {"rarity": s["rarity"], "odds": s["odds"]},
    }
    if "sleeve_plan" in s:
        out["sleeve_plan"] = s["sleeve_plan"]
    if s["triggered"]:
        why = {"heat": " (trigger: short-term overheating, heat %.0f%%)" % ((s["heat"] or 0) * 100),
               "asi": " (trigger: smoothed ASI in the 52-75 band)"}.get(s["trigger_reason"], "")
        out["alert"] = ALERT % (s["date"], s["asi_smoothed_5d"], s["asi_today"], s["coverage"] * 100,
                                s["prior_state"], s["state"], why, s["satellite_target_weight"] * 100)
    return out


def main(argv=None):
    p = argparse.ArgumentParser(description="Daily ASI signal check.")
    p.add_argument("--reserve", type=float)
    p.add_argument("--funds", type=int, default=1)
    p.add_argument("--invested", type=float)
    a = p.parse_args(argv)
    out = reshape(indices.run(a.reserve, a.funds, a.invested, symbols=[indices.PRIMARY]))
    if "alert" in out:
        print(out["alert"], file=sys.stderr)
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
