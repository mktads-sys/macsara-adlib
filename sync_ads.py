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
  MAX_VIDEO_MB           optional  default 45 on Supabase (Free caps files at 50MB), 100 on R2
  MEDIA_WORKERS          optional  parallel downloads, default 8
  VIDEO_POLICY           optional  "strong" (default): video only for creatives running >= 14 days
                                   or with >= 3 variants; "all"; "none" (thumbnails only)
  ONLY_PAGE_IDS          optional  comma list to test with 1-2 brands

Media storage (Cloudflare R2: 10 GB free, no egress fees). When all R2_* vars are set,
new media goes to R2 and the DB stores the full public URL; otherwise Supabase Storage.
  R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_BUCKET,
  R2_PUBLIC_URL          e.g. https://pub-xxxx.r2.dev
  STORAGE                optional  "r2" | "supabase" to force a backend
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
MEDIA_WORKERS = int(env("MEDIA_WORKERS", "8"))
VIDEO_POLICY = env("VIDEO_POLICY", "strong").lower()   # strong | all | none
VIDEO_MIN_DAYS = int(env("VIDEO_MIN_DAYS", "14"))
VIDEO_MIN_VARIANTS = int(env("VIDEO_MIN_VARIANTS", "3"))
ONLY_PAGE_IDS = [p.strip() for p in env("ONLY_PAGE_IDS", "").split(",") if p.strip()]
BUCKET = "ad-media"
TODAY = dt.date.today()

R2_ACCOUNT_ID = env("R2_ACCOUNT_ID")
R2_ACCESS_KEY_ID = env("R2_ACCESS_KEY_ID")
R2_SECRET_ACCESS_KEY = env("R2_SECRET_ACCESS_KEY")
R2_BUCKET = env("R2_BUCKET")
R2_PUBLIC_URL = env("R2_PUBLIC_URL").rstrip("/")
_r2_ready = all([R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_BUCKET, R2_PUBLIC_URL])
STORAGE = env("STORAGE", "r2" if _r2_ready else "supabase").lower()
if STORAGE == "r2" and not _r2_ready:
    sys.exit("[ERROR] STORAGE=r2 but some R2_* variables are missing")
# Supabase Free caps uploads at 50 MB; R2 has no such limit for our sizes
MAX_VIDEO_MB = int(env("MAX_VIDEO_MB", "45" if STORAGE == "supabase" else "100"))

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


# ---------------------------------------------------------------- media storage (R2 or Supabase)
_r2_client = None


def r2():
    global _r2_client
    if _r2_client is None:
        import boto3
        from botocore.config import Config
        _r2_client = boto3.client(
            "s3",
            endpoint_url=f"https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com",
            aws_access_key_id=R2_ACCESS_KEY_ID,
            aws_secret_access_key=R2_SECRET_ACCESS_KEY,
            region_name="auto",
            config=Config(retries={"max_attempts": 4, "mode": "standard"},
                          request_checksum_calculation="when_required",
                          response_checksum_validation="when_required",
                          max_pool_connections=32),
        )
    return _r2_client


def store_upload(path: str, content: bytes, content_type: str) -> str:
    """Saves a file; returns what the DB stores (full R2 URL, or Supabase path)."""
    if STORAGE == "r2":
        r2().put_object(Bucket=R2_BUCKET, Key=path, Body=content, ContentType=content_type,
                        CacheControl="public, max-age=31536000, immutable")
        return f"{R2_PUBLIC_URL}/{path}"
    sb_upload(path, content, content_type)
    return path


def public_url(ref: str | None) -> str:
    """DB value -> browser URL. Full URLs (R2) pass through; bare paths are Supabase Storage."""
    if not ref:
        return ""
    if ref.startswith("http://") or ref.startswith("https://"):
        return ref
    return f"{SUPABASE_URL}/storage/v1/object/public/{BUCKET}/{quote(ref)}"


def store_delete(refs: list[str]) -> None:
    r2_keys = [r[len(R2_PUBLIC_URL) + 1:] for r in refs if R2_PUBLIC_URL and r.startswith(R2_PUBLIC_URL + "/")]
    sb_paths = [r for r in refs if not r.startswith(("http://", "https://"))]
    for i in range(0, len(r2_keys), 1000):
        r2().delete_objects(Bucket=R2_BUCKET, Delete={"Objects": [{"Key": k} for k in r2_keys[i:i + 1000]],
                                                      "Quiet": True})
    for i in range(0, len(sb_paths), 500):
        r = requests.delete(f"{SUPABASE_URL}/storage/v1/object/{BUCKET}",
                            headers={**AUTH_HEADERS, "Content-Type": "application/json"},
                            data=json.dumps({"prefixes": sb_paths[i:i + 500]}), timeout=120)
        if r.status_code >= 300:
            raise RuntimeError(f"Supabase delete failed {r.status_code}: {short(r.text)}")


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


def creative_key(ad: dict) -> str:
    return ad.get("collation_id") or ad["ad_archive_id"]


def has_mp4(paths) -> bool:
    return any(str(p).lower().endswith(".mp4") for p in (paths or []))


def days_running(ad: dict) -> int:
    try:
        start = dt.date.fromisoformat(ad["start_date"])
    except Exception:
        return 0
    end = dt.date.fromisoformat(ad["end_date"]) if ad.get("end_date") else TODAY
    return max(0, (end - start).days)


def wants_video(ad: dict) -> bool:
    """Videos are ~95% of storage. Keep them only for creatives worth studying."""
    if not ad["media_urls"]["videos"] or VIDEO_POLICY == "none":
        return False
    if VIDEO_POLICY == "all":
        return True
    return days_running(ad) >= VIDEO_MIN_DAYS or (ad.get("collation_count") or 1) >= VIDEO_MIN_VARIANTS


def download_media(ad: dict, images: bool = True, video: bool = False) -> tuple[list[str], str | None]:
    saved, thumb = [], None
    base = f"{ad['page_id']}/{ad['ad_archive_id']}"
    jobs = []
    if images:
        jobs += [("img", u) for u in ad["media_urls"]["images"][:6]]
        jobs += [("thumb", v["thumb"]) for v in ad["media_urls"]["videos"][:2] if v.get("thumb")]
    if video:
        jobs += [("video", v["url"]) for v in ad["media_urls"]["videos"][:1]]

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
            path = f"{base}/{kind[0]}{n}_{kind}.{ext}"
            ref = store_upload(path, content, ct or "application/octet-stream")
            saved.append(ref)
            if thumb is None and kind in ("img", "thumb"):
                thumb = ref
        except Exception as e:
            log(f"    media fail {ad['ad_archive_id']} ({kind}): {short(str(e))}")
    return saved, thumb


def plan_media(ads: list[dict], existing: dict) -> list[dict]:
    """
    One storage copy per creative (Meta collation), not per ad.
    Returns jobs: {"key", "ads": [...], "have": paths, "thumb", "images": bool, "video": bool}
    """
    group_have: dict[str, dict] = {}
    for aid, r in existing.items():
        if r.get("stored_media"):
            k = r.get("collation_id") or aid
            g = group_have.get(k)
            if not g or (has_mp4(r["stored_media"]) and not has_mp4(g["paths"])):
                group_have[k] = {"paths": r["stored_media"], "thumb": r.get("thumbnail_path")}

    by_key: dict[str, list[dict]] = {}
    for a in ads:
        by_key.setdefault(creative_key(a), []).append(a)

    jobs = []
    for k, group in by_key.items():
        have = group_have.get(k, {"paths": [], "thumb": None})
        source = max(group, key=lambda a: (len(a["media_urls"]["videos"]), len(a["media_urls"]["images"])))
        need_images = not have["paths"]
        need_video = wants_video(source) and not has_mp4(have["paths"])
        missing_ads = [a for a in group
                       if (existing.get(a["ad_archive_id"]) or {}).get("stored_media") != have["paths"] or need_images or need_video]
        if not (need_images or need_video or missing_ads):
            continue
        jobs.append({"key": k, "source": source, "ads": missing_ads or group, "have": have["paths"],
                     "thumb": have["thumb"], "images": need_images, "video": need_video})
    return jobs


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
            "ads", {"select": "ad_archive_id,collation_id,stored_media,thumbnail_path,is_active,page_id",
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

        # 2) Media: one copy per creative; videos only for strong creatives
        jobs = plan_media(ads, existing)
        stats["media_reused"] = 0
        log(f"Media jobs: {len(jobs)} creatives, storage={STORAGE} "
            f"({sum(j['images'] for j in jobs)} need images, {sum(j['video'] for j in jobs)} need video, "
            f"policy={VIDEO_POLICY}, {MEDIA_WORKERS} in parallel)")

        def handle(job: dict) -> tuple[int, int]:
            paths, thumb = list(job["have"]), job["thumb"]
            new_files = 0
            if job["images"] or job["video"]:
                got, t = download_media(job["source"], images=job["images"], video=job["video"])
                paths += got
                thumb = thumb or t
                new_files = len(got)
            if not paths:
                return 0, 0
            vals = {"stored_media": paths}
            if thumb:
                vals["thumbnail_path"] = thumb
            ids = [a["ad_archive_id"] for a in job["ads"]]
            for i in range(0, len(ids), 50):
                sb_patch("ads", {"ad_archive_id": f"in.({','.join(ids[i:i + 50])})"}, vals)
            return new_files, max(0, len(ids) - (1 if new_files else 0))

        done = 0
        with ThreadPoolExecutor(max_workers=MEDIA_WORKERS) as pool:
            for fut in as_completed([pool.submit(handle, j) for j in jobs]):
                try:
                    saved, reused = fut.result()
                    stats["media_saved"] += saved
                    stats["media_reused"] += reused
                except Exception as e:
                    log(f"    media save fail: {short(str(e))}")
                done += 1
                if done % 25 == 0 or done == len(jobs):
                    log(f"  media {done}/{len(jobs)} creatives, {stats['media_saved']} files saved, "
                        f"{stats['media_reused']} ads reused a stored copy")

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

        stats.pop("media_reused", None)   # not a scan_runs column
        sb_patch("scan_runs", {"id": f"eq.{run_row['id']}"},
                 {**stats, "status": "ok", "finished_at": dt.datetime.now(dt.timezone.utc).isoformat()})
        log(f"DONE {stats}")
    except Exception as e:
        stats.pop("media_reused", None)
        sb_patch("scan_runs", {"id": f"eq.{run_row['id']}"},
                 {**stats, "status": "error", "error": str(e)[:1000],
                  "finished_at": dt.datetime.now(dt.timezone.utc).isoformat()})
        raise


if __name__ == "__main__":
    main()
