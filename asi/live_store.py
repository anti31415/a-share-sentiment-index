# -*- coding: utf-8 -*-
"""
What has to survive between daily runs, kept on a data-only git branch.

  inputs.csv   the market-wide inputs of every trading day after the last row
               of data/asi_history.csv. Some sources only serve recent days
               (East Money's limit pools: ~14 trading days), so a day that is
               not written down is lost and its score changes later.
  signals.csv  the state each index was in after each daily run, exactly as
               published. Later runs continue from it instead of replaying
               the whole history: a revised input can no longer move a past
               state change, and a run that was missed is caught up with.

The scheduled run starts from a fresh clone, so both files live on the
branch BRANCH (nothing else is on it) and are cached in data/live/, which is
gitignored. Code changes go to master through pull requests; the daily run
only ever writes to the data branch. Market data only -- never put holdings
or amounts in these files, the repository is public.

    python asi/live_store.py push       # commit data/live/ to the data branch
"""
import csv
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
LIVE_DIR = os.path.join(HERE, "data", "live")
BRANCH = "claude/asi-live-data"
FILES = ("inputs.csv", "signals.csv")
TIP = os.path.join(LIVE_DIR, "branch_tip.txt")

INPUT_KEYS = ("broken_net_rate", "erp", "iv_temp", "margin_chg5", "margin_buy_ratio",
              "limit_up_rate", "limit_down_rate", "max_consec_limit")
INPUT_COLS = ("date",) + INPUT_KEYS + ("estimated",)
SIGNAL_COLS = ("date", "symbol", "close", "asi", "asi_sm", "heat", "state",
               "trim_by", "trim_days", "trim_close", "signal_ok")

# Margin and below-book figures for a day are published the next morning, so
# the evening run carries the previous value. The newest few days may still be
# corrected; anything older is final and only its blanks can be filled.
SETTLE_DAYS = 3


# ------------------------------------------------------------------ git
def _git(*args, **kw):
    p = subprocess.run(("git",) + args, cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       timeout=90, **kw)
    if p.returncode:
        raise RuntimeError("git %s: %s" % (args[0], p.stderr.decode("utf-8", "replace").strip()[:300]))
    return p.stdout


def pull():
    """Replaces data/live/ with the data branch's files. Raises if the branch
    can't be read -- the caller must not issue signals without the ledger."""
    _git("fetch", "-q", "origin", "+refs/heads/%s:refs/asi/live" % BRANCH)
    tip = _git("rev-parse", "refs/asi/live").decode().strip()
    blobs = [(name, _git("show", "%s:%s" % (tip, name))) for name in FILES]
    os.makedirs(LIVE_DIR, exist_ok=True)
    for name, raw in blobs:
        with open(os.path.join(LIVE_DIR, name), "wb") as f:
            f.write(raw)
    with open(TIP, "w") as f:
        f.write(tip)


def push(message):
    """Commits data/live/ on top of the tip pull() read. A plain
    (non-forced) push, so if anything else moved the branch meanwhile this
    fails instead of overwriting it. Returns False if nothing changed."""
    with open(TIP) as f:
        parent = f.read().strip()
    tree = "".join("100644 blob %s\t%s\n" % (
        _git("hash-object", "-w", "--no-filters", os.path.join(LIVE_DIR, n)).decode().strip(), n) for n in FILES)
    keep = [ln for ln in _git("ls-tree", "--full-tree", parent).decode().splitlines() if ln.split("\t")[1] not in FILES]
    tree = _git("mktree", input=("\n".join(keep + [tree])).lstrip("\n").encode()).decode().strip()
    if tree == _git("rev-parse", parent + "^{tree}").decode().strip():
        return False
    commit = _git("-c", "user.name=Claude", "-c", "user.email=noreply@anthropic.com",
                  "commit-tree", tree, "-p", parent, "-m", message).decode().strip()
    _git("push", "-q", "origin", "%s:refs/heads/%s" % (commit, BRANCH))
    with open(TIP, "w") as f:
        f.write(commit)
    return True


# ------------------------------------------------------------------ files
def _read(name):
    path = os.path.join(LIVE_DIR, name)
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def _write(name, cols, rows):
    os.makedirs(LIVE_DIR, exist_ok=True)
    path = os.path.join(LIVE_DIR, name)
    with open(path + ".tmp", "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, lineterminator="\n")
        w.writeheader()
        for r in rows:
            w.writerow({k: "" if r.get(k) is None else r[k] for k in cols})
    os.replace(path + ".tmp", path)


def _num(x):
    return None if x in ("", None) else float(x)


def load_inputs():
    """{date: {input: value or None, "estimated": set of input names}}"""
    out = {}
    for r in _read("inputs.csv"):
        row = {k: _num(r[k]) for k in INPUT_KEYS}
        row["estimated"] = set(filter(None, r["estimated"].split(";")))
        out[r["date"]] = row
    return out


def save_inputs(inputs):
    _write("inputs.csv", INPUT_COLS,
           [dict({k: None if inputs[d][k] is None else round(inputs[d][k], 3) for k in INPUT_KEYS},
                 date=d, estimated=";".join(sorted(inputs[d]["estimated"]))) for d in sorted(inputs)])


def merge_inputs(stored, fresh):
    """Adds freshly fetched days to the stored ones. A stored value is never
    replaced by a blank, nor an official value by an estimate; days older
    than the newest SETTLE_DAYS keep every value they have."""
    out = {d: dict(r, estimated=set(r["estimated"])) for d, r in stored.items()}
    recent = set(sorted(set(stored) | set(fresh))[-SETTLE_DAYS:])
    for d, new in fresh.items():
        row = out.setdefault(d, dict({k: None for k in INPUT_KEYS}, estimated=set()))
        for k in INPUT_KEYS:
            v, est = new.get(k), k in new["estimated"]
            if v is None:
                continue
            if row[k] is None or (d in recent and not (est and k not in row["estimated"])):
                row[k] = v
                (row["estimated"].add if est else row["estimated"].discard)(k)
    return out


def load_signals():
    """{symbol: {date: row}}"""
    out = {}
    for r in _read("signals.csv"):
        out.setdefault(r["symbol"], {})[r["date"]] = {
            "date": r["date"], "symbol": r["symbol"], "state": r["state"],
            "trim_by": r["trim_by"] or None, "signal_ok": r["signal_ok"] == "1",
            **{k: _num(r[k]) for k in ("close", "asi", "asi_sm", "heat", "trim_days", "trim_close")}}
    return out


def save_signals(signals):
    rows = [dict(r, signal_ok=int(r["signal_ok"])) for by_date in signals.values() for r in by_date.values()]
    _write("signals.csv", SIGNAL_COLS, sorted(rows, key=lambda r: (r["date"], r["symbol"])))


if __name__ == "__main__":
    if sys.argv[1:] != ["push"]:
        sys.exit(__doc__)
    last = max((d for by in load_signals().values() for d in by), default="?")
    print("pushed" if push("Record ASI inputs and signal states through %s" % last) else "nothing to push")
