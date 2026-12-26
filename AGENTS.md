# Instrucciones para agentes que trabajen en este repositorio

## Continuidad de trabajo: arranque obligatorio

Antes de analizar, modificar, probar o fusionar código, leer `docs/CONTINUIDAD_MEMORIA.md` y `docs/ASISTENTE_MEMORIA_OPERATIVA.md`. Después, recuperar el contexto vigente con **una única llamada de bootstrap** a Supabase:

```sql
select assistant_memory.bootstrap_context('scraper-normalizador-cloud-test', 12, 20);
```

- Proyecto Supabase: `paxfgswmfaozapgwojgn`
- Esquema privado: `assistant_memory`
- Registro append-only: `assistant_memory.records`
- `project_key`: `scraper-normalizador-cloud-test`

Usar primero `latest_snapshot`, `latest_session_summary`, `active_objective`, `open_work`, `active_decisions` y `recent_activity`. La memoria es el punto de partida: **no volver a ejecutar una auditoría general ni releer grandes partes del repositorio para reconstruir contexto que ya esté registrado y vigente**. Inspeccionar únicamente los archivos, PRs, runs o consultas necesarios para el próximo paso, o para comprobar un dato que esté vencido, incompleto o contradicho.

Si la función de bootstrap falla, registrar el error como bloqueo de continuidad y utilizar la consulta de arranque detallada de este documento como fallback. No fingir que se leyó el contexto.

## Memoria: intercambio obligatorio

La continuidad no consiste solo en leer. Se debe escribir información nueva en Supabase en cada hito relevante y al cerrar cada sesión:

1. Tras confirmar una causa raíz, decisión, riesgo o nueva dependencia, insertar un registro con evidencia y nivel de confianza.
2. Tras modificar código, migración, configuración o workflow, insertar el cambio con commit/PR y alcance.
3. Tras ejecutar pruebas, CI, workflow o consulta productiva, registrar resultado exacto, alcance y límites. Un CI verde no equivale a validación productiva.
4. Tras resolver, bloquear o cambiar prioridad de una tarea, insertar un nuevo estado enlazado al registro anterior mediante `supersedes_id`; no actualizar ni borrar historia.
5. En cada entrega o pausa, insertar un `session_summary` y un `project_snapshot` con estado, evidencias, pendientes y **un próximo paso concreto**.

Usar la función de escritura:

```sql
select assistant_memory.append_record(
  p_project_key => 'scraper-normalizador-cloud-test',
  p_record_type => 'session_summary',
  p_title => 'Resumen de sesión — <tema>',
  p_summary => '<resultado en una o dos frases>',
  p_content_text => '<qué se inspeccionó, cambió, probó y qué quedó pendiente>',
  p_details => jsonb_build_object(
    'changes', jsonb_build_array(),
    'tests', jsonb_build_array(),
    'verified', jsonb_build_array(),
    'not_verified', jsonb_build_array(),
    'next_action', '<paso siguiente>'
  ),
  p_status => 'active',
  p_priority => 1::smallint,
  p_confidence => 'observed',
  p_source_type => 'github',
  p_source_ref => '<commit, PR o workflow>',
  p_tags => array['continuity', 'session']
);
```

La función también permite registrar `task`, `issue`, `root_cause`, `decision`, `hypothesis`, `validation`, `learning`, `progress`, `objective` y `project_snapshot`. Elegir el tipo correcto; no meter todo en un único resumen.

## Reglas de evidencia y confidencialidad

- Diferenciar `confirmed`, `observed`, `inferred`, `hypothesis` y `unverified`. No elevar una hipótesis a hecho.
- Guardar hechos, decisiones, criterios, cambios, resultados, referencias, límites y próximos pasos. No guardar razonamiento privado literal, secretos, claves, tokens ni contraseñas.
- Preferir métricas y extractos diagnósticos pequeños a logs completos. Guardar el enlace/ID del workflow o artefacto para recuperar el original.
- Cuando la evidencia posterior contradiga un registro, insertar una corrección enlazada con `supersedes_id`; no ocultar el historial.
- Un snapshot debe ser compacto y operativo: misión, foco actual, rama/commit, PR o workflow relevante, hechos demostrados, bloqueos, decisiones y próximo paso.
- No convertir cada mensaje o consulta exploratoria en memoria. Persistir cuando cambie el estado de conocimiento, el plan, el código, la evidencia o la siguiente acción.

## Principios de ingeniería del scraper

1. Priorizar causas raíz y mejoras generalizadas del generador, clasificador, validador, runtime, sincronizador, auditor y supervisor.
2. Usar scrapers individuales y HTML real como fixtures de regresión; evitar convertirlos en una colección de parches específicos.
3. No confundir URLs visitadas, filas SQLite, `Guardadas`, `PROCESSED`, observaciones procesadas o cero pendientes con productos nuevos confirmados.
4. Medir el crecimiento mediante EAN únicos validados y confirmados en `public.productos`.
5. No fusionar PRs automáticas de Cerebro sin inspeccionar diff, commit base/cabeza, pruebas y posible regresión en aislamiento de mercados.
6. Toda corrección generalizada debe incorporar pruebas de regresión y evidencia de comportamiento.
7. No debilitar validaciones para maquillar métricas ni reescribir aserciones de tests sin justificar el contrato correcto.
8. Mantener separadas la memoria evolutiva del scraper (`public.pipeline_estado`) y la memoria operativa del desarrollo (`assistant_memory.records`).

## Fallback si el bootstrap no está disponible

```sql
select id, record_type, title, summary, details, status, confidence,
       source_type, source_ref, created_at
from assistant_memory.records
where project_key = 'scraper-normalizador-cloud-test'
  and status in ('active','pending','in_progress','blocked','needs_verification','observed')
order by priority nulls last, created_at desc
limit 40;
```

La fuente de continuidad no es el historial del chat: es el repositorio más el registro persistente de Supabase. El procedimiento completo está en `docs/ASISTENTE_MEMORIA_OPERATIVA.md`.
