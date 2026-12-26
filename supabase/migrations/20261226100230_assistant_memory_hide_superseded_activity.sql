-- Remove superseded historical rows from the bootstrap's recent_activity view.
-- The append-only records themselves remain untouched.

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
        select r.*
        from assistant_memory.records as r
        where r.project_key = p_project_key
          and r.status is distinct from 'superseded'
          and not exists (
              select 1 from assistant_memory.records as replacement
              where replacement.supersedes_id = r.id
          )
        order by r.created_at desc, r.id desc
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

revoke all on function assistant_memory.bootstrap_context(text, integer, integer) from public, anon, authenticated;
grant execute on function assistant_memory.bootstrap_context(text, integer, integer) to service_role;

comment on function assistant_memory.bootstrap_context(text, integer, integer)
is 'Returns compact current context; excludes records superseded by a later append from recent activity.';
