-- Persistent per-attempt telemetry for the autonomous scraper generator.
-- Applied to project paxfgswmfaozapgwojgn on 2026-12-26.
-- service_role only; never expose this table to anon/authenticated.

create table if not exists public.scraper_attempts (
  attempt_id text primary key,
  run_id text not null default '',
  domain_name text not null,
  script_name text not null default '',
  scraper_sha256 text,
  started_at timestamptz,
  finished_at timestamptz,
  status text not null check (status in ('running','completed','failed','interrupted','unknown')),
  exit_code integer,
  duration_seconds double precision check (duration_seconds is null or duration_seconds >= 0),
  http_requests integer not null default 0 check (http_requests >= 0),
  http_2xx integer not null default 0 check (http_2xx >= 0),
  http_4xx integer not null default 0 check (http_4xx >= 0),
  http_5xx integer not null default 0 check (http_5xx >= 0),
  http_exceptions integer not null default 0 check (http_exceptions >= 0),
  html_responses integer not null default 0 check (html_responses >= 0),
  product_candidates integer not null default 0 check (product_candidates >= 0),
  sqlite_rows_delta bigint check (sqlite_rows_delta is null or sqlite_rows_delta >= 0),
  urls_delta bigint check (urls_delta is null or urls_delta >= 0),
  products_ingest_valid bigint check (products_ingest_valid is null or products_ingest_valid >= 0),
  products_catalog_valid bigint check (products_catalog_valid is null or products_catalog_valid >= 0),
  products_ingest_rejected bigint check (products_ingest_rejected is null or products_ingest_rejected >= 0),
  rows_evaluated bigint check (rows_evaluated is null or rows_evaluated >= 0),
  db_key text,
  rowid_start bigint,
  rowid_end bigint,
  products_updated_confirmed bigint,
  products_existing_no_change bigint,
  products_quality_rejected bigint,
  products_market_review bigint,
  products_out_of_market bigint,
  products_sync_errors bigint,
  sync_status text not null default 'PENDING'
    check (sync_status in ('PENDING','PARTIAL','COMPLETE','UNATTRIBUTED')),
  sync_completed_at timestamptz,
  sync_error_text text,
  quality_measurement text not null default 'UNKNOWN'
    check (quality_measurement in ('KNOWN_POSITIVE','KNOWN_ZERO','UNKNOWN')),
  new_unique_ean_confirmed bigint check (new_unique_ean_confirmed is null or new_unique_ean_confirmed >= 0),
  quality_metrics jsonb not null default '{}'::jsonb check (jsonb_typeof(quality_metrics) = 'object'),
  http_metrics jsonb not null default '{}'::jsonb check (jsonb_typeof(http_metrics) = 'object'),
  error_text text,
  updated_at timestamptz not null default now()
);

create index if not exists scraper_attempts_run_started_idx
  on public.scraper_attempts (run_id, started_at desc);
create index if not exists scraper_attempts_domain_started_idx
  on public.scraper_attempts (domain_name, started_at desc);
create index if not exists scraper_attempts_quality_started_idx
  on public.scraper_attempts (quality_measurement, started_at desc);
create index if not exists scraper_attempts_db_rowid_idx
  on public.scraper_attempts (db_key, rowid_start, rowid_end)
  where db_key is not null and rowid_start is not null and rowid_end is not null;

alter table public.scraper_attempts enable row level security;
revoke all on table public.scraper_attempts from public, anon, authenticated;
grant select, insert, update on table public.scraper_attempts to service_role;

comment on table public.scraper_attempts is
  'Append-by-attempt telemetry for autonomous scraper generation/runtime. Raw SQLite deltas and validated ingestion metrics are deliberately separate; new_unique_ean_confirmed remains NULL until sync can be attributed to an attempt.';
