"""
Macsara Ad Library — move existing media from Supabase Storage to Cloudflare R2 (run once)

Steps (each is safe to re-run; files already on R2 are skipped):
  1. python migrate_media_to_r2.py                 dry run: counts only, changes nothing
  2. python migrate_media_to_r2.py --apply         copy files to R2 (same keys), point DB rows to the R2 URLs
     -> open the dashboard and check images/videos load
  3. python migrate_media_to_r2.py --delete-supabase
                                                   delete the old copies from Supabase Storage
                                                   (only files whose R2 copy exists)

Needs in .env: SUPABASE_URL, SUPABASE_SERVICE_KEY and all R2_* variables (see README).
"""

from __future__ import annotations

import argparse
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

import sync_ads as core


def is_url(ref: str | None) -> bool:
    return bool(ref) and ref.startswith(("http://", "https://"))


def load_rows() -> list[dict]:
    return core.sb_get("ads", {"select": "ad_archive_id,stored_media,thumbnail_path",
                               "or": "(stored_media.not.is.null,thumbnail_path.not.is.null)"})


def r2_has(key: str) -> bool:
    try:
        core.r2().head_object(Bucket=core.R2_BUCKET, Key=key)
        return True
    except Exception:
        return False


def copy_one(path: str) -> tuple[str, str | None, int, str]:
    """Supabase path -> (path, r2_url or None, bytes, error)."""
    if r2_has(path):
        return path, f"{core.R2_PUBLIC_URL}/{path}", 0, ""
    try:
        r = requests.get(core.public_url(path), timeout=300)
        if r.status_code == 404:
            return path, None, 0, "missing on Supabase"
        r.raise_for_status()
        ct = (r.headers.get("Content-Type") or "application/octet-stream").split(";")[0]
        url = core.store_upload(path, r.content, ct)
        return path, url, len(r.content), ""
    except Exception as e:
        return path, None, 0, core.short(str(e))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="copy to R2 and repoint DB rows")
    ap.add_argument("--delete-supabase", action="store_true", help="delete old Supabase copies (after checking)")
    ap.add_argument("--workers", type=int, default=8)
    args = ap.parse_args()

    if core.STORAGE != "r2":
        sys.exit("[ERROR] R2 is not configured. Add R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, "
                 "R2_BUCKET, R2_PUBLIC_URL to .env")

    rows = load_rows()
    old_paths = sorted({p for r in rows for p in (r.get("stored_media") or []) + [r.get("thumbnail_path")]
                        if p and not is_url(p)})
    on_r2 = sum(1 for r in rows for p in (r.get("stored_media") or []) if is_url(p))
    print(f"Ad rows with media: {len(rows)}")
    print(f"Files still on Supabase: {len(old_paths)} · file refs already on R2: {on_r2}")

    if args.delete_supabase:
        referenced = {p for r in rows for p in (r.get("stored_media") or []) + [r.get("thumbnail_path")] if p}
        still_used = [p for p in old_paths if p in referenced]
        if still_used:
            sys.exit(f"[STOP] {len(still_used)} Supabase files are still used by the DB. Run --apply first.")
        # Supabase copies of everything now on R2
        r2_keys = sorted({p[len(core.R2_PUBLIC_URL) + 1:] for p in referenced
                          if is_url(p) and p.startswith(core.R2_PUBLIC_URL + "/")})
        confirmed = [k for k in r2_keys if r2_has(k)]
        print(f"Deleting {len(confirmed)} Supabase copies whose R2 copy is confirmed...")
        core.store_delete(confirmed)      # bare paths -> Supabase Storage
        print("Done. Check Supabase > Storage > ad-media; it can take a minute to refresh.")
        return

    if not args.apply:
        print("\nDry run. Nothing changed. Re-run with --apply.")
        return

    mapping: dict[str, str] = {}
    missing: set[str] = set()          # broken refs (file already gone) are removed from rows
    copied_bytes = failed = 0
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = [pool.submit(copy_one, p) for p in old_paths]
        for i, fut in enumerate(as_completed(futs), 1):
            path, url, size, err = fut.result()
            if url:
                mapping[path] = url
                copied_bytes += size
            else:
                failed += 1
                if err == "missing on Supabase":
                    missing.add(path)
                print(f"  skip {path}: {err}")
            if i % 50 == 0 or i == len(futs):
                print(f"  {i}/{len(futs)} files, {copied_bytes / 1e6:.0f} MB copied, {failed} skipped")

    # Repoint rows; rows of the same creative share values -> one PATCH per distinct value set
    groups: dict[str, tuple[list[str], dict]] = {}
    for r in rows:
        sm = r.get("stored_media") or []
        new_sm = [mapping.get(p, p) for p in sm if p not in missing]
        th = r.get("thumbnail_path")
        new_th = None if th in missing else mapping.get(th, th)
        if new_th is None:
            new_th = next((x for x in new_sm if not x.lower().endswith(".mp4")), None)
        if new_sm == sm and new_th == r.get("thumbnail_path"):
            continue
        vals = {"stored_media": new_sm or None, "thumbnail_path": new_th}
        key = repr(vals)
        groups.setdefault(key, ([], vals))[0].append(r["ad_archive_id"])
    n = 0
    for ids, vals in groups.values():
        for i in range(0, len(ids), 50):
            core.sb_patch("ads", {"ad_archive_id": f"in.({','.join(ids[i:i + 50])})"}, vals)
        n += len(ids)
    print(f"\nCopied {len(mapping)} files ({copied_bytes / 1e6:.0f} MB) to R2, repointed {n} ad rows, {failed} skipped.")
    print("Next: open the dashboard (F5) and check a few images and videos, then run:")
    print("  python migrate_media_to_r2.py --delete-supabase")


if __name__ == "__main__":
    main()
