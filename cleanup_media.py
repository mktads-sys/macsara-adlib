"""
Macsara Ad Library — reclaim Supabase Storage (run once after upgrading to v2)

The first sync stored a separate copy for every ad, even when several ads are the same
creative, and kept every video. This script:
  1. keeps ONE copy per creative (the ad with a video, or with the most files)
  2. deletes videos of weak creatives (< VIDEO_MIN_DAYS days and < VIDEO_MIN_VARIANTS variants),
     unless VIDEO_POLICY=all
  3. points every ad of the creative to the kept files

Dry run by default (prints what it would do). Add --apply to delete.
  python cleanup_media.py
  python cleanup_media.py --apply
Check storage before/after in Supabase SQL Editor:
  select count(*), round(sum((metadata->>'size')::bigint)/1e6) as mb from storage.objects where bucket_id = 'ad-media';
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict

import requests

import sync_ads as core


def strong(group: list[dict]) -> bool:
    if core.VIDEO_POLICY == "all":
        return True
    if core.VIDEO_POLICY == "none":
        return False
    variants = max([g.get("collation_count") or 1 for g in group] + [len(group)])
    days = max(core.days_running(g) for g in group)
    return days >= core.VIDEO_MIN_DAYS or variants >= core.VIDEO_MIN_VARIANTS


def delete_paths(paths: list[str]) -> None:
    for i in range(0, len(paths), 500):
        r = requests.delete(f"{core.SUPABASE_URL}/storage/v1/object/{core.BUCKET}",
                            headers={**core.AUTH_HEADERS, "Content-Type": "application/json"},
                            data=json.dumps({"prefixes": paths[i:i + 500]}), timeout=120)
        if r.status_code >= 300:
            raise RuntimeError(f"Delete failed {r.status_code}: {core.short(r.text)}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="really delete (default: dry run)")
    args = ap.parse_args()

    ads = core.sb_get("ads", {"select": "ad_archive_id,collation_id,collation_count,start_date,end_date,"
                                        "stored_media,thumbnail_path", "stored_media": "not.is.null"})
    groups: dict[str, list[dict]] = defaultdict(list)
    for a in ads:
        groups[a.get("collation_id") or a["ad_archive_id"]].append(a)

    to_delete: list[str] = []
    patches: list[tuple[list[str], dict]] = []
    videos_dropped = dup_files = 0
    for key, group in groups.items():
        keeper = max(group, key=lambda a: (core.has_mp4(a["stored_media"]), len(a["stored_media"] or [])))
        keep = list(keeper["stored_media"] or [])
        if not strong(group):
            vids = [p for p in keep if p.lower().endswith(".mp4")]
            videos_dropped += len(vids)
            to_delete += vids
            keep = [p for p in keep if p not in vids]
        keep_set = set(keep)
        for a in group:
            if a is keeper:
                continue
            extra = [p for p in (a["stored_media"] or []) if p not in keep_set]
            dup_files += len(extra)
            to_delete += extra
        thumb = keeper.get("thumbnail_path") if keeper.get("thumbnail_path") in keep_set else \
            next((p for p in keep if not p.lower().endswith(".mp4")), None)
        need = [a["ad_archive_id"] for a in group if a["stored_media"] != keep or a.get("thumbnail_path") != thumb]
        if need:
            patches.append((need, {"stored_media": keep or None, "thumbnail_path": thumb}))

    to_delete = sorted(set(to_delete))
    print(f"Ads with media: {len(ads)} · creatives: {len(groups)}")
    print(f"Duplicate files (same creative, other ads): {dup_files}")
    print(f"Videos of weak creatives (policy={core.VIDEO_POLICY}, <{core.VIDEO_MIN_DAYS}d and <{core.VIDEO_MIN_VARIANTS} variants): {videos_dropped}")
    print(f"Files to delete: {len(to_delete)} · ad rows to repoint: {sum(len(p[0]) for p in patches)}")
    if not args.apply:
        print("\nDry run. Nothing changed. Re-run with --apply to delete.")
        return
    # repoint rows first, then delete files: a failure never leaves rows pointing to missing files
    for ids, vals in patches:
        for i in range(0, len(ids), 50):
            core.sb_patch("ads", {"ad_archive_id": f"in.({','.join(ids[i:i + 50])})"}, vals)
    delete_paths(to_delete)
    print(f"Done. Deleted {len(to_delete)} files.")


if __name__ == "__main__":
    main()
