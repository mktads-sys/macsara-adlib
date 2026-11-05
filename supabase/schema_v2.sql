-- =====================================================================
-- Macsara Ad Library — schema v2
-- Run ONCE in Supabase SQL Editor, after schema.sql and dashboard_access.sql.
-- Safe to re-run.
--
-- What changes:
--   1. "creatives" view: ads that Meta groups as the same creative (collation_id)
--      are counted once. Dashboard + skill read this view.
--   2. Stricter "winning": ran >= 30 days AND (top 20% of the brand OR >= 5 variants)
--   3. New "testing" signal: new creative (<= 14 days) with >= 3 variants
--   4. AI decode columns (Phase 2) + "formulas" view = winning formulas across brands
--   5. ai_batches table for the Claude Batch API
-- =====================================================================

-- 1) Columns for AI decode -------------------------------------------------
alter table public.ads add column if not exists ai_batch_id text;        -- pending Claude batch
alter table public.ads add column if not exists ai_attempts int not null default 0;
alter table public.ads add column if not exists ai_model    text;

create table if not exists public.ai_batches (
  id          text primary key,              -- msgbatch_...
  created_at  timestamptz not null default now(),
  model       text,
  n_requests  int,
  status      text not null default 'in_progress',   -- in_progress | done | failed
  finished_at timestamptz
);
alter table public.ai_batches enable row level security;  -- private (secret key only)

create index if not exists ads_creative_idx on public.ads ((coalesce(collation_id, ad_archive_id)));

-- 2) Drop old views (order matters: dependents first) ----------------------
drop view if exists public.formulas;
drop view if exists public.brand_weekly;
drop view if exists public.ads_scored;
drop view if exists public.creatives;

-- 3) CREATIVES: one row per creative ---------------------------------------
create view public.creatives with (security_invoker = true) as
with grp as (
  select
    a.page_id,
    coalesce(a.collation_id, a.ad_archive_id)                         as creative_key,
    count(*)                                                          as ads_in_group,
    greatest(max(coalesce(a.collation_count, 1)), count(*))::int      as variants,
    bool_or(a.is_active)                                              as is_active,
    min(a.start_date)                                                 as start_date,
    case when bool_or(a.is_active) then null else max(a.end_date) end as end_date,
    min(a.first_seen)                                                 as first_seen,
    max(a.last_seen)                                                  as last_seen,
    -- representative ad = the one that has run longest
    (array_agg(a.ad_archive_id order by a.start_date asc nulls last, a.ad_archive_id))[1] as ad_archive_id,
    (array_agg(a.thumbnail_path order by (a.thumbnail_path is null), a.start_date asc nulls last))[1] as thumbnail_path,
    (array_agg(a.stored_media order by (a.stored_media is null), jsonb_array_length(coalesce(a.stored_media,'[]'::jsonb)) desc))[1] as stored_media,
    (array_agg(a.ai order by a.ai_decoded_at desc nulls last))[1]     as ai,
    max(a.ai_decoded_at)                                              as ai_decoded_at
  from public.ads a
  group by a.page_id, coalesce(a.collation_id, a.ad_archive_id)
),
scored as (
  select g.*,
    greatest(0, coalesce(g.end_date, current_date) - g.start_date)   as days_running
  from grp g
),
ranked as (
  select s.*,
    round(
        least(s.days_running, 180) / 180.0 * 60
      + least(s.variants, 10) / 10.0 * 30
      + case when s.is_active then 10 else 0 end
    )::int as win_score
  from scored s
),
pct as (
  select r.*,
    percent_rank() over (partition by r.page_id order by r.win_score desc) as brand_top_pct  -- 0 = best in brand
  from ranked r
)
select
  p.creative_key, p.page_id, b.name as brand_name, b.tier as brand_tier,
  p.ad_archive_id, x.page_name, x.media_type, x.display_format,
  x.body, x.title, x.caption, x.cta_text, x.link_url, x.platforms, x.ad_library_url,
  p.ads_in_group, p.variants, p.is_active, p.start_date, p.end_date,
  p.first_seen, p.last_seen, p.days_running, p.win_score,
  round(p.brand_top_pct::numeric, 2) as brand_top_pct,
  (p.days_running >= 30 and (p.brand_top_pct <= 0.2 or p.variants >= 5))        as is_winning,
  (p.is_active and p.days_running <= 14 and p.variants >= 3)                 as is_testing,
  (p.first_seen >= now() - interval '7 days')                                as is_new_this_week,
  p.thumbnail_path, p.stored_media,
  p.ai, p.ai_decoded_at,
  p.ai->>'angle'        as ai_angle,
  p.ai->>'hook_type'    as ai_hook_type,
  p.ai->>'concept'      as ai_concept,
  p.ai->>'product_type' as ai_product_type,
  p.ai->>'awareness'    as ai_awareness
from pct p
join public.ads x on x.ad_archive_id = p.ad_archive_id
left join public.brands b on b.page_id = p.page_id;

-- 4) ADS_SCORED (per ad, kept for old queries) — flags come from its creative
create view public.ads_scored with (security_invoker = true) as
select a.*, c.brand_name, c.brand_tier, c.creative_key, c.ads_in_group, c.variants,
       c.days_running, c.win_score, c.is_winning, c.is_testing, c.is_new_this_week
from public.ads a
join public.creatives c on c.creative_key = coalesce(a.collation_id, a.ad_archive_id) and c.page_id = a.page_id;

-- 5) BRAND_WEEKLY (counted by creative) -------------------------------------
create view public.brand_weekly with (security_invoker = true) as
select
  b.name, b.page_id, b.tier,
  count(c.creative_key) filter (where c.is_active)                        as active_ads,
  count(c.creative_key) filter (where c.is_new_this_week)                 as new_ads_7d,
  count(c.creative_key) filter (where c.is_testing)                       as testing_ads,
  count(c.creative_key) filter (where c.is_winning and c.is_active)       as winning_ads,
  count(c.creative_key) filter (where c.end_date >= current_date - 7)     as stopped_ads_7d,
  count(c.creative_key)                                                   as total_ads_archived
from public.brands b
left join public.creatives c on c.page_id = b.page_id
where b.active
group by b.name, b.page_id, b.tier
order by active_ads desc;

-- 6) FORMULAS: angle + hook type + concept repeated across brands ------------
create view public.formulas with (security_invoker = true) as
select
  ai_angle, ai_hook_type, ai_concept,
  count(*)                                        as creatives,
  count(distinct page_id)                         as brands,
  count(*) filter (where is_winning)              as winning,
  count(*) filter (where is_active)               as active,
  round(avg(win_score))::int                      as avg_score,
  max(days_running)                               as max_days,
  array_agg(distinct brand_name)                  as brand_names,
  (array_agg(creative_key order by win_score desc))[1:6] as top_creatives
from public.creatives
where ai is not null and ai_angle is not null
group by ai_angle, ai_hook_type, ai_concept
order by brands desc, winning desc, avg_score desc;

-- 7) Read access for the dashboard (publishable key, read only) -------------
grant select on public.creatives, public.ads_scored, public.brand_weekly, public.formulas to anon, authenticated;

-- 8) Keep-alive helper (Supabase Free pauses projects after 7 idle days) ----
create or replace function public.ping() returns timestamptz
language sql stable as $$ select now() $$;
grant execute on function public.ping() to anon, authenticated;
