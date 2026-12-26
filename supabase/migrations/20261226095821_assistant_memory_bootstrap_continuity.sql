-- See docs/ASISTENTE_MEMORIA_OPERATIVA.md for the assistant continuity contract.
-- Additive RPC helpers over the existing private append-only assistant_memory.records table.

create or replace function assistant_memory.bootstrap_context(
    p_project_key text,
    p_recent_limit integer default 12,
    p_work_limit integer default 20
)
returns jsonb
language sql
stable
security definer
set search_path = pg_catalog, assistant_memory
as $function$
with latest_by_key as (
    select distinct on (r.record_type, r.title)
        r.id, r.record_type, r.title, r.summary, r.content_text, r.details,
        r.status, r.priority, r.confidence, r.source_type, r.source_ref,
        r.source_name, r.tags, r.supersedes_id, r.created_at, r.occurred_at
    from assistant_memory.records as r
    where r.project_key = p_project_key
    order by r.record_type, r.title, r.created_at desc, r.id desc
),
latest_snapshot as (
    select r.* from assistant_memory.records as r
    where r.project_key = p_project_key and r.record_type = 'project_snapshot'
    order by r.created_at desc, r.id desc limit 1
),
latest_session as (
    select r.* from assistant_memory.records as r
    where r.project_key = p_project_key and r.record_type = 'session_summary'
    order by r.created_at desc, r.id desc limit 1
),
active_objective as (
    select r.* from latest_by_key as r
    where r.record_type = 'objective'
      and r.status in ('active', 'in_progress', 'needs_verification')
    order by coalesce(r.priority, 5), r.created_at desc limit 1
),
open_work as (
    select coalesce(jsonb_agg(jsonb_build_object(
        'id', w.id, 'type', w.record_type, 'title', w.title, 'summary', w.summary,
        'status', w.status, 'priority', w.priority, 'confidence', w.confidence,
        'source_ref', w.source_ref, 'created_at', w.created_at, 'details', w.details
    ) order by coalesce(w.priority, 5), w.created_at desc), '[]'::jsonb) as items
    from (
        select * from latest_by_key
        where record_type in ('task', 'issue', 'hypothesis', 'validation', 'progress')
          and status in ('active', 'pending', 'in_progress', 'blocked', 'needs_verification', 'observed')
        order by coalesce(priority, 5), created_at desc
        limit greatest(1, least(coalesce(p_work_limit, 20), 30))
    ) as w
),
active_decisions as (
    select coalesce(jsonb_agg(jsonb_build_object(
        'id', d.id, 'title', d.title, 'summary', d.summary,
        'confidence', d.confidence, 'source_ref', d.source_ref, 'created_at', d.created_at
    ) order by d.created_at desc), '[]'::jsonb) as items
    from (
        select * from latest_by_key
        where record_type = 'decision'
          and status in ('active', 'in_progress', 'needs_verification', 'observed')
        order by created_at desc limit 10
    ) as d
),
recent_activity as (
    select coalesce(jsonb_agg(jsonb_build_object(
        'id', a.id, 'type', a.record_type, 'title', a.title, 'summary', a.summary,
        'status', a.status, 'confidence', a.confidence, 'source_ref', a.source_ref,
        'created_at', a.created_at
    ) order by a.created_at desc), '[]'::jsonb) as items
    from (
        select * from assistant_memory.records
        where project_key = p_project_key and status is distinct from 'superseded'
        order by created_at desc, id desc
        limit greatest(1, least(coalesce(p_recent_limit, 12), 20))
    ) as a
)
select jsonb_build_object(
    'project_key', p_project_key,
    'generated_at', now(),
    'latest_snapshot', (
        select jsonb_build_object(
            'id', s.id, 'title', s.title, 'summary', s.summary,
            'content_text', s.content_text, 'details', s.details,
            'status', s.status, 'confidence', s.confidence,
            'source_ref', s.source_ref, 'created_at', s.created_at
        ) from latest_snapshot as s
    ),
    'latest_session_summary', (
        select jsonb_build_object(
            'id', s.id, 'title', s.title, 'summary', s.summary,
            'content_text', s.content_text, 'details', s.details, 'created_at', s.created_at
        ) from latest_session as s
    ),
    'active_objective', (
        select jsonb_build_object(
            'id', o.id, 'title', o.title, 'summary', o.summary,
            'content_text', o.content_text, 'details', o.details,
            'status', o.status, 'priority', o.priority, 'confidence', o.confidence,
            'source_ref', o.source_ref, 'created_at', o.created_at
        ) from active_objective as o
    ),
    'open_work', (select items from open_work),
    'active_decisions', (select items from active_decisions),
    'recent_activity', (select items from recent_activity)
);
$function$;

create or replace function assistant_memory.append_record(
    p_project_key text,
    p_record_type text,
    p_title text,
    p_summary text default '',
    p_content_text text default null,
    p_details jsonb default '{}'::jsonb,
    p_status text default null,
    p_priority smallint default null,
    p_confidence text default 'observed',
    p_source_type text default null,
    p_source_ref text default null,
    p_source_name text default null,
    p_tags text[] default '{}'::text[],
    p_session_key text default null,
    p_supersedes_id uuid default null,
    p_occurred_at timestamptz default now()
)
returns uuid
language plpgsql
volatile
security definer
set search_path = pg_catalog, assistant_memory
as $function$
declare
    v_id uuid;
begin
    if nullif(btrim(p_project_key), '') is null then
        raise exception 'p_project_key is required';
    end if;
    if nullif(btrim(p_title), '') is null then
        raise exception 'p_title is required';
    end if;

    insert into assistant_memory.records (
        project_key, record_type, title, summary, content_text, details,
        status, priority, confidence, source_type, source_ref, source_name,
        tags, session_key, supersedes_id, occurred_at
    )
    values (
        p_project_key, p_record_type, p_title, coalesce(p_summary, ''),
        p_content_text, coalesce(p_details, '{}'::jsonb), p_status, p_priority,
        coalesce(p_confidence, 'observed'), p_source_type, p_source_ref,
        p_source_name, coalesce(p_tags, '{}'::text[]), p_session_key,
        p_supersedes_id, coalesce(p_occurred_at, now())
    )
    returning id into v_id;
    return v_id;
end;
$function$;

revoke all on function assistant_memory.bootstrap_context(text, integer, integer) from public, anon, authenticated;
revoke all on function assistant_memory.append_record(text, text, text, text, text, jsonb, text, smallint, text, text, text, text, text[], text, uuid, timestamptz) from public, anon, authenticated;
grant usage on schema assistant_memory to service_role;
grant execute on function assistant_memory.bootstrap_context(text, integer, integer) to service_role;
grant execute on function assistant_memory.append_record(text, text, text, text, text, jsonb, text, smallint, text, text, text, text, text[], text, uuid, timestamptz) to service_role;

comment on function assistant_memory.bootstrap_context(text, integer, integer)
is 'Returns a compact, current working context from the append-only assistant memory log.';
comment on function assistant_memory.append_record(text, text, text, text, text, jsonb, text, smallint, text, text, text, text, text[], text, uuid, timestamptz)
is 'Appends a structured, evidence-backed memory record without updating or deleting history.';
