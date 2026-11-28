"""
Mega-cap watchlist builder -- free, no TradingView subscription, no installs.

Uses ONLY the Python standard library (no pip / yfinance / requests needed).
It talks directly to the same free Yahoo Finance web endpoints that the
yfinance package uses.

Builds two watchlists -- US and Asia -- of companies with a market cap of
at least US$50B:
  * Primary listings only
      - US: NYSE / NASDAQ only (no OTC). Foreign companies whose home
        listing is abroad (ADRs such as TSMC, Novartis, Toyota, HSBC) are
        excluded; foreign-incorporated firms whose main listing IS the US
        (Linde, Spotify, Arm, Medtronic ...) are kept.
      - Asia: one listing per company (NSE kept over BSE, A-share vs
        H-share duplicates collapsed).
  * No duplicate companies (GOOGL/GOOG, BRK-A/BRK-B collapsed to one).
  * Sorted by market cap in USD, descending.
  * US market caps are re-checked against SEC EDGAR: official share count
    from the company's latest 10-K/10-Q/20-F x live price. The top-10 detail
    also shows revenue / net income straight from the annual report.
  * Prints the full watchlist, then a detailed top 10 for each region.

Run:   python mega_cap_watchlist.py                 (both regions)
       python mega_cap_watchlist.py --region us     (or: asia)
       python mega_cap_watchlist.py --min-cap 100 --top 15
       python mega_cap_watchlist.py --sec-contact "Your Name you@email.com"

Data is delayed and for information only -- not financial advice.
"""

from __future__ import annotations

import argparse
import http.client
import http.cookiejar
import json
import re
import os
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

US_EXCHANGES = ["NMS", "NYQ", "NGM", "NCM", "ASE"]  # NASDAQ tiers, NYSE, NYSE American

ASIA_REGIONS = {  # Yahoo screener region code -> label
    "jp": "Japan",
    "cn": "China",
    "hk": "Hong Kong",
    "tw": "Taiwan",
    "kr": "South Korea",
    "in": "India",
    "sg": "Singapore",
}

# When one company has several listings, the exchange earliest in this list wins.
EXCHANGE_PRIORITY = [
    "NMS", "NYQ", "NGM", "NCM", "ASE",   # US
    "JPX",                               # Tokyo
    "SHH", "SHZ",                        # Shanghai / Shenzhen A-shares
    "HKG",                               # Hong Kong
    "TAI", "TWO",                        # Taiwan
    "KSC", "KOE",                        # Korea
    "NSI", "BSE",                        # India (NSE first)
    "SES",                               # Singapore
]

# Home-country exchange codes (Yahoo). A non-US company that trades on its
# home exchange is treated as primary-listed there -> its US line is an ADR.
EURONEXT = {"AMS", "PAR", "BRU", "LIS", "ISE"}
HOME_EXCHANGES = {
    "United Kingdom": {"LSE"}, "Ireland": EURONEXT | {"LSE"}, "Switzerland": {"EBS"},
    "Netherlands": EURONEXT, "France": EURONEXT, "Germany": {"GER"},
    "Belgium": EURONEXT, "Portugal": EURONEXT, "Luxembourg": EURONEXT, "Denmark": {"CPH"}, "Sweden": {"STO"},
    "Norway": {"OSL"}, "Finland": {"HEL"}, "Spain": {"MCE"}, "Italy": {"MIL"},
    "Japan": {"JPX"}, "Taiwan": {"TAI", "TWO"}, "South Korea": {"KSC", "KOE"},
    "China": {"SHH", "SHZ", "HKG"}, "Hong Kong": {"HKG"},
    "India": {"NSI", "BSE"}, "Singapore": {"SES"}, "Australia": {"ASX"},
    "Canada": {"TOR"}, "Brazil": {"SAO"}, "Mexico": {"MEX"},
    "Argentina": {"BUE"}, "South Africa": {"JNB"}, "Israel": {"TLV"},
    "Chile": {"SGO"}, "Peru": {"LIM"},
}

NAME_NOISE = re.compile(
    r"\b(inc|incorporated|corp|corporation|co|company|ltd|limited|plc|sa|ag|nv|se|"
    r"holdings?|group|the|class [a-z]|cl [a-z]|ordinary shares?|common stock|"
    r"k ?k|kabushiki kaisha)\b"
)

# Identify yourself to the SEC (required by their fair-access policy). Put your
# own name and email here, or pass --sec-contact / set SEC_CONTACT instead.
SEC_CONTACT = "MegaCapWatchlist contact@example.com"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")


# --------------------------------------------------------------------------
# Minimal Yahoo Finance client (standard library only)
# --------------------------------------------------------------------------

class Yahoo:
    BASE = "https://query1.finance.yahoo.com"

    def __init__(self) -> None:
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.crumb = ""
        self._fx: dict[str, float] = {"USD": 1.0}
        self._login()

    def _open(self, url: str, data: dict | None = None, retries: int = 4):
        body = json.dumps(data).encode() if data is not None else None
        req = urllib.request.Request(url, data=body, headers={
            "User-Agent": UA, "Accept": "*/*",
            **({"Content-Type": "application/json"} if body else {}),
        })
        for attempt in range(retries):
            last = attempt == retries - 1
            try:
                with self.opener.open(req, timeout=30) as r:
                    return r.read().decode("utf-8")
            except urllib.error.HTTPError as e:
                # 429 = rate limited, 5xx = Yahoo having a moment -> wait and retry
                if (e.code == 429 or e.code >= 500) and not last:
                    time.sleep(3 * (attempt + 1))
                    continue
                raise
            except (urllib.error.URLError, TimeoutError, ConnectionError,
                    http.client.HTTPException, OSError):
                # slow or dropped connections (e.g. "The read operation timed out")
                if not last:
                    time.sleep(3 * (attempt + 1))
                    continue
                raise

    def _login(self) -> None:
        """Get Yahoo's session cookie + crumb (same as yfinance does)."""
        try:
            self._open("https://fc.yahoo.com", retries=1)
        except urllib.error.HTTPError:
            pass  # returns 404 but still sets the cookie we need
        self.crumb = self._open(f"{self.BASE}/v1/test/getcrumb").strip()
        if not self.crumb or "<" in self.crumb:
            sys.exit("Could not get a Yahoo Finance session. Check your internet connection.")

    def _get_json(self, path: str, params: dict | None = None) -> dict:
        params = {**(params or {}), "crumb": self.crumb}
        return json.loads(self._open(f"{self.BASE}{path}?{urllib.parse.urlencode(params)}"))

    # --- endpoints -------------------------------------------------------

    def screen(self, query: dict, size: int = 250, offset: int = 0) -> list[dict]:
        url = (f"{self.BASE}/v1/finance/screener?"
               + urllib.parse.urlencode({"formatted": "false", "lang": "en-US",
                                         "region": "US", "crumb": self.crumb}))
        payload = {"size": size, "offset": offset, "sortField": "intradaymarketcap",
                   "sortType": "DESC", "quoteType": "EQUITY", "query": query,
                   "userId": "", "userIdType": "guid"}
        res = json.loads(self._open(url, payload))["finance"]["result"]
        return res[0].get("quotes", []) if res else []

    def screen_all(self, query: dict, local_min_cap: float) -> list[dict]:
        out, offset = [], 0
        while True:
            batch = self.screen(query, 250, offset)
            out.extend(batch)
            if len(batch) < 250 or (batch[-1].get("marketCap") or 0) < local_min_cap:
                return out
            offset += 250

    def summary(self, symbol: str) -> dict:
        mods = "assetProfile,financialData,defaultKeyStatistics"
        res = None
        for attempt in range(3):
            try:
                d = self._get_json(f"/v10/finance/quoteSummary/{urllib.parse.quote(symbol)}",
                                   {"modules": mods})
                res = d["quoteSummary"]["result"][0]
                break
            except Exception:
                time.sleep(1.5 * (attempt + 1))
        if res is None:
            return {}
        flat: dict = {}
        for mod in res.values():
            for k, v in (mod or {}).items():
                flat[k] = v.get("raw") if isinstance(v, dict) and "raw" in v else v
        return flat

    def search(self, text: str) -> list[dict] | None:
        """Equity matches for `text`; None if the lookup itself failed."""
        for attempt in range(3):
            try:
                d = self._get_json("/v1/finance/search",
                                   {"q": text, "quotesCount": 15, "newsCount": 0})
                return [q for q in d.get("quotes", []) if q.get("quoteType") == "EQUITY"]
            except Exception:
                time.sleep(1.5 * (attempt + 1))
        return None

    def usd_per_unit(self, currency: str) -> float:
        currency = (currency or "USD").upper()
        if currency not in self._fx:
            d = self._get_json(f"/v8/finance/chart/{currency}=X", {"range": "1d", "interval": "1d"})
            rate = d["chart"]["result"][0]["meta"]["regularMarketPrice"]  # units per USD
            self._fx[currency] = 1.0 / float(rate)
        return self._fx[currency]


# Query-building helpers (Yahoo screener JSON format)
def q_and(*ops):  return {"operator": "AND", "operands": list(ops)}
def q_or(*ops):   return {"operator": "OR", "operands": list(ops)}
def q_eq(f, v):   return {"operator": "EQ", "operands": [f, v]}
def q_gte(f, v):  return {"operator": "GTE", "operands": [f, v]}


# --------------------------------------------------------------------------
# Building the lists
# --------------------------------------------------------------------------

def normalize_name(name: str) -> str:
    name = (name or "").lower().replace("&", " and ")
    name = re.sub(r"[^a-z0-9 ]", " ", name)
    name = NAME_NOISE.sub(" ", name)
    return " ".join(name.split())


def to_row(yh: Yahoo, q: dict, label: str) -> dict:
    cur = q.get("currency", "USD")
    return {
        "symbol": q["symbol"],
        "name": q.get("longName") or q.get("shortName") or q["symbol"],
        "short_name": q.get("shortName") or "",
        "exchange": q.get("exchange", ""),
        "exchange_name": q.get("fullExchangeName", q.get("exchange", "")),
        "market": label,
        "currency": cur,
        "mcap_usd": (q.get("marketCap") or 0) * yh.usd_per_unit(cur),
        "price": q.get("regularMarketPrice"),
        "change_pct": q.get("regularMarketChangePercent"),
        "pe": q.get("trailingPE"),
        "fwd_pe": q.get("forwardPE"),
        "eps": q.get("epsTrailingTwelveMonths"),
        "div_yield": q.get("dividendYield"),
        "low52": q.get("fiftyTwoWeekLow"),
        "high52": q.get("fiftyTwoWeekHigh"),
        "chg52_pct": q.get("fiftyTwoWeekChangePercent"),
        "rating": q.get("averageAnalystRating"),
        "avg_vol": q.get("averageDailyVolume3Month"),
        "earnings_ts": q.get("earningsTimestamp"),
        "first_trade_ms": q.get("firstTradeDateMilliseconds"),
    }


MIN_DAILY_DOLLAR_VOLUME = 5e6  # a real $50B+ company trades far more than this


def looks_valid(r: dict, usd_rate: float) -> bool:
    """Drop rows where Yahoo's share count is clearly broken (tiny stocks
    showing up with a mega-cap valuation)."""
    dollar_vol = (r["avg_vol"] or 0) * (r["price"] or 0) * usd_rate
    return dollar_vol >= MIN_DAILY_DOLLAR_VOLUME


def dedupe(rows: list[dict]) -> list[dict]:
    def rank(r):
        ex = r["exchange"]
        return (EXCHANGE_PRIORITY.index(ex) if ex in EXCHANGE_PRIORITY else 99,
                -(r["avg_vol"] or 0))
    best: dict[str, dict] = {}
    for r in rows:
        key = normalize_name(r["name"]) or r["symbol"]
        if key not in best or rank(r) < rank(best[key]):
            best[key] = r
    return sorted(best.values(), key=lambda r: r["mcap_usd"], reverse=True)


def ascii_fold(text: str) -> str:
    return unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()


def search_variants(r: dict) -> list[str]:
    """Different spellings of the company to look it up with."""
    full = ascii_fold(r["name"])
    suffixes = {"s.a.b.", "s.a.", "sa", "n.v.", "nv", "se", "plc", "p.l.c.", "ag", "ltd", "ltd.",
                "limited", "inc", "inc.", "corporation", "corp.", "co.", "co", "holding",
                "holdings", "group", "de", "c.v."}
    core = " ".join(w for w in full.replace(",", " ").split() if w.lower() not in suffixes)
    out = []
    for t in (full, core, ascii_fold(r["short_name"]), r["symbol"]):
        if t and t not in out:
            out.append(t)
    return out


def is_foreign_primary(yh: Yahoo, r: dict) -> bool | None:
    """True if a US-traded company's primary listing is on its home exchange.
    None if it could not be determined (lookups failed)."""
    country = r.get("country") or ""
    if not country or country == "United States":
        return False
    home = HOME_EXCHANGES.get(country)
    if not home:
        return False  # no known home exchange -> treat US as primary
    failed = 0
    variants = search_variants(r)
    for text in variants:
        hits = yh.search(text)
        if hits is None:
            failed += 1
            continue
        for h in hits:
            sym, ex = h.get("symbol", ""), h.get("exchange")
            # LSE codes starting with a digit (e.g. 0VQD.L) are foreign-share lines
            if ex in home and not (ex == "LSE" and sym[:1].isdigit()):
                return True
    return None if failed == len(variants) else False


def build_us(yh: Yahoo, min_cap: float, sec: "SecEdgar | None") -> list[dict]:
    # Fetch a bit below the cut-off: the SEC share count may lift a company over it.
    fetch_min = min_cap * (0.9 if sec else 1.0)
    query = q_and(q_or(*[q_eq("exchange", e) for e in US_EXCHANGES]),
                  q_gte("intradaymarketcap", fetch_min))
    rows = [to_row(yh, q, "US") for q in yh.screen_all(query, fetch_min)
            if q.get("quoteType") == "EQUITY"]
    rows = dedupe([r for r in rows if r["mcap_usd"] >= fetch_min and looks_valid(r, 1.0)])

    print(f"  checking {len(rows)} companies for ADRs / foreign primary listings ...")
    with ThreadPoolExecutor(max_workers=8) as pool:
        for r, info in zip(rows, pool.map(lambda r: yh.summary(r["symbol"]), rows)):
            r["info"] = info
            r["country"] = info.get("country", "")
        # second, one-at-a-time pass for anything whose profile lookup failed
        for r in rows:
            if not r["info"]:
                r["info"] = yh.summary(r["symbol"])
                r["country"] = r["info"].get("country", "")
        flags = list(pool.map(lambda r: is_foreign_primary(yh, r), rows))
    for i, (r, flag) in enumerate(zip(rows, flags)):
        if flag is None:                       # retry undecided ones sequentially
            flags[i] = is_foreign_primary(yh, r)
    unknown = [r["symbol"] for r, f in zip(rows, flags) if f is None]
    if unknown:
        print(f"  note: could not check home listing for {', '.join(unknown)} -- kept in list")
    rows = [r for r, foreign in zip(rows, flags) if not foreign]

    if sec:
        print(f"  verifying market caps against SEC EDGAR filings ({len(rows)} companies) ...")
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(sec.verify, rows))
    rows = [r for r in rows if r["mcap_usd"] >= min_cap]
    return sorted(rows, key=lambda r: r["mcap_usd"], reverse=True)


# --------------------------------------------------------------------------
# SEC EDGAR (official US filings -- free, no key)
# --------------------------------------------------------------------------

class SecEdgar:
    """Official share counts and financials from US SEC filings.

    The SEC requires every request to carry a User-Agent naming who you are
    and a contact email: https://www.sec.gov/os/accessing-edgar-data
    """
    MAX_AGE_DAYS = 400      # ignore share counts older than this
    AGREE = (0.8, 1.25)     # SEC cap / Yahoo cap ratio we accept as the same company

    def __init__(self, contact: str) -> None:
        self.headers = {"User-Agent": contact, "Accept": "application/json"}
        self._lock = threading.Lock()
        self._last = 0.0
        tickers = self._get("https://www.sec.gov/files/company_tickers.json")
        self.cik = {v["ticker"].upper(): int(v["cik_str"]) for v in tickers.values()}

    def _get(self, url: str):
        with self._lock:                       # SEC limit: max 10 requests / second
            wait = self._last + 0.12 - time.time()
            if wait > 0:
                time.sleep(wait)
            self._last = time.time()
        req = urllib.request.Request(url, headers=self.headers)
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode("utf-8"))

    def _cik_for(self, symbol: str) -> int | None:
        return self.cik.get(symbol.upper()) or self.cik.get(symbol.upper().replace("-", "."))

    def _latest(self, cik: int, taxonomy: str, tag: str, forms: tuple) -> dict | None:
        try:
            d = self._get(f"https://data.sec.gov/api/xbrl/companyconcept/"
                          f"CIK{cik:010d}/{taxonomy}/{tag}.json")
        except urllib.error.HTTPError:
            return None
        facts = [u for u in d.get("units", {}).get("shares", []) if u.get("form") in forms]
        if not facts:
            return None
        best = max(facts, key=lambda u: (u["end"], u.get("filed", "")))
        age = (datetime.now() - datetime.strptime(best["end"], "%Y-%m-%d")).days
        return best if age <= self.MAX_AGE_DAYS else None

    def verify(self, r: dict) -> None:
        """Recompute market cap = SEC share count x live price, where possible."""
        r["sec_status"] = "not in SEC data"
        cik = self._cik_for(r["symbol"])
        if not cik or not r.get("price"):
            return
        r["cik"] = cik
        yahoo_cap = r["mcap_usd"]
        candidates = [
            ("cover page", "dei", "EntityCommonStockSharesOutstanding",
             ("10-K", "10-Q", "20-F", "40-F", "10-K/A", "10-Q/A")),
            # multi-class companies (Alphabet, Meta ...) only report this as a total:
            ("diluted avg", "us-gaap", "WeightedAverageNumberOfDilutedSharesOutstanding",
             ("10-K", "10-Q")),
        ]
        seen_any = False
        for label, tax, tag, forms in candidates:
            fact = self._latest(cik, tax, tag, forms)
            if not fact:
                continue
            seen_any = True
            sec_cap = fact["val"] * r["price"]
            ratio = sec_cap / yahoo_cap if yahoo_cap else 0
            if self.AGREE[0] <= ratio <= self.AGREE[1]:
                r["mcap_yahoo"] = yahoo_cap
                r["mcap_usd"] = sec_cap
                r["sec_shares"] = fact["val"]
                r["sec_asof"] = fact["end"]
                r["sec_status"] = f"SEC verified ({(ratio - 1) * 100:+.1f}% vs Yahoo)"
                return
        r["sec_status"] = ("SEC share count disagrees -- using Yahoo, check manually"
                           if seen_any else "no recent SEC share count -- using Yahoo")

    def financials(self, cik: int) -> dict:
        """Latest annual revenue / net income (+ growth) straight from the 10-K / 20-F."""
        try:
            facts = self._get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json")
        except Exception:
            return {}
        out = {}
        groups = {
            "revenue": ["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues",
                        "RevenuesNetOfInterestExpense", "SalesRevenueNet", "Revenue"],
            "net_income": ["NetIncomeLoss", "ProfitLoss", "ProfitLossAttributableToOwnersOfParent"],
        }
        for key, tags in groups.items():
            best = None
            for tax in ("us-gaap", "ifrs-full"):
                for tag in tags:
                    for cur, items in facts.get("facts", {}).get(tax, {}).get(tag, {}).get("units", {}).items():
                        annual = [u for u in items if u.get("form") in ("10-K", "20-F", "40-F")
                                  and u.get("fp") == "FY" and u.get("start")
                                  and 330 <= (datetime.strptime(u["end"], "%Y-%m-%d")
                                              - datetime.strptime(u["start"], "%Y-%m-%d")).days <= 380]
                        if not annual:
                            continue
                        latest = max(annual, key=lambda u: (u["end"], u.get("filed", "")))
                        if best is None or latest["end"] > best[0]["end"]:
                            prev_end = str(int(latest["end"][:4]) - 1)
                            prev = [u for u in annual if u["end"][:4] == prev_end]
                            prev = max(prev, key=lambda u: u.get("filed", "")) if prev else None
                            best = (latest, prev, cur)
            if best:
                latest, prev, cur = best
                out[key] = latest["val"]
                out[key + "_cur"] = cur
                out[key + "_fy_end"] = latest["end"]
                if prev and prev["val"]:
                    out[key + "_growth"] = (latest["val"] / prev["val"] - 1) * 100
        return out


ASIA_CURRENCIES = {"jp": "JPY", "cn": "CNY", "hk": "HKD", "tw": "TWD",
                   "kr": "KRW", "in": "INR", "sg": "SGD"}
SKIPPED_MARKETS: list[str] = []      # Asian markets that could not be reached this run


def build_asia(yh: Yahoo, min_cap: float) -> list[dict]:
    rows = []
    SKIPPED_MARKETS.clear()
    for code, label in ASIA_REGIONS.items():
        try:                        # one market failing must not stop the others
            local_min = min_cap / yh.usd_per_unit(ASIA_CURRENCIES.get(code, "USD"))
            query = q_and(q_eq("region", code), q_gte("intradaymarketcap", local_min * 0.95))
            for q in yh.screen_all(query, local_min):
                if q.get("quoteType") == "EQUITY":
                    r = to_row(yh, q, label)
                    if r["mcap_usd"] >= min_cap and looks_valid(r, yh.usd_per_unit(r["currency"])):
                        rows.append(r)
        except Exception as e:
            SKIPPED_MARKETS.append(label)
            print(f"  warning: skipped {label} -- {type(e).__name__}: {e}", flush=True)
    if len(SKIPPED_MARKETS) == len(ASIA_REGIONS):
        raise RuntimeError("Could not reach any Asian market on Yahoo Finance")
    return dedupe(rows)


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------

def fmt_cap(v: float) -> str:
    return f"${v / 1e12:.2f}T" if v >= 1e12 else f"${v / 1e9:.1f}B"


def fmt(v, nd=2, suffix="") -> str:
    return f"{v:,.{nd}f}{suffix}" if isinstance(v, (int, float)) else "-"


def print_watchlist(title: str, rows: list[dict]) -> None:
    print(f"\n{'=' * 92}\n {title}  --  {len(rows)} companies\n{'=' * 92}")
    print(f"{'#':>3}  {'Symbol':<12} {'Company':<40} {'Market':<12} {'Mkt Cap (USD)':>14}  Source")
    print("-" * 92)
    for i, r in enumerate(rows, 1):
        status = r.get("sec_status", "")
        src = ("SEC" if status.startswith("SEC verified")
               else "Yahoo*" if "disagrees" in status else "Yahoo")
        print(f"{i:>3}  {r['symbol']:<12} {r['name'][:40]:<40} "
              f"{r['market'][:12]:<12} {fmt_cap(r['mcap_usd']):>14}  {src}")
    if any("sec_status" in r for r in rows):
        print("Source: SEC = SEC-filed share count x live price | Yahoo = Yahoo figure "
              "| Yahoo* = SEC and Yahoo disagree, check manually")


def fmt_money(v, cur: str) -> str:
    if not isinstance(v, (int, float)):
        return "-"
    return f"{v / 1e9:,.1f}B {cur}"


def print_top(yh: Yahoo, title: str, rows: list[dict], n: int,
              sec: "SecEdgar | None" = None) -> None:
    print(f"\n{'#' * 92}\n TOP {n} -- {title}\n{'#' * 92}")
    for i, r in enumerate(rows[:n], 1):
        info = r.get("info") or yh.summary(r["symbol"])
        cur, price = r["currency"], r["price"]
        target = info.get("targetMeanPrice")
        upside = f"{(target / price - 1) * 100:+.1f}%" if target and price else "-"
        pos52 = "-"
        if r["low52"] and r["high52"] and price and r["high52"] > r["low52"]:
            pos52 = f"{(price - r['low52']) / (r['high52'] - r['low52']) * 100:.0f}% of range"
        earn = "-"
        if r.get("earnings_ts"):
            d = datetime.fromtimestamp(r["earnings_ts"], tz=timezone.utc)
            earn = d.strftime("%Y-%m-%d") + (" (last)" if d < datetime.now(timezone.utc) else " (next)")
        pm, rg = info.get("profitMargins"), info.get("revenueGrowth")

        print(f"\n{i:>2}. {r['name']}  ({r['symbol']} on {r['exchange_name']})")
        print(f"    Market cap   : {fmt_cap(r['mcap_usd'])}    "
              f"Sector: {info.get('sector', '-')} / {info.get('industry', '-')}")
        print(f"    Price        : {fmt(price)} {cur}  ({fmt(r['change_pct'], 2, '%')} today)")
        print(f"    52-wk range  : {fmt(r['low52'])} - {fmt(r['high52'])} {cur}  "
              f"(now at {pos52}; 1-yr change {fmt(r['chg52_pct'], 1, '%')})")
        print(f"    P/E ttm/fwd  : {fmt(r['pe'], 1)} / {fmt(r['fwd_pe'], 1)}    "
              f"EPS ttm: {fmt(r['eps'])}    Dividend yield: {fmt(r['div_yield'], 2, '%')}")
        print(f"    Profit margin: {fmt(pm * 100 if pm is not None else None, 1, '%')}    "
              f"Revenue growth: {fmt(rg * 100 if rg is not None else None, 1, '%')}    "
              f"Beta: {fmt(info.get('beta'))}")
        print(f"    Analysts     : {r['rating'] or '-'}  | mean target {fmt(target)} {cur} "
              f"({upside} upside, {info.get('numberOfAnalystOpinions') or '-'} analysts)")
        print(f"    Earnings date: {earn}    Avg volume (3m): {fmt(r['avg_vol'], 0)}")
        if sec and "sec_status" in r:
            line = f"    SEC EDGAR    : {r['sec_status']}"
            if r.get("sec_shares"):
                line += f"; {r['sec_shares']:,.0f} shares as of {r['sec_asof']}"
            print(line)
            f = sec.financials(r["cik"]) if r.get("cik") else {}
            if f:
                rev, ni = f.get("revenue"), f.get("net_income")
                same_cur = f.get("revenue_cur") == f.get("net_income_cur")
                margin = (f"{ni / rev * 100:.1f}%"
                          if isinstance(rev, (int, float)) and rev and isinstance(ni, (int, float))
                          and same_cur else "-")
                print(f"    10-K figures : revenue {fmt_money(rev, f.get('revenue_cur', ''))} "
                      f"({fmt(f.get('revenue_growth'), 1, '%')} y/y), net income "
                      f"{fmt_money(ni, f.get('net_income_cur', ''))} "
                      f"({fmt(f.get('net_income_growth'), 1, '%')} y/y), net margin {margin} "
                      f"[FY ending {f.get('revenue_fy_end', '-')}]")


# --------------------------------------------------------------------------

def main() -> None:
    p = argparse.ArgumentParser(description="US / Asia mega-cap watchlist (free, no installs)")
    p.add_argument("--region", choices=["us", "asia", "both"], default="both")
    p.add_argument("--min-cap", type=float, default=50, help="minimum market cap in US$ billions")
    p.add_argument("--top", type=int, default=10, help="how many companies to show in detail")
    p.add_argument("--sec-contact", default=os.environ.get("SEC_CONTACT", SEC_CONTACT),
                   help='your name + email for SEC EDGAR, e.g. "Jane Doe jane@example.com" '
                        "(or set the SEC_CONTACT environment variable)")
    p.add_argument("--no-sec", action="store_true", help="skip the SEC EDGAR check")
    args = p.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    min_cap = args.min_cap * 1e9

    print("Connecting to Yahoo Finance ...")
    yh = Yahoo()

    sec = None
    if args.region in ("us", "both") and not args.no_sec:
        if args.sec_contact == SEC_CONTACT:
            print("Note: please set your own SEC contact, e.g. "
                  "--sec-contact 'Your Name you@email.com' (the SEC asks users to identify themselves).")
        try:
            sec = SecEdgar(args.sec_contact)
        except Exception as e:
            print(f"SEC EDGAR unavailable ({e}); continuing with Yahoo market caps only.")

    if args.region in ("us", "both"):
        print("Fetching US companies ...")
        us = build_us(yh, min_cap, sec)
        print_watchlist(f"US WATCHLIST (>= ${args.min_cap:g}B, primary listings, ADRs excluded)", us)
        print_top(yh, "US", us, args.top, sec)

    if args.region in ("asia", "both"):
        print("\nFetching Asian companies ...")
        asia = build_asia(yh, min_cap)
        print_watchlist(f"ASIA WATCHLIST (>= ${args.min_cap:g}B, primary listings)", asia)
        print_top(yh, "ASIA", asia, args.top)

    print("\nData: Yahoo Finance (delayed prices) + SEC EDGAR (official US filings). "
          "Information only -- not financial advice.")


if __name__ == "__main__":
    main()
