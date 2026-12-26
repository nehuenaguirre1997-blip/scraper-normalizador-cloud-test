# Instrucciones para agentes que trabajen en este repositorio

Antes de analizar, modificar o fusionar código, leer `docs/CONTINUIDAD_MEMORIA.md` y recuperar el contexto vigente desde Supabase:

- Proyecto: `paxfgswmfaozapgwojgn`
- Esquema privado: `assistant_memory`
- Tabla: `assistant_memory.records`
- `project_key`: `scraper-normalizador-cloud-test`

Consultar objetivos, tareas pendientes/bloqueadas, problemas abiertos, hipótesis, decisiones y validaciones recientes. Contrastar la memoria con el estado vivo de GitHub y Supabase; no tratar snapshots antiguos como estado actual.

Reglas obligatorias:

1. Priorizar causas raíz y mejoras generalizadas del generador, clasificador, validador, runtime, sincronizador, auditor y supervisor.
2. Usar scrapers individuales y HTML real como fixtures de regresión; evitar convertirlos en una colección de parches específicos.
3. No confundir URLs visitadas, filas SQLite, `Guardadas`, `PROCESSED`, observaciones procesadas o cero pendientes con productos nuevos confirmados.
4. Medir el crecimiento mediante EAN únicos validados y confirmados en `public.productos`.
5. No fusionar PRs automáticas de Cerebro sin inspeccionar diff, commit base/cabeza, pruebas y posible regresión en aislamiento de mercados.
6. Toda corrección generalizada debe incorporar pruebas de regresión y evidencia de comportamiento.
7. No debilitar validaciones para maquillar métricas ni reescribir aserciones de tests sin justificar el contrato correcto.
8. Mantener separadas la memoria evolutiva del scraper (`public.pipeline_estado`) y la memoria operativa del desarrollo (`assistant_memory.records`).
9. Al terminar cada trabajo, insertar nuevos registros append-only en Supabase con cambios, pruebas, resultados, límites y próximo paso.
10. Los estados automáticos `saltados` y `scrapers_cuarentena` deben conservar motivo, fecha y versión del motor; solo revalidarlos con evidencia nueva/cambio compartido, límites por workflow y clasificación AR. `descartados_triaje` permanece separado y no debe reabrirse automáticamente.
11. No guardar secretos ni pensamientos privados literales. Guardar decisiones y resúmenes técnicos verificables.

La fuente de continuidad no es el historial del chat: es el repositorio más el registro persistente de Supabase.