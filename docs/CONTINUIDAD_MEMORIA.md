# Continuidad y memoria operativa del proyecto

**Repositorio:** `nehuenaguirre1997-blip/scraper-normalizador-cloud-test`  
**Proyecto Supabase:** `paxfgswmfaozapgwojgn`  
**Memoria persistente:** `assistant_memory.records`  
**Notebook de referencia:** [Memoria operativa en Supabase](https://supabase.com/dashboard/project/paxfgswmfaozapgwojgn/explorer/notebook/02329966-b031-40b8-bdb9-1f3c7bf8a027)

Este documento define cómo retomar el desarrollo sin depender del historial de una conversación. La base persistente es la fuente de continuidad; este archivo explica el procedimiento y los criterios técnicos.

## 1. Protocolo obligatorio al comenzar

Antes de diagnosticar o cambiar código:

1. Leer este archivo y las instrucciones de `AGENTS.md`.
2. Consultar `assistant_memory.records` para `project_key = 'scraper-normalizador-cloud-test'`.
3. Recuperar primero objetivos activos, tareas pendientes/bloqueadas, problemas abiertos, hipótesis sin verificar, decisiones y validaciones recientes.
4. Contrastar el snapshot guardado con el estado vivo de `main`, GitHub Actions, PR abiertas y Supabase. Nunca asumir que el estado de una sesión anterior sigue vigente.
5. Diferenciar los registros `confirmed`, `observed`, `inferred`, `hypothesis` y `unverified`. No elevar una hipótesis a hecho sin evidencia.

Consulta de arranque:

```sql
select id, record_type, title, summary, details, status, confidence,
       source_type, source_ref, created_at
from assistant_memory.records
where project_key = 'scraper-normalizador-cloud-test'
  and status in ('active','pending','in_progress','blocked','needs_verification','observed')
order by priority nulls last, created_at desc;
```

Para buscar por texto:

```sql
select id, record_type, title, summary, status, confidence, source_ref, created_at
from assistant_memory.records
where project_key = 'scraper-normalizador-cloud-test'
  and search_vector @@ websearch_to_tsquery('spanish', 'términos de búsqueda')
order by ts_rank(search_vector, websearch_to_tsquery('spanish', 'términos de búsqueda')) desc,
         created_at desc
limit 50;
```

## 2. Protocolo obligatorio al terminar

Registrar nuevos hechos mediante `INSERT`; nunca actualizar ni borrar historia. Cada registro relevante debe incluir:

- Tipo de registro, título y resumen claro.
- Estado y prioridad cuando corresponda.
- Nivel de confianza.
- Evidencia concreta: commit, PR, workflow, consulta SQL, artefacto o prueba.
- `details` JSONB con métricas y archivos importantes.
- `supersedes_id` cuando una nueva conclusión sustituya una anterior.

Al terminar una sesión, dejar al menos un `session_summary` con: qué se inspeccionó, qué se modificó, qué pruebas se ejecutaron, qué quedó demostrado, qué no se pudo demostrar y cuál es el próximo paso.

No guardar pensamientos privados literales. Guardar resúmenes técnicos accionables, decisiones, fundamentos, hipótesis diferenciadas, experimentos y evidencias. No persistir secretos, claves, tokens ni contraseñas.

## 3. Esquema y seguridad de la memoria

- Esquema PostgreSQL privado: `assistant_memory`.
- Tabla: `assistant_memory.records`.
- Clave estable: `scraper-normalizador-cloud-test`.
- RLS está habilitado.
- `anon` y `authenticated` no tienen USAGE del esquema ni privilegios sobre la tabla.
- `service_role` tiene únicamente SELECT e INSERT explícitos en la tabla y USAGE del esquema. Mantener esa clave solo en backend/CI; no exponerla en frontend, prompts, archivos, logs o repositorio.
- Un trigger bloquea UPDATE y DELETE. La historia es append-only.
- Índices: proyecto/fecha, tipo/fecha, tags, JSONB, búsqueda de texto en español y referencia `supersedes_id`.
- La prueba transaccional con `SET LOCAL ROLE service_role` confirmó lectura/escritura y fue revertida; el recuento de registros quedó en cinco.
- La tabla no está expuesta a la Data API. No agregar `assistant_memory` a los esquemas expuestos ni conceder acceso a `anon`/ `authenticated`.
- Referencia SQL versionada en el repositorio: `supabase/reference/assistant_memory_schema.sql` (baseline de referencia, no migración aplicada).

La creación inicial se ejecutó directamente en PostgreSQL y quedó verificada en la base, pero todavía debe convertirse en una migración versionada dentro del flujo de migraciones del repositorio antes de considerar el esquema totalmente reproducible en otros entornos.

## 4. Separación de memorias: no confundirlas

El pipeline ya posee memoria evolutiva propia dentro de `public.pipeline_estado`, con claves como:

- `memoria_patrones`
- `sensores_radiografia`
- `auditor_memoria_aprendizaje_v1`
- `cerebro_vigilancia_estado`
- `progreso_scrapers`

Esa memoria es utilizada por el código de scraping para adaptar generación, radiografía y supervisión. **No reemplazarla ni sobrescribirla con esta memoria conversacional.**

`assistant_memory.records` tiene otro propósito: recordar el contexto de ingeniería, acuerdos, arquitectura, decisiones, avances, pruebas, riesgos y próximos pasos entre sesiones del asistente y del equipo.

Ambas memorias pueden enlazarse mediante commit, workflow, archivo o identificador de ejecución, pero sus responsabilidades deben permanecer separadas.

## 5. Principio rector de ingeniería

Priorizar la mejora generalizada del sistema que descubre, clasifica, extrae, valida, persiste y supervisa scrapers. No convertir cada fallo de tienda en un parche permanente individual.

Procedimiento al investigar una tienda fallida:

1. Usar la tienda y su HTML/telemetría como caso reproducible.
2. Identificar qué componente compartido permitió el fallo.
3. Corregir descubrimiento, clasificador, contrato, extractor común, validador, runtime, persistencia, sincronizador, auditor o supervisor.
4. Añadir una prueba de regresión basada en la evidencia real.
5. Ejecutar pruebas relevantes y comprobar efectos adversos en otros patrones/plataformas.
6. Regenerar o reparar scrapers solo después de validar la mejora generalizada.

No relajar reglas de calidad para aumentar artificialmente métricas. No aceptar que el mero aumento de filas SQLite, URLs visitadas, `Guardadas`, `PROCESSED`, lotes enviados o cero pendientes equivalga a productos incorporados.

## 6. Definición de progreso real

Seguir cada artículo a través de etapas independientes:

`URL descubierta → ficha de producto clasificada → producto extraído → validación de calidad → SQLite → sincronización → confirmación en public.productos`.

La métrica principal es el delta de EAN únicos válidos confirmados en `public.productos`, medido antes y después de la ejecución. Separar explícitamente:

- Filas SQLite brutas.
- Productos con extracción válida.
- Rechazos por calidad y motivo.
- Observaciones en revisión/cuarentena.
- Errores de sincronización.
- Productos nuevos/actualizados/existentes en catálogo.
- EAN únicos efectivamente confirmados en Supabase.

La validación de Supabase debe consultar las claves persistidas en la tabla de destino; una respuesta exitosa del upsert no sustituye la lectura de confirmación.

## 7. Snapshot vivo inicial (25 de diciembre de 2026, aproximadamente 21:58 ART)

Este snapshot se guarda como evidencia histórica inicial, no como estado perpetuo:

### Supabase

- Proyecto activo: `paxfgswmfaozapgwojgn`, región `sa-east-1`, PostgreSQL 17.
- `public.productos`: 106.511 filas y 106.511 EAN distintos en la consulta realizada.
- `max(scraped_at)` de `public.productos`: 2026-12-25 22:39:59 UTC (19:39:59 ART). Esto indica que el timestamp más reciente del catálogo era anterior a la hora de la consulta; debe investigarse contra escrituras/upserts recientes antes de atribuir una causa.
- Estado persistente del pipeline se actualizó alrededor de 00:54–00:58 UTC del 26/12: `progreso_scrapers`, `urls_vtex_analisis`, `mapa_mercados_tiendas`, `sensores_radiografia`, `memoria_patrones` y `cerebro_vigilancia_estado`.
- La memoria evolutiva propia del scraper continúa escribiéndose; la clave `auditor_memoria_aprendizaje_v1` era más antigua (22:41 UTC del 25/12).

### GitHub

- `main` tenía como commit más reciente visible `4fa2b43c5a55b586b94888db4615c814a6243d3a` (2026-12-26 00:51 UTC), mensaje: actualización de URLs y estado persistente del extractor.
- El commit de auditoría de extremo a extremo de la PR #275 es `b5a99cc88200291ca0e299532341ece0f7f2c76f`; aparece en el historial de main.
- La rama `main` tiene varios commits automáticos posteriores que actualizan estado/URLs del buscador. No confundir esos cambios de estado con commits de código funcional.
- Había PRs automáticas abiertas y sin fusionar; entre ellas #276, #273, #272, #271, #270, #269 y varias anteriores. Hay propuestas repetidas sobre estancamiento, timeout y sincronización. Revisar cada diff, base, cabeza y pruebas; no fusionarlas en bloque.
- PR #276 modifica solo `core/supabase_sync.py`: agrega un loop que ejecuta `UPDATE public.productos SET auditado=false` para cada EAN de los `payloads` de observaciones. Esto podría volver a marcar productos principales como pendientes a partir de observaciones y debe revisarse contra el aislamiento de mercados y el flujo de auditoría antes de aceptar. Estaba abierta, sin fusionar y GitHub indicaba `mergeable=false`; su base era el commit anterior a las actualizaciones posteriores de main.
- PR #272 reemplaza `MAX_REPETIDOS_PROPIOS` por un valor fijo `30`; no fusionar sin justificar el umbral y sus efectos en la rotación.

### Lectura provisional

El estado del buscador y la memoria evolutiva seguían actualizándose, mientras el catálogo principal tenía un `max(scraped_at)` anterior. En una consulta adicional, las observaciones de las últimas seis horas aportaron 342 filas y 342 EAN distintos; todos esos EAN ya existían en `public.productos`, todos los productos principales estaban `auditado=true`, los 342 precios comparables coincidían y no había diferencias de marca/categoría (ocho nombres variaban). Esto confirma que, al menos en esa muestra, se estaban registrando observaciones de productos ya conocidos y no nuevas altas de catálogo. La causa global de los 314 ciclos todavía debe demostrarse. Revalidar el estado actual en cada sesión.

PR #276 propone marcar `auditado=false` a partir de cada observación. Para la muestra de las 342 observaciones, eso no agregaría EAN nuevos ni reflejaría cambios de precio; potencialmente volvería a poner esos productos en una cola de auditoría. Antes de aprobarlo, confirmar con el consumidor de auditoría si toda observación nueva debe forzar una revisión, cómo se evita reprocesar sin cambios y si se necesita limpiar `auditado_at`.

## 8. Próximo orden de trabajo

1. Revisar la salud y las ejecuciones actuales de GitHub Actions, no asumir que el estado de workflows de snapshots anteriores sigue vigente.
2. Auditar los PR automáticos abiertos y agruparlos por causa común; detectar propuestas repetidas y cambios sin evidencia.
3. Analizar el flujo actual de `core/supabase_sync.py`, especialmente el upsert de observaciones, la confirmación de catálogo, el campo `auditado` y el aislamiento por mercado.
4. Comparar las métricas de descubrimiento con el delta real de EAN en `public.productos`.
5. Validar que la instrumentación de la PR #275 permite distinguir extracción válida, rechazo, observación y alta confirmada.
6. Mantener esta memoria actualizada con hallazgos y pruebas.
7. Convertir el DDL de `assistant_memory` en una migración versionada reproducible, sin modificar tablas existentes de producto.

## 9. Referencia rápida

- Workflow principal: `.github/workflows/pipeline_cloud.yml`.
- Sincronización: `core/supabase_sync.py`.
- Telemetría: `core/scraper_telemetria.py`.
- Auditor vivo: `supervisor/auditor_vivo.py`.
- Generador: `generador/`.
- Supervisor: `supervisor_guardian.py`.
- Estado cloud y memoria evolutiva: `public.pipeline_estado`.
- Memoria del desarrollo: `assistant_memory.records`.


## 10. Incidente confirmado: métricas de scraping de procesos hijos (PR #278)

**Causa raíz:** `core/procesos.py` inicia cada scraper con `cwd=OUT_DIR` (`scrapers_generados`), mientras que `core/metricas_corrida.py` construía `METRICS_FILE` usando `OUT_DIR` relativo. El supervisor, cuyo cwd es la raíz del repositorio, leía `scrapers_generados/metricas_corrida_...`; los hijos resolvían el mismo valor relativo desde el directorio `scrapers_generados`, y por tanto escribían en `scrapers_generados/scrapers_generados/metricas_corrida_...`. Así la telemetría de cada hijo mostraba productos válidos/rechazados, pero el archivo raíz consultado por el supervisor conservaba los contadores de scraping en cero.

**Evidencia:** artefactos de los workflows #1158 y #1159 mostraron este patrón. En #1158, Forrajería registró 25 productos válidos de ingesta y 261 rechazos; Tienda ROY registró 267 válidos de ingesta y 218 rechazos. En #1159 las cifras fueron 25/233 y 267/226 respectivamente. Ambos runs finalizaron con cierre intencional (exit 143) y telemetría persistida; no aparecía el mensaje de error al incrementar métricas globales. En ambos archivos globales, todos los contadores de `scraping` quedaron en cero. La ruta relativa distinta explica la divergencia.

**Corrección:** PR #278 fue fusionada en `main` el 2026-12-26 como commit `1c83ee98ef27fb2ecb55573cc2d4a862713cb3ea`. `METRICS_FILE` ahora se normaliza respecto a la raíz del repositorio, con independencia del cwd del proceso. Las rutas relativas configuradas mediante `PIPELINE_METRICS_FILE` también se anclan a la raíz; las absolutas se respetan.

**Pruebas:** CI #1284 sobre la cabeza de PR terminó en success; agregó una prueba de integración que ejecuta el módulo desde un cwd igual a `scrapers_generados` y comprueba que el hijo actualiza el único archivo global, sin crear un subdirectorio duplicado. CI posterior al merge #1285 quedó encolada al momento del registro.

**Validación productiva pendiente:** el workflow #1160 ya estaba en curso sobre el commit anterior `a29c201`; no contiene la corrección. El primer workflow que arranque desde `1c83ee9` o posterior debe mostrar `scraping.scrapers_finalizados > 0` y contadores coherentes con los archivos `telemetria_scrapers/*/estado.json`. No extrapolar ni reconstruir contadores históricos; validar con el nuevo artefacto.

Este incidente explica una falla de observabilidad, no demuestra por sí solo un aumento de productos ni resuelve la baja conversión del EAN buscador hacia el catálogo.


## 11. Cuarentena versionada y revalidación controlada del motor

La cuarentena de un scraper ya no debe considerarse un bloqueo eterno ni tampoco una invitación a repetir los mismos rescates.

- Al poner un scraper en cuarentena, guardar `engine_fingerprint`: SHA-256 del contenido de los componentes compartidos de descubrimiento, generación, validación, runtime, telemetría, persistencia, mercado, sincronización, auditoría y supervisor.
- Si el fingerprint actual coincide con el guardado, el scraper permanece en cuarentena. No se repiten intentos bajo el mismo motor.
- Si cambia el fingerprint, se permite una revalidación controlada: máximo 8 dominios por workflow, siempre que exista el archivo del scraper y la clasificación actual confirme mercado AR.
- Los registros legacy sin fingerprint solo se revalidan si tienen `actualizado_en` válido y llevan al menos 24 horas; los que no tienen fecha válida permanecen bloqueados.
- Un dominio en `saltados` o `descartados_triaje` nunca se libera de cuarentena por un cambio de motor.
- Las cuarentenas liberadas se trasladan a `scrapers_cuarentena_historial` con motivo, fingerprint anterior/nuevo y fecha; no se elimina la evidencia.
- Los contadores de reparación se reinician para el nuevo motor. El auditor reinicia también sus contadores locales de rescate una sola vez al detectar el nuevo fingerprint.
- La cola mantiene su capacidad y concurrencia normal; la revalidación no crea procesos fuera del supervisor.

Pruebas de regresión requeridas: mismo fingerprint mantiene bloqueo; fingerprint nuevo habilita revalidación; límite por workflow; legacy requiere antigüedad; skips explícitos y mercados no argentinos no se reactivan. La revalidación no prueba extracción exitosa: solo autoriza un nuevo intento bajo el motor cambiado. El éxito debe medirse en productos válidos extraídos y EAN realmente confirmados en `public.productos`.


## 11. Cuarentena versionada y revalidación controlada del motor

La cuarentena de un scraper ya no debe considerarse un bloqueo eterno ni tampoco una invitación a repetir los mismos rescates.

- Al poner un scraper en cuarentena, guardar `engine_fingerprint`: SHA-256 del contenido de los componentes compartidos de descubrimiento, generación, validación, runtime, telemetría, persistencia, mercado, sincronización, auditoría y supervisor.
- Si el fingerprint actual coincide con el guardado, el scraper permanece en cuarentena. No se repiten intentos bajo el mismo motor.
- Si cambia el fingerprint, se permite una revalidación controlada: máximo 8 dominios por workflow, siempre que exista el archivo del scraper y la clasificación actual confirme mercado AR.
- Cuarentenas legacy sin fingerprint solo se revalidan una sola vez, si tienen fecha `actualizado_en` válida y llevan al menos 24 horas; las que no tienen fecha válida permanecen bloqueadas.
- Un dominio en `saltados` o `descartados_triaje` nunca se libera de cuarentena por un cambio de motor.
- Si una tienda aún en cuarentena aparece por error en `cola_ejecucion`, se elimina esa entrada residual antes de ejecutar cualquier cosa.
- Las cuarentenas liberadas se trasladan a `scrapers_cuarentena_historial` con motivo, fingerprint anterior/nuevo y fecha; no se elimina la evidencia.
- Los contadores de reparación se reinician para el nuevo motor. El auditor reinicia también sus contadores locales de rescate una sola vez al detectar el nuevo fingerprint.
- El supervisor informa el número de revalidaciones en el resumen de cola inicial; los registros individuales incluyen el dominio y el motivo.
- La revalidación no cambia la concurrencia normal ni crea procesos fuera del supervisor.

Pruebas de regresión requeridas: mismo fingerprint mantiene bloqueo; fingerprint nuevo habilita revalidación; límite por workflow; legacy requiere antigüedad; skips explícitos, colas residuales y mercados no argentinos no se reactivan. La revalidación solo autoriza un nuevo intento: no demuestra extracción exitosa. El éxito debe medirse en productos válidos extraídos y EAN realmente confirmados en `public.productos`.


## 12. Protección común contra enlaces externos de compartir

El workflow #1161 dejó evidencia de que `scraper_tiendaroy_com_ar.py` recorrió enlaces sociales en lugar de limitarse al catálogo de la tienda. En sus eventos HTTP aparecían 40 peticiones a `api.whatsapp.com`, 20 a `www.whatsapp.com`, 4 a `wa.me`, 2 a `web.whatsapp.com` y enlaces de Facebook, Instagram, Threads, X y YouTube. En la telemetría se observó una cola de hasta 13.854 enlaces cuando el scraper llevaba 773 URLs visitadas.

El HTML de las tiendas se entregaba al scraper generado sin eliminar estos enlaces, y el bucle de descubrimiento aceptaba cualquier `a[href]` aunque perteneciera a otro dominio. El prompt ya pedía restringir enlaces al host de la tienda, pero el scraper generado no cumplía esa regla.

La rama `fix/runtime-block-external-share-links` introduce una defensa en profundidad:

- `core/scraper_url_policy.py` identifica dominios sociales/share con coincidencia DNS por límite de host, evitando falsos positivos como `notwhatsapp.com`.
- El wrapper común `core/scraper_runner.py` intercepta `requests.Session.send` y responde localmente con HTTP 204 vacío para dominios de compartir, sin enviar la petición a Internet.
- Antes de entregar HTML al scraper, elimina los `href` que apuntan a esos dominios; preserva los enlaces relativos y los enlaces del catálogo.
- La telemetría agrega `blocked_share_requests` y `filtered_share_links`, con eventos explícitos de bloqueo/filtrado.
- El prompt del generador refuerza la frontera de dominio y mantiene la responsabilidad de no encolar externos desde el origen.
- La lista de archivos del fingerprint de motor incluye `core/scraper_url_policy.py`, por lo que una variación futura de esta política activa revalidación controlada de cuarentenas.

Las pruebas cubren dominios/subdominios, límites DNS, enlaces HTML legítimos y bloqueo de red sin invocar el destino externo. La corrección aún debe superar CI antes de fusionarse y su efecto en producción debe validarse con una nueva telemetría: solicitudes a WhatsApp/redes bloqueadas, cola acotada y productos válidos nuevos confirmados.


## 13. Límite mínimo de frecuencia HTTP en el runtime

El artefacto del workflow #1163 registró que `scraper_autoserviciosantaana_com_ar.py` inició con `delay=0.45` y redujo su espera hasta `0.06` segundos tras respuestas HTTP exitosas, pese a la política del generador que prohíbe bajar de `0.75` segundos en el rastreo completo. La cola local alcanzó 80.000 URLs y todas las solicitudes observadas pertenecían al dominio de la tienda; no debe atribuirse esa cola al tráfico de WhatsApp.

La rama `fix/runtime-min-http-interval` agrega un límite independiente del scraper generado en `core/scraper_runner.py`:

- Por defecto garantiza al menos 0,75 s entre envíos HTTP reales por proceso.
- Se configura mediante `SCRAPER_MIN_HTTP_INTERVAL_SECONDS`, limitado entre 0 y 10 s.
- Las solicitudes bloqueadas por la política social no consumen el intervalo porque no salen a la red.
- La telemetría registra `rate_limit_wait_seconds`, el mínimo configurado y el tiempo total agregado de espera.
- Una prueba con reloj simulado demuestra que el runtime aplica el intervalo aunque el scraper generado indique un delay inferior.

El límite evita la aceleración por debajo de la política; no resuelve por sí solo la expansión de URLs internas que llenó la cola de AutoServicios Santa Ana. Esa expansión debe investigarse de forma separada revisando el sitemap, los parámetros conservados por `normalizar_url`, la deduplicación y el origen de URLs nuevas.


## 14. Cola de rastreo deduplicada y límite de pendientes

El artefacto del workflow #1163 de AutoServicios Santa Ana registró 482 solicitudes y 474 URLs distintas visitadas, pero la cola llegó al límite de 80.000 pendientes. El código guardaba solamente las URLs ya visitadas; no mantenía un conjunto de URLs que ya estaban esperando en la cola. Por eso las mismas categorías/productos podían volver a agregarse mientras seguían pendientes. El sitemap también podía aportar grandes lotes sin un límite suficientemente bajo.

Se detectó además un error en el patrón de carga de historial SQLite: iterar `cursor.fetchall()` y agregar directamente cada `row` al set conserva tuplas `(url,)`, mientras las URLs que se encolan son strings. Esas claves nunca coinciden, por lo que la deduplicación entre ejecuciones falla.

La rama `fix/shared-deduplicated-crawler-queue` incorpora:

- `core.crawler_queue.ColaURLsDeduplicada`: mantiene una `deque` priorizada y un set de pendientes; rechaza URLs ya visitadas o ya en cola y limita los pendientes.
- Tope de 10.000 URLs pendientes por scraper en lugar de 80.000/100.000.
- `cargar_urls_visitadas(cursor.fetchall())` para transformar filas SQLite a strings y evitar el set de tuplas.
- Prompt del generador que exige el helper compartido y el límite.
- Validador AST que rechaza scrapers con `deque` directa o sin ambos argumentos `visitadas` y `max_pendientes <= 10000`.
- Pruebas de deduplicación en ambas prioridades, URLs ya visitadas, prioridad, límite y carga de filas SQLite.

La nueva política afecta scrapers que se generen o regeneren con el motor actualizado. Los scrapers antiguos que ya están guardados en `scrapers_codigo` no incorporan el helper automáticamente; su regeneración debe gestionarse como una migración controlada, acotada y verificable, sin reemplazar masivamente código en producción sin smoke tests.


## 10. Reanudación y medición viva — 26 de diciembre de 2026, 04:57 ART

Consulta SQL consolidada de Supabase ejecutada a las **07:57:53 UTC**:

- `public.productos`: **106.941 filas y 106.941 EAN únicos**.
- Comparado con el snapshot anterior de 106.511 EAN, hay un incremento neto de **430 EAN**. Esto sí es crecimiento del catálogo, no solo actividad de scraping.
- 110 productos estaban `auditado=false`; 106.831 estaban `auditado=true`.
- El `scraped_at` máximo era 07:56:55 UTC; `auditado_at` máximo era 07:13:12 UTC.
- En la última hora había 4.912 filas de observaciones y 4.771 EAN distintos, repartidos en 8 dominios. Todos los EAN de esa ventana ya existían en `public.productos`; no había EAN sin correspondencia en el catálogo. Esto incluye tanto EAN recién incorporados antes de su observación como productos ya existentes; no contar esos registros de observación como nuevas altas.
- La auditoría Cerebro se actualizó a 07:53:02 UTC y registraba 4 ciclos sin crecimiento y 106.935 productos. En la consulta de 07:57:53 el catálogo tenía 106.941: **diferencia de 6 EAN**, compatible con retraso de actualización de su contador, no evidencia de fallo de upsert.
- `progreso_scrapers` estaba actualizado a 07:44:37 UTC y reportaba 196 elementos en `cola_ejecucion` y 287 en `scrapers_validados`. No asumir que los 196 son necesariamente scrapers ejecutándose simultáneamente; interpretar el contenido de la cola antes de llamarlos activos.
- Los 110 productos pendientes de auditoría se distribuían en: anikashop_com_ar 47, menorprecio_com_ar 47, puntofarma_com_ar 9, autoserviciosantaana_com_ar 4 y forrajeriahernandarias_com_ar 3.

### Conclusión actualizada

El estancamiento de 314 ciclos del snapshot anterior ya no describe el estado vigente. El contador bajó a 4 y el catálogo creció en 430 EAN netos entre snapshots. Los 3.813 EAN con `scraped_at` posterior al timestamp histórico no son 3.813 altas: esa métrica también incluye filas existentes vueltas a raspar/actualizar. Usar el delta entre conteos de EAN únicos como métrica de crecimiento neto y conservar cada snapshot para comparar.

### Revisión de PRs automáticas (sin fusionar)

Se dejaron comentarios de revisión en las siguientes propuestas:

- **#288:** peligrosa. Su patch marca `productos.sincronizado_supabase=1` después de subir observaciones, antes de hacer el upsert/read-back en `public.productos`. El sincronizador selecciona luego solo filas con `sincronizado_supabase=0`; podría saltarse productos válidos nuevos. Además no filtra AR ni calidad. No fusionar.
- **#276:** marca `auditado=false` para cada EAN de observaciones, sin mercado ni cambio de datos. Puede reabrir auditorías para observaciones internacionales o idénticas. En la muestra anterior de 342 EAN, precios/marcas/categorías coincidían; solo ocho nombres diferían. No fusionar sin comparación de cambios validada y deduplicación por EAN.
- **#287:** el título dice `INSUFFICIENT_PRODUCTS`, pero el diff solo aumenta los timeouts SQLite a 60s y activa WAL. No soluciona extracción 0/10. No fusionar bajo ese diagnóstico.
- **#289:** solo cambia el test para esperar 60.000ms, mientras `main` sigue configurando 30.000ms en `_conectar_sqlite_sync()`. Fusionarla sola desalinearía test y producción. No fusionar.
- El CI `CI - Tests y sintaxis` del commit `5be77f1e5894670625e3631b185ac77aebb9e4a9` terminó con éxito (run #1335). Esto no equivale a confirmar el workflow cloud de scraping.

### Próximo orden de trabajo

1. Mantener snapshots de `COUNT(DISTINCT ean)` en `public.productos` y del contador Cerebro con timestamp de medición para medir latencia y crecimiento real.
2. Confirmar el significado/estructura de `cola_ejecucion` (196 elementos) y separar tiendas pendientes, en ejecución, completadas y validadas.
3. Auditar la cobertura de las tiendas que generan los 110 productos pendientes de auditoría y medir cuántos se validan finalmente.
4. Mantener separadas la sincronización de observaciones y la sincronización del catálogo; jamás permitir que el éxito de una observación marque como sincronizado el producto principal.
5. Revaluar PR #276/#288/#287/#289 cuando sus autores actualicen los diffs; los comentarios actuales se basan en los patches revisados el 26/12/2026.


## 11. Semántica real de la cola y estado del auditor de catálogo

### `progreso_scrapers` no es un contador de finalización

La consulta de `public.pipeline_estado.progreso_scrapers` mostró que `cola_ejecucion` y `scrapers_validados` son arrays de dominios (strings). La implementación actual aclara su semántica:

- `scrapers_validados`: scrapers generados y validados (no equivale a scrapers que terminaron su crawl).
- `cola_ejecucion`: dominios pendientes de lanzar o reanudables; no equivale a procesos simultáneos.
- `gestionar_cola_slots()` inicia dominios mientras haya slots, elimina de la cola los que se inician o ya están activos, y conserva los que quedan esperando.
- En el cierre limpio, `_reencolar_scrapers_activos()` vuelve a poner en `cola_ejecucion` los scrapers que estaban activos para que el próximo workflow los retome.
- `cargar_progreso()` contiene una migración explícita que copia el antiguo campo `completados` a `scrapers_validados` y luego vacía `completados`, porque históricamente ese campo contaba scrapers generados/validados y no crawls terminados.

Por eso, un snapshot con 287 validados y 204 en cola no demuestra 83 terminados ni 204 procesos activos. Para medir finalización real hay que consultar telemetría por dominio/attempt y distinguir `running`, `completed`, `failed`, cantidad de productos válidos y confirmaciones de catálogo.

### Frescura del snapshot cloud

En el corte de las 07:57 UTC, `progreso_scrapers` tenía `updated_at=07:44:37 UTC`, mientras `public.productos` ya mostraba `MAX(scraped_at)=07:56:55 UTC`. El código actual guarda varios cambios de cola con `guardar_progreso(..., sync_nube=False)`; por tanto, el estado remoto puede quedar atrasado respecto del estado local durante la ejecución. No presentar el tamaño de la cola remota como contador en tiempo real. Debe mostrarse su `updated_at` y compararse con la última telemetría/cierre del workflow.

En ese snapshot remoto había 204 dominios en cola, 287 validados, 545 saltados, 154 descartados en triaje y 58 en cuarentena. Un cruce exploratorio encontró 161 dominios en cola con productos históricos, 43 sin filas de catálogo y cinco con `scraped_at` de las últimas dos horas; el cruce combina timestamps distintos y solo sirve para orientar investigación, no para afirmar que todos esos dominios estaban activos.

### Auditoría de catálogo: backlog drenado, worker aún sin identificar

La medición posterior, ejecutada a las **08:02:23 UTC**, comprobó:

- `public.productos`: 106.941 productos.
- `auditado=true`: **106.941**.
- `auditado=false`: **0**.
- `auditado_at` más reciente: 08:00:40 UTC.
- Desde el anterior máximo auditado (07:13:12 UTC), 112 filas recibieron un `auditado_at` dentro de la ventana.

Por lo tanto, los 110 productos que estaban pendientes en el corte de las 07:57 UTC ya fueron procesados. El backlog no está bloqueado en este momento.

La inspección de los repositorios visibles en la integración GitHub (`lunatec-showroom`, `scraper-normalizador-cloud-test` y `dataean-pro`) y de las Edge Functions del proyecto Supabase no permitió identificar con certeza qué servicio realizó esa auditoría. `dataean-pro` parece ser el front-end del catálogo; no atribuirle la auditoría sin evidencia.

**Siguiente validación:** identificar el worker que escribió los últimos `auditado_at`, su repositorio/servicio, heartbeat y workflow. El objetivo ya no es destrabar el backlog actual, sino hacer observable y verificable su ejecución futura.

## 15. Auditor de catálogo identificado y desfase con la sincronización de scrapers — 26 de diciembre de 2026

### Worker identificado

El worker que procesa `public.productos.auditado = false` está en el repositorio **[`nehuenaguirre2002/auditor`](https://github.com/nehuenaguirre2002/auditor)**, cuenta GitHub nueva. Es un repositorio independiente del scraper y tiene el workflow `.github/workflows/auditor_cloud.yml`, que ejecuta `python main_auditor.py`.

El flujo principal está confirmado en el código:

1. `leer_productos_pendientes_auditoria()` lee `productos` filtrando `auditado = false`.
2. `main_auditor.py` normaliza marca, categorías, presentación y unidad.
3. `actualizar_productos_auditados()` llama la RPC `aplicar_auditoria_lote` en lotes de 300 y valida que la respuesta sea un entero dentro del rango del lote.
4. La función SQL desplegada `public.aplicar_auditoria_lote(jsonb)` actualiza los campos normalizados, pone `auditado = TRUE` y asigna `auditado_at = now()`. También verifica `expected_source` contra la versión de origen leída por el auditor y aplica una defensa semántica para no clasificar productos de cuidado personal como alimentos.

### Evidencia de la ejecución #265

- Auditor run **#265**, ID `51918696780`, evento `schedule`: comenzó el **2026-12-26 07:58:57 UTC** y finalizó exitosamente a las **08:11:30 UTC**.
- Su job `auditar-normalizar` inició el worker a las 07:59:51 UTC.
- A las 08:00:27 leyó **110 productos pendientes**.
- A las 08:00:46 registró **`Guardados: 110`**. El log muestra una sola ronda con ese lote; después consultó repetidamente y registró 0 pendientes.
- La base informó un máximo `auditado_at = 2026-12-26 08:00:40.73996+00`.

Esto identifica con evidencia de código y logs al worker que procesó el backlog de 110. El estado verde del workflow por sí solo no habría sido suficiente; la línea `Guardados: 110` y la RPC desplegada aportan la confirmación del propio proceso.

### Causa del nuevo backlog: el auditor terminó antes de la sincronización de cierre

El workflow scraper **#1190**, ID `51918643172`, corrió entre **07:58:23 y 08:14:12 UTC**. Durante la ejecución:

- Lanzó ocho bases de scraper y reportó que esas bases activas se omitían de la sincronización periódica para no interferir con sus procesos SQLite.
- El supervisor registró repetidamente `[SUPABASE SYNC] Se omitieron 8 bases de scrapers activos; se sincronizarán cuando terminen o durante el cierre limpio`.
- La sincronización de cierre comenzó a las **08:12:10 UTC**, después del cierre del auditor #265 (**08:11:30 UTC**).
- El diagnóstico final del scraper se registró a las 08:13:54 UTC.

Por tanto, el auditor #265 pudo procesar los 110 registros visibles al inicio, pero terminó antes de que las bases SQLite activas se publicaran en Supabase. El polling cada 45 segundos no podía encontrar filas que todavía no habían sido sincronizadas. El scraper publicó esas filas durante su cierre limpio, después de la última lectura del auditor.

En la consulta posterior, Supabase mostraba **66 pendientes**:

| Tienda | Pendientes |
|---|---:|
| menorprecio_com_ar | 36 |
| puntofarma_com_ar | 24 |
| anikashop_com_ar | 4 |
| autoserviciosantaana_com_ar | 2 |
| **Total** | **66** |

Los cuatro dominios estaban entre los ocho scrapers activos del workflow #1190. El campo `scraped_at` refleja el momento de extracción local; no debe interpretarse como prueba de que la fila ya estaba publicada en Supabase en ese instante.

### Trigger que protege la vigencia de la auditoría

Supabase tiene el trigger `trg_proteger_auditado` sobre `public.productos`, ejecutado antes de INSERT o UPDATE mediante `fn_proteger_auditado()`:

- En INSERT fuerza `auditado = false`, `auditado_at = NULL` y limpia los campos normalizados.
- En UPDATE, si cambia cualquiera de `nombre, marca, cat1, cat2, url, tienda`, vuelve a poner `auditado = false`, limpia `auditado_at` y limpia los campos normalizados.
- Si el scraper omite `auditado` y no cambió la fuente semántica, conserva el estado anterior.

Esta protección es correcta y **no debe desactivarse**: una auditoría de una versión anterior del producto deja de ser confiable cuando cambian los datos fuente.

La consulta posterior al run #265 encontró 50 filas que aún conservaban exactamente el timestamp 08:00:40.73996 UTC; el resto de las filas afectadas puede haber sido invalidado por el trigger tras cambios de fuente o coexistir con nuevas inserciones. La diferencia de 60 respecto de las 110 confirmadas debe reconciliarse por EAN antes de atribuirla a un fallo de la RPC. No asumir que `Guardados: 110` significa que las 110 filas continúan auditadas después de la sincronización posterior.

### Snapshot actualizado y límites de interpretación

En la consulta posterior al cierre del scraper #1190:

- `public.productos`: **106.943 filas**.
- `auditado = true`: **106.877**.
- `auditado = false`: **66**.
- `MAX(auditado_at)`: continúa en **08:00:40.73996 UTC**.
- Contra el snapshot previo de 106.941 filas, el crecimiento neto observado es de **2 filas**, no de 66. Los 66 pendientes son estado de auditoría y no deben contarse como altas netas.

### Configuración actual y observabilidad faltante

El workflow del auditor está activo y declara `schedule: "*/15 * * * *"`, pero no declara `repository_dispatch` ni recibe un evento cuando el scraper termina de sincronizar. La ejecución manual es DRY RUN por defecto; el cron programado habilita escrituras. El grupo de concurrencia es `auditor-normalizador-cloud`. El run #265 fue el más reciente visible al consultar la API a las 08:16 UTC; el disparo de 08:15 todavía podía estar demorado, por lo que no se concluye que el scheduler esté deshabilitado.

El auditor no persiste un heartbeat ni un resumen de corrida con `GITHUB_RUN_ID`, inicio/fin, pendientes leídos, filas aplicadas, filas rechazadas/omitidas y errores de RPC. Hoy esas evidencias quedan principalmente en los logs de GitHub Actions y, si hubo filas guardadas, en el mensaje de Telegram.

Además, la documentación README del repositorio auditor está desactualizada respecto del workflow: describe un cron de 25 minutos y permisos `contents: write`, mientras el YAML actual declara 15 minutos y `contents: read`, sin un paso de commit/push de los JSON de memoria. En `tests/test_controlled_trial.py`, varias comprobaciones del workflow aparecen como tuplas sueltas en vez de `self.assertIn(...)`; esas líneas no validan los valores que aparentan probar.

### Corrección sistémica recomendada

1. Incorporar una notificación de fin de sincronización desde el scraper hacia el auditor (por ejemplo, `repository_dispatch`), de modo que el auditor vuelva a consultar la cola después de que SQLite haya sido sincronizado a Supabase. Mantener el cron como respaldo.
2. Para ese evento, exigir un token acotado al repositorio auditor y un payload explícito que autorice la corrida de producción; no hacer que cualquier ejecución manual escriba.
3. Persistir en Supabase un resumen por corrida con run ID, estado, inicio/fin, duración, pendientes encontrados, filas confirmadas por RPC, rechazos por snapshot/semántica y error de sincronización. Registrar también corridas que procesen cero filas.
4. Correlacionar por EAN las 110 filas confirmadas por el run #265 con las filas reabiertas por `trg_proteger_auditado` y con las 66 pendientes posteriores.
5. Conservar el trigger de vigencia y la comprobación `expected_source`; no resolver el backlog desactivando las protecciones ni marcando masivamente filas como auditadas.

## 16. Propuesta de coordinación post-sync entre scraper y auditor — PRs borrador, 26 de diciembre de 2026

Para corregir el desfase demostrado entre el cierre SQLite→Supabase y la auditoría, se abrieron dos PRs coordinados. **Ninguno está fusionado ni activo en producción.**

### Receptor del evento en el auditor

PR [`nehuenaguirre2002/auditor#2`](https://github.com/nehuenaguirre2002/auditor/pull/2), rama `fix/post-scraper-sync-dispatch`, HEAD `1a428edd3f31d5fc56452dd0e09a36d6dfc258bb`.

- Agrega `repository_dispatch.types: [scraper_sync_completed]`.
- El job solo acepta el evento cuando `github.event.action` coincide, `client_payload.source_repo` es exactamente `nehuenaguirre1997-blip/scraper-normalizador-cloud-test` y `client_payload.confirmar_escrituras` es booleano `true`.
- El cron de respaldo conserva su política actual de escrituras. Las ejecuciones manuales continúan en DRY RUN por defecto.
- Se corrigió `tests/test_controlled_trial.py`: las antiguas expresiones entre paréntesis eran tuplas sueltas, no assertions.
- README alineado con el workflow real: cron de 15 minutos, `contents: read`, concurrencia y nueva integración.

CI del PR: run #266, ID `51921224720`, resultado **success**. Compilación Python y pruebas unitarias exitosas. El job `auditar-normalizar` quedó omitido por ser un evento de pull request; esta ejecución no escribió datos en Supabase.

### Emisor post-sync en el scraper

PR [`scraper-normalizador-cloud-test#291`](https://github.com/nehuenaguirre1997-blip/scraper-normalizador-cloud-test/pull/291), rama `feat/notify-auditor-after-sync`, HEAD `cbf6f01fa1a2f71fe1049b247ec2f217a30567c5`.

- Agrega un paso después de que `supervisor_guardian.py` termina, después de que el cierre limpio sincronizó las bases activas y publicó los diagnósticos.
- Solo se ejecuta cuando el job conserva estado exitoso. El supervisor devuelve código 0 solo si las integraciones esenciales —incluida Supabase y SQLite— están sanas.
- Envía `scraper_sync_completed` al repositorio auditor con repositorio de origen, run ID, número de corrida y `confirmar_escrituras: true`.
- Si falta el secret o falla la llamada API, muestra una advertencia sin romper la corrida de scraping; el cron queda como respaldo.

CI del PR: run #1344, ID `51921239317`, resultado **success**.

### Activación requerida — aún pendiente

1. Fusionar primero el PR #2 del repositorio auditor, para que el workflow en la rama predeterminada ya reciba el evento.
2. Crear un fine-grained PAT con acceso únicamente al repositorio `nehuenaguirre2002/auditor` y permiso `Contents: write` (requisito de GitHub para crear un `repository_dispatch`).
3. Guardar ese token como secret `AUDITOR_DISPATCH_TOKEN` en `nehuenaguirre1997-blip/scraper-normalizador-cloud-test`. El token no debe compartirse por chat, comentarios ni commits.
4. Revisar/fusionar el PR #291 del scraper.
5. Verificar un ciclo real: run del scraper con sincronización limpia → evento recibido en el auditor → auditoría de filas pendientes → conteo real de filas aplicadas y pendientes en Supabase.

El evento `repository_dispatch` solo activa el workflow si el archivo receptor ya está presente en la rama por defecto del auditor. El cron puede retrasarse en periodos de alta carga de GitHub Actions, por lo que se conserva como mecanismo de respaldo; el evento post-sync será el mecanismo inmediato de coordinación.

### Estado al cierre de esta revisión

- Auditor identificado: sí.
- Causa del desfase entre auditor #265 y scraper #1190: confirmada por horarios y logs.
- PR receptor auditor: borrador abierto; CI success.
- PR emisor scraper: borrador abierto; CI success.
- Token/secreto cross-repo: pendiente de creación/configuración por el propietario.
- PRs fusionados: ninguno.
- Cambios de producción en Supabase: ninguno.
- Trigger `trg_proteger_auditado` y validación `expected_source`: preservados.
- Telemetría persistente por corrida (run ID, heartbeat, inicio/fin, filas leídas/aplicadas/omitidas/rechazadas): sigue pendiente; los logs de GitHub no la reemplazan como historial consultable en Supabase.

## 17. Cerebro conectado al auditor vigente — 26 de diciembre de 2026

Se identificó una segunda referencia obsoleta: **Cerebro** estaba vigilando `nehuenaguirre1998/auditor-normalizador-cloud`, aunque el worker vigente y más actualizado es `nehuenaguirre2002/auditor`.

Evidencia del falso diagnóstico:
- Cerebro runs #1430, #1431 y #1432 reportaban que el auditor llevaba 8 días sin ejecutar.
- En el repositorio real, auditor run #265 (ID `51918696780`) era un evento `schedule`, iniciado el **2026-12-26 07:58:57 UTC**, completado a las 08:11:30 UTC y con log `Guardados: 110`.
- Run #266 (ID `51921224720`) fue el CI de un pull request, no una auditoría programada. No se usa como prueba de vida del cron.
- La causa del falso positivo era `core/config.py` apuntando por defecto al repositorio viejo y el workflow `cerebro_cloud.yml` inyectando `REPO2_OWNER` / `REPO2_NAME` desde Secrets antiguos.

### Corrección integrada

Repositorio: [`nehuenaguirre00/cerebro-vigilancia-cloud`](https://github.com/nehuenaguirre00/cerebro-vigilancia-cloud).

PR [#2](https://github.com/nehuenaguirre00/cerebro-vigilancia-cloud/pull/2) se fusionó el **2026-12-26** mediante commit `ad0ef50ffa65e70b1510156208120a6f7458f556`.

Cambios incluidos:
- Destino del auditor por defecto y en el workflow fijado en `nehuenaguirre2002/auditor`; deja de leer los Secrets legacy `REPO2_OWNER` y `REPO2_NAME`.
- Inspector actualiza sus archivos de arquitectura a `main_auditor.py`, `core/supabase_dual.py`, `core/config.py` y normalizadores reales.
- Consulta la última ejecución GitHub Actions cuyo evento sea `schedule`. No considera PR, CI o `workflow_dispatch` como señal de vida del cron del auditor.
- El umbral es 45 minutos. Si no hay evidencia de ejecución programada o supera 45 minutos, genera alerta determinística.
- Los logs incluyen el repo objetivo, antigüedad de cron y enlace al run relevante.
- Prompt de Gemini y README alineados con el worker actual.
- Se agregó CI y pruebas funcionales del caso donde un workflow_dispatch reciente no debe ocultar un schedule atrasado.

Validaciones:
- PR CI run #3, ID `51922343733`, concluyó **success** sobre el último commit de la rama.
- Tras la fusión se creó CI push run #4, ID `51922426102`, sobre el merge commit; al último chequeo seguía `in_progress`, por lo que no declararlo todavía exitoso.
- El job de Cerebro sobre `main` todavía no se reejecutó con el nuevo destino; el run #1433 fue anterior a la fusión y usó el código viejo.

### Dependencia de acceso aún no verificada

El workflow conserva `REPO2_TOKEN` como Secret. Su valor no es visible desde la integración GitHub, así que no se puede confirmar si el token actual de Actions tiene lectura de Actions, logs y contenidos en `nehuenaguirre2002/auditor`. La conexión GitHub usada para el repositorio Cerebro informa permiso `pull` sobre el nuevo auditor, suficiente para lectura desde el conector, pero no para escribir en el auditor.

- Para monitorizar el repo, `REPO2_TOKEN` debe tener lectura de Actions y Contents sobre el nuevo auditor.
- Si Cerebro debe crear PRs automáticos dentro de ese repositorio, el token también necesita `Contents: write` y `Pull requests: write`, y el usuario del token debe tener permiso de escritura en el auditor.
- No pegar tokens en chat, PRs o archivos. Actualizar el Secret en GitHub Settings → Secrets and variables → Actions si el valor existente no tiene acceso al repositorio actual.

### Verificación de extremo a extremo pendiente

1. Confirmar CI push #4 exitoso.
2. Ejecutar Cerebro desde `main` (manual o siguiente cron) y revisar que el log diga `Auditor vigente=nehuenaguirre2002/auditor`.
3. Confirmar que lea la última corrida `schedule` del auditor #265 y calcule la antigüedad; si el cron sigue sin dispararse, debe emitir alerta solo cuando supere 45 minutos.
4. Confirmar que no aparezca el falso mensaje de “auditor detenido hace 8 días” y que la telemetría GitHub no devuelva 401/403/404.
5. La integración post-sync entre scraper y auditor sigue separada: PR auditor #2 y scraper #291 de la sección 16 continúan pendientes de fusión y configuración de `AUDITOR_DISPATCH_TOKEN`.

La corrección de Cerebro ya está en `main`; la observabilidad real con Secrets y el disparo post-sync aún necesitan la prueba en producción.



## 18. Sistema de continuidad del asistente: bootstrap + escritura append-only — 26 de diciembre de 2026

Se implementó una vía única para recuperar y mantener el contexto operativo, sin crear otra base de memoria ni alterar `public.pipeline_estado`.

### Funciones instaladas en Supabase

- `assistant_memory.bootstrap_context(project_key, recent_limit, work_limit)`: entrega `latest_snapshot`, `latest_session_summary`, `active_objective`, `open_work`, `active_decisions` y `recent_activity` en un único JSON.
- `assistant_memory.append_record(...)`: inserta un registro estructurado en `assistant_memory.records`; conserva la política append-only y permite enlazar cambios de estado mediante `supersedes_id`.
- Ambas funciones están en el esquema privado. La ejecución se revocó a `PUBLIC`, `anon` y `authenticated`, y se concedió a `service_role`.
- Migración versionada: `supabase/migrations/20261226095821_assistant_memory_bootstrap_continuity.sql`.

### Prueba de permisos y resultado

Consulta ejecutada en Supabase:
- resultado de bootstrap: tipo JSON `object`;
- `service_role` puede ejecutar bootstrap: `true`;
- `anon` puede ejecutar bootstrap: `false`;
- `authenticated` puede ejecutar append: `false`.

La migración fue aplicada correctamente. No se crearon tablas nuevas ni se tocaron tablas del catálogo.

### Contrato de trabajo

- Arranque: leer `AGENTS.md` y continuidad, luego ejecutar una sola consulta bootstrap antes de explorar el repo.
- Durante el trabajo: guardar cambios de conocimiento, decisiones, causas raíz, pruebas, resultados productivos y cambios de estado al completar cada hito.
- Cierre: insertar `session_summary` y `project_snapshot`; ejecutar bootstrap otra vez para confirmar lectura.
- Los cambios de estado son nuevos registros enlazados, nunca UPDATE/DELETE.
- Guardar evidencia verificable, referencias, límites y próximo paso; no guardar secretos ni razonamiento privado literal.
- Si el snapshot está vigente, inspeccionar solo lo necesario para ejecutar el próximo paso; no repetir una auditoría general por defecto.

### Limitación explícita

La base no puede iniciar por sí sola una consulta dentro de cada nueva conversación de ChatGPT. El intercambio se realiza mediante las herramientas conectadas y queda convertido en procedimiento obligatorio de este repositorio por `AGENTS.md`. No afirmar que el contexto fue recuperado o guardado sin ejecutar y verificar la operación correspondiente.

Documentación operativa completa: `docs/ASISTENTE_MEMORIA_OPERATIVA.md`.


### 18.1. Limpieza de actividad reciente supersedida — 26 de diciembre de 2026

Se aplicó la migración `20261226101500_assistant_memory_hide_superseded_activity` para que `bootstrap_context` excluya de `recent_activity` cualquier registro que tenga un sucesor que lo referencie mediante `supersedes_id`. El historial original sigue append-only y no se modifica.

Prueba posterior a la migración:
- Snapshot recuperado: `Snapshot operativo principal — scraper-normalizador-cloud-test`.
- Resumen recuperado: `Cierre de sesión — creación del circuito de memoria y continuidad`.
- `open_work`: 20 elementos; las tareas cerradas no aparecen como abiertas.
- La tarea anterior del ledger (ID `82b22a9a-2ee6-45c4-8cfc-4337f131bf2f`) no aparece en `open_work` ni en `recent_activity`; su reemplazo con estado `done` permanece como estado vigente.

Los ejemplos de escritura de `AGENTS.md` y del documento operativo usan ahora `p_priority => 1::smallint`, que coincide con la firma de la función.
