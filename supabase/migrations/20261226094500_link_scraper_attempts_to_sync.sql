-- Add attempt-to-Supabase-sync attribution to the scraper attempt ledger.
-- This is safe for projects where the initial ledger migration was already applied.

alter table public.scraper_attempts
  add column if not exists db_key text,
  add column if not exists rowid_start bigint,
  add column if not exists rowid_end bigint,
  add column if not exists products_updated_confirmed bigint,
  add column if not exists products_existing_no_change bigint,
  add column if not exists products_quality_rejected bigint,
  add column if not exists products_market_review bigint,
  add column if not exists products_out_of_market bigint,
  add column if not exists products_sync_errors bigint,
  add column if not exists sync_status text not null default 'PENDING'
    check (sync_status in ('PENDING','PARTIAL','COMPLETE','UNATTRIBUTED')),
  add column if not exists sync_completed_at timestamptz;

create index if not exists scraper_attempts_db_rowid_idx
  on public.scraper_attempts (db_key, rowid_start, rowid_end)
  where db_key is not null and rowid_start is not null and rowid_end is not null;

comment on column public.scraper_attempts.new_unique_ean_confirmed is
  'Count of distinct EANs whose NUEVO status was persisted and read back from Supabase for this attempt rowid range. Only final when sync_status=COMPLETE.';

alter table public.scraper_attempts
  add column if not exists sync_error_text text;
