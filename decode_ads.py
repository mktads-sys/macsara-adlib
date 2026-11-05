"""
Macsara Ad Library — AI decode (Phase 2)

For each creative (not each ad: duplicates share one decode) Claude reads the copy and
the stored thumbnail, then returns a fixed JSON: hook, hook type, angle, concept,
awareness level, product type, offer, proof, why it works, and an idea for Macsara.
Results go to ads.ai on the creative's representative ad; the `formulas` view groups them.

Cost control:
  - one request per creative, never per duplicate ad
  - Batch API by default (50% cheaper), Haiku 5.5 by default
  - only creatives not decoded yet; failed ones retried once without the image, then skipped
  - DECODE_LIMIT caps each run

Env (.env or GitHub secrets):
  ANTHROPIC_API_KEY      required
  SUPABASE_URL, SUPABASE_SERVICE_KEY   required (same as sync_ads.py)
  DECODE_MODEL           default claude-haiku-5-5  (claude-sonnet-5-5 = deeper, ~20x cost)
  DECODE_MODE            batch (default) | sync   (sync = instant, full price; good for tests)
  DECODE_SCOPE           active (default) | priority (winning/testing/new only) | all
  DECODE_LIMIT           default 400 creatives per run
  DECODE_MAX_WAIT_MIN    default 40: how long to wait for a batch; unfinished ones are
                         collected on the next run
  DECODE_ONLY_PAGE_IDS   optional comma list (testing)

Run:  python decode_ads.py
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

import sync_ads as core   # .env loader + Supabase helpers

API = "https://api.anthropic.com/v1"
KEY = os.getenv("ANTHROPIC_API_KEY", "")
MODEL = os.getenv("DECODE_MODEL", "claude-haiku-5-5")
MODE = os.getenv("DECODE_MODE", "batch").lower()
SCOPE = os.getenv("DECODE_SCOPE", "active").lower()
LIMIT = int(os.getenv("DECODE_LIMIT", "400"))
MAX_WAIT_MIN = int(os.getenv("DECODE_MAX_WAIT_MIN", "40"))
ONLY = [p.strip() for p in os.getenv("DECODE_ONLY_PAGE_IDS", "").split(",") if p.strip()]
SYNC_WORKERS = 4
MAX_ATTEMPTS = 2

# USD per million tokens (input, output), standard API. Batch = 50% of this.
PRICES = {"claude-haiku-5-5": (0.10, 0.50), "claude-sonnet-5-5": (2.0, 10.0), "claude-opus-5-5": (4.0, 20.0)}

H = {"x-api-key": KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"}

log = core.log

# ---------------------------------------------------------------- the analysis contract
ENUMS = {
    "hook_type": ["pain_point", "transformation_result", "question", "number_stat", "social_proof",
                  "offer_price", "curiosity", "identity_callout", "problem_solution", "authority_expert",
                  "ugc_reaction", "trend_seasonal", "other"],
    "angle": ["volume_thickness", "length", "natural_blend_undetectable", "quick_easy_install",
              "damage_free_vs_salon", "cost_saving_vs_salon", "quality_human_hair", "color_match",
              "occasion_event", "confidence_self_esteem", "thinning_hair_loss", "styling_versatility",
              "trend_celebrity", "gift", "offer_sale", "other"],
    "concept": ["before_after", "tutorial_how_to", "ugc_testimonial", "influencer_demo", "product_showcase",
                "lifestyle", "comparison", "unboxing", "review_screenshot", "static_offer_banner",
                "meme_trend", "catalog_product", "other"],
    "awareness": ["unaware", "problem_aware", "solution_aware", "product_aware", "most_aware"],
    "product_type": ["clip_in", "tape_in", "halo", "ponytail", "wig", "topper", "weft_sew_in",
                     "k_tip_i_tip", "bangs", "multiple", "other"],
    "offer_type": ["none", "percent_off", "fixed_price", "bundle", "free_shipping", "gift", "bogo",
                   "financing", "guarantee", "other"],
    "proof": ["before_after", "review_count_rating", "customer_ugc", "expert_stylist", "guarantee",
              "press_celebrity", "sales_volume", "none"],
    "cta_intent": ["shop_now", "learn_more", "message", "sign_up", "other"],
    "confidence": ["low", "medium", "high"],
}

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["hook_text", "hook_type", "angle", "concept", "awareness", "product_type",
                 "target_customer", "pain_points", "offer_type", "offer_text", "price_mentioned",
                 "proof", "cta_intent", "visual_notes", "why_it_works", "macsara_idea", "confidence"],
    "properties": {
        "hook_text": {"type": "string", "description": "Opening line / hook, original language, max ~20 words"},
        "hook_type": {"type": "string", "enum": ENUMS["hook_type"]},
        "angle": {"type": "string", "enum": ENUMS["angle"], "description": "Main persuasion angle"},
        "concept": {"type": "string", "enum": ENUMS["concept"], "description": "Creative execution"},
        "awareness": {"type": "string", "enum": ENUMS["awareness"], "description": "Eugene Schwartz awareness level targeted"},
        "product_type": {"type": "string", "enum": ENUMS["product_type"]},
        "target_customer": {"type": "string", "description": "Vietnamese, 1 short phrase"},
        "pain_points": {"type": "array", "items": {"type": "string"}, "description": "Vietnamese, 0-3 short items"},
        "offer_type": {"type": "string", "enum": ENUMS["offer_type"]},
        "offer_text": {"type": "string", "description": "Offer as written, '' if none"},
        "price_mentioned": {"type": "string", "description": "Price as written, '' if none"},
        "proof": {"type": "array", "items": {"type": "string", "enum": ENUMS["proof"]}},
        "cta_intent": {"type": "string", "enum": ENUMS["cta_intent"]},
        "visual_notes": {"type": "string", "description": "Vietnamese: what the image shows (on-screen text, model, before/after, product shot)"},
        "why_it_works": {"type": "string", "description": "Vietnamese, 1-2 sentences"},
        "macsara_idea": {"type": "string", "description": "Vietnamese, 1-2 sentences: how Macsara Hair could adapt the structure (never copy)"},
        "confidence": {"type": "string", "enum": ENUMS["confidence"]},
    },
}

SYSTEM = """You are a senior performance-creative strategist for DTC hair extensions in the US market.
You decode competitor Meta ads for Macsara Hair (Vietnamese manufacturer, 100% human hair; clip-in, tape-in,
halo and weft extensions; ships from a US warehouse; sells on Shopify).

For each ad you get: brand, format, run length, number of variants, CTA, landing domain, ad copy and,
when available, one image (the ad image or the video's first frame).

Rules:
- Base every field only on what is in the copy and image. If something is not shown, use "none", "other",
  "" or an empty list, and lower `confidence`.
- `hook_text`: the first line or on-screen headline that stops the scroll, in its original language.
- `hook_type`: how the hook grabs attention. `angle`: the core reason-to-buy being sold.
  `concept`: how the creative is executed.
- `awareness`: unaware (no problem named) / problem_aware (names the hair problem) / solution_aware
  (sells extensions as the fix) / product_aware (sells this brand vs others) / most_aware (pure offer/reminder).
- Video ads: you only see the first frame plus copy; judge the concept from those and say so in visual_notes.
- Long run time and many variants are spend signals, not proof of profit. Do not invent metrics.
- `why_it_works` and `macsara_idea` in Vietnamese, concrete and specific to hair extensions.
  `macsara_idea` adapts the structure to Macsara's products; never suggest copying wording or visuals.
- Output only the JSON object defined by the schema."""


def public_url(path: str) -> str:
    return f"{core.SUPABASE_URL}/storage/v1/object/public/{core.BUCKET}/{quote(path)}"


def build_params(c: dict, with_image: bool) -> dict:
    host = ""
    if c.get("link_url"):
        try:
            from urllib.parse import urlparse
            host = urlparse(c["link_url"]).netloc.replace("www.", "")
        except Exception:
            pass
    facts = (f"Brand: {c.get('brand_name') or c.get('page_name')}\n"
             f"Format: {c.get('display_format') or c.get('media_type')}\n"
             f"Running: {c.get('days_running')} days, {c.get('variants')} variants, "
             f"{'still active' if c.get('is_active') else 'stopped'}\n"
             f"CTA button: {c.get('cta_text') or '-'}\nLanding domain: {host or '-'}\n"
             f"Headline: {c.get('title') or '-'}\nLink caption: {c.get('caption') or '-'}\n"
             f"Ad copy:\n{(c.get('body') or '(no copy)')[:3000]}")
    content = []
    if with_image and c.get("thumbnail_path"):
        content.append({"type": "image", "source": {"type": "url", "url": public_url(c["thumbnail_path"])}})
    content.append({"type": "text", "text": facts})
    return {
        "model": MODEL,
        "max_tokens": 1200,
        "system": [{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral", "ttl": "1h"}}],
        "messages": [{"role": "user", "content": content}],
        "output_config": {"format": {"type": "json_schema", "schema": SCHEMA}},
    }


def parse_message(msg: dict) -> dict | None:
    text = "".join(b.get("text", "") for b in msg.get("content", []) if b.get("type") == "text")
    try:
        data = json.loads(text)
    except Exception:
        return None
    for k, allowed in ENUMS.items():        # enum casing isn't guaranteed
        if k in data and isinstance(data[k], str):
            v = data[k].lower()
            data[k] = v if v in allowed else "other" if "other" in allowed else allowed[0]
    if isinstance(data.get("proof"), list):
        data["proof"] = [p.lower() for p in data["proof"] if isinstance(p, str) and p.lower() in ENUMS["proof"]]
    return data


# ---------------------------------------------------------------- Supabase I/O
def save_ok(ad_id: str, data: dict, basis: str) -> None:
    data["analysis_basis"] = basis
    core.sb_patch("ads", {"ad_archive_id": f"eq.{ad_id}"},
                  {"ai": data, "ai_decoded_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                   "ai_model": MODEL, "ai_batch_id": None})


def save_fail(ad_id: str, attempts: int) -> None:
    core.sb_patch("ads", {"ad_archive_id": f"eq.{ad_id}"}, {"ai_batch_id": None, "ai_attempts": attempts + 1})


def ads_state(ids: list[str]) -> dict[str, dict]:
    out = {}
    for i in range(0, len(ids), 100):
        rows = core.sb_get("ads", {"select": "ad_archive_id,ai_batch_id,ai_attempts",
                                   "ad_archive_id": f"in.({','.join(ids[i:i + 100])})"})
        out.update({r["ad_archive_id"]: r for r in rows})
    return out


def candidates() -> list[dict]:
    params = {"select": "creative_key,ad_archive_id,page_id,brand_name,page_name,media_type,display_format,"
                        "body,title,caption,cta_text,link_url,is_active,days_running,variants,thumbnail_path,"
                        "is_winning,is_testing,win_score",
              "ai": "is.null",
              "order": "is_winning.desc,is_testing.desc,win_score.desc",
              "limit": str(LIMIT * 2)}
    if SCOPE == "active":
        params["is_active"] = "is.true"
    elif SCOPE == "priority":
        params["or"] = "(is_winning.is.true,is_testing.is.true,is_new_this_week.is.true)"
    if ONLY:
        params["page_id"] = f"in.({','.join(ONLY)})"
    rows = core.sb_get("creatives", params)
    # skip text-free, image-free creatives: nothing to analyse
    rows = [r for r in rows if (r.get("body") or r.get("title") or r.get("thumbnail_path"))]
    state = ads_state([r["ad_archive_id"] for r in rows])
    keep = []
    for r in rows:
        s = state.get(r["ad_archive_id"], {})
        if s.get("ai_batch_id") or (s.get("ai_attempts") or 0) >= MAX_ATTEMPTS:
            continue
        r["ai_attempts"] = s.get("ai_attempts") or 0
        keep.append(r)
    return keep[:LIMIT]


# ---------------------------------------------------------------- cost
class Usage:
    def __init__(self, batch: bool):
        self.inp = self.out = self.cache_r = self.cache_w = 0
        self.batch = batch

    def add(self, u: dict) -> None:
        self.inp += u.get("input_tokens", 0)
        self.out += u.get("output_tokens", 0)
        self.cache_r += u.get("cache_read_input_tokens", 0) or 0
        self.cache_w += u.get("cache_creation_input_tokens", 0) or 0

    def usd(self) -> float:
        pin, pout = PRICES.get(MODEL, (2.0, 10.0))
        cost = (self.inp * pin + self.cache_w * pin * 2 + self.cache_r * pin * 0.1 + self.out * pout) / 1e6
        return cost * (0.5 if self.batch else 1.0)

    def __str__(self) -> str:
        return (f"tokens in={self.inp:,} cache_read={self.cache_r:,} cache_write={self.cache_w:,} "
                f"out={self.out:,} ≈ ${self.usd():.4f}")


# ---------------------------------------------------------------- batch mode
def collect_batch(batch_id: str) -> tuple[bool, int, int]:
    """Returns (ended, ok, failed)."""
    r = requests.get(f"{API}/messages/batches/{batch_id}", headers=H, timeout=60)
    if r.status_code == 404:
        core.sb_patch("ai_batches", {"id": f"eq.{batch_id}"}, {"status": "failed"})
        return True, 0, 0
    r.raise_for_status()
    b = r.json()
    if b["processing_status"] != "ended":
        return False, 0, 0

    pending = {row["ad_archive_id"]: row for row in core.sb_get(
        "ads", {"select": "ad_archive_id,ai_attempts,thumbnail_path", "ai_batch_id": f"eq.{batch_id}"})}
    usage, ok, failed = Usage(batch=True), 0, 0
    res = requests.get(b["results_url"], headers=H, timeout=300, stream=True)
    res.raise_for_status()
    for line in res.iter_lines():
        if not line:
            continue
        item = json.loads(line)
        ad_id = item["custom_id"].split("__")[0]
        basis = "image+copy" if item["custom_id"].endswith("__img") else "copy"
        row = pending.pop(ad_id, {"ai_attempts": 0})
        result = item.get("result", {})
        data = parse_message(result.get("message", {})) if result.get("type") == "succeeded" else None
        if result.get("type") == "succeeded":
            usage.add(result["message"].get("usage", {}))
        if data:
            save_ok(ad_id, data, basis)
            ok += 1
        else:
            save_fail(ad_id, row.get("ai_attempts") or 0)
            failed += 1
    for ad_id, row in pending.items():          # not in results at all
        save_fail(ad_id, row.get("ai_attempts") or 0)
        failed += 1
    core.sb_patch("ai_batches", {"id": f"eq.{batch_id}"},
                  {"status": "done", "finished_at": dt.datetime.now(dt.timezone.utc).isoformat()})
    log(f"Batch {batch_id}: {ok} decoded, {failed} failed · {usage}")
    return True, ok, failed


def run_batch(cands: list[dict]) -> str | None:
    reqs = []
    for c in cands:
        with_img = bool(c.get("thumbnail_path")) and c["ai_attempts"] == 0
        reqs.append({"custom_id": f"{c['ad_archive_id']}__{'img' if with_img else 'txt'}"[:64],
                     "params": build_params(c, with_img)})
    r = requests.post(f"{API}/messages/batches", headers=H, json={"requests": reqs}, timeout=120)
    if r.status_code >= 300:
        raise RuntimeError(f"Batch create failed {r.status_code}: {core.short(r.text, 300)}")
    batch_id = r.json()["id"]
    core.sb_upsert("ai_batches", [{"id": batch_id, "model": MODEL, "n_requests": len(reqs)}], "id")
    ids = [c["ad_archive_id"] for c in cands]
    for i in range(0, len(ids), 100):
        core.sb_patch("ads", {"ad_archive_id": f"in.({','.join(ids[i:i + 100])})"}, {"ai_batch_id": batch_id})
    log(f"Submitted batch {batch_id} with {len(reqs)} creatives ({MODEL}, 50% batch price)")
    return batch_id


# ---------------------------------------------------------------- sync mode
def run_sync(cands: list[dict]) -> None:
    usage, ok, failed = Usage(batch=False), 0, 0

    def one(c: dict):
        with_img = bool(c.get("thumbnail_path")) and c["ai_attempts"] == 0
        for attempt in range(3):
            r = requests.post(f"{API}/messages", headers=H, json=build_params(c, with_img), timeout=120)
            if r.status_code in (429, 500, 502, 503, 529):
                time.sleep(5 * (attempt + 1))
                continue
            break
        if r.status_code >= 300:
            return c, None, {}, with_img, core.short(r.text)
        msg = r.json()
        return c, parse_message(msg), msg.get("usage", {}), with_img, ""

    with ThreadPoolExecutor(max_workers=SYNC_WORKERS) as pool:
        for i, fut in enumerate(as_completed([pool.submit(one, c) for c in cands]), 1):
            c, data, u, with_img, err = fut.result()
            usage.add(u)
            if data:
                save_ok(c["ad_archive_id"], data, "image+copy" if with_img else "copy")
                ok += 1
            else:
                save_fail(c["ad_archive_id"], c["ai_attempts"])
                failed += 1
                log(f"    fail {c['ad_archive_id']}: {err or 'unparseable output'}")
            if i % 20 == 0 or i == len(cands):
                log(f"  {i}/{len(cands)} done")
    log(f"Sync decode: {ok} decoded, {failed} failed · {usage}")


# ---------------------------------------------------------------- main
def main() -> None:
    if not KEY:
        sys.exit("[ERROR] Missing ANTHROPIC_API_KEY")
    if not core.SUPABASE_URL or not core.SUPABASE_KEY:
        sys.exit("[ERROR] Missing SUPABASE_URL / SUPABASE_SERVICE_KEY")

    # 1) collect batches from earlier runs
    for b in core.sb_get("ai_batches", {"select": "id", "status": "eq.in_progress"}):
        ended, _, _ = collect_batch(b["id"])
        if not ended:
            log(f"Batch {b['id']} still processing; will collect next run")

    # 2) new work
    cands = candidates()
    log(f"{len(cands)} creatives to decode (scope={SCOPE}, limit={LIMIT}, model={MODEL}, mode={MODE})")
    if not cands:
        return
    if MODE == "sync":
        run_sync(cands)
        return
    batch_id = run_batch(cands)
    deadline = time.time() + MAX_WAIT_MIN * 60
    while time.time() < deadline:
        time.sleep(30)
        ended, _, _ = collect_batch(batch_id)
        if ended:
            return
    log(f"Batch {batch_id} not finished after {MAX_WAIT_MIN} min; results will be collected next run")


if __name__ == "__main__":
    main()
