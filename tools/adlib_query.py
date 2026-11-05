#!/usr/bin/env python3
"""
Read-only query helper for the Macsara Ad Library (Supabase). Standard library only.
Used by the `macsara-adlib` Claude skill; also handy by hand.

Config (.env in the repo root, or environment):
  SUPABASE_URL=https://xxxx.supabase.co
  SUPABASE_PUBLISHABLE_KEY=sb_publishable_...   (read-only; preferred)
  # or SUPABASE_SERVICE_KEY=sb_secret_...

Commands (run from repo root):
  python tools/adlib_query.py brands
  python tools/adlib_query.py top [--brand NAME] [--winning|--testing|--new] [--format video] [--angle ANGLE] [--limit 15]
  python tools/adlib_query.py report --brand NAME          # one competitor, this week
  python tools/adlib_query.py formulas [--brand NAME] [--limit 20]
  python tools/adlib_query.py search "clip in" [--limit 20]
  python tools/adlib_query.py export [--brand NAME] [--winning] --out data.json   # full JSON for deep analysis
Add --json to any command for raw JSON instead of Markdown.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIELDS = ("creative_key,ad_archive_id,page_id,brand_name,media_type,body,title,cta_text,link_url,ad_library_url,"
          "variants,ads_in_group,is_active,start_date,end_date,days_running,win_score,is_winning,is_testing,"
          "is_new_this_week,ai,ai_angle,ai_hook_type,ai_concept,thumbnail_path")


def load_env() -> None:
    for path in (os.path.join(ROOT, ".env"), ".env"):
        if os.path.exists(path):
            for line in open(path, encoding="utf-8"):
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
            return


load_env()
URL = os.getenv("SUPABASE_URL", "").rstrip("/")
KEY = os.getenv("SUPABASE_PUBLISHABLE_KEY") or os.getenv("SUPABASE_SERVICE_KEY", "")


def get(path: str, params: dict) -> list:
    if not URL or not KEY:
        sys.exit("Missing SUPABASE_URL and SUPABASE_PUBLISHABLE_KEY (or SUPABASE_SERVICE_KEY) in .env")
    qs = urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
    req = urllib.request.Request(f"{URL}/rest/v1/{path}?{qs}", headers={"apikey": KEY, "Accept": "application/json"})
    if not KEY.startswith("sb_"):
        req.add_header("Authorization", f"Bearer {KEY}")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        sys.exit(f"Supabase error {e.code}: {e.read().decode()[:300]}")


def brand_ids(name: str | None) -> str | None:
    if not name:
        return None
    rows = get("brands", {"select": "name,page_id", "name": f"ilike.*{name}*"})
    if not rows:
        sys.exit(f"No brand matches '{name}'. Run: python tools/adlib_query.py brands")
    return f"in.({','.join(r['page_id'] for r in rows)})"


def creatives(args, extra: dict | None = None, limit: int | None = None) -> list:
    p = {"select": FIELDS, "order": "win_score.desc,days_running.desc", "limit": str(limit or args.limit)}
    if getattr(args, "brand", None):
        p["page_id"] = brand_ids(args.brand)
    if getattr(args, "winning", False):
        p["is_winning"] = "is.true"
    if getattr(args, "testing", False):
        p["is_testing"] = "is.true"
    if getattr(args, "new", False):
        p["is_new_this_week"] = "is.true"
    if getattr(args, "format", None):
        p["media_type"] = f"eq.{args.format}"
    if getattr(args, "angle", None):
        p["ai_angle"] = f"eq.{args.angle}"
    if not getattr(args, "include_stopped", False):
        p["is_active"] = "is.true"
    p.update(extra or {})
    return get("creatives", p)


def clip(s: str | None, n: int = 110) -> str:
    return re.sub(r"\s+", " ", s or "").strip()[:n].replace("|", "/")


def host(u: str | None) -> str:
    return urllib.parse.urlparse(u).netloc.replace("www.", "") if u else ""


def md_creatives(rows: list) -> str:
    out = ["| # | Brand | Format | Ngày | Biến thể | Điểm | Cờ | Hook / copy | AI: góc · hook · concept | Link |",
           "|---|---|---|---|---|---|---|---|---|---|"]
    for i, r in enumerate(rows, 1):
        flags = "".join(["★" if r["is_winning"] else "", "⚑" if r["is_testing"] else "", "N" if r["is_new_this_week"] else ""])
        ai = r.get("ai") or {}
        hook = ai.get("hook_text") or r.get("body") or r.get("title")
        tags = f"{r.get('ai_angle') or '-'} · {r.get('ai_hook_type') or '-'} · {r.get('ai_concept') or '-'}" if ai else "(chưa decode)"
        out.append(f"| {i} | {r['brand_name']} | {r['media_type']} | {r['days_running']} | {r['variants']} | {r['win_score']} | {flags} "
                   f"| {clip(hook)} | {tags} | {r.get('ad_library_url') or 'https://www.facebook.com/ads/library/?id=' + r['ad_archive_id']} |")
    return "\n".join(out)


def cmd_brands(args):
    rows = get("brand_weekly", {"select": "*"})
    if args.json:
        return print(json.dumps(rows, ensure_ascii=False, indent=1))
    print("| Brand | Đang chạy | Mới 7 ngày | Đang test | Đang thắng | Tắt 7 ngày | Tổng đã lưu |\n|---|---|---|---|---|---|---|")
    for r in rows:
        print(f"| {r['name']} | {r['active_ads']} | {r['new_ads_7d']} | {r.get('testing_ads', '-')} | {r.get('winning_ads', '-')} "
              f"| {r['stopped_ads_7d']} | {r['total_ads_archived']} |")
    print("\n(Đếm theo creative: các ad trùng creative chỉ tính 1.)")


def cmd_top(args):
    rows = creatives(args)
    print(json.dumps(rows, ensure_ascii=False, indent=1) if args.json else md_creatives(rows))


def cmd_search(args):
    q = re.sub(r'[,()*%\\:"]', " ", args.text).strip()
    rows = creatives(args, {"or": f'(body.ilike."*{q}*",title.ilike."*{q}*")'})
    print(json.dumps(rows, ensure_ascii=False, indent=1) if args.json else md_creatives(rows))


def cmd_formulas(args):
    if args.brand:
        rows = creatives(args, {"ai_angle": "not.is.null"}, limit=5000)
        agg: dict = {}
        for r in rows:
            k = (r["ai_angle"], r["ai_hook_type"], r["ai_concept"])
            a = agg.setdefault(k, {"creatives": 0, "winning": 0, "brands": set()})
            a["creatives"] += 1
            a["winning"] += 1 if r["is_winning"] else 0
            a["brands"].add(r["brand_name"])
        data = [{"ai_angle": k[0], "ai_hook_type": k[1], "ai_concept": k[2], "creatives": v["creatives"],
                 "winning": v["winning"], "brands": len(v["brands"]), "brand_names": sorted(v["brands"])}
                for k, v in sorted(agg.items(), key=lambda x: (-len(x[1]["brands"]), -x[1]["winning"]))][:args.limit]
    else:
        data = get("formulas", {"select": "*", "limit": str(args.limit)})
    if args.json:
        return print(json.dumps(data, ensure_ascii=False, indent=1))
    if not data:
        return print("Chưa có dữ liệu AI decode (chạy decode_ads.py).")
    print("| Góc tiếp cận | Kiểu hook | Concept | Brand | Creative | Đang thắng | Brand dùng |\n|---|---|---|---|---|---|---|")
    for r in data:
        print(f"| {r['ai_angle']} | {r['ai_hook_type']} | {r['ai_concept']} | {r['brands']} | {r['creatives']} | {r['winning']} "
              f"| {', '.join(x for x in (r.get('brand_names') or []) if x)} |")


def cmd_report(args):
    if not args.brand:
        sys.exit("report needs --brand")
    args.include_stopped = True
    rows = creatives(args, limit=2000)
    active = [r for r in rows if r["is_active"]]
    new = [r for r in rows if r["is_new_this_week"]]
    testing = [r for r in rows if r["is_testing"]]
    winning = [r for r in active if r["is_winning"]]
    stopped7 = [r for r in rows if not r["is_active"] and r.get("end_date")]
    fmt = Counter(r["media_type"] for r in active)
    landing = Counter(host(r["link_url"]) for r in active if r.get("link_url"))
    cta = Counter(r["cta_text"] for r in active if r.get("cta_text"))
    angles = Counter(r["ai_angle"] for r in active if r.get("ai_angle"))
    offers = Counter((r.get("ai") or {}).get("offer_text") for r in active if (r.get("ai") or {}).get("offer_text"))
    summary = {"brand": args.brand, "active_creatives": len(active), "new_7d": len(new), "testing": len(testing),
               "winning_active": len(winning), "stopped_total": len(stopped7),
               "formats": dict(fmt), "top_landing": landing.most_common(5), "ctas": cta.most_common(5),
               "angles": angles.most_common(6), "offers": offers.most_common(6),
               "decoded_share": round(sum(1 for r in active if r.get("ai")) / max(1, len(active)), 2)}
    if args.json:
        return print(json.dumps({"summary": summary, "new": new[:15], "testing": testing[:10], "winning": winning[:10]},
                                ensure_ascii=False, indent=1))
    print(f"# {args.brand}\n")
    for k, v in summary.items():
        print(f"- **{k}**: {v}")
    for title, lst in (("Mới 7 ngày", new), ("Đang test", testing), ("Đang thắng (còn chạy)", winning)):
        print(f"\n## {title} ({len(lst)})\n")
        print(md_creatives(lst[:10]) if lst else "(không có)")


def cmd_export(args):
    rows = creatives(args, limit=args.limit if args.limit != 15 else 500)
    out = args.out or "adlib-export.json"
    with open(out, "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=1)
    print(f"Wrote {len(rows)} creatives -> {out}")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--brand"); p.add_argument("--limit", type=int, default=15); p.add_argument("--json", action="store_true")
        p.add_argument("--winning", action="store_true"); p.add_argument("--testing", action="store_true")
        p.add_argument("--new", action="store_true"); p.add_argument("--format"); p.add_argument("--angle")
        p.add_argument("--include-stopped", action="store_true")
        return p

    p = sub.add_parser("brands"); p.add_argument("--json", action="store_true"); p.set_defaults(fn=cmd_brands)
    common(sub.add_parser("top")).set_defaults(fn=cmd_top)
    p = common(sub.add_parser("search")); p.add_argument("text"); p.set_defaults(fn=cmd_search)
    common(sub.add_parser("formulas")).set_defaults(fn=cmd_formulas)
    common(sub.add_parser("report")).set_defaults(fn=cmd_report)
    p = common(sub.add_parser("export")); p.add_argument("--out"); p.set_defaults(fn=cmd_export)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
