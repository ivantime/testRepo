"""
Candlestick charts with the 5-line standard-deviation channel
(+2 / +1 / regression / -3 / -4), same settings as the TradingView indicator:
Length 2500 bars, Source = close.

Writes ONE self-contained HTML file (no internet or installs needed to view it)
and opens it in your browser. Pick a company in the left-hand list.
  * mouse wheel = zoom, drag = pan, double-click = reset
  * hover for the candle's date / OHLC and the five line values

Just run it:
    python channel_chart.py
  -> scans US companies worth $50B+ that have traded 10+ years, keeps those at or
     below the -3 / -4 line of a rising channel, and opens their charts.
     (Same as `python channel_scan.py`; options such as --chart-near pass through.)

Or chart any tickers you choose:
    python channel_chart.py INTU NOW AAPL 7203.T 2330.TW
    python channel_chart.py INTU --length 2500 --out intuit.html

Information only -- not financial advice.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import webbrowser
from datetime import datetime, timezone
from pathlib import Path

LINE_MULTS = {"+2": 2.0, "+1": 1.0, "reg": 0.0, "-3": -3.0, "-4": -4.0}


def _r(v: float) -> float:
    """Round prices to keep the file small without visibly changing anything."""
    a = abs(v)
    return round(v, 2) if a >= 100 else round(v, 3) if a >= 1 else round(v, 5)


def _distance(close: float, line: float) -> str:
    if line <= 0:
        return "n/a (line below 0)"
    if close > line:
        return f"fall {(1 - line / close) * 100:.1f}% to reach"
    return f"{(1 - close / line) * 100:.1f}% under"


def _fmt_cap(v: float) -> str:
    if not v:
        return "-"
    return f"${v / 1e12:.2f}T" if v >= 1e12 else f"${v / 1e9:.1f}B"


def _payload(r: dict) -> dict:
    bars = r["ohlc"]                       # oldest first: (t, h, l, c, o)
    n = len(bars)
    intercept, slope, sd = r["intercept"], r["slope"], r["sd"]
    return {
        "sym": r["symbol"],
        "name": r.get("name") or r.get("chart_name") or r["symbol"],
        "exch": r.get("exchange_name", ""),
        "cur": r.get("currency", ""),
        "cap": _fmt_cap(r.get("mcap_usd", 0)),
        "rank": r.get("rank"),
        "group": r.get("group", ""),
        "status": r.get("status") or "",
        "rising": bool(r.get("rising")),
        "trend": (f"{r['trend_pa']:+.1f}%/yr" if r.get("trend_pa") is not None
                  else ("rising" if r.get("rising") else "falling")),
        "z": round(r["z"], 2),
        "close": _r(r["close"]),
        "levels": {k: _r(v) for k, v in r["levels"].items()},
        "d3": _distance(r["close"], r["levels"]["-3"]),
        "d4": _distance(r["close"], r["levels"]["-4"]),
        "gmt": int(r.get("gmtoffset") or 0),
        "t": [b[0] for b in bars],
        "o": [_r(b[4]) for b in bars],
        "h": [_r(b[1]) for b in bars],
        "l": [_r(b[2]) for b in bars],
        "c": [_r(b[3]) for b in bars],
        # regression line value at the first (oldest) and last bar
        "ls": intercept + slope * (n - 1),
        "le": intercept,
        "sd": sd,
    }


def data_file(symbol: str) -> str:
    """File name of one company's chart data, e.g. 'INTU.json', '7203.T.json'.
    The search box in the page uses the same rule (fileFor)."""
    return re.sub(r"[^A-Za-z0-9.\-]", "_", symbol) + ".json"


def write_data_dir(rows: list[dict], folder: str | os.PathLike, region: str = "") -> list[dict]:
    """Write one JSON file per company (candles + channel) into `folder`, for the
    search box. Returns the search-list entries for these companies."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    index = []
    for r in rows:
        if not r.get("ohlc"):
            continue
        f = data_file(r["symbol"])
        (folder / f).write_text(json.dumps(_payload(r), separators=(",", ":")), encoding="utf-8")
        index.append({"s": r["symbol"], "n": r.get("name") or r.get("chart_name") or r["symbol"],
                      "f": f, "r": region, "z": round(r["z"], 2),
                      "st": r.get("zone_label") or r.get("status") or "", "up": bool(r.get("rising"))})
    return index


def write_html(rows: list[dict], path: str | os.PathLike, title: str,
               subtitle: str = "", open_browser: bool = True,
               nav: list[dict] | None = None, search: str | None = None) -> str:
    """nav: optional links shown above the list, e.g.
    [{"label": "Home", "href": "index.html"}, {"label": "US", "href": "us.html", "active": True}]
    search: URL of the search list (e.g. "data/index.json"); adds the search box."""
    items = [_payload(r) for r in rows if r.get("ohlc")]
    data = {"title": title, "subtitle": subtitle, "mults": LINE_MULTS, "nav": nav or [],
            "search": search,
            "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"), "items": items}
    html = TEMPLATE.replace("__SEARCH_CSS__", SEARCH_CSS).replace("__SEARCH_JS__", SEARCH_JS)
    html = html.replace("__DATA__", json.dumps(data, separators=(",", ":")))
    html = html.replace("__TITLE__", title.replace("<", "&lt;"))
    out = Path(path).resolve()
    out.write_text(html, encoding="utf-8")
    if open_browser:
        try:
            webbrowser.open(out.as_uri())
        except Exception:
            pass
    return str(out)


# --------------------------------------------------------------------------
# Command line: chart any tickers directly
# --------------------------------------------------------------------------

def main() -> None:
    # No tickers given -> run the full scan (US, $50B+, 10+ years, at/below -3 or -4,
    # rising channel) and open the chart page with those companies.
    # Any options (e.g. --region both, --chart-near) are passed through to the scan.
    takes_value = {"--region", "--min-cap", "--length", "--years", "--interval", "--show",
                   "--sec-contact", "--chart-file", "--out", "--summary-json"}
    tickers, skip = [], False
    for a in sys.argv[1:]:
        if skip:                       # this word is the value of the previous option
            skip = False
        elif a.startswith("-"):
            skip = a in takes_value    # e.g. "--region asia": skip "asia"
        else:
            tickers.append(a)
    if not tickers:
        import channel_scan
        sys.argv = ["channel_scan.py"] + sys.argv[1:]
        channel_scan.main()
        return

    ap = argparse.ArgumentParser(description="Candlestick + 5-line std-dev channel chart")
    ap.add_argument("symbols", nargs="+", help="Yahoo tickers, e.g. INTU NOW 7203.T 2330.TW")
    ap.add_argument("--length", type=int, default=2500, help="channel length in bars (default 2500)")
    ap.add_argument("--interval", choices=["1d", "1wk"], default="1d")
    ap.add_argument("--out", default="channel_charts.html", help="output HTML file")
    ap.add_argument("--no-open", action="store_true", help="don't open the browser")
    args = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    import channel_scan as cs
    import mega_cap_watchlist as mcw

    yh = mcw.Yahoo()
    rows = []
    for i, sym in enumerate(args.symbols, 1):
        res = cs.analyse(yh, {"symbol": sym.upper(), "mcap_usd": 0}, args.length, args.interval)
        if not res:
            print(f"{sym}: not enough price history for {args.length} bars (or unknown ticker) -- skipped")
            continue
        res["rank"] = i
        res["name"] = res.get("chart_name") or sym.upper()
        rows.append(res)
        print(f"{sym.upper():<10} close {res['close']:,.2f}  sigma {res['z']:+.2f}  "
              f"-3 at {res['levels']['-3']:,.2f}  -4 at {res['levels']['-4']:,.2f}  "
              f"{res['status'] or ''}")
    if not rows:
        sys.exit("Nothing to chart.")
    out = write_html(rows, args.out, "Std Dev Channel charts",
                     f"Length {args.length} {args.interval} bars, source close",
                     open_browser=not args.no_open)
    print(f"\nChart saved to {out}")


# --------------------------------------------------------------------------
# Search box (shared by the chart pages and the site's home page)
# --------------------------------------------------------------------------

SEARCH_CSS = r"""
  .srch input { width:100%; background:#0f1320; color:var(--text); border:1px solid var(--line);
                border-radius:8px; padding:8px 10px; font:inherit; font-size:14px; outline:none; }
  .srch input:focus { border-color:#2962ff; }
  .sres { position:fixed; z-index:50; background:#1b2030; border:1px solid var(--line); border-radius:8px;
          max-height:min(360px, 60vh); overflow-y:auto; box-shadow:0 8px 24px rgba(0,0,0,.5); }
  .sres[hidden] { display:none; }
  .sr-it { display:flex; align-items:baseline; gap:8px; padding:7px 10px; cursor:pointer;
           border-top:1px solid #222838; font-size:13px; }
  .sr-it:first-child { border-top:none; }
  .sr-it.on, .sr-it:hover { background:#2a3350; }
  .sr-it b { white-space:nowrap; }
  .sr-nm { color:var(--muted); flex:1; min-width:0; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .sr-r { color:var(--muted); font-size:11px; white-space:nowrap; }
  .sr-msg { padding:9px 10px; color:var(--muted); font-size:12px; }
  .sres .tag { font-size:10px; padding:1px 6px; border-radius:9px; font-weight:600; white-space:nowrap; }
  .sres .t4 { background:#7f1d1d; color:#fecaca; } .sres .t3 { background:#78350f; color:#fde68a; }
  .sres .t0 { background:#283044; color:var(--muted); }
"""

SEARCH_JS = r"""
// ---------- search box: company name or ticker, e.g. "Intuit Inc." / "INTU" ----------
const esc = s => String(s ?? "").replace(/[&<>"']/g, c =>
  ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const fileFor = s => s.replace(/[^A-Za-z0-9.\-]/g, "_") + ".json";      // same rule as data_file()
const norm = s => String(s || "").normalize("NFKD").toLowerCase().replace(/[^\p{L}\p{N}]/gu, "");
const REGION_LABEL = {us: "US", asia: "Asia"};
function searchIndex(index, q) {
  // "Intuit.Inc", "intuit inc" and "INTU" all match Intuit Inc. (INTU);
  // "7203" matches 7203.T. Best matches first: ticker, then name start, then anywhere.
  const nq = norm(q); if (!nq) return [];
  const out = [];
  for (const e of index) {
    const s = norm(e.s), base = norm(e.s.split(".")[0]), n = norm(e.n);
    const sc = s === nq || base === nq ? 0 : s.startsWith(nq) ? 1 : n.startsWith(nq) ? 2
             : n.includes(nq) ? 3 : s.includes(nq) ? 4 : -1;
    if (sc >= 0) out.push([sc, e]);
  }
  out.sort((x, y) => x[0] - y[0] || x[1].s.localeCompare(y[1].s));
  return out.slice(0, 15).map(x => x[1]);
}
function setupSearch(opt) {        // {input, results, indexUrl, onPick(entry)}
  const inp = opt.input, box = opt.results;
  let index = null, err = null, hits = [], act = -1;
  const ready = fetch(opt.indexUrl, {cache: "no-cache"})
    .then(r => { if (!r.ok) throw new Error(r.status); return r.json(); })
    .then(j => (index = j))
    .catch(() => { err = location.protocol === "file:"
      ? "Search works on the published site. To try it locally run  python -m http.server  in the site folder."
      : "The search list could not be loaded. Reload the page, or press Refresh to rebuild the site."; return null; });
  const place = () => {
    const r = inp.getBoundingClientRect(), w = Math.max(r.width, Math.min(380, innerWidth - 16));
    box.style.left = Math.max(8, Math.min(r.left, innerWidth - w - 8)) + "px";
    box.style.top = (r.bottom + 3) + "px"; box.style.width = w + "px";
  };
  const tag = st => st.includes("-4") ? "t4" : st.includes("-3") ? "t3" : "t0";
  function show() {
    const q = inp.value.trim();
    if (!q) { box.hidden = true; hits = []; return; }
    place(); box.hidden = false;
    if (err) { box.innerHTML = `<div class="sr-msg">${esc(err)}</div>`; return; }
    if (!index) { box.innerHTML = `<div class="sr-msg">Loading the company list…</div>`; return; }
    hits = searchIndex(index, q); act = hits.length ? 0 : -1;
    box.innerHTML = hits.length ? hits.map((e, i) =>
      `<div class="sr-it${i === act ? " on" : ""}" data-i="${i}"><b>${esc(e.s)}</b>` +
      `<span class="sr-nm">${esc(e.n)}</span>` +
      `<span class="tag ${tag(e.st)}">${esc(e.st || "σ " + e.z.toFixed(2))}</span>` +
      `<span class="sr-r">${esc(REGION_LABEL[e.r] || e.r || "")}</span></div>`).join("")
      : `<div class="sr-msg">No match among the ${index.length} scanned companies
         ($50B+, listed 10+ years).</div>`;
  }
  function pick(i) {
    const e = hits[i]; if (!e) return;
    box.hidden = true; inp.value = ""; inp.blur(); opt.onPick(e);
  }
  inp.addEventListener("input", show);
  inp.addEventListener("focus", show);
  inp.addEventListener("keydown", e => {
    e.stopPropagation();
    if ((e.key === "ArrowDown" || e.key === "ArrowUp") && hits.length) {
      e.preventDefault();
      act = (act + (e.key === "ArrowDown" ? 1 : -1) + hits.length) % hits.length;
      const els = box.querySelectorAll(".sr-it");
      els.forEach((el, i) => el.classList.toggle("on", i === act));
      els[act].scrollIntoView({block: "nearest"});
    } else if (e.key === "Enter") { e.preventDefault(); pick(act < 0 ? 0 : act); }
    else if (e.key === "Escape") { box.hidden = true; inp.blur(); }
  });
  box.addEventListener("mousedown", e => {
    const it = e.target.closest(".sr-it");
    e.preventDefault(); if (it) pick(+it.dataset.i);
  });
  inp.addEventListener("blur", () => setTimeout(() => { box.hidden = true; }, 150));
  window.addEventListener("resize", () => { if (!box.hidden) place(); });
  ready.then(() => { if (document.activeElement === inp) show(); });
  return ready;
}
"""


# --------------------------------------------------------------------------
# HTML page (canvas chart, no external libraries)
# --------------------------------------------------------------------------

TEMPLATE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
  :root { --bg:#131722; --panel:#1b2030; --line:#2a3042; --text:#d1d4dc; --muted:#8b93a7; }
  * { box-sizing:border-box; }
  html,body { margin:0; height:100%; background:var(--bg); color:var(--text);
              font:13px/1.4 system-ui,-apple-system,Segoe UI,Roboto,sans-serif; }
  #app { display:grid; grid-template-columns:290px 1fr; height:100vh; }
  #side { background:var(--panel); border-right:1px solid var(--line); overflow-y:auto; }
  #side h1 { font-size:15px; margin:14px 14px 2px; }
  #side .sub { color:var(--muted); font-size:12px; margin:0 14px 10px; }
  .grp { padding:10px 14px 4px; font-size:11px; font-weight:700; letter-spacing:.06em;
         text-transform:uppercase; color:var(--muted); border-top:1px solid var(--line); }
  .item { padding:8px 14px; border-top:1px solid var(--line); cursor:pointer; }
  .item:hover { background:#232a3d; }
  .item.sel { background:#2a3350; box-shadow:inset 3px 0 0 #3b82f6; }
  .item .top { display:flex; justify-content:space-between; gap:8px; font-weight:600; }
  .item .nm { color:var(--muted); font-size:12px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .tag { font-size:11px; padding:1px 6px; border-radius:9px; font-weight:600; white-space:nowrap; }
  .t4 { background:#7f1d1d; color:#fecaca; } .t3 { background:#78350f; color:#fde68a; }
  .t0 { background:#283044; color:var(--muted); }
  #main { display:grid; grid-template-rows:auto 1fr; min-width:0; }
  #head { padding:10px 16px; border-bottom:1px solid var(--line); display:flex; flex-wrap:wrap;
          gap:6px 22px; align-items:baseline; }
  #head .big { font-size:17px; font-weight:700; }
  #head .k { color:var(--muted); }
  #head button { margin-left:auto; background:#2a3350; color:var(--text); border:1px solid var(--line);
                 border-radius:6px; padding:4px 10px; cursor:pointer; }
  #wrap { position:relative; min-height:0; }
  canvas { position:absolute; inset:0; width:100%; height:100%; cursor:crosshair; }
  #tip { position:absolute; pointer-events:none; background:rgba(19,23,34,.94); border:1px solid var(--line);
         border-radius:6px; padding:6px 9px; font-size:12px; display:none; white-space:nowrap; }
  #legend { position:absolute; left:12px; top:8px; font-size:12px; pointer-events:none; }
  #legend span { margin-right:12px; }
  .help { color:var(--muted); font-size:11px; margin:10px 14px 16px; }
  #nav { display:flex; gap:6px; flex-wrap:wrap; margin:12px 14px 0; }
  #nav:empty { display:none; }
  #nav a { color:var(--text); text-decoration:none; font-size:12px; padding:3px 10px;
           border:1px solid var(--line); border-radius:14px; }
  #nav a.on { background:#2962ff; border-color:#2962ff; color:#fff; }
  canvas { touch-action:none; }
  .srch { position:sticky; top:0; z-index:5; background:var(--panel); padding:12px 14px 10px;
          border-bottom:1px solid var(--line); }
  .srch[hidden] { display:none; }
  .srch .smsg { color:var(--muted); font-size:11px; margin-top:5px; }
  .srch .smsg:empty { display:none; }
  .srch .smsg.err { color:#fca5a5; }
  .item .x { color:var(--muted); cursor:pointer; padding:0 2px; font-weight:400; }
  .item .x:hover { color:var(--text); }
__SEARCH_CSS__
  /* ---- phones / narrow screens: list on top, chart below ---- */
  @media (max-width: 820px) {
    #app { grid-template-columns:1fr; grid-template-rows:auto 1fr; height:100vh; height:100dvh; }
    #side { border-right:none; border-bottom:1px solid var(--line); max-height:32vh; max-height:32dvh; }
    #side h1 { font-size:14px; margin:8px 12px 0; }
    #side .sub { margin:0 12px 6px; font-size:11px; }
    #nav { margin:8px 12px 0; }
    .srch { padding:8px 12px 6px; }
    .grp { padding:6px 12px 3px; }
    .item { padding:6px 12px; }
    .help { margin:6px 12px 8px; }
    #main { min-height:0; }
    #head { padding:6px 10px; gap:2px 12px; font-size:12px; }
    #head .big { font-size:15px; width:100%; }
    #head button { margin-left:0; padding:2px 8px; }
    #legend { font-size:10px; left:8px; top:4px; }
    #legend span { margin-right:6px; }
    #tip { font-size:11px; white-space:normal; max-width:240px; }
  }
</style></head>
<body><div id="app">
  <aside id="side">
    <div class="srch" id="srch" hidden>
      <input id="q" type="search" placeholder="Search name or ticker, e.g. INTU"
             autocomplete="off" autocapitalize="off" spellcheck="false" aria-label="Search company or ticker">
      <div class="smsg" id="smsg"></div>
    </div>
    <div class="sres" id="sres" hidden></div>
    <nav id="nav"></nav><h1 id="ttl"></h1><div class="sub" id="sub"></div><div id="list"></div>
    <div class="help">Zoom: mouse wheel or pinch &middot; pan: drag &middot; details: hover or tap &middot;
    reset: double-click or double-tap<br>
    Information only &mdash; not financial advice.</div></aside>
  <main id="main"><div id="head"></div>
    <div id="wrap"><canvas id="cv"></canvas><div id="legend"></div><div id="tip"></div></div>
  </main>
</div>
<script>
const DATA = __DATA__;
__SEARCH_JS__
const LINES = [
  {key:"+2",  m:2,  col:"#22c55e", w:1.2, dash:[6,4]},
  {key:"+1",  m:1,  col:"#3b82f6", w:1.2, dash:[6,4]},
  {key:"reg", m:0,  col:"#9ca3af", w:1.5, dash:[]},
  {key:"-3",  m:-3, col:"#f59e0b", w:2,   dash:[7,4]},
  {key:"-4",  m:-4, col:"#ef4444", w:2,   dash:[7,4]},
];
const UP = "#26a69a", DN = "#ef5350";
const cv = document.getElementById("cv"), ctx = cv.getContext("2d");
const tip = document.getElementById("tip"), wrap = document.getElementById("wrap");
let cur = 0, view = [0, 1], mouse = null, drag = null;

const fmt = v => Math.abs(v) < 1e-6 ? "0" : Math.abs(v) >= 1000 ? v.toLocaleString(undefined,{maximumFractionDigits:0})
             : Math.abs(v) >= 1 ? v.toFixed(2) : v.toPrecision(4);
const tagFor = s => s.includes("-4") ? "t4" : s.includes("-3") ? "t3" : "t0";
const dateOf = (d,k) => new Date((d.t[k] + d.gmt) * 1000);
const dstr = dt => dt.toISOString().slice(0,10);
function lineAt(d, k, m) { const n = d.c.length; return d.ls + (d.le - d.ls) * k / (n - 1) + m * d.sd; }

// ---------- sidebar + header ----------
const navEl = document.getElementById("nav");
(DATA.nav || []).forEach(n => {
  const a = document.createElement("a");
  a.href = n.href; a.textContent = n.label; if (n.active) a.className = "on";
  navEl.appendChild(a);
});
document.getElementById("ttl").textContent = DATA.title;
document.getElementById("sub").textContent = DATA.subtitle + " · " + DATA.generated;
const list = document.getElementById("list");
function renderList() {
  list.innerHTML = "";
  let lastGroup = null;
  DATA.items.forEach((d, i) => {
    if (d.group && d.group !== lastGroup) {
      const g = document.createElement("div");
      g.className = "grp"; g.textContent = d.group;
      list.appendChild(g); lastGroup = d.group;
    }
    const el = document.createElement("div");
    el.className = "item" + (i === cur ? " sel" : "");
    el.innerHTML = `<div class="top"><span>${d.rank ? "#" + d.rank + " " : ""}${esc(d.sym)}</span>
      <span><span class="tag ${tagFor(d.status)}">${esc(d.status || ("σ " + d.z.toFixed(2)))}</span>` +
      (d.searched ? ` <span class="x" title="Remove from list">✕</span>` : "") + `</span></div>
      <div class="nm">${esc(d.name)}</div>`;
    el.onclick = ev => { if (ev.target.classList.contains("x")) removeSearched(i); else select(i); };
    el.dataset.idx = i;
    list.appendChild(el);
  });
}
renderList();

// ---------- search: load any scanned company and draw its chart ----------
const MAX_SEARCHED = 10;
const smsg = document.getElementById("smsg");
const DATA_BASE = (DATA.search || "").replace(/[^/]*$/, "");       // "data/index.json" -> "data/"
async function openSym(sym, file) {
  smsg.className = "smsg"; smsg.textContent = "";
  let i = DATA.items.findIndex(d => d.sym === sym);
  if (i < 0) {
    smsg.textContent = `Loading ${sym} …`;
    try {
      const r = await fetch(DATA_BASE + (file || fileFor(sym)), {cache: "no-cache"});
      if (!r.ok) throw new Error(r.status);
      const d = await r.json();
      d.searched = true; d.rank = null; d.group = "Search results";
      if (!d.rising) d.status = d.status ? d.status + " · falling" : "falling channel";
      DATA.items.unshift(d);
      // keep at most MAX_SEARCHED searched companies at the top of the list
      const extra = DATA.items.filter(x => x.searched).slice(MAX_SEARCHED);
      DATA.items = DATA.items.filter(x => !extra.includes(x));
      i = 0; smsg.textContent = "";
    } catch (e) {
      smsg.className = "smsg err";
      smsg.textContent = location.protocol === "file:"
        ? "Search works on the published site (or run  python -m http.server  in the site folder)."
        : `Could not load ${sym}. It may not be in this scan; press Refresh on the home page to rebuild.`;
      return false;
    }
  }
  cur = i; renderList(); select(i);
  const el = list.querySelector(".item.sel"); if (el) el.scrollIntoView({block: "nearest"});
  return true;
}
function removeSearched(i) {
  const wasCur = i === cur;
  DATA.items.splice(i, 1);
  if (i < cur) cur--;
  cur = Math.min(cur, DATA.items.length - 1);
  renderList();
  if (DATA.items.length) select(wasCur ? Math.min(i, DATA.items.length - 1) : cur);
  else { document.getElementById("head").textContent = "No companies to chart."; draw(); }
}
function select(i) {
  cur = i;
  if (DATA.search && DATA.items[i]) history.replaceState(null, "", "?s=" + encodeURIComponent(DATA.items[i].sym));
  list.querySelectorAll(".item").forEach(el => el.classList.toggle("sel", +el.dataset.idx === i));
  const d = DATA.items[i], L = d.levels;
  document.getElementById("head").innerHTML =
    `<span class="big">${esc(d.name)} (${esc(d.sym)})</span>` +
    `<span><span class="k">Cap</span> ${d.cap}</span>` +
    `<span><span class="k">Close</span> ${fmt(d.close)} ${d.cur}</span>` +
    `<span><span class="k">σ</span> ${d.z.toFixed(2)}</span>` +
    `<span><span class="k">Trend</span> <b style="color:${d.rising ? "#22c55e" : "#ef4444"}">${d.trend}</b></span>` +
    `<span><span class="k">-3</span> ${fmt(L["-3"])} (${d.d3})</span>` +
    `<span><span class="k">-4</span> ${fmt(L["-4"])} (${d.d4})</span>` +
    (d.status ? `<span class="tag ${tagFor(d.status)}">${d.status}</span>` : "") +
    `<button id="png">Save PNG</button>`;
  document.getElementById("png").onclick = savePng;
  document.getElementById("legend").innerHTML = LINES.map(l =>
    `<span style="color:${l.col}">— ${l.key === "reg" ? "Regression" : l.key} ${fmt(L[l.key])}</span>`).join("");
  reset();
}
function reset() { const n = DATA.items[cur].c.length; view = [-0.5, n - 0.5 + n * 0.04]; draw(); }

// ---------- drawing ----------
function niceStep(range, count) {
  const raw = range / count, p = Math.pow(10, Math.floor(Math.log10(raw))), f = raw / p;
  return (f < 1.5 ? 1 : f < 3 ? 2 : f < 7 ? 5 : 10) * p;
}
function draw() {
  const dpr = window.devicePixelRatio || 1, Wc = wrap.clientWidth, Hc = wrap.clientHeight;
  if (cv.width !== Wc * dpr || cv.height !== Hc * dpr) { cv.width = Wc * dpr; cv.height = Hc * dpr; }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, Wc, Hc);
  const d = DATA.items[cur]; if (!d) return;
  const n = d.c.length, PR = 78, PB = 26, PT = 30, W = Wc - PR, H = Hc - PB;
  const [a, b] = view, bw = W / (b - a);
  const X = k => (k - a) * bw;
  const i0 = Math.max(0, Math.floor(a)), i1 = Math.min(n - 1, Math.ceil(b));
  let lo = Infinity, hi = -Infinity;
  for (let k = i0; k <= i1; k++) { if (d.l[k] < lo) lo = d.l[k]; if (d.h[k] > hi) hi = d.h[k]; }
  // Full view: always fit all five lines. Zoomed in (< 500 bars): fit the candles and
  // only pull in lines that are reasonably close, so candles don't get squashed.
  const zoomed = (i1 - i0) < 500, cLo = lo, cHi = hi, cR = (cHi - cLo) || cHi * 0.05;
  for (const ln of LINES) for (const k of [Math.max(a, 0), Math.min(b, n - 1)]) {
    const v = lineAt(d, k, ln.m);
    if (zoomed && (v < cLo - 0.6 * cR || v > cHi + 0.6 * cR)) continue;
    if (v < lo) lo = v; if (v > hi) hi = v;
  }
  const pad = (hi - lo) * 0.04; lo -= pad; hi += pad;
  const Y = v => PT + (hi - v) / (hi - lo) * (H - PT);

  // grid + price axis
  ctx.font = "11px system-ui, sans-serif"; ctx.textBaseline = "middle";
  const step = niceStep(hi - lo, Math.max(3, (H - PT) / 55));
  for (let i = Math.ceil(lo / step); i * step <= hi; i++) {
    const v = i * step, y = Math.round(Y(v)) + 0.5;
    ctx.strokeStyle = "#1f2536"; ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(W, y); ctx.stroke();
    ctx.fillStyle = "#8b93a7"; ctx.fillText(fmt(v), W + 6, y);
  }
  // date axis (year or month boundaries, spaced >= 70px)
  ctx.textBaseline = "top"; ctx.textAlign = "center";
  const spanDays = (i1 - i0) , byYear = spanDays > 500;
  let lastX = -1e9, prevKey = null;
  for (let k = i0; k <= i1; k++) {
    const dt = dateOf(d, k), key = byYear ? dt.getUTCFullYear() : dt.getUTCFullYear() * 12 + dt.getUTCMonth();
    if (prevKey !== null && key !== prevKey && X(k) - lastX >= 70 && X(k) > 24) {
      const x = Math.round(X(k)) + 0.5;
      ctx.strokeStyle = "#1f2536"; ctx.beginPath(); ctx.moveTo(x, PT); ctx.lineTo(x, H); ctx.stroke();
      ctx.fillStyle = "#8b93a7";
      ctx.fillText(byYear ? String(dt.getUTCFullYear()) : dt.toISOString().slice(0, 7), x, H + 6);
      lastX = X(k);
    }
    prevKey = key;
  }
  ctx.textAlign = "left";

  // channel shading
  ctx.save(); ctx.beginPath(); ctx.rect(0, 0, W, H); ctx.clip();
  const xa = Math.max(a, 0), xb = Math.min(b, n - 1);
  const band = (m1, m2, col) => {
    ctx.fillStyle = col; ctx.beginPath();
    ctx.moveTo(X(xa), Y(lineAt(d, xa, m1))); ctx.lineTo(X(xb), Y(lineAt(d, xb, m1)));
    ctx.lineTo(X(xb), Y(lineAt(d, xb, m2))); ctx.lineTo(X(xa), Y(lineAt(d, xa, m2))); ctx.fill();
  };
  band(2, 1, "rgba(34,197,94,.06)"); band(1, 0, "rgba(59,130,246,.06)");
  band(0, -3, "rgba(245,158,11,.04)"); band(-3, -4, "rgba(239,68,68,.08)");

  // candles
  const body = Math.max(1, bw * 0.7);
  for (let k = i0; k <= i1; k++) {
    const up = d.c[k] >= d.o[k], col = up ? UP : DN, x = X(k);
    ctx.strokeStyle = col; ctx.fillStyle = col; ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(Math.round(x) + 0.5, Y(d.h[k])); ctx.lineTo(Math.round(x) + 0.5, Y(d.l[k])); ctx.stroke();
    if (bw >= 3) {
      const y1 = Y(Math.max(d.o[k], d.c[k])), y2 = Y(Math.min(d.o[k], d.c[k]));
      ctx.fillRect(x - body / 2, y1, body, Math.max(1, y2 - y1));
    }
  }
  // channel lines
  for (const ln of LINES) {
    ctx.strokeStyle = ln.col; ctx.lineWidth = ln.w; ctx.setLineDash(ln.dash);
    ctx.beginPath(); ctx.moveTo(X(xa), Y(lineAt(d, xa, ln.m))); ctx.lineTo(X(xb), Y(lineAt(d, xb, ln.m))); ctx.stroke();
  }
  ctx.setLineDash([]); ctx.restore();

  // right-edge labels for line values (at the latest bar)
  ctx.textBaseline = "middle";
  for (const ln of LINES) {
    const v = lineAt(d, n - 1, ln.m), y = Y(v);
    if (y < PT || y > H) continue;
    const txt = fmt(v), w = ctx.measureText(txt).width + 10;
    ctx.fillStyle = ln.col; ctx.fillRect(W + 2, y - 8, w, 16);
    ctx.fillStyle = "#0b0e14"; ctx.fillText(txt, W + 7, y);
  }
  // last close marker
  { const y = Y(d.c[n - 1]), txt = fmt(d.c[n - 1]), w = ctx.measureText(txt).width + 10;
    if (y >= PT && y <= H) { ctx.fillStyle = d.c[n-1] >= d.o[n-1] ? UP : DN;
      ctx.fillRect(W + 2, y - 8, w, 16); ctx.fillStyle = "#fff"; ctx.fillText(txt, W + 7, y); } }

  // crosshair + tooltip
  if (mouse && mouse.x < W && mouse.y < H) {
    const k = Math.round(a + mouse.x / bw);
    ctx.strokeStyle = "#5d6479"; ctx.setLineDash([3, 3]); ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(mouse.x + .5, PT); ctx.lineTo(mouse.x + .5, H);
    ctx.moveTo(0, mouse.y + .5); ctx.lineTo(W, mouse.y + .5); ctx.stroke(); ctx.setLineDash([]);
    const pv = hi - (mouse.y - PT) / (H - PT) * (hi - lo), t2 = fmt(pv), w2 = ctx.measureText(t2).width + 10;
    ctx.fillStyle = "#363c4e"; ctx.fillRect(W + 2, mouse.y - 8, w2, 16); ctx.fillStyle = "#fff"; ctx.fillText(t2, W + 7, mouse.y);
    if (k >= 0 && k < n) {
      const sig = (d.c[k] - lineAt(d, k, 0)) / d.sd;
      tip.innerHTML = `<b>${dstr(dateOf(d, k))}</b><br>O ${fmt(d.o[k])} &nbsp;H ${fmt(d.h[k])} &nbsp;L ${fmt(d.l[k])} &nbsp;C ${fmt(d.c[k])}<br>` +
        LINES.map(l => `<span style="color:${l.col}">${l.key === "reg" ? "Reg" : l.key} ${fmt(lineAt(d, k, l.m))}</span>`).join(" &nbsp;") +
        `<br>σ from regression: ${sig.toFixed(2)}`;
      tip.style.display = "block";
      let tx = mouse.x + 16 + tip.offsetWidth > W ? mouse.x - tip.offsetWidth - 16 : mouse.x + 16;
      tx = Math.max(4, Math.min(tx, Wc - tip.offsetWidth - 4));          // keep on screen (phones)
      tip.style.left = tx + "px"; tip.style.top = Math.max(4, mouse.y - tip.offsetHeight - 10) + "px";
    } else tip.style.display = "none";
  } else tip.style.display = "none";
}

// ---------- interaction ----------
cv.addEventListener("wheel", e => {
  e.preventDefault();
  if (!DATA.items[cur]) return;
  const d = DATA.items[cur], n = d.c.length, W = wrap.clientWidth - 78, [a, b] = view;
  const c = a + e.offsetX / W * (b - a), f = e.deltaY > 0 ? 1.15 : 1 / 1.15;
  let na = c - (c - a) * f, nb = c + (b - c) * f;
  if (nb - na < 20) return;
  if (nb - na > n * 1.1) { reset(); return; }
  view = [na, nb]; draw();
}, {passive: false});
// Pointer events cover mouse, touch and pen:
//   one finger / mouse drag = pan, two-finger pinch = zoom,
//   tap = show the crosshair + values, double-tap = reset.
const pts = new Map();
let pinch = null, tap = null, lastTap = 0;
cv.addEventListener("pointerdown", e => {
  cv.setPointerCapture(e.pointerId);
  pts.set(e.pointerId, {x: e.offsetX, y: e.offsetY});
  if (pts.size === 1) {
    drag = {x: e.offsetX, v: view.slice()};
    tap = {x: e.offsetX, y: e.offsetY, t: Date.now(), touch: e.pointerType !== "mouse"};
  } else if (pts.size === 2) {
    const [p1, p2] = [...pts.values()];
    pinch = {dist: Math.max(10, Math.abs(p1.x - p2.x)), mid: (p1.x + p2.x) / 2, v: view.slice()};
    drag = null; tap = null;
  }
});
cv.addEventListener("pointermove", e => {
  if (pts.has(e.pointerId)) pts.set(e.pointerId, {x: e.offsetX, y: e.offsetY});
  if (!DATA.items[cur]) return;
  const W = wrap.clientWidth - 78, n = DATA.items[cur].c.length;
  if (pinch && pts.size >= 2) {
    const [p1, p2] = [...pts.values()], dist = Math.max(10, Math.abs(p1.x - p2.x));
    const [a, b] = pinch.v, c = a + pinch.mid / W * (b - a), f = pinch.dist / dist;
    const na = c - (c - a) * f, nb = c + (b - c) * f;
    if (nb - na >= 20 && nb - na <= n * 1.1) { view = [na, nb]; draw(); }
    return;
  }
  if (tap && Math.hypot(e.offsetX - tap.x, e.offsetY - tap.y) > 6) tap = null;   // it's a drag
  if (e.pointerType === "mouse") mouse = {x: e.offsetX, y: e.offsetY};
  else if (drag) mouse = null;                       // hide the crosshair while panning by touch
  if (drag) {
    const [a, b] = drag.v, sh = (e.offsetX - drag.x) / W * (b - a);
    view = [a - sh, b - sh];
  }
  draw();
});
function endPointer(e) {
  pts.delete(e.pointerId);
  if (pts.size < 2) pinch = null;
  if (pts.size === 0) {
    if (tap && tap.touch && Date.now() - tap.t < 350) {
      if (Date.now() - lastTap < 350) { reset(); lastTap = 0; }      // double-tap
      else { mouse = {x: tap.x, y: tap.y}; lastTap = Date.now(); draw(); }
    }
    drag = null; tap = null;
  }
}
cv.addEventListener("pointerup", endPointer);
cv.addEventListener("pointercancel", endPointer);
cv.addEventListener("pointerleave", e => { if (e.pointerType === "mouse") { mouse = null; draw(); } });
cv.addEventListener("dblclick", reset);
window.addEventListener("resize", draw);
if (window.ResizeObserver) new ResizeObserver(() => draw()).observe(wrap);
document.addEventListener("keydown", e => {
  if (e.target.tagName === "INPUT") return;              // typing in the search box
  if (e.key === "/" && DATA.search) { e.preventDefault(); document.getElementById("q").focus(); return; }
  if (e.key === "ArrowDown" && cur < DATA.items.length - 1) select(cur + 1);
  if (e.key === "ArrowUp" && cur > 0) select(cur - 1);
});
function savePng() {
  const m = mouse; mouse = null; draw();
  const a = document.createElement("a"); a.download = DATA.items[cur].sym + "_channel.png";
  a.href = cv.toDataURL("image/png"); a.click(); mouse = m; draw();
}
// ---------- start: ?s=INTU opens that company (links from the home page's search box) ----------
if (DATA.search) {
  document.getElementById("srch").hidden = false;
  setupSearch({input: document.getElementById("q"), results: document.getElementById("sres"),
               indexUrl: DATA.search, onPick: e => openSym(e.s, e.f)});
}
const want = DATA.search ? new URLSearchParams(location.search).get("s") : null;
const startAt = want ? DATA.items.findIndex(d => d.sym === want) : -1;
if (startAt >= 0) { select(startAt); list.querySelector(".item.sel")?.scrollIntoView({block: "nearest"}); }
else if (want) openSym(want).then(ok => { if (!ok && DATA.items.length) select(0); });
else if (DATA.items.length) select(0);
else document.getElementById("head").textContent = "No companies to chart.";
</script></body></html>
"""

if __name__ == "__main__":
    main()
