# Sistema operativo de memoria del asistente

**Proyecto:** `scraper-normalizador-cloud-test`  
**Supabase:** `paxfgswmfaozapgwojgn`  
**Memoria:** `assistant_memory.records` (esquema privado, append-only)  
**Objetivo:** retomar trabajo con una carga compacta de contexto y mantener una sincronización continua entre lo que se descubre, lo que se hace y lo que queda pendiente.

## 1. Qué resuelve y qué no

El sistema separa tres responsabilidades:

- **Registro de hechos:** `assistant_memory.records` conserva el historial append-only. No se edita ni se borra; una nueva conclusión enlaza la anterior con `supersedes_id`.
- **Recuperación rápida:** `assistant_memory.bootstrap_context(project_key, recent_limit, work_limit)` devuelve snapshot, última sesión, objetivo activo, trabajo abierto, decisiones y actividad reciente en un JSON compacto.
- **Escritura normalizada:** `assistant_memory.append_record(...)` valida los campos y añade un registro sin modificar el historial.

Esto reduce la reconstrucción innecesaria, pero no crea una memoria omnisciente ni un disparador autónomo dentro de ChatGPT. En cada nueva sesión o tarea, el asistente debe ejecutar el bootstrap mediante la conexión disponible; después de cada hito debe escribir el checkpoint. Las instrucciones de `AGENTS.md` convierten este intercambio en requisito para el trabajo del repositorio.

La memoria contiene resúmenes técnicos verificables, no pensamientos privados literales. Los datos sensibles de acceso y los secretos nunca se almacenan.

## 2. Arranque: una sola consulta

Primero leer `AGENTS.md` y `docs/CONTINUIDAD_MEMORIA.md`. Luego ejecutar:

```sql
select assistant_memory.bootstrap_context('scraper-normalizador-cloud-test', 12, 20);
```

El resultado tiene estas claves:

| Clave | Uso |
|---|---|
| `latest_snapshot` | Estado operativo que manda: foco, rama/commit, estado demostrado, bloqueos y próximo paso. |
| `latest_session_summary` | Qué se hizo en la última sesión y qué quedó sin terminar. |
| `active_objective` | Objetivo principal vigente. |
| `open_work` | Última versión conocida de tareas, problemas, hipótesis, validaciones y avances no cerrados. |
| `active_decisions` | Decisiones vigentes que condicionan el trabajo. |
| `recent_activity` | Últimos eventos vigentes para detectar cambios recientes; los registros con un sucesor (`supersedes_id`) se excluyen de esta vista, pero siguen guardados en el historial. |

**Regla anti-reconstrucción:** si el snapshot es reciente y coincide con GitHub/Supabase en los puntos que afectan al próximo paso, continuar desde `next_action`. No releer todo el repo, no reabrir auditorías ya cerradas y no repetir búsquedas de contexto por costumbre. Verificar solo los datos volátiles que cambian la decisión (rama actual, PR, workflow activo, tablas o contadores relevantes).

**Fallback:** si falla la función, ejecutar la consulta de arranque de `AGENTS.md`, dejar constancia del fallo y repararlo como tarea de continuidad.

## 3. Cuándo guardar memoria

La memoria se actualiza cuando cambia el conocimiento útil para una sesión futura, no por cada mensaje.

| Evento | Tipo de registro | Qué incluir |
|---|---|---|
| Se confirma una causa raíz | `root_cause` | Síntoma, causa probada, evidencia, alcance y casos que la refutan. |
| Se toma una decisión técnica | `decision` | Decisión, alternativas descartadas y razón. |
| Aparece un riesgo o fallo nuevo | `issue` | Impacto, evidencia, prioridad, estado y mitigación. |
| Hay una explicación aún no verificada | `hypothesis` | Predicción, evidencia a favor/en contra y prueba que la distingue. |
| Se implementa un cambio | `progress` o `validation` | Archivos, commit/PR, alcance y regresiones cubiertas. |
| Se ejecutan tests o workflows | `validation` | Run ID/número, SHA, conclusión, artefactos, qué prueba y qué no prueba. |
| Se abre, cambia o cierra trabajo | `task` | Estado nuevo, prioridad, criterio de aceptación y vínculo con el anterior. |
| Cambia el objetivo o la hoja de ruta | `objective` | Objetivo vigente y condiciones medibles de aceptación. |
| Se completa un bloque de trabajo | `session_summary` | Qué se hizo, qué se demostró, qué no y próximo paso. |
| Se entrega o pausa el trabajo | `project_snapshot` | Imagen compacta del estado para el siguiente arranque. |

### Puntos de control obligatorios

1. **Después del diagnóstico:** guardar la causa raíz/hipótesis y el dato exacto que falta.
2. **Después de modificar:** guardar commit o PR, archivos afectados y propósito.
3. **Después de probar:** guardar resultados reales, incluyendo fallos y límites.
4. **Después de desplegar o correr producción:** guardar run ID, métricas, lectura posterior y conclusión prudente.
5. **Antes de detenerse o entregar:** escribir `session_summary` y actualizar `project_snapshot`.

No hace falta una escritura si solo se leyó información ya conocida y no cambió el plan ni el estado. Sí hace falta cuando una búsqueda revela una condición que cambia la siguiente acción.

## 4. Cómo escribir: formato de los registros

Usar `assistant_memory.append_record` para mantener una única vía de escritura:

```sql
select assistant_memory.append_record(
  p_project_key => 'scraper-normalizador-cloud-test',
  p_record_type => 'validation',
  p_title => 'Validación — <componente o cambio>',
  p_summary => '<resultado breve>',
  p_content_text => '<detalle verificable y límites>',
  p_details => jsonb_build_object(
    'commit', '<sha>',
    'pr', 0,
    'workflow_run_id', '<id>',
    'tests_passed', jsonb_build_array(),
    'tests_failed', jsonb_build_array(),
    'verified', jsonb_build_array(),
    'not_verified', jsonb_build_array(),
    'next_action', '<siguiente paso concreto>'
  ),
  p_status => 'needs_verification',
  p_priority => 1::smallint,
  p_confidence => 'observed',
  p_source_type => 'github',
  p_source_ref => '<url o ID de evidencia>',
  p_tags => array['validation', 'continuity']
);
```

Confianza epistemológica:

- `confirmed`: corroborado con prueba reproducible, consulta o evidencia inequívoca.
- `observed`: observado en logs, snapshot o estado remoto, pero no necesariamente explicado causalmente.
- `inferred`: conclusión derivada de evidencia incompleta; exponer la inferencia.
- `hypothesis`: explicación por probar.
- `unverified`: sin validación suficiente.

Estados de trabajo admitidos por la tabla: `active`, `pending`, `in_progress`, `blocked`, `done`, `needs_verification`, `superseded`, `archived` y `observed`.

## 5. Cómo mantener pendientes sin borrar historia

La tabla es append-only. Para cambiar el estado de una tarea:

1. Recuperar su registro más reciente por `record_type + title`.
2. Insertar un nuevo registro con el estado actual.
3. Pasar el UUID anterior en `p_supersedes_id`.
4. No emitir UPDATE/DELETE ni duplicar una tarea con títulos distintos por una corrección menor.

El bootstrap selecciona el último registro por tipo y título y devuelve solo los estados abiertos. Los registros históricos se conservan para saber qué se decidió y por qué.

Títulos estables sugeridos:
- `P1 — Primera escritura y reconciliación productiva del ledger`
- `P1 — Promoción de patrones solo desde intentos COMPLETE`
- `P1 — Auditoría controlada de scrapers históricos`

Un pendiente se cierra solo cuando su criterio de aceptación está respaldado por evidencia. Un PR integrado o CI verde no acredita por sí solo un resultado de producción.

## 6. Snapshot: el paquete de reanudación

El último `project_snapshot` es el paquete que debe permitir continuar sin reanalizar el proyecto. Mantenerlo breve y operacional, con estas claves sugeridas dentro de `details`:

```json
{
  "mission": "Objetivo estable del proyecto",
  "active_focus": "Bloque de trabajo en curso",
  "next_action": "Una acción concreta, ejecutable y priorizada",
  "repository": {
    "default_branch": "main",
    "main_sha": "commit actual comprobado",
    "working_branch": "rama de trabajo",
    "pull_request": "URL o null"
  },
  "production": {
    "last_run_id": "ID comprobado o null",
    "last_run_status": "estado comprobado",
    "last_verified_metrics": {}
  },
  "verified_facts": [],
  "not_verified": [],
  "blockers": [],
  "decisions_to_preserve": [],
  "do_not_repeat": [],
  "updated_at_utc": "timestamp ISO-8601"
}
```

El snapshot no reemplaza los registros de evidencia; los resume y apunta a ellos. Reemplazarlo insertando otro snapshot nuevo. El registro anterior no se borra.

## 7. Protocolo de cierre de sesión

Antes de entregar el trabajo, persistir dos entradas:

**A. `session_summary`**
- qué archivos, PRs, workflows y datos se inspeccionaron;
- qué cambios se realizaron;
- qué pruebas pasaron/fallaron;
- qué quedó demostrado y qué no;
- errores encontrados durante el propio proceso;
- próximo paso concreto y sus dependencias.

**B. `project_snapshot`**
- objetivo estable;
- foco actual;
- SHA de `main` y rama de trabajo;
- PR/run activo;
- tareas abiertas más prioritarias;
- decisiones que no deben rediscutirse;
- próximo paso.

Después, ejecutar de nuevo el bootstrap para comprobar que ambos registros se leen correctamente. Si la escritura falla, no declarar la memoria actualizada: incluirlo como bloqueo de continuidad.

## 8. Protección de datos y separación de responsabilidades

- `assistant_memory.records` es la memoria operativa del desarrollo y las conversaciones.
- `public.pipeline_estado` conserva la memoria evolutiva que utiliza el motor de scrapers. No se reemplaza ni se sobrescribe desde esta rutina.
- `public.scraper_attempts` conserva los intentos y resultados de ejecución. No es un sustituto de la memoria de decisiones.
- No guardar claves API, PAT, tokens, contraseñas, datos personales ni cadenas completas de entorno.
- No guardar logs masivos; usar referencias a GitHub Actions y extractos mínimos.
- No guardar razonamiento privado literal. Guardar conclusiones y fundamentos verificables.

## 9. Seguridad y despliegue

Las funciones viven en el esquema privado `assistant_memory`. La migración revoca ejecución de `PUBLIC`, `anon` y `authenticated`, y la concede a `service_role`. El esquema sigue fuera de los esquemas expuestos de la Data API. Mantener la service-role key únicamente en backend/CI; nunca usarla desde frontend ni escribirla en memoria.

Migración: `supabase/migrations/20261226100000_assistant_memory_bootstrap_continuity.sql`.

Pruebas de seguridad realizadas sobre producción:
- `bootstrap_context` devuelve un objeto JSON.
- `service_role` puede ejecutar bootstrap.
- `anon` no puede ejecutar bootstrap.
- `authenticated` no puede ejecutar `append_record`.

La función es genérica y acepta distintos `project_key`; el protocolo de este repositorio utiliza `scraper-normalizador-cloud-test`.


### Corrección de registros supersedidos

La vista `recent_activity` omite cualquier fila que tenga un registro posterior que la referencie mediante `supersedes_id`. Los hechos anteriores permanecen en la tabla, pero el paquete de reanudación no presenta como vigente una tarea reemplazada.

Migración adicional: `supabase/migrations/20261226101500_assistant_memory_hide_superseded_activity.sql`.
