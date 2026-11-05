"""
Macsara Ad Library — discover new competitors by keyword

Searches the Meta Ad Library by keyword (e.g. "clip in hair extensions"), groups the
ads by advertiser page, ranks the pages, and writes:
  output/discover-<date>.csv   ranked candidate pages
  output/discover-<date>.sql   ready-to-run INSERT for the brands table (review first)

Two engines:
  --engine local  (default) free. Opens the Ad Library in a headless Chromium on YOUR
                  machine and reads the data the page loads. Needs once:
                    pip install -r requirements-discover.txt
                    python -m playwright install chromium
                  Logic ported from github.com/cuongbigdigi/meta-ads-library-skill (MIT).
  --engine apify  uses your APIFY_TOKEN (same actor as sync_ads.py). Works on GitHub
                  Actions too. Cost: Apify price per ad scraped.

Examples:
  python discover.py --q "clip in hair extensions" --q "tape in extensions" --q "hair extensions human hair"
  python discover.py --keywords-file keywords.txt --max 200 --engine apify
  python discover.py --q "halo hair extension" --headed      # watch the browser

Pages already in your `brands` table are marked as tracked (needs SUPABASE_URL and a
key in .env: SUPABASE_PUBLISHABLE_KEY or SUPABASE_SERVICE_KEY).
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import re
import sys
import time
from collections import defaultdict
from urllib.parse import urlencode, urlparse

import requests

import sync_ads as core  # reuse .env loader, normalize(), run_apify()

DEFAULT_MATCH = r"hair|extension|clip.?in|tape.?in|wig|ponytail|weft|halo|topper|bangs|keratin|i.?tip|k.?tip"
DEFAULT_KEYWORDS = [
    "clip in hair extensions",
    "tape in hair extensions",
    "human hair extensions",
    "halo hair extension",
    "seamless clip ins",
]


def log(msg: str) -> None:
    print(f"[{dt.datetime.now():%H:%M:%S}] {msg}", flush=True)


def search_url(q: str, country: str, status: str) -> str:
    params = {"active_status": status, "ad_type": "all", "country": country,
              "media_type": "all", "q": q, "search_type": "keyword_unordered"}
    return "https://www.facebook.com/ads/library/?" + urlencode(params) + \
        "&sort_data[direction]=desc&sort_data[mode]=relevancy_monthly_grouped"


# ---------------------------------------------------------------- engine: local (Playwright)
def _walk(node, out: dict) -> None:
    if isinstance(node, list):
        for x in node:
            _walk(x, out)
    elif isinstance(node, dict):
        if node.get("ad_archive_id") and node.get("snapshot"):
            out[str(node["ad_archive_id"])] = node
        for v in node.values():
            if isinstance(v, (dict, list)):
                _walk(v, out)


def _parse_text(text: str, out: dict) -> None:
    if not text or "ad_archive_id" not in text:
        return
    for line in re.sub(r"^for \(;;\);", "", text).split("\n"):
        try:
            _walk(json.loads(line), out)
        except Exception:
            pass


def scrape_local(q: str, country: str, status: str, max_ads: int, headed: bool) -> list[dict]:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        sys.exit("[ERROR] Playwright chưa cài. Chạy: pip install -r requirements-discover.txt "
                 "rồi python -m playwright install chromium (hoặc dùng --engine apify)")
    found: dict[str, dict] = {}
    url = search_url(q, country, status)
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not headed, args=["--disable-blink-features=AutomationControlled"])
        page = browser.new_context(locale="en-US", viewport={"width": 1366, "height": 900}).new_page()

        def on_response(r):
            if "/api/graphql" in r.url:
                try:
                    _parse_text(r.text(), found)
                except Exception:
                    pass
        page.on("response", on_response)

        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(4000)
        # First batch is embedded in the HTML, not loaded via graphql
        for t in page.eval_on_selector_all('script[type="application/json"]',
                                           "els => els.map(e => e.textContent).filter(t => t.includes('ad_archive_id'))"):
            try:
                _walk(json.loads(t), found)
            except Exception:
                pass
        stale, last = 0, -1
        while len(found) < max_ads and stale < 6:
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            page.wait_for_timeout(2500)
            if len(found) == last:
                stale += 1
            else:
                stale, last = 0, len(found)
        browser.close()
    return list(found.values())[:max_ads]


# ---------------------------------------------------------------- engine: apify
def scrape_apify(keywords: list[str], country: str, status: str, max_ads: int) -> dict[str, list[dict]]:
    core.COUNTRY, core.MODE, core.MAX_ADS_PER_BRAND = country, ("all" if status == "all" else "active"), max_ads
    core.APIFY_HEADERS["Authorization"] = f"Bearer {os.getenv('APIFY_TOKEN', '')}"
    out = {}
    for q in keywords:
        items = core.run_apify([search_url(q, country, status)])
        out[q] = items
    return out


# ---------------------------------------------------------------- tracked brands
def tracked_page_ids() -> set[str]:
    url = os.getenv("SUPABASE_URL", "").rstrip("/")
    key = os.getenv("SUPABASE_PUBLISHABLE_KEY") or os.getenv("SUPABASE_SERVICE_KEY")
    if not url or not key:
        return set()
    h = {"apikey": key}
    if not key.startswith("sb_"):
        h["Authorization"] = f"Bearer {key}"
    try:
        r = requests.get(f"{url}/rest/v1/brands", headers=h, params={"select": "page_id"}, timeout=30)
        r.raise_for_status()
        return {str(x["page_id"]) for x in r.json()}
    except Exception as e:
        log(f"[WARN] could not read brands from Supabase: {core.short(str(e))}")
        return set()


# ---------------------------------------------------------------- aggregate
def aggregate(results: dict[str, list[dict]], match: re.Pattern | None, tracked: set[str]) -> list[dict]:
    pages: dict[str, dict] = {}
    for q, items in results.items():
        for it in items:
            a = core.normalize(it)
            if not a or not a["page_id"]:
                continue
            text = f"{a['page_name'] or ''} {a['title'] or ''} {a['body'] or ''} {a['link_url'] or ''}"
            if match and not match.search(text):
                continue
            p = pages.setdefault(a["page_id"], {
                "page_id": a["page_id"], "page_name": a["page_name"] or "", "keywords": set(),
                "creatives": set(), "ads": 0, "active": 0, "long_running": 0, "max_days": 0,
                "variants": 0, "domains": defaultdict(int), "formats": defaultdict(int), "sample": ""})
            p["keywords"].add(q)
            p["ads"] += 1
            p["creatives"].add(a["collation_id"] or a["ad_archive_id"])
            p["active"] += 1 if a["is_active"] else 0
            d = core.days_running(a) if hasattr(core, "days_running") else 0
            p["max_days"] = max(p["max_days"], d)
            p["long_running"] += 1 if d >= 30 else 0
            p["variants"] += min(a["collation_count"] or 1, 10)
            if a["link_url"]:
                p["domains"][urlparse(a["link_url"]).netloc.replace("www.", "")] += 1
            p["formats"][a["media_type"]] += 1
            if not p["sample"] and a["body"]:
                p["sample"] = re.sub(r"\s+", " ", a["body"])[:140]

    rows = []
    for p in pages.values():
        n_creatives = len(p["creatives"])
        # Spending signal: many live creatives, long-running ones, many variants
        score = n_creatives + 2 * p["long_running"] + p["variants"] * 0.5 + len(p["keywords"]) * 2
        rows.append({
            "page_id": p["page_id"], "page_name": p["page_name"], "score": round(score, 1),
            "creatives": n_creatives, "ads": p["ads"], "active": p["active"],
            "long_running_30d": p["long_running"], "max_days": p["max_days"],
            "keywords": " | ".join(sorted(p["keywords"])),
            "top_domain": max(p["domains"], key=p["domains"].get) if p["domains"] else "",
            "formats": ", ".join(f"{k}:{v}" for k, v in sorted(p["formats"].items(), key=lambda x: -x[1])),
            "tracked": "yes" if p["page_id"] in tracked else "",
            "ad_library": f"https://www.facebook.com/ads/library/?active_status=active&ad_type=all&country=US&view_all_page_id={p['page_id']}",
            "sample_copy": p["sample"],
        })
    rows.sort(key=lambda r: -r["score"])
    return rows


def sql_escape(s: str) -> str:
    return (s or "").replace("'", "''")


def write_outputs(rows: list[dict], min_creatives: int) -> tuple[str, str]:
    os.makedirs("output", exist_ok=True)
    stamp = dt.date.today().isoformat()
    csv_path, sql_path = f"output/discover-{stamp}.csv", f"output/discover-{stamp}.sql"
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:   # utf-8-sig: opens cleanly in Excel
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()) if rows else ["page_id"])
        w.writeheader()
        w.writerows(rows)
    cands = [r for r in rows if not r["tracked"] and r["creatives"] >= min_creatives]
    with open(sql_path, "w", encoding="utf-8") as f:
        f.write("-- Candidate competitors from discover.py. Delete lines you don't want, then run in Supabase SQL Editor.\n")
        f.write("-- tier: direct | aspirational | adjacent (default 'candidate' = review later)\n")
        # One statement per line: deleting any line keeps the file valid
        for r in cands:
            f.write(f"insert into public.brands (name, page_id, website, tier) values "
                    f"('{sql_escape(r['page_name'])}', '{r['page_id']}', '{sql_escape(r['top_domain'])}', 'candidate') "
                    f"on conflict (page_id) do nothing;  -- {r['creatives']} creatives, {r['long_running_30d']} running 30d+\n")
        if not cands:
            f.write("-- (no new candidates)\n")
    return csv_path, sql_path


def main() -> None:
    ap = argparse.ArgumentParser(description="Discover competitor pages by keyword in the Meta Ad Library")
    ap.add_argument("--q", action="append", help="keyword (repeatable)")
    ap.add_argument("--keywords-file", help="one keyword per line")
    ap.add_argument("--engine", choices=["local", "apify"], default=os.getenv("DISCOVER_ENGINE", "local"))
    ap.add_argument("--country", default="US")
    ap.add_argument("--status", choices=["active", "all"], default="active")
    ap.add_argument("--max", type=int, default=150, help="max ads per keyword")
    ap.add_argument("--match", default=DEFAULT_MATCH, help="regex to keep only relevant ads ('' = keep all)")
    ap.add_argument("--min-creatives", type=int, default=3, help="min creatives for the SQL candidate list")
    ap.add_argument("--top", type=int, default=25)
    ap.add_argument("--headed", action="store_true", help="show the browser (local engine)")
    args = ap.parse_args()

    keywords = list(args.q or [])
    if args.keywords_file:
        keywords += [l.strip() for l in open(args.keywords_file, encoding="utf-8") if l.strip() and not l.startswith("#")]
    keywords = keywords or DEFAULT_KEYWORDS
    log(f"{len(keywords)} keyword(s), engine={args.engine}, country={args.country}, max {args.max}/keyword")

    results: dict[str, list[dict]] = {}
    if args.engine == "apify":
        if not os.getenv("APIFY_TOKEN"):
            sys.exit("[ERROR] Missing APIFY_TOKEN in .env")
        results = scrape_apify(keywords, args.country, args.status, args.max)
    else:
        for i, q in enumerate(keywords):
            log(f"Searching '{q}'...")
            results[q] = scrape_local(q, args.country, args.status, args.max, args.headed)
            log(f"  {len(results[q])} ads")
            if i < len(keywords) - 1:
                time.sleep(8)   # be gentle: Facebook rate-limits fast

    match = re.compile(args.match, re.I) if args.match else None
    rows = aggregate(results, match, tracked_page_ids())
    csv_path, sql_path = write_outputs(rows, args.min_creatives)

    print(f"\n# Top {min(args.top, len(rows))} advertiser pages "
          f"(score = creatives + 2×running 30d+ + 0.5×variants + 2×keywords matched)\n")
    print(f"{'#':>3}  {'score':>6}  {'crtv':>4}  {'30d+':>4}  {'maxd':>4}  tracked  page")
    for i, r in enumerate(rows[:args.top], 1):
        print(f"{i:>3}  {r['score']:>6}  {r['creatives']:>4}  {r['long_running_30d']:>4}  {r['max_days']:>4}  "
              f"{'  ✓    ' if r['tracked'] else '       '}  {r['page_name']}  ({r['page_id']})  {r['top_domain']}")
    print(f"\nCSV: {csv_path}\nSQL (new candidates only): {sql_path}")


if __name__ == "__main__":
    main()
