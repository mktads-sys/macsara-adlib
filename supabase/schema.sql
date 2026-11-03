-- =====================================================================
-- Macsara Ad Library — Supabase schema (Phase 1)
-- Run this whole file once in: Supabase Dashboard > SQL Editor > New query
-- =====================================================================

-- 1) BRANDS: the competitors you track ---------------------------------
create table if not exists public.brands (
  id          bigserial primary key,
  name        text not null,
  page_id     text not null unique,          -- Facebook Page ID (numbers only)
  website     text,
  tier        text default 'direct',         -- direct | aspirational | adjacent
  notes       text,
  active      boolean not null default true, -- false = stop scanning
  created_at  timestamptz not null default now()
);

-- 2) ADS: one row per ad, kept forever (even after the ad stops) -------
create table if not exists public.ads (
  ad_archive_id    text primary key,
  page_id          text references public.brands(page_id) on update cascade,
  page_name        text,
  collation_id     text,
  collation_count  int,                     -- number of variants Meta groups together
  is_active        boolean,
  start_date       date,
  end_date         date,                    -- null while still running
  first_seen       timestamptz not null default now(),
  last_seen        timestamptz not null default now(),
  display_format   text,                    -- IMAGE | VIDEO | DCO | CAROUSEL ...
  media_type       text,                    -- image | video | carousel | text
  body             text,
  title            text,
  caption          text,
  cta_text         text,
  link_url         text,
  platforms        text[],
  media_urls       jsonb,                   -- original fbcdn URLs (they expire!)
  stored_media     jsonb,                   -- paths inside Supabase Storage bucket
  thumbnail_path   text,
  ad_library_url   text,
  raw              jsonb,                   -- full scraper record, for later use
  ai               jsonb,                   -- Phase 2: AI decode result
  ai_decoded_at    timestamptz
);

create index if not exists ads_page_id_idx    on public.ads (page_id);
create index if not exists ads_is_active_idx  on public.ads (is_active);
create index if not exists ads_start_date_idx on public.ads (start_date);
create index if not exists ads_collation_idx  on public.ads (collation_id);

-- 3) AD_SNAPSHOTS: weekly history (status + variant count per scan) ---
create table if not exists public.ad_snapshots (
  ad_archive_id    text references public.ads(ad_archive_id) on delete cascade,
  scan_date        date not null default current_date,
  is_active        boolean,
  collation_count  int,
  primary key (ad_archive_id, scan_date)
);

-- 4) SCAN_RUNS: log of each sync run ----------------------------------
create table if not exists public.scan_runs (
  id           bigserial primary key,
  started_at   timestamptz not null default now(),
  finished_at  timestamptz,
  mode         text,
  brands       int,
  ads_seen     int,
  ads_new      int,
  ads_stopped  int,
  media_saved  int,
  status       text,
  error        text
);

-- 5) VIEW ads_scored: days running + winning score --------------------
-- Score (0-100):
--   60 pts  days running (caps at 180 days)
--   30 pts  number of variants (caps at 10)
--   10 pts  still active
-- is_winning = running >= 30 days AND (>= 2 variants OR still active)
create or replace view public.ads_scored as
select
  a.*,
  b.name as brand_name,
  b.tier as brand_tier,
  greatest(0, coalesce(a.end_date, current_date) - a.start_date) as days_running,
  round(
      least(greatest(0, coalesce(a.end_date, current_date) - a.start_date), 180) / 180.0 * 60
    + least(coalesce(a.collation_count, 1), 10) / 10.0 * 30
    + case when a.is_active then 10 else 0 end
  )::int as win_score,
  (
    greatest(0, coalesce(a.end_date, current_date) - a.start_date) >= 30
    and (coalesce(a.collation_count, 1) >= 2 or a.is_active)
  ) as is_winning,
  (a.first_seen >= now() - interval '7 days') as is_new_this_week
from public.ads a
left join public.brands b on b.page_id = a.page_id;

-- 6) VIEW brand_weekly: quick competitor summary ----------------------
create or replace view public.brand_weekly as
select
  b.name,
  b.page_id,
  count(*) filter (where a.is_active)                                     as active_ads,
  count(*) filter (where a.first_seen >= now() - interval '7 days')       as new_ads_7d,
  count(*) filter (where a.end_date >= current_date - 7)                  as stopped_ads_7d,
  count(*)                                                                as total_ads_archived
from public.brands b
left join public.ads a on a.page_id = b.page_id
group by b.name, b.page_id
order by new_ads_7d desc;

-- 7) STORAGE bucket for images / videos -------------------------------
insert into storage.buckets (id, name, public)
values ('ad-media', 'ad-media', true)
on conflict (id) do nothing;

-- 8) SECURITY: internal tool -> lock tables, script uses service_role key
alter table public.brands       enable row level security;
alter table public.ads          enable row level security;
alter table public.ad_snapshots enable row level security;
alter table public.scan_runs    enable row level security;
-- (No policies = only the service_role key can read/write. Phase 3 dashboard
--  will add a login-based read policy.)
