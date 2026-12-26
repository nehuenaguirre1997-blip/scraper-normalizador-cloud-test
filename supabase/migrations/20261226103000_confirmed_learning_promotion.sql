-- Carry a provisional generation candidate through runtime attempts.
-- Only a production-complete attempt can be promoted into learned patterns.

alter table public.scraper_attempts
  add column if not exists learning_candidate_id text,
  add column if not exists platform text,
  add column if not exists strategy text,
  add column if not exists learning_candidate jsonb not null default '{}'::jsonb
    check (jsonb_typeof(learning_candidate) = 'object'),
  add column if not exists learning_status text not null default 'NO_CANDIDATE'
    check (learning_status in ('PENDING','PROMOTED','NO_GAIN','UNATTRIBUTED','NO_CANDIDATE')),
  add column if not exists learning_error_text text;

create index if not exists scraper_attempts_learning_pending_idx
  on public.scraper_attempts (sync_status, learning_status, sync_completed_at desc)
  where sync_status='COMPLETE' and learning_status='PENDING';
