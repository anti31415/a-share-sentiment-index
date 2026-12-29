# -*- coding: utf-8 -*-
"""
Implied volatility ("fear gauge") for the "trading cooldown" dimension --
SSE 50ETF options QVIX (China's rough analogue of the CBOE VIX), via akshare
`index_option_50etf_qvix`. One call returns the full history: SSE 50ETF
options launched 2015-02-09, so this covers 2015-02 onward -- essentially
the project's entire usable window, no 5-year cutoff needed unlike ERP/margin.

High IV = the options market is pricing in large future moves, which in
practice on the A-share market means fear/panic, not euphoria (2015-08-26's
Black Monday aftermath is the all-time QVIX high at 63.79; the calmest,
most complacent read was 8.31 on 2017-05-11, deep in a slow grinding bull).
So direction is "neg" like drawdown/broken_net_rate: rising IV -> falling
sentiment score.
"""
import bisect
import csv
import json
import os

import net
from net import days_between, fetch

HERE = os.path.dirname(os.path.abspath(__file__))
CSV_PATH = os.path.join(HERE, "data", "qvix_50etf.csv")


def fetch_and_save():
    import warnings
    import urllib3
    urllib3.disable_warnings()
    import requests
    old_request = requests.Session.request

    def patched(self, *a, **kw):
        kw.setdefault("timeout", 25)
        kw["verify"] = False
        return old_request(self, *a, **kw)
    requests.Session.request = patched
    import akshare as ak

    df = ak.index_option_50etf_qvix()
    df["date"] = df["date"].astype(str)
    df = df[["date", "close"]].rename(columns={"close": "qvix"})
    df = df.dropna().sort_values("date")
    df.to_csv(CSV_PATH, index=False, encoding="utf-8-sig")
    return len(df)


# The committed CSV only advances when fetch_and_save() is rerun and committed.
# Newer days come from the same optbbs CSV akshare reads (columns 0-4 are the
# 50ETF QVIX date/open/high/low/close), stdlib only. A value older than this
# many calendar days is not forward-filled -- a stale IV would otherwise read
# as a perfectly calm, unchanging market.
LIVE_URL = "http://1.optbbs.com/d/csv/d/k.csv"
MAX_STALE_DAYS = 4


def _live_rows():
    try:
        raw = fetch(LIVE_URL, retries=4)
    except Exception as e:                           # noqa: BLE001
        net.note("qvix", e)
        return {}
    out = {}
    for line in raw.splitlines()[1:]:
        cells = line.split(",")
        if len(cells) < 5:
            continue
        try:
            y, m, d = (int(x) for x in cells[0].split("/"))
            out["%04d-%02d-%02d" % (y, m, d)] = float(cells[4])
        except ValueError:
            continue
    return out


# ------------------------------------------------------------------ estimate
# optbbs stopped publishing after 2026-11-18. The Shanghai Stock Exchange
# publishes each option contract's own implied volatility and delta every day,
# from which a 30-day at-the-money volatility follows directly. It runs
# steadily below QVIX (a variance-swap style index that also prices the
# wings): on 14 dates between 2026-06-01 and 2026-10-15 the gap was
# 1.24 +- 0.39 points, and adding it back reproduced QVIX with a
# leave-one-out mean error of 0.35 (worst 0.84). Adding +-1.5 points to every
# estimate did not change any state in the 2026-11/12 replay.
SSE_URL = ("http://query.sse.com.cn/commonQuery.do?isPagination=false&trade_date=%s"
           "&sqlId=SSE_ZQPZ_YSP_GGQQZSXT_YSHQ_QQFXZB_DATE_L&contractSymbol=")
ATM_TO_QVIX = 1.24


def _expiry(yymm):
    """Fourth Wednesday of the contract month."""
    import datetime
    first = datetime.date(2000 + int(yymm[:2]), int(yymm[2:]), 1)
    return first + datetime.timedelta((2 - first.weekday()) % 7 + 21)


def atm30(date, contracts):
    """30-day at-the-money implied volatility in points, from
    [(contract id, delta, iv as a fraction), ...] of the 50ETF options
    (id = 510050 + C/P + yymm + ...). Interpolates to |delta| = 0.5 within
    each expiry, averages calls and puts, then interpolates total variance to
    30 calendar days. None if no usable expiry is left."""
    import datetime
    y, m, d = (int(x) for x in date.split("-"))
    today = datetime.date(y, m, d)
    by_expiry = {}
    for cid, delta, vol in contracts:
        if vol > 0.01 and 0.05 < abs(delta) < 0.95:
            by_expiry.setdefault(cid[7:11], {}).setdefault(cid[6], []).append((abs(delta), vol))
    term = []
    for yymm, sides in by_expiry.items():
        days = (_expiry(yymm) - today).days
        vols = []
        for pts in sides.values():
            pts.sort()
            for (d0, v0), (d1, v1) in zip(pts, pts[1:]):
                if d0 <= 0.5 <= d1 and d1 > d0:
                    vols.append(v0 + (v1 - v0) * (0.5 - d0) / (d1 - d0))
                    break
        if vols and days >= 7:
            term.append((days, sum(vols) / len(vols)))
    term.sort()
    if not term:
        return None
    if term[0][0] >= 30 or len(term) == 1:
        return term[0][1] * 100
    for (t0, v0), (t1, v1) in zip(term, term[1:]):
        if t0 <= 30 <= t1:
            w0, w1 = v0 * v0 * t0, v1 * v1 * t1
            return ((w0 + (w1 - w0) * (30 - t0) / (t1 - t0)) / 30.0) ** 0.5 * 100
    return term[-1][1] * 100


def _sse_contracts(date):
    raw = fetch(SSE_URL % date.replace("-", ""), retries=2, timeout=12,
                headers={"Referer": "http://www.sse.com.cn/"})
    return [(r["CONTRACT_ID"], float(r["DELTA_VALUE"]), float(r["IMPLC_VOLATLTY"]))
            for r in json.loads(raw).get("result") or [] if r["CONTRACT_ID"].startswith("510050")]


def estimates(dates):
    """{date: QVIX estimate} for days the published series doesn't cover."""
    from concurrent.futures import ThreadPoolExecutor

    def one(d):
        try:
            v = atm30(d, _sse_contracts(d))
        except Exception as e:                       # noqa: BLE001
            net.note("sse option iv", e)
            return d, None
        return d, (round(v + ATM_TO_QVIX, 2) if v else None)

    with ThreadPoolExecutor(max_workers=4) as ex:
        return {d: v for d, v in ex.map(one, dates) if v is not None}


def load(live=True):
    """{date: QVIX close}, chronological."""
    out = {}
    if os.path.exists(CSV_PATH):
        with open(CSV_PATH, encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                try:
                    out[r["date"]] = float(r["qvix"])
                except (KeyError, ValueError):
                    continue
    if live:
        last = max(out) if out else ""
        out.update({d: v for d, v in _live_rows().items() if d > last})
    return out


def daily_series(dates, live=True):
    """{date: QVIX}, forward-filled onto the given trading-day list (no lookahead --
    only ever carries the most recent [past] value forward, and never more
    than MAX_STALE_DAYS)."""
    qvix = load(live)
    keys = sorted(qvix)
    if not keys:
        return {}
    out = {}
    for d in dates:
        j = bisect.bisect_right(keys, d) - 1
        if j >= 0 and days_between(keys[j], d) <= MAX_STALE_DAYS:
            out[d] = qvix[keys[j]]
    return out
