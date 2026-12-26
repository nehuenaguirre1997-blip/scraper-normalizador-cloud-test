-- Align the learning-candidate lifecycle columns used by runtime telemetry.
-- The production table existed before these fields were represented in migrations;
-- IF NOT EXISTS keeps this safe on projects where the columns were applied manually.

alter table public.scraper_attempts
  add column if not exists learning_candidate_id text,
  add column if not exists platform text,
  add column if not exists strategy text,
  add column if not exists learning_candidate jsonb not null default '{}'::jsonb,
  add column if not exists learning_status text not null default 'NO_CANDIDATE',
  add column if not exists learning_error_text text;

do $$
begin
  if not exists (
    select 1 from pg_constraint
    where conrelid = 'public.scraper_attempts'::regclass
      and conname = 'scraper_attempts_learning_candidate_check'
  ) then
    alter table public.scraper_attempts
      add constraint scraper_attempts_learning_candidate_check
      check (jsonb_typeof(learning_candidate) = 'object');
  end if;

  if not exists (
    select 1 from pg_constraint
    where conrelid = 'public.scraper_attempts'::regclass
      and conname = 'scraper_attempts_learning_status_check'
  ) then
    alter table public.scraper_attempts
      add constraint scraper_attempts_learning_status_check
      check (learning_status in ('PENDING','PROMOTED','NO_GAIN','UNATTRIBUTED','NO_CANDIDATE'));
  end if;
end
$$;

create index if not exists scraper_attempts_learning_pending_idx
  on public.scraper_attempts (db_key, started_at desc)
  where learning_status = 'PENDING';
