-- Add your competitors here, then run in Supabase SQL Editor.
-- page_id = numbers only. How to find it: see README, step 3.
-- Replace the placeholder IDs below (0000...) with real ones before running.

insert into public.brands (name, page_id, website, tier) values
  ('Bellami Hair',     '000000000000001', 'bellamihair.com',     'aspirational'),
  ('Luxy Hair',        '000000000000002', 'luxyhair.com',        'direct'),
  ('Glam Seamless',    '000000000000003', 'glamseamless.com',    'direct'),
  ('ZALA Hair',        '000000000000004', 'zalahair.com',        'direct'),
  ('Irresistible Me',  '000000000000005', 'irresistibleme.com',  'direct')
on conflict (page_id) do update
  set name = excluded.name, website = excluded.website, tier = excluded.tier;

-- Pause a brand without deleting its history:
-- update public.brands set active = false where name = 'ZALA Hair';
