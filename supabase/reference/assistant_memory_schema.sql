-- Reference baseline for the assistant's private, append-only project memory.
-- This file documents the live schema. It is NOT a tracked Supabase migration.
-- When a Supabase CLI environment is available, generate a proper migration from
-- the live schema using the supported Supabase migration workflow.
-- Do not expose this schema through the Data API.

create schema if not exists assistant_memory;

revoke all on schema assistant_memory from public, anon, authenticated;
grant usage on schema assistant_memory to service_role;

create table if not exists assistant_memory.records (
  id uuid primary key default gen_random_uuid(),
  project_key text not null,
  record_type text not null
    check (record_type in (
      'project_snapshot','architecture','decision','objective','progress',
      'task','issue','root_cause','hypothesis','learning','validation',
      'session_summary','source_snapshot','reference','metric'
    )),
  title text not null,
  summary text not null default '',
  content_text text,
  details jsonb not null default '{}'::jsonb
    check (jsonb_typeof(details) = 'object'),
  status text
    check (status is null or status in (
      'active','pending','in_progress','blocked','done',
      'needs_verification','superseded','archived','observed'
    )),
  priority smallint check (priority is null or priority between 1 and 5),
  confidence text not null default 'observed'
    check (confidence in ('confirmed','observed','inferred','hypothesis','unverified')),
  source_type text,
  source_ref text,
  source_name text,
  tags text[] not null default '{}',
  session_key text,
  supersedes_id uuid references assistant_memory.records(id) on delete restrict,
  occurred_at timestamptz,
  created_at timestamptz not null default now(),
  search_vector tsvector generated always as (
    setweight(to_tsvector('spanish'::regconfig, coalesce(title, '')), 'A') ||
    setweight(to_tsvector('spanish'::regconfig, coalesce(summary, '')), 'B') ||
    setweight(to_tsvector('spanish'::regconfig, coalesce(content_text, '')), 'C')
  ) stored
);

comment on schema assistant_memory is
  'Memoria operativa privada y persistente del asistente para continuidad del proyecto. No exponer mediante Data API.';
comment on table assistant_memory.records is
  'Historial append-only de contexto, decisiones, avances, tareas, problemas, hipótesis, validaciones y fuentes. Las correcciones deben agregarse como nuevos registros y enlazarse con supersedes_id.';
comment on column assistant_memory.records.confidence is
  'Nivel epistemológico: confirmed=verificado; observed=observado; inferred=inferido; hypothesis=hipótesis; unverified=no verificado.';
comment on column assistant_memory.records.details is
  'Metadatos estructurados JSONB: métricas, archivos, commits, workflows, pruebas y demás evidencia asociada.';

create index if not exists assistant_memory_records_project_time_idx
  on assistant_memory.records (project_key, created_at desc);
create index if not exists assistant_memory_records_type_time_idx
  on assistant_memory.records (project_key, record_type, created_at desc);
create index if not exists assistant_memory_records_tags_idx
  on assistant_memory.records using gin (tags);
create index if not exists assistant_memory_records_search_idx
  on assistant_memory.records using gin (search_vector);
create index if not exists assistant_memory_records_details_idx
  on assistant_memory.records using gin (details jsonb_path_ops);
create index if not exists assistant_memory_records_supersedes_idx
  on assistant_memory.records (supersedes_id) where supersedes_id is not null;

alter table assistant_memory.records enable row level security;
revoke all on table assistant_memory.records from public, anon, authenticated;
revoke all on table assistant_memory.records from service_role;
grant select, insert on table assistant_memory.records to service_role;

create or replace function assistant_memory.prevent_record_mutation()
returns trigger
language plpgsql
set search_path = assistant_memory, pg_temp
as $$
begin
  raise exception 'assistant_memory.records is append-only; insert a superseding record instead';
end;
$$;

revoke all on function assistant_memory.prevent_record_mutation() from public, anon, authenticated, service_role;

drop trigger if exists assistant_memory_records_append_only on assistant_memory.records;
create trigger assistant_memory_records_append_only
before update or delete on assistant_memory.records
for each row execute function assistant_memory.prevent_record_mutation();
