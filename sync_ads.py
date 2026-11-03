"""
Macsara Ad Library — weekly sync (Phase 1)

Flow:
  1. Read active competitors from Supabase table `brands`
  2. Run the Apify Facebook Ad Library scraper for each brand's page (country = US)
  3. Normalize every ad and upsert into `ads` (first_seen is kept, last_seen updated)
  4. Download images / videos into Supabase Storage (fbcdn links expire)
  5. Ads that were active before but are missing now -> mark stopped (is_active=false, end_date=today)
  6. Write a weekly snapshot row per ad + a log row in `scan_runs`

Env vars (GitHub Actions secrets or a local .env file):
  APIFY_TOKEN            required
  SUPABASE_URL           required  e.g. https://xxxx.supabase.co
  SUPABASE_SERVICE_KEY   required  service_role key (NOT the anon key)
  APIFY_ACTOR            optional  default curious_coder/facebook-ads-library-scraper
  COUNTRY                optional  default US
  MODE                   optional  "active" (weekly, default) or "all" (first run: also pulls stopped ads)
  MAX_ADS_PER_BRAND      optional  default 300
  DOWNLOAD_VIDEOS        optional  "true" (default) / "false"
  MAX_VIDEO_MB           optional  default 45 (Supabase Free caps files at 50MB)
  MEDIA_WORKERS          optional  parallel downloads, default 8
  ONLY_PAGE_IDS          optional  comma list to test with 1-2 brands
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote

import requests

# ---------------------------------------------------------------- config
def env(name: str, default: str | None = None, required: bool = False) -> str:
    val = os.getenv(name, default)
    if required and not val:
        sys.exit(f"[ERROR] Missing env var {name}")
    return val or ""


def load_dotenv(path: str = ".env") -> None:
    """Tiny .env loader so you don't need python-dotenv locally."""
    if not os.path.exists(path):
        return
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_dotenv()

APIFY_TOKEN = env("APIFY_TOKEN", required=True) if __name__ == "__main__" else env("APIFY_TOKEN")
SUPABASE_URL = env("SUPABASE_URL", required=__name__ == "__main__").rstrip("/")
SUPABASE_KEY = env("SUPABASE_SERVICE_KEY", required=__name__ == "__main__")
APIFY_ACTOR = env("APIFY_ACTOR", "curious_coder/facebook-ads-library-scraper")
COUNTRY = env("COUNTRY", "US")
MODE = env("MODE", "active").lower()
MAX_ADS_PER_BRAND = int(env("MAX_ADS_PER_BRAND", "300"))
DOWNLOAD_VIDEOS = env("DOWNLOAD_VIDEOS", "true").lower() == "true"
MAX_VIDEO_MB = int(env("MAX_VIDEO_MB", "45"))  # Supabase Free: 50MB/file
MEDIA_WORKERS = int(env("MEDIA_WORKERS", "8"))
ONLY_PAGE_IDS = [p.strip() for p in env("ONLY_PAGE_IDS", "").split(",") if p.strip()]
BUCKET = "ad-media"
TODAY = dt.date.today()

# New Supabase keys (sb_secret_...) are not JWTs -> send only `apikey`.
# Legacy service_role keys (eyJ...) also need the Authorization header.
AUTH_HEADERS = {"apikey": SUPABASE_KEY}
if SUPABASE_KEY and not SUPABASE_KEY.startswith("sb_"):
    AUTH_HEADERS["Authorization"] = f"Bearer {SUPABASE_KEY}"

SB_HEADERS = {**AUTH_HEADERS, "Content-Type": "application/json"}


def log(msg: str) -> None:
    print(f"[{dt.datetime.now():%H:%M:%S}] {msg}", flush=True)


# ---------------------------------------------------------------- supabase helpers
def sb_get(table: str, params: dict) -> list[dict]:
    rows, offset = [], 0
    while True:
        h = {**SB_HEADERS, "Range-Unit": "items", "Range": f"{offset}-{offset + 999}"}
        r = requests.get(f"{SUPABASE_URL}/rest/v1/{table}", headers=h, params=params, timeout=60)
        r.raise_for_status()
        batch = r.json()
        rows.extend(batch)
        if len(batch) < 1000:
            return rows
        offset += 1000


def sb_upsert(table: str, rows: list[dict], on_conflict: str) -> None:
    if not rows:
        return
    h = {**SB_HEADERS, "Prefer": "resolution=merge-duplicates,return=minimal"}
    for i in range(0, len(rows), 200):
        chunk = rows[i:i + 200]
        r = requests.post(
            f"{SUPABASE_URL}/rest/v1/{table}",
            headers=h, params={"on_conflict": on_conflict},
            data=json.dumps(chunk, default=str), timeout=120,
        )
        if r.status_code >= 300:
            raise RuntimeError(f"Upsert {table} failed: {r.status_code} {r.text[:500]}")


def sb_patch(table: str, match: dict, values: dict) -> None:
    h = {**SB_HEADERS, "Prefer": "return=minimal"}
    r = requests.patch(f"{SUPABASE_URL}/rest/v1/{table}", headers=h, params=match,
                       data=json.dumps(values, default=str), timeout=60)
    r.raise_for_status()


def sb_insert(table: str, row: dict) -> dict:
    h = {**SB_HEADERS, "Prefer": "return=representation"}
    r = requests.post(f"{SUPABASE_URL}/rest/v1/{table}", headers=h,
                      data=json.dumps(row, default=str), timeout=60)
    r.raise_for_status()
    return r.json()[0]


def sb_upload(path: str, content: bytes, content_type: str) -> None:
    h = {**AUTH_HEADERS, "Content-Type": content_type, "x-upsert": "true"}
    last = ""
    for attempt in range(3):
        try:
            r = requests.post(f"{SUPABASE_URL}/storage/v1/object/{BUCKET}/{quote(path)}",
                              headers=h, data=content, timeout=300)
            if r.status_code < 300:
                return
            last = f"{r.status_code} {short(r.text)}"
            if r.status_code < 500 and r.status_code != 429:
                break                      # 4xx (e.g. file too large) -> no point retrying
        except requests.RequestException as e:
            last = short(str(e))
        time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"Upload failed {last}")


def short(text: str, n: int = 120) -> str:
    """One-line error text; hides Cloudflare HTML pages."""
    t = (text or "").strip()
    if t.lower().startswith(("<!doctype", "<html")):
        return "(server HTML error page)"
    return t.replace("\n", " ")[:n]


# ---------------------------------------------------------------- apify
APIFY_HEADERS = {"Authorization": f"Bearer {APIFY_TOKEN}"}


def run_apify(urls: list[str]) -> list[dict]:
    actor = APIFY_ACTOR.replace("/", "~")
    run_input = {
        "urls": [{"url": u} for u in urls],
        "count": MAX_ADS_PER_BRAND * len(urls),
        "limitPerSource": MAX_ADS_PER_BRAND,
        "scrapeAdDetails": False,
        "scrapePageAds.activeStatus": "all" if MODE == "all" else "active",
        "scrapePageAds.countryCode": COUNTRY,
    }
    log(f"Starting Apify actor {APIFY_ACTOR} for {len(urls)} page(s)...")
    r = requests.post(f"https://api.apify.com/v2/acts/{actor}/runs",
                      headers=APIFY_HEADERS, json=run_input, timeout=60)
    if r.status_code == 401:
        raise RuntimeError("Apify 401 Unauthorized: APIFY_TOKEN sai. Token phai bat dau bang 'apify_api_'.")
    r.raise_for_status()
    run = r.json()["data"]
    run_id = run["id"]

    while True:
        time.sleep(15)
        s = requests.get(f"https://api.apify.com/v2/actor-runs/{run_id}",
                         headers=APIFY_HEADERS, timeout=60).json()["data"]
        status = s["status"]
        log(f"  Apify run {run_id}: {status}")
        if status in ("SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT"):
            break
    if status != "SUCCEEDED":
        raise RuntimeError(f"Apify run ended with status {status}")

    items, offset = [], 0
    while True:
        d = requests.get(f"https://api.apify.com/v2/datasets/{s['defaultDatasetId']}/items",
                         headers=APIFY_HEADERS,
                         params={"clean": "true", "format": "json",
                                 "offset": offset, "limit": 1000}, timeout=120)
        d.raise_for_status()
        batch = d.json()
        items.extend(batch)
        if len(batch) < 1000:
            break
        offset += 1000
    log(f"  Got {len(items)} ads from Apify")
    return items


def ad_library_url(page_id: str) -> str:
    status = "all" if MODE == "all" else "active"
    return ("https://www.facebook.com/ads/library/?active_status=" + status +
            "&ad_type=all&country=" + COUNTRY + "&media_type=all"
            "&search_type=page&view_all_page_id=" + page_id)


# ---------------------------------------------------------------- normalize
def _to_date(v) -> str | None:
    if v in (None, "", 0):
        return None
    try:
        if isinstance(v, (int, float)) or str(v).isdigit():
            return dt.datetime.fromtimestamp(int(v), dt.timezone.utc).date().isoformat()
        return dt.date.fromisoformat(str(v)[:10]).isoformat()
    except Exception:
        return None


def _text(v) -> str | None:
    if v is None:
        return None
    if isinstance(v, dict):
        v = v.get("text") or v.get("markup", {}).get("__html")
    v = str(v).strip() if v else None
    if v and "{{product." in v:      # DCO placeholder, useless on its own
        return None
    return v or None


def normalize(item: dict) -> dict | None:
    ad_id = str(item.get("ad_archive_id") or item.get("adArchiveID") or item.get("adId") or "")
    if not ad_id:
        return None
    snap = item.get("snapshot") or {}
    cards = snap.get("cards") or []
    first_card = cards[0] if cards else {}

    images, videos = [], []
    for im in snap.get("images") or []:
        u = im.get("original_image_url") or im.get("resized_image_url")
        if u:
            images.append(u)
    for v in snap.get("videos") or []:
        u = v.get("video_hd_url") or v.get("video_sd_url")
        if u:
            videos.append({"url": u, "thumb": v.get("video_preview_image_url")})
    for c in cards:
        u = c.get("original_image_url") or c.get("resized_image_url")
        if u:
            images.append(u)
        vu = c.get("video_hd_url") or c.get("video_sd_url")
        if vu:
            videos.append({"url": vu, "thumb": c.get("video_preview_image_url")})

    fmt = (snap.get("display_format") or "").upper() or None
    if videos:
        media_type = "video"
    elif len(cards) > 1 or fmt in ("CAROUSEL", "DCO", "DPA"):
        media_type = "carousel"
    elif images:
        media_type = "image"
    else:
        media_type = "text"

    body = _text(snap.get("body")) or _text(first_card.get("body"))
    title = _text(snap.get("title")) or _text(first_card.get("title"))

    return {
        "ad_archive_id": ad_id,
        "page_id": str(item.get("page_id") or snap.get("page_id") or ""),
        "page_name": item.get("page_name") or snap.get("page_name"),
        "collation_id": str(item["collation_id"]) if item.get("collation_id") else None,
        "collation_count": item.get("collation_count"),
        "is_active": bool(item.get("is_active", True)),
        "start_date": _to_date(item.get("start_date") or item.get("start_date_formatted")),
        "end_date": None if item.get("is_active", True)
                    else _to_date(item.get("end_date") or item.get("end_date_formatted")),
        "last_seen": dt.datetime.now(dt.timezone.utc).isoformat(),
        "display_format": fmt,
        "media_type": media_type,
        "body": body,
        "title": title,
        "caption": _text(snap.get("caption")) or _text(first_card.get("caption")),
        "cta_text": snap.get("cta_text") or first_card.get("cta_text"),
        "link_url": snap.get("link_url") or first_card.get("link_url"),
        "platforms": item.get("publisher_platform") or item.get("publisher_platforms") or [],
        "media_urls": {"images": images, "videos": videos},
        "ad_library_url": item.get("ad_library_url")
                          or f"https://www.facebook.com/ads/library/?id={ad_id}",
        "raw": item,
    }


# ---------------------------------------------------------------- media
EXT = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "video/mp4": "mp4"}


def download_media(ad: dict) -> tuple[list[str], str | None]:
    saved, thumb = [], None
    base = f"{ad['page_id']}/{ad['ad_archive_id']}"
    jobs = [("img", u) for u in ad["media_urls"]["images"][:6]]
    for i, v in enumerate(ad["media_urls"]["videos"][:2]):
        if v.get("thumb"):
            jobs.append(("thumb", v["thumb"]))
        if DOWNLOAD_VIDEOS:
            jobs.append(("video", v["url"]))

    for n, (kind, url) in enumerate(jobs):
        try:
            r = requests.get(url, timeout=120, stream=True)
            r.raise_for_status()
            ct = (r.headers.get("Content-Type") or "").split(";")[0]
            size = int(r.headers.get("Content-Length") or 0)
            if kind == "video" and size > MAX_VIDEO_MB * 1024 * 1024:
                log(f"    skip video {ad['ad_archive_id']} ({size // 1_048_576} MB)")
                continue
            content = r.content
            if kind == "video" and len(content) > MAX_VIDEO_MB * 1024 * 1024:
                log(f"    skip video {ad['ad_archive_id']} ({len(content) // 1_048_576} MB)")
                continue
            ext = EXT.get(ct, "mp4" if kind == "video" else "jpg")
            path = f"{base}/{n}_{kind}.{ext}"
            sb_upload(path, content, ct or "application/octet-stream")
            saved.append(path)
            if thumb is None and kind in ("img", "thumb"):
                thumb = path
        except Exception as e:
            log(f"    media fail {ad['ad_archive_id']} ({kind}): {short(str(e))}")
    return saved, thumb


# ---------------------------------------------------------------- main
def main() -> None:
    run_row = sb_insert("scan_runs", {"mode": MODE, "status": "running"})
    stats = {"brands": 0, "ads_seen": 0, "ads_new": 0, "ads_stopped": 0, "media_saved": 0}
    try:
        brands = sb_get("brands", {"select": "name,page_id", "active": "eq.true"})
        if ONLY_PAGE_IDS:
            brands = [b for b in brands if b["page_id"] in ONLY_PAGE_IDS]
        if not brands:
            sys.exit("[ERROR] No active brands in table `brands`. Add competitors first.")
        stats["brands"] = len(brands)
        log(f"{len(brands)} brand(s): {', '.join(b['name'] for b in brands)}")

        page_ids = {b["page_id"] for b in brands}
        existing = {r["ad_archive_id"]: r for r in sb_get(
            "ads", {"select": "ad_archive_id,stored_media,is_active,page_id",
                    "page_id": f"in.({','.join(page_ids)})"})}

        # Scrape in batches of 10 pages per Apify run
        raw_items: list[dict] = []
        scraped_pages: set[str] = set()
        blist = list(brands)
        for i in range(0, len(blist), 10):
            batch = blist[i:i + 10]
            try:
                raw_items += run_apify([ad_library_url(b["page_id"]) for b in batch])
                scraped_pages |= {b["page_id"] for b in batch}
            except Exception as e:
                log(f"[WARN] batch failed, skipping these brands this week: {e}")
        if not scraped_pages:
            raise RuntimeError("Apify failed for every brand - nothing scraped. See WARN lines above.")

        ads, seen = [], set()
        for it in raw_items:
            a = normalize(it)
            if not a or a["ad_archive_id"] in seen:
                continue
            if a["page_id"] not in page_ids:      # keyword noise / other advertisers
                continue
            seen.add(a["ad_archive_id"])
            ads.append(a)
        stats["ads_seen"] = len(ads)

        # 1) Save ad rows first, so a media problem never loses the data
        media_cols = ("stored_media", "thumbnail_path")
        rows = [{k: v for k, v in a.items() if k not in media_cols} for a in ads]
        sb_upsert("ads", rows, "ad_archive_id")
        stats["ads_new"] = sum(1 for a in ads if a["ad_archive_id"] not in existing)
        log(f"Upserted {len(ads)} ads ({stats['ads_new']} new)")

        # 2) Media only for ads that have nothing stored yet (also retries past failures)
        todo = [a for a in ads if not (existing.get(a["ad_archive_id"]) or {}).get("stored_media")]
        log(f"Downloading media for {len(todo)} ads ({MEDIA_WORKERS} in parallel)...")

        def handle(a: dict) -> int:
            stored, thumb = download_media(a)
            if stored:
                vals = {"stored_media": stored}
                if thumb:
                    vals["thumbnail_path"] = thumb
                sb_patch("ads", {"ad_archive_id": f"eq.{a['ad_archive_id']}"}, vals)
            return len(stored)

        done = 0
        with ThreadPoolExecutor(max_workers=MEDIA_WORKERS) as pool:
            for fut in as_completed([pool.submit(handle, a) for a in todo]):
                try:
                    stats["media_saved"] += fut.result()
                except Exception as e:
                    log(f"    media save fail: {short(str(e))}")
                done += 1
                if done % 25 == 0 or done == len(todo):
                    log(f"  media {done}/{len(todo)} ads, {stats['media_saved']} files saved")

        # Ads that disappeared -> stopped (only for pages scraped successfully)
        stopped = [aid for aid, r in existing.items()
                   if r.get("is_active") and r["page_id"] in scraped_pages and aid not in seen]
        for aid in stopped:
            sb_patch("ads", {"ad_archive_id": f"eq.{aid}"},
                     {"is_active": False, "end_date": TODAY.isoformat()})
        stats["ads_stopped"] = len(stopped)
        log(f"Marked {len(stopped)} ads as stopped")

        sb_upsert("ad_snapshots", [
            {"ad_archive_id": a["ad_archive_id"], "scan_date": TODAY.isoformat(),
             "is_active": a["is_active"], "collation_count": a["collation_count"]}
            for a in ads], "ad_archive_id,scan_date")

        sb_patch("scan_runs", {"id": f"eq.{run_row['id']}"},
                 {**stats, "status": "ok", "finished_at": dt.datetime.now(dt.timezone.utc).isoformat()})
        log(f"DONE {stats}")
    except Exception as e:
        sb_patch("scan_runs", {"id": f"eq.{run_row['id']}"},
                 {**stats, "status": "error", "error": str(e)[:1000],
                  "finished_at": dt.datetime.now(dt.timezone.utc).isoformat()})
        raise


if __name__ == "__main__":
    main()
