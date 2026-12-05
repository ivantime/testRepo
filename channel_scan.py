"""
Regression-channel scanner -- finds mega-caps trading at or below the -3 / -4
standard-deviation line of a 10-year linear regression channel.

Same maths as the TradingView "Standard Deviation Channel" Pine script
(see std_dev_channel_5_lines.pine):
  * least-squares straight line through the last N bars of closing prices
  * stdDev = sqrt( sum((close - line)^2) / (N - 1) )
  * channel lines = regression line +/- k * stdDev, here:
        +2   +1   regression   -3   -4
  * a stock only QUALIFIES if its regression line is trending UP
    (hits on a channel sloping down are listed separately as excluded)

The universe is the >= US$50B watchlist from mega_cap_watchlist.py (US + Asia,
primary listings, no duplicates), keeping only companies that have been
trading for at least 10 years.

Standard library only -- no installs. Keep this file in the same folder as
mega_cap_watchlist.py.

Run:   python channel_scan.py                  (US + Asia, daily bars, 10 years)
       python channel_scan.py --region us
       python channel_scan.py --length 2500    (bars, like the indicator Length; default 2500)
       python channel_scan.py --interval 1wk --length 520   (weekly bars)
       python channel_scan.py --show 25        (how many "closest" names to list)

Information only -- not financial advice. A stock far below its long-term
trend can keep falling; the channel says nothing about *why* it fell.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import mega_cap_watchlist as mcw

LINES = [("+2", 2.0), ("+1", 1.0), ("reg", 0.0), ("-3", -3.0), ("-4", -4.0)]


# --------------------------------------------------------------------------
# Data
# --------------------------------------------------------------------------

def history(yh: mcw.Yahoo, symbol: str, years: float, interval: str) -> tuple[list[tuple], dict]:
    """([(timestamp, high, low, close, open), ...] oldest first, meta) from Yahoo's chart API."""
    end = int(time.time())
    start = int(end - years * 365.25 * 86400)
    for attempt in range(3):
        try:
            d = yh._get_json(f"/v8/finance/chart/{symbol}",
                             {"period1": start, "period2": end, "interval": interval,
                              "events": "split", "includePrePost": "false"})
            res = d["chart"]["result"][0]
            q = res["indicators"]["quote"][0]
            bars = [(t, h, l, c, o if o is not None else c) for t, h, l, c, o in
                    zip(res.get("timestamp", []), q["high"], q["low"], q["close"], q["open"])
                    if c is not None and h is not None and l is not None]
            return bars, res.get("meta", {})
        except Exception:
            time.sleep(1.5 * (attempt + 1))
    return [], {}


# --------------------------------------------------------------------------
# Channel maths -- a line-for-line port of the Pine script
# --------------------------------------------------------------------------

def regression_channel(closes_newest_first: list[float]) -> tuple[float, float, float]:
    """Returns (slope, intercept, stdDev) exactly as Pine's slpclc + devcalc.

    Pine indexes bars backwards: i = 0 is the latest bar, x = i + 1.
    The line's value i bars ago is  intercept + slope * i.
    """
    src = closes_newest_first
    n = len(src)
    sum_x = sum_y = sum_x2 = sum_xy = 0.0
    for i, val in enumerate(src):
        per = i + 1.0
        sum_x += per
        sum_y += val
        sum_x2 += per * per
        sum_xy += val * per
    slope = (n * sum_xy - sum_x * sum_y) / (n * sum_x2 - sum_x * sum_x)
    average = sum_y / n
    intercept = average - slope * sum_x / n + slope

    acc = 0.0
    val = intercept
    for price in src:
        acc += (price - val) ** 2
        val += slope
    std_dev = math.sqrt(acc / (n - 1 if n > 1 else 1))
    return slope, intercept, std_dev


def analyse(yh: mcw.Yahoo, r: dict, length: int, interval: str) -> dict | None:
    """`length` = number of bars, same as the Pine indicator's Length input."""
    bars_per_year = 52 if interval == "1wk" else 240          # conservative for all markets
    years_needed = length / bars_per_year + 0.5
    bars, meta = history(yh, r["symbol"], years_needed, interval)
    if len(bars) < length:
        return None          # not enough history for a full channel
    bars = bars[-length:]    # exactly the last `length` bars, like Pine

    newest_first = bars[::-1]
    closes = [b[3] for b in newest_first]
    slope, intercept, sd = regression_channel(closes)
    if sd <= 0:
        return None

    levels = {name: intercept + k * sd for name, k in LINES}    # values at latest bar
    _, high, low, close, _open = newest_first[0]

    # z-score: how many standard deviations the latest close is from the line
    z_close = (close - intercept) / sd
    z_low = (low - intercept) / sd

    # How often over the window did the daily low reach the -3 / -4 lines?
    touches3 = touches4 = 0
    last_touch3 = None
    for i, (t, h, l, c, _o) in enumerate(newest_first):
        line_i = intercept + slope * i
        if l <= line_i - 3 * sd:
            touches3 += 1
            last_touch3 = last_touch3 or t
            if l <= line_i - 4 * sd:
                touches4 += 1

    if close <= levels["-4"]:
        status = "BELOW -4"
    elif low <= levels["-4"]:
        status = "TOUCHED -4"
    elif close <= levels["-3"]:
        status = "BELOW -3"
    elif low <= levels["-3"]:
        status = "TOUCHED -3"
    else:
        status = ""

    # Trend of the regression line. Pine's slope runs backwards in time, so a
    # RISING channel has slope < 0. Expressed as average % per year of the line.
    start_val = intercept + slope * (len(bars) - 1)
    rising = slope < 0
    span_years = (bars[-1][0] - bars[0][0]) / (365.25 * 86400)
    # yearly rise of the line, as % of today's line value (robust even when the
    # straight line starts near or below zero 10 years ago)
    rise_per_year = (intercept - start_val) / span_years if span_years > 0 else 0
    trend_pa = rise_per_year / intercept * 100 if intercept > 0 else None

    return {**r, "bars": len(bars), "levels": levels, "sd": sd, "close": close, "low": low,
            "rising": rising, "trend_pa": trend_pa, "line_start": start_val,
            "z": z_close, "z_low": z_low, "status": status,
            "touch3_bars": touches3, "touch4_bars": touches4, "last_touch3": last_touch3,
            "pct_to_m3": (levels["-3"] / close - 1) * 100,
            # kept for the chart page
            "ohlc": bars, "intercept": intercept, "slope": slope,
            "gmtoffset": meta.get("gmtoffset", 0), "interval": interval,
            "chart_name": meta.get("longName") or meta.get("shortName")}


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------

def p(v: float) -> str:
    if v is None:
        return "-"
    return f"{v:,.0f}" if abs(v) >= 10000 else f"{v:,.2f}"


def distance(close: float, line: float) -> str:
    """How far the close is from a channel line, as a % of the price.
    'fall 5.8%'  = price must drop 5.8% to reach the line
    '3.1% under' = price is already 3.1% below the line"""
    if line <= 0:
        return "n/a (<0)"
    if close > line:
        return f"fall {(1 - line / close) * 100:.1f}%"
    return f"{(1 - close / line) * 100:.1f}% under"


def print_table(title: str, rows: list[dict]) -> None:
    w = 154
    print(f"\n{'=' * w}\n {title}\n{'=' * w}")
    print(f"{'#':>3} {'Symbol':<12} {'Company':<26} {'Cap':>8} {'Cur':<4} {'Close':>10} "
          f"{'+2':>10} {'Reg':>10} {'-3':>10} {'-4':>10} {'Sigma':>6} {'Trend/yr':>9}  "
          f"{'To -3':>12} {'To -4':>12}  Status")
    print("-" * w)
    for r in rows:
        L = r["levels"]
        trend = (f"{r['trend_pa']:+.1f}%" if r["trend_pa"] is not None
                 else ("UP" if r["rising"] else "DOWN"))
        print(f"{r.get('rank', ''):>3} {r['symbol']:<12} {r['name'][:26]:<26} {mcw.fmt_cap(r['mcap_usd']):>8} "
              f"{r['currency']:<4} {p(r['close']):>10} {p(L['+2']):>10} "
              f"{p(L['reg']):>10} {p(L['-3']):>10} {p(L['-4']):>10} {r['z']:>+6.2f} {trend:>9}  "
              f"{distance(r['close'], L['-3']):>12} {distance(r['close'], L['-4']):>12}  "
              f"{r.get('zone_label') or r['status'] or '-'}")


def ask_region() -> str:
    """Ask in the terminal which market to scan (US if nothing can be read)."""
    options = {"1": "us", "2": "asia", "3": "both", "us": "us", "asia": "asia", "both": "both"}
    print("Which market do you want to scan?", flush=True)
    print("  1) US", flush=True)
    print("  2) Asia (Japan, China, Hong Kong, Taiwan, Korea, India, Singapore)", flush=True)
    print("  3) Both", flush=True)
    while True:
        try:
            choice = input("Enter 1, 2 or 3 [1]: ").strip().lower() or "1"
        except (EOFError, OSError):
            print("\nNo answer -- scanning US.", flush=True)
            return "us"
        if choice in options:
            return options[choice]
        print("Please type 1, 2 or 3.")


def main() -> None:
    ap = argparse.ArgumentParser(description="10-year regression channel scan (-3 / -4 sigma)")
    ap.add_argument("--region", choices=["us", "asia", "both"], default=None,
                    help="market to scan; if omitted you are asked in the terminal")
    ap.add_argument("--min-cap", type=float, default=50, help="minimum market cap in US$ billions")
    ap.add_argument("--length", type=int, default=2500,
                    help="channel length in bars (same as the indicator's Length; default 2500)")
    ap.add_argument("--years", type=float, default=10, help="minimum years since listing")
    ap.add_argument("--interval", choices=["1d", "1wk"], default="1d", help="bar size")
    ap.add_argument("--show", type=int, default=10,
                    help="how many companies to list and chart in total (hits first; default 10)")
    ap.add_argument("--sec-contact", default=os.environ.get("SEC_CONTACT", mcw.SEC_CONTACT))
    ap.add_argument("--no-sec", action="store_true", help="skip SEC market-cap verification")
    ap.add_argument("--no-chart", action="store_true", help="don't create the chart page")
    ap.add_argument("--chart-near", action="store_true",
                    help="(kept for compatibility -- the chart now always shows the full ranked list)")
    ap.add_argument("--chart-file", default="channel_charts.html", help="chart page file name")
    ap.add_argument("--no-open", action="store_true", help="create the chart page but don't open it")
    ap.add_argument("--site-nav", action="store_true",
                    help="add Home / US / Asia links (used when building the GitHub Pages site)")
    ap.add_argument("--summary-json", help="also write a short JSON summary of the results here")
    ap.add_argument("--data-dir",
                    help="write one chart-data JSON per scanned company here (for the search box); "
                         "the search list goes into --summary-json as 'index'")
    ap.add_argument("--search-index",
                    help="URL of the search list, relative to the chart page (e.g. data/index.json); "
                         "adds the search box to the chart page")
    args = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if args.region is None:
        args.region = ask_region()
    min_cap = args.min_cap * 1e9

    print("Connecting to Yahoo Finance ...")
    yh = mcw.Yahoo()
    sec = None
    if args.region in ("us", "both") and not args.no_sec:
        try:
            sec = mcw.SecEdgar(args.sec_contact)
        except Exception as e:
            print(f"SEC EDGAR unavailable ({e}); using Yahoo market caps.")

    universe = []
    if args.region in ("us", "both"):
        print("Building US watchlist ...")
        universe += mcw.build_us(yh, min_cap, sec)
    if args.region in ("asia", "both"):
        print("Building Asia watchlist ...")
        universe += mcw.build_asia(yh, min_cap)

    # Listed for at least `years` years (Yahoo's first-trade date)
    cutoff_ms = (time.time() - args.years * 365.25 * 86400) * 1000
    old_enough = [r for r in universe
                  if r.get("first_trade_ms") is None or r["first_trade_ms"] <= cutoff_ms]
    print(f"{len(universe)} companies >= ${args.min_cap:g}B; "
          f"{len(old_enough)} have traded for {args.years:g}+ years. "
          f"Downloading the last {args.length} {args.interval} bars ...")

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda r: analyse(yh, r, args.length, args.interval), old_enough))
    skipped = [r["symbol"] for r, res in zip(old_enough, results) if res is None]
    rows = sorted([x for x in results if x], key=lambda x: x["z"])

    # Only channels that are trending UP qualify.
    up = [r for r in rows if r["rising"]]
    down_hits = [r for r in rows if not r["rising"] and r["status"]]
    # Ranking -- by where the price sits in its channel, lowest band first:
    #   at/below -4  >  at/below -3  >  between -3 and regression  >
    #   between regression and +1  >  between +1 and +2  >  above +2
    # Within the -4 / -3 bands: furthest % under the line first (closing below beats
    # only touching it intraday). Other bands: lowest sigma first. Tie-break: market cap.
    def depth(r, line):        # % the close is below the line (negative = above it)
        lvl = r["levels"][line]
        return (1 - r["close"] / lvl) * 100 if lvl > 0 else float("-inf")

    BANDS = [  # (upper line of the band, group heading, short status)
        ("-4", "Hit -4 line", None),
        ("-3", "Hit -3 line", None),
        ("reg", "Between -3 and regression", "below reg"),
        ("+1", "Between regression and +1", "below +1"),
        ("+2", "Between +1 and +2", "below +2"),
        ("+2", "Above +2", "above +2"),
    ]

    def band(r):
        if "-4" in r["status"]:
            return 0
        if "-3" in r["status"]:
            return 1
        c, L = r["close"], r["levels"]
        return 2 if c < L["reg"] else 3 if c < L["+1"] else 4 if c < L["+2"] else 5

    def within_band(r):
        # -4 / -3 hits: furthest % under the line first.
        # Other bands: lowest in the channel first, measured in standard deviations
        # (sigma), so wide and narrow channels are compared fairly.
        b = band(r)
        return -depth(r, BANDS[b][0]) if b <= 1 else r["z"]

    ranked = sorted(up, key=lambda r: (band(r), within_band(r), -r["mcap_usd"]))
    hits4 = [r for r in ranked if band(r) == 0]
    hits3 = [r for r in ranked if band(r) == 1]
    for r in ranked:
        r["group"] = BANDS[band(r)][1]
        r["zone_label"] = r["status"] or BANDS[band(r)][2]
    for r in rows:             # falling channels: labelled for the search box only
        if not r["rising"]:
            r["group"] = "Falling channel (excluded)"
            r["zone_label"] = f"{r['status']} · falling" if r["status"] else "falling channel"
    rank = 1
    for r in hits4 + hits3:
        r["rank"] = rank
        rank += 1
    span = f"Length {args.length}, {args.interval} bars, rising trend only"

    if hits4:
        print_table(f"QUALIFY: AT OR BELOW THE -4 LINE  ({span})  -- {len(hits4)} companies", hits4)
    if hits3:
        print_table(f"QUALIFY: AT OR BELOW THE -3 LINE  ({span})  -- {len(hits3)} companies", hits3)
    if not hits3 and not hits4:
        print("\nNo company with a rising channel is touching or below its -3 line right now.")
    if down_hits:
        print_table(f"EXCLUDED: at/below -3 or -4 but the channel is trending DOWN "
                    f"-- {len(down_hits)} companies", down_hits)

    # the rest of the list (up to --show companies in total), in channel order
    rest = [r for r in ranked if band(r) >= 2][:max(0, args.show - len(hits4) - len(hits3))]
    for r in rest:
        r["rank"] = rank
        rank += 1
    if rest:
        print_table(f"NEXT IN LINE (rising channels, ranked by position in the channel) "
                    f"-- {len(rest)} companies", rest)

    print(f"\nSigma = how many standard deviations the latest close is from the regression line.")
    print("To -3 / To -4 = 'fall X%' means the price must drop X% to reach that line; "
          "'X% under' means it is already X% below it.")
    print("Note: the lines keep rising with the trend, so the gap can close even if the price stays flat.")
    print("Trend/yr = how much the regression line rises per year, as % of today's line value "
          "(must be positive to qualify).")
    print(f"Prices in each stock's own trading currency. {len(rows)} companies scanned"
          + (f"; skipped (not enough history): {', '.join(skipped)}" if skipped else "") + ".")
    print("Information only -- not financial advice.")

    # ---- chart page: the same ranked list (hits first, then the rest) ----
    if not args.no_chart:
        import channel_chart
        chart_rows = hits4 + hits3 + rest
        region_name = {"us": "US", "asia": "Asia", "both": "US + Asia"}[args.region]
        nav = None
        if args.site_nav:      # links between the pages of the GitHub Pages site
            nav = [{"label": "Home", "href": "index.html"},
                   {"label": "US", "href": "us.html", "active": args.region == "us"},
                   {"label": "Asia", "href": "asia.html", "active": args.region == "asia"}]
        out = channel_chart.write_html(
            chart_rows, args.chart_file, f"{region_name}: -3 / -4 hits",
            f"${args.min_cap:g}B+, {args.years:g}+ yrs listed, length {args.length} "
            f"{args.interval} bars, source close, rising channels only",
            open_browser=not args.no_open, nav=nav, search=args.search_index)
        print(f"\nChart page ({len(chart_rows)} companies): {out}")

    # ---- per-company chart data for the search box (every scanned company) ----
    search_index = []
    if args.data_dir:
        import channel_chart
        search_index = channel_chart.write_data_dir(rows, args.data_dir, args.region)
        print(f"Search data: {len(search_index)} companies written to {args.data_dir}")

    # ---- small JSON summary (used by build_site.py for the home page) ----
    if args.summary_json:
        def brief(r):
            L = r["levels"]
            return {"rank": r.get("rank"), "symbol": r["symbol"], "name": r.get("name", ""),
                    "cap": mcw.fmt_cap(r["mcap_usd"]) if r.get("mcap_usd") else "-",
                    "currency": r.get("currency", ""), "close": r["close"],
                    "m3": L["-3"], "m4": L["-4"], "sigma": round(r["z"], 2),
                    "status": r.get("zone_label") or r["status"] or "",
                    "to_m3": distance(r["close"], L["-3"]),
                    "to_m4": distance(r["close"], L["-4"])}
        summary = {"region": args.region, "scanned": len(rows),
                   "universe": len(universe), "old_enough": len(old_enough),
                   "skipped_markets": list(mcw.SKIPPED_MARKETS) if args.region != "us" else [],
                   "hits4": [brief(r) for r in hits4], "hits3": [brief(r) for r in hits3],
                   "near": [brief(r) for r in rest],
                   "index": search_index}
        with open(args.summary_json, "w", encoding="utf-8") as fh:
            json.dump(summary, fh, indent=1)


if __name__ == "__main__":
    main()
