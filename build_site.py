"""
Builds the GitHub Pages site into ./site:

    site/index.html   home page: today's -4 / -3 hits for US and Asia (phone friendly)
    site/us.html      interactive charts for the US hits
    site/asia.html    interactive charts for the Asia hits
    site/us.json, site/asia.json   the raw summaries behind the home page
    site/data/index.json           search list (every scanned company, both regions)
    site/data/<TICKER>.json        candles + channel for one company (loaded by the search box)

Rules (same as running channel_chart.py locally):
  companies worth US$50B+, listed 10+ years, at or below the -3 / -4 line of a
  2500-bar rising regression channel (source = close).

Run locally to preview:   python build_site.py
                          cd site && python -m http.server    then open http://localhost:8000
(the search box needs the http server; opening index.html directly can't load data files)
GitHub Actions runs this automatically (see .github/workflows/update-pages.yml).

Standard library only -- no installs. Information only, not financial advice.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from channel_chart import SEARCH_CSS, SEARCH_JS

HERE = Path(__file__).resolve().parent
REGIONS = [("us", "US"), ("asia", "Asia")]


def run_region(region: str, out: Path, chart_near: bool) -> dict | None:
    """Run channel_scan.py for one region; return its summary, or None if it failed."""
    summary = out / f"{region}.json"
    cmd = [sys.executable, str(HERE / "channel_scan.py"), "--region", region,
           "--no-open", "--site-nav",
           "--chart-file", str(out / f"{region}.html"),
           "--summary-json", str(summary),
           "--data-dir", str(out / "data"), "--search-index", "data/index.json"]
    if chart_near:
        cmd.append("--chart-near")
    env = os.environ.copy()
    if not env.get("SEC_CONTACT"):          # empty secret -> fall back to the built-in placeholder
        env.pop("SEC_CONTACT", None)
    print(f"\n=== Scanning {region.upper()} ===", flush=True)
    result = subprocess.run(cmd, cwd=HERE, env=env, stdin=subprocess.DEVNULL)
    if result.returncode != 0 or not summary.exists():
        print(f"!!! {region.upper()} scan failed (exit code {result.returncode})", flush=True)
        return None
    return json.loads(summary.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------
# Home page
# --------------------------------------------------------------------------

def esc(v) -> str:
    return html.escape(str(v if v is not None else ""))


def price(v) -> str:
    if not isinstance(v, (int, float)):
        return "-"
    return f"{v:,.0f}" if abs(v) >= 10000 else f"{v:,.2f}"


def rows_html(items: list[dict]) -> str:
    out = []
    for r in items:
        st = r["status"]
        cls = "t4" if "-4" in st else "t3" if "-3" in st else "t0"
        out.append(f"""
      <tr>
        <td class="rk">{esc(r['rank'])}</td>
        <td><b>{esc(r['symbol'])}</b><div class="nm">{esc(r['name'])}</div></td>
        <td class="num">{price(r['close'])} <span class="cur">{esc(r['currency'])}</span></td>
        <td class="num">{price(r['m3'])}<div class="sub">{esc(r['to_m3'])}</div></td>
        <td class="num hide-s">{price(r['m4'])}<div class="sub">{esc(r['to_m4'])}</div></td>
        <td class="num hide-s">{r['sigma']:+.2f}</td>
        <td><span class="tag {cls}">{esc(st or 'not yet')}</span></td>
      </tr>""")
    return "".join(out)


def table(items: list[dict]) -> str:
    return f"""
    <div class="tw"><table>
      <thead><tr><th>#</th><th>Company</th><th class="num">Close</th><th class="num">-3 line</th>
        <th class="num hide-s">-4 line</th><th class="num hide-s">&sigma;</th><th>Status</th></tr></thead>
      <tbody>{rows_html(items)}</tbody>
    </table></div>"""


def region_card(region: str, label: str, s: dict | None) -> str:
    if s is None:
        return f"""
  <section class="card"><h2>{label}</h2>
    <p class="warn">The {label} scan failed on this run (the data source may have been
    unavailable). Press Refresh to try again.</p></section>"""
    hits = s["hits4"] + s["hits3"]
    meta = (f"{s['old_enough']} companies scanned ($50B+, listed 10+ years) &middot; "
            f"{len(s['hits4'])} at/below -4 &middot; {len(s['hits3'])} at/below -3")
    skipped = s.get("skipped_markets") or []
    if skipped:
        meta += (f'<br><span class="warn">Not reached this run: {esc(", ".join(skipped))} '
                 f'&mdash; press Refresh to try again.</span>')
    lead = "" if hits else ('<p class="none">No company is at or below its -3 line on a rising '
                            'channel today. Next in line:</p>')
    body = lead + table(hits + s["near"])
    return f"""
  <section class="card">
    <div class="ch"><h2>{label}</h2><a class="btn" href="{region}.html">Open {label} charts &rarr;</a></div>
    <p class="meta">{meta}</p>
    {body}
  </section>"""


def write_index(out: Path, summaries: dict[str, dict | None]) -> None:
    # search list: every scanned company of both regions
    index = [e for s in summaries.values() if s for e in s.get("index", [])]
    (out / "data").mkdir(exist_ok=True)
    (out / "data" / "index.json").write_text(json.dumps(index, separators=(",", ":")),
                                             encoding="utf-8")
    n_index = len(index)
    now = datetime.now(timezone.utc)
    updated = now.strftime("%Y-%m-%d %H:%M UTC")
    updated_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    cards = "".join(region_card(r, label, summaries.get(r)) for r, label in REGIONS)
    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Std Dev Channel: -3 / -4 hits</title>
<style>
  :root {{ --bg:#131722; --panel:#1b2030; --line:#2a3042; --text:#d1d4dc; --muted:#8b93a7; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:var(--bg); color:var(--text);
         font:14px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif; }}
  main {{ max-width:980px; margin:0 auto; padding:20px 16px 40px; }}
  h1 {{ font-size:22px; margin:0 0 4px; }}
  .lead {{ color:var(--muted); margin:0 0 6px; padding-left:20px; }}
  .lead li {{ margin:2px 0; }} .lead b {{ color:var(--text); }}
  .card {{ background:var(--panel); border:1px solid var(--line); border-radius:10px;
          padding:14px 16px; margin-bottom:16px; }}
  .ch {{ display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap; }}
  h2 {{ font-size:18px; margin:0; }}
  .btn {{ background:#2962ff; color:#fff; text-decoration:none; padding:7px 12px; border-radius:6px;
          font-weight:600; font-size:13px; }}
  .meta {{ color:var(--muted); font-size:12px; margin:6px 0 10px; }}
  .none {{ margin:6px 0; }}
  .warn {{ color:#fde68a; }}
  .tw {{ overflow-x:auto; }}
  table {{ width:100%; border-collapse:collapse; font-size:13px; }}
  th {{ text-align:left; color:var(--muted); font-weight:600; font-size:12px; padding:6px 8px;
        border-bottom:1px solid var(--line); white-space:nowrap; }}
  td {{ padding:8px; border-bottom:1px solid #222838; vertical-align:top; }}
  .num {{ text-align:right; white-space:nowrap; font-variant-numeric:tabular-nums; }}
  .rk {{ color:var(--muted); }}
  .nm, .sub, .cur {{ color:var(--muted); font-size:11px; }}
  .nm {{ max-width:240px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }}
  .tag {{ font-size:11px; padding:2px 7px; border-radius:9px; font-weight:600; white-space:nowrap; }}
  .t4 {{ background:#7f1d1d; color:#fecaca; }} .t3 {{ background:#78350f; color:#fde68a; }}
  .t0 {{ background:#283044; color:var(--muted); }}
  footer {{ color:var(--muted); font-size:12px; }}
  .srch {{ margin:12px 0 16px; }}
  .srch .meta {{ margin:5px 2px 0; }}
{SEARCH_CSS}
  @media (max-width: 600px) {{
    .hide-s {{ display:none; }}
    .nm {{ max-width:140px; }}
    td, th {{ padding:6px 5px; }}
  }}
</style></head>
<body><main>
  <h1>Std Dev Channel: -3 / -4 hits</h1>
  <div class="srch">
    <input id="q" type="search" placeholder="Search any company or ticker, e.g. Intuit Inc. or INTU"
           autocomplete="off" autocapitalize="off" spellcheck="false" aria-label="Search company or ticker">
    <p class="meta">Opens its candlestick chart with the +2 / +1 / regression / -3 / -4 lines.
      Covers every company scanned ({n_index} companies: $50B+, listed 10+ years).</p>
  </div>
  <div class="sres" id="sres" hidden></div>
  <ul class="lead">
    <li><b>$50B+</b> market cap</li>
    <li>Listed <b>10+ years</b></li>
    <li>At or below the <b>-3 / -4 STD</b> line (rising channel)</li>
    <li><b>2,500-day</b> regression channel</li>
  </ul>
  <p class="meta">Up to 10 companies per region: -4 hits first, then -3 hits, then the rest by
  position in the channel, lowest first (below regression, below +1, below +2, above +2).</p>
  <section class="card refresh">
    <div class="ch">
      <div><b>Last updated:</b> <span id="upd" data-ts="{updated_iso}">{updated}</span>
        <span id="ago" class="meta"></span></div>
      <a class="btn" id="refresh" href="#" target="_blank" rel="noopener">Refresh now &#8635;</a>
    </div>
    <p class="meta" id="rhelp">Refresh opens this site's GitHub Actions page: press
      <b>Run workflow</b> &rarr; <b>Run workflow</b> (you must be signed in to GitHub as the
      repository owner). The new scan takes about 3&ndash;5 minutes; then reload this page.</p>
  </section>
  {cards}
  <footer><p>"fall X%" = drop needed to reach the line; "X% under" = already below it.
  &sigma; = standard deviations from the regression line. Prices delayed, from Yahoo Finance
  (US market caps checked against SEC filings). Information only &mdash; not financial advice.</p></footer>
</main>
<script>
{SEARCH_JS}
  // search box: open the company on its region's chart page
  setupSearch({{input: document.getElementById("q"), results: document.getElementById("sres"),
               indexUrl: "data/index.json",
               onPick: e => {{ location.href = (e.r === "asia" ? "asia" : "us") + ".html?s=" +
                                               encodeURIComponent(e.s); }} }});

  // "x hours ago", in the viewer's own time
  const upd = document.getElementById("upd"), ts = new Date(upd.dataset.ts);
  upd.textContent = ts.toLocaleString();
  const mins = Math.round((Date.now() - ts) / 60000);
  document.getElementById("ago").textContent = "(" + (mins < 60 ? mins + " min" :
      mins < 2880 ? Math.round(mins / 60) + " h" : Math.round(mins / 1440) + " days") + " ago)";

  // Work out the repository from the GitHub Pages address:
  //   https://OWNER.github.io/REPO/   ->  github.com/OWNER/REPO
  //   https://OWNER.github.io/        ->  github.com/OWNER/OWNER.github.io
  const btn = document.getElementById("refresh"), host = location.hostname;
  if (host.endsWith(".github.io")) {{
    const owner = host.split(".")[0];
    const first = location.pathname.split("/").filter(Boolean)[0];
    const repo = first && !first.endsWith(".html") ? first : host;
    btn.href = `https://github.com/${{owner}}/${{repo}}/actions/workflows/update-pages.yml`;
  }} else {{
    btn.removeAttribute("href"); btn.style.opacity = .5; btn.style.cursor = "default";
    document.getElementById("rhelp").textContent =
      "Local preview: the Refresh button works once this site is on GitHub Pages. " +
      "Locally, just run  python build_site.py  again.";
  }}
</script>
</body></html>
"""
    (out / "index.html").write_text(page, encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser(description="Build the GitHub Pages site into ./site")
    ap.add_argument("--out", default="site", help="output folder (default: site)")
    ap.add_argument("--chart-near", action="store_true",
                    help="also chart the companies closest to -3, not only the hits")
    args = ap.parse_args()

    out = (HERE / args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    summaries = {}
    for region, _ in REGIONS:
        s = run_region(region, out, args.chart_near)
        if s is None:                     # one retry after a short pause (Yahoo hiccups)
            print(f"Retrying {region.upper()} in 30 seconds ...", flush=True)
            time.sleep(30)
            s = run_region(region, out, args.chart_near)
        summaries[region] = s
    write_index(out, summaries)
    (out / ".nojekyll").write_text("", encoding="utf-8")
    print(f"\nSite written to {out}")
    if all(s is None for s in summaries.values()):
        sys.exit("Every scan failed -- not publishing an empty site.")


if __name__ == "__main__":
    main()
