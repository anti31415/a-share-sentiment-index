# -*- coding: utf-8 -*-
"""Minimal HTTP layer: retries + gzip disk cache. No third-party dependencies."""
import gzip, json, os, random, time, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "data", "cache")
os.makedirs(CACHE, exist_ok=True)

_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
STATS = {"http": 0, "retry": 0, "cache": 0, "fail": 0}
BLOCKED = (403, 429, 456, 501)

# Why an input is missing. The fetchers degrade to "missing" instead of
# raising, so one dead source doesn't take the whole check down -- but the
# cause has to surface somewhere, or an outage can last a month unnoticed.
NOTES = []


def note(source, why):
    msg = "%s: %s" % (source, str(why)[:200])
    if msg not in NOTES:
        NOTES.append(msg)


def fetch(url, retries=6, timeout=30, data=None, headers=None):
    h = dict(_UA)
    if headers:
        h.update(headers)
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        h["Content-Type"] = "application/json"
    last = None
    for i in range(retries):
        try:
            # some market-data gateways cache a bad response; add a random
            # param to dodge that
            u = url + ("&" if "?" in url else "?") + "_=%d" % random.randrange(10 ** 13)
            raw = urllib.request.urlopen(
                urllib.request.Request(u, data=body, headers=h), timeout=timeout).read()
            STATS["http"] += 1
            return raw.decode("utf-8", "ignore")
        except Exception as e:                       # noqa: BLE001
            last = e
            # An anti-scraping block (Sina 456, Tencent 501, 403/429) doesn't
            # clear in a few seconds; retrying only deepens it. Give up at once
            # so the caller can fail over to another source.
            if getattr(e, "code", None) in BLOCKED:
                break
            STATS["retry"] += 1
            time.sleep(min(0.3 * (i + 1), 3.0) * (0.5 + random.random()))
    STATS["fail"] += 1
    raise RuntimeError("fetch failed %s: %r" % (url[:100], last))


def em_datacenter(report, columns, date_col, since, page_size=500):
    """East Money datacenter-web rows with `date_col` > since, oldest first,
    as [(YYYY-MM-DD, row), ...]. Raises on network/parse failure."""
    import urllib.parse
    q = {"reportName": report, "columns": columns,
         "filter": "(%s>'%s')" % (date_col, since),
         "pageNumber": "1", "pageSize": str(page_size),
         "sortColumns": date_col, "sortTypes": "1",
         "source": "WEB", "client": "WEB"}
    s = fetch("https://datacenter-web.eastmoney.com/api/data/v1/get?"
              + urllib.parse.urlencode(q), retries=4)
    res = json.loads(s).get("result") or {}
    return [(r[date_col][:10], r) for r in (res.get("data") or [])]


def days_between(a, b):
    """Calendar days from date string a to date string b (YYYY-MM-DD)."""
    import datetime as _dt
    p = lambda x: _dt.date(int(x[:4]), int(x[5:7]), int(x[8:10]))  # noqa: E731
    return (p(b) - p(a)).days


def cached_json(key, build, max_age=None):
    """data/cache/<key>.json.gz -- returned on a hit, otherwise build() fetches and it's persisted.
    max_age (seconds) expires the hit; without it an entry is kept forever."""
    p = os.path.join(CACHE, key + ".json.gz")
    fresh = os.path.exists(p) and (max_age is None or time.time() - os.path.getmtime(p) < max_age)
    if fresh and os.path.getsize(p) > 1:
        STATS["cache"] += 1
        try:
            with gzip.open(p, "rt", encoding="utf-8") as f:
                return json.load(f)
        except Exception:                            # noqa: BLE001
            os.remove(p)                             # corrupted cache -- refetch
    data = build()
    tmp = p + ".tmp"
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, p)
    return data
