-- =====================================================================
-- Dashboard read access (run once in Supabase SQL Editor)
-- Lets the dashboard READ ads with the publishable key (sb_publishable_...).
-- Nobody can insert / update / delete with that key: only SELECT policies exist.
-- Writes still need the secret key (sync_ads.py).
-- =====================================================================

-- Views must respect the RLS policies of the tables underneath
alter view public.ads_scored   set (security_invoker = true);
alter view public.brand_weekly set (security_invoker = true);

-- Read-only policies
drop policy if exists "dashboard read brands"    on public.brands;
drop policy if exists "dashboard read ads"       on public.ads;
drop policy if exists "dashboard read snapshots" on public.ad_snapshots;

create policy "dashboard read brands"    on public.brands       for select to anon, authenticated using (true);
create policy "dashboard read ads"       on public.ads          for select to anon, authenticated using (true);
create policy "dashboard read snapshots" on public.ad_snapshots for select to anon, authenticated using (true);

-- Make sure the API roles can see the tables and views (read only)
grant usage  on schema public to anon, authenticated;
grant select on public.brands, public.ads, public.ad_snapshots,
                public.ads_scored, public.brand_weekly to anon, authenticated;

-- scan_runs stays private (no policy).
