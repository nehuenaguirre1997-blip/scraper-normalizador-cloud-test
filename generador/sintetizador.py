import hashlib
import json
import re
from typing import Any, Dict, List, Tuple

from config import MEMORIA_PATRONES_FILE
from core.gemini_pool import consultar_gemini_con_pool
from core.memoria_evolutiva import LOCK_ESTADO, _leer_o_hidratar_json
from generador.radiografia import cargar_sensores_evolutivos

DEFAULT_MEMORIA: Dict[str, Any] = {
    "version": 3,
    "total_exitos": 0,
    "plataformas": {},
    "patrones_globales": [],
    "anti_patrones": {},
    "reglas_evolutivas_globales": [],
    "errores_recurrentes": [],
    "promoted_learning_candidate_ids": [],
}

REGLAS_SCRAPER_PROMPT = """
Eres un ingeniero senior de Web Scraping en Python. Genera un scraper completo, rápido, profundo y anti-trampas para esta tienda NO-VTEX.

REGLAS OBLIGATORIAS:

SINTAXIS PYTHON (NO JSON):
- La respuesta debe ser código Python ejecutable, no un bloque de valores JSON.
- En expresiones Python usa exclusivamente los literales nativos `True`, `False` y `None`.
- Está PROHIBIDO escribir `true`, `false` o `null` sin comillas como nombres o expresiones Python. Si debes leer JSON, decodifícalo con `json.loads()` y no copies sus literales directamente al código.

1. Librerías permitidas: `requests`, `bs4` (BeautifulSoup), `sqlite3`, `re`, `json`, `time`, `datetime` (`datetime.now(timezone.utc).isoformat()`), `urllib.parse`, `argparse`, `collections`, `from core.crawler_queue import ColaURLsDeduplicada, cargar_urls_visitadas`, `from core.sqlite_product_store import AlmacenProductosSQLite` y `from core.validacion_producto import parsear_precio_localizado, validar_ean_gs1` (helpers compartidos obligatorios del proyecto).
2. Implementar `def extraer_producto(url: str, html: str) -> list[dict] | dict | None:` devolviendo un dict o una LISTA de dicts (si la ficha tiene múltiples variantes/tonos/presentaciones con distintos EAN en JSON-LD `hasVariant`/`offers`, `__NEXT_DATA__` o estado JS). Cada variante debe tener:
   - `ean`: string numérico REAL extraído del HTML/JSON-LD/meta de la tienda y válido por GS1 Módulo 10 (8, 12, 13 o 14 dígitos). Excluir balanza/internos (EAN-13 que empiece con 20..29, o EAN-8/12 que empiece con 2). Conservar ISBN (`978`/`979`). PROHIBIDO calcular o fabricar EANs sintéticos a partir de IDs/SKUs; si el producto no trae EAN real en la página, devolver `None`.
     - VALIDACIÓN GS1 OBLIGATORIA Y COMPARTIDA: define exactamente `def validar_ean(ean: str) -> bool: return validar_ean_gs1(str(ean or "").strip())` usando la función importada de `core.validacion_producto`. Utiliza ese wrapper para todo GTIN obtenido desde URL, JSON-LD, meta o HTML. PROHIBIDO reimplementar Módulo 10: el peso empieza en 3 para el dígito a la izquierda del check digit y alterna 3,1 de derecha a izquierda.
   - VINCULACIÓN OBLIGATORIA EAN↔PRODUCTO: cuando haya varios nodos `Product` en JSON-LD/`@graph`, NO recolectar GTINs de toda la página para elegir el primero. Evaluar cada nodo como unidad: asociar su `gtin*`, `name`, `url`/`@id` y sus variantes `hasVariant`/ `offers`. Priorizar el nodo cuya URL corresponda a la ficha actual o cuyo nombre coincida con el `h1`/título de la página; los EAN de variantes deben pertenecer a ese nodo. Ignorar productos relacionados, recomendaciones, carruseles y otros nodos Product que no correspondan a la ficha. Si no se demuestra la relación EAN↔producto, devolver `None`; nunca usar el primer EAN global como sustituto.
   - En la validación con `ean_esperado`, la extracción debe devolver ese GTIN (o su equivalente GS1 canónico) para la ficha de muestra. Si el EAN esperado aparece en el HTML pero no se puede asociar con seguridad al producto, no sustituirlo por otro GTIN válido de la página.
   - EAN_URL_REFERENCIA_CONTEXTUAL: cuando `ean_ref_contextual_producto=true` y `ean_esperado_muestra_1` está informado, el verificador ya vinculó ese GTIN a la ficha principal. Si el path de `url_muestra_1` contiene un GTIN GS1 válido (por ejemplo, al final del slug antes de `.html`) equivalente a `ean_esperado_muestra_1`, extrae ese GTIN del parámetro `url` al inicio de `extraer_producto`, antes de consultar JSON-LD, meta o códigos de otros nodos. No reemplazarlo por GTINs de recomendaciones, carruseles, variantes ajenas ni el primer número válido del HTML. Esta prioridad aplica solo a la URL de muestra cuya referencia fue confirmada; para el resto de las fichas, extraer el GTIN propio del Product asociado a su URL/H1. Si URL y referencia discrepan, no inventar ni forzar: devolver None y dejar que la validación informe el conflicto.
   - `nombre`: título comercial específico de la ficha, con presentación/gramaje/variante cuando exista. No uses H1 que sea solo un rubro o etiqueta de categoría como nombre del producto; si el H1 es genérico, busca `Product.name`, `og:title` específico u otra evidencia del artículo. Si no hay un nombre comercial concreto, devolver `None`.
   - `marca`: marca real (`Product.brand`, fabricante, meta/itemprop o especificaciones del bloque principal). PROHIBIDO inferirla del nombre de la tienda, menú, distribuidor, categoría, dominio, SKU numérico o primer nodo JSON-LD genérico. PROHIBIDO inventar `'Genérica'` o `'Sin Marca'`; si falta evidencia explícita, devolver `None`.
   - `cat1` y `cat2`: deben ser dos niveles de la taxonomía del PRODUCTO y demostrar relación padre-hijo. Solo usar `Product.category`/datos estructurados asociados al `Product` principal, o breadcrumbs específicos de la ficha cuya última entrada identifique el producto actual y cuyas entradas anteriores sean categorías.
   - PROHIBIDO usar el menú global, `.cbp-category-tree`, sidebar, filtros, enlaces de categorías hermanas, nube de etiquetas, navegación o footer. No tomar el primer o segundo enlace encontrado como categoría.
   - Nunca repetir `cat1` en `cat2` para completar un campo faltante. `cat2` debe ser una subcategoría distinta y demostrablemente hija de `cat1`. Si no hay evidencia de ambos niveles, devolver `None` y descartar esa fila; no inferir relaciones por el orden en que aparecen los enlaces. Ejemplo: no convertir `BEBIDAS` > `SOCIALES` en jerarquía solo porque esos textos estén próximos en el HTML.
   - Opcionales: `precio` (float), `url` (str). Para precio JSON-LD, `content` de meta o texto visible, pasa siempre el valor original por `parsear_precio_localizado(valor)`; nunca uses `float()` directo ni `replace(',', '.')` sobre moneda localizada. Debe convertir `$65.618,10` a `65618.10`, `$58,546.60` a `58546.60`, `1.200` a `1200` y aceptar valores JSON numéricos. Si devuelve `None`, deja `precio=None`; no inventes ni infieras importes.
   - Al guardar en SQLite, soportar tanto `dict` como `list[dict]`: si devuelve lista, iterar cada variante y persistir cada EAN validado usando `almacen_productos.guardar(item)`.
   - Después de crear `productos` y `urls_visitadas`, inicializar exactamente una vez `almacen_productos = AlmacenProductosSQLite(conn)`. El helper agrega la columna `sincronizado_supabase` si falta y exige el esquema estándar con `ean TEXT PRIMARY KEY`.
   - Para cada producto válido, usar el resultado de `almacen_productos.guardar(item)`: `INSERTED` significa EAN nuevo; `UPDATED` significa actualización in-place de un EAN existente; `UNCHANGED` significa que los campos comerciales no cambiaron. Incrementar `guardadas` solo para `INSERTED`, `actualizadas` solo para `UPDATED` y `sin_cambios` solo para `UNCHANGED`; no contar `UNCHANGED` como producto nuevo.
   - AlmacenProductosSQLite.guardar(item) NO ejecuta commit. Después de persistir los productos y registrar la URL visitada, ejecutar conn.commit() dentro del mismo ciclo que procesa esa URL, antes de continuar o dormir. No diferir los commits hasta el final del scraping: la validación puede terminar el proceso al alcanzar 10 productos y perdería las escrituras pendientes.
   - PROHIBIDO ejecutar `INSERT OR REPLACE INTO productos` o escribir directamente en esa tabla: SQLite REPLACE borra y recrea la fila, altera rowid y puede reiniciar indebidamente su estado de sincronización. No usar `INSERT OR IGNORE` para ocultar conflictos de productos. Las escrituras en `urls_visitadas` siguen siendo independientes.
3. COBERTURA COMPLETA Y DISYUNTOR ANTI-BUCLE:
   - No te limites a la categoría de `url_muestra_1`: la radiografía entrega hasta 30 URLs de productos con EAN verificado en `todas_urls_muestra_conocidas`. Debes copiar TODAS esas URLs entregadas (sin inventar ni sustituirlas) en una lista literal llamada exactamente `todas_muestras`, y recorrer esa lista con un `for` que invoque `cola.appendleft(url)` para cada muestra. El validador AST comprueba que todas las URLs estén en esa lista y se siembren prioritariamente; si falta una URL o no se usa appendleft(), el scraper será rechazado. No reduzcas la lista a seis URLs ni a una sola categoría. Si la lista tiene menos de 30 elementos, utiliza todos los disponibles. El argumento `--muestra-url` también debe quedar prioritario si no estaba incluido. Solo después de sembrar todas las muestras agrega al final (`append`) URLs de `sitemaps` (`<loc>`) y enlaces de categorías, subcategorías y marcas del menú/navegación del dominio.
   - Inicializar `guardadas = 0`, `actualizadas = 0` y `sin_cambios = 0`. Si `visitadas >= 150`, `guardadas == 0` y `actualizadas == 0`, imprimir `[ANOMALIA_CERO_GUARDADAS]` y hacer `break`; no activar el disyuntor cuando sí hubo actualizaciones in-place. Los EAN sin cambios se cuentan para telemetría, pero no impiden el disyuntor si no aportan altas ni cambios comerciales.
4. SITEMAPS Y PAGINACIÓN:
   - En URLs `.xml` o contenido `<?xml`/`<urlset`/`<sitemapindex`, extraer `<loc>` con `re.findall(r'<loc>\\s*(https?://[^<\\s]+)\\s*</loc>', resp.text, re.I)`, nunca con `html.parser`.
   - `normalizar_url(u)` eliminando `#` y params basura (`utm_*`, `fbclid`, `gclid`, `orderby`, `order`, `dir`, `sort`, `limit`, `view`, `mode`, `filter*`, `filtro*`, `color`, `talle`, `size`, `min_price`, `max_price`), conservando solo estructurales (`p`, `page`, `pagina`, `offset`, `start`, `id`, `Pr`, `sku`, `categoria`).
    - Limitar paginación <= 400 y cola pendiente máxima de 10.000 URLs. ColaURLsDeduplicada.pendientes devuelve un frozenset de URLs, NO un contador: está PROHIBIDO comparar cola.pendientes > 0 (o con otro entero). Para iterar, usar while cola: o while len(cola) > 0; el consumo sigue siendo cola.popleft(). No usar collections.deque directamente: cargar `visitadas_set = cargar_urls_visitadas(cursor.fetchall())` y crear `cola = ColaURLsDeduplicada(visitadas=visitadas_set, max_pendientes=10000)`. Sembrar fichas/muestras al frente (`appendleft`) y navegación/sitemaps al final (`append`) sobre esa misma instancia. La cola descarta automáticamente las URLs que ya están visitadas o que ya están pendientes.
   - Encolar únicamente páginas HTTP/HTTPS del host de la tienda (permitiendo subdominios propios cuando correspondan). Resolver enlaces con `urljoin(url_actual, href)`; nunca concatenar `BASE_URL + href`.
    - Antes de cada append/appendleft, resolver con `urljoin`, analizar `urlsplit(...).hostname` y aceptar solo el dominio raíz de la tienda o subdominios propios; respetar límites DNS exactos. Rechazar enlaces externos aunque respondan HTTP 200.
    - No encolar dominios externos de compartir/redes: whatsapp.com, whatsappbusiness.com, wa.me, facebook.com, fb.me, instagram.com, threads.net, threads.com, twitter.com, x.com, tiktok.com, youtube.com, youtu.be, pinterest.com, linkedin.com, telegram.me y t.me; tampoco esquemas `mailto:`/`tel:`. El runtime común vuelve a bloquear estas peticiones y filtra sus href, pero el scraper debe evitar agregarlas a la cola desde el inicio.
    - Excluir recursos estáticos (.jpg, .jpeg, .png, .webp, .gif, .svg, .ico, .css, .js y fuentes). No descubrir URLs desde `img src`, `srcset` o CSS; las imágenes son datos del producto, no páginas del catálogo.
5. VELOCIDAD AIMD:
   - Con `--max-productos > 0`: `delay = 0.50` y cortar al llegar a `max_productos`.
   - Con `--max-productos == 0`: iniciar `delay = 0.90`, nunca bajar de `0.75` segundos por solicitud; acelerar suavemente `max(0.75, round(delay * 0.97, 3))` cada 35 HTTP 200 seguidos; ante 429/403/503/timeout frenar `min(8.0, max(1.5, round(delay * 2.5, 3)))` y esperar al menos 15s antes de reintentar.
4.1. FILTRADO DE URLS Y PROGRESO REAL:
   - Antes de encolar, normalizar la URL, validar host/esquema/extensión y llamar solo a `cola.append(...)` o `cola.appendleft(...)`; no mantener otra deque paralela ni agregar directamente a una lista. No se puede volver a encolar una URL que ya esté pendiente aunque todavía no haya sido visitada.
   - Cargar el historial SQLite exclusivamente con `visitadas_set = cargar_urls_visitadas(cursor.fetchall())`. Esta utilidad convierte filas `tuple` a URL `str`, quita vacíos y elimina duplicados; no insertar filas completas de SQLite en el set.
   - Antes de cada extracción, ejecutar exactamente `url_actual = cola.popleft()`; luego añadir esa URL string a `visitadas_set` y persistirla en `urls_visitadas` al terminar la descarga.
   - PROHIBIDO usar `cola.pop()`: ese método no existe en ColaURLsDeduplicada y en una deque quitaría el extremo incorrecto, rompiendo la prioridad FIFO. El único consumidor válido es `cola.popleft()`.
   - `Guardadas` debe contar únicamente filas nuevas que realmente quedaron persistidas en SQLite después de validar los campos; no contar enlaces descubiertos, productos sólo parseados ni EAN repetidos.
6. SQLITE Y CLI:
   - Soportar `--max-productos` (int, default `0`) y `--db` (str, default `"datos_{slug}.db"`).
   - Antes de inicializar `AlmacenProductosSQLite(conn)`, ejecutar sobre ESA MISMA conexión SQLite un DDL explícito: `conn.execute("CREATE TABLE IF NOT EXISTS productos (ean TEXT PRIMARY KEY, nombre TEXT, marca TEXT, cat1 TEXT, cat2 TEXT, precio REAL, url TEXT, scraped_at TEXT)")` y crear también `urls_visitadas (url TEXT PRIMARY KEY)`. No confiar en que la base existe, no abrir otra conexión y no inicializar el helper antes del DDL. El validador AST exige que la creación completa de `productos` aparezca antes de `AlmacenProductosSQLite(conn)`; un scraper sin ese orden se rechaza sin smoke test.
   - El helper `AlmacenProductosSQLite(conn)` agrega/mantiene `sincronizado_supabase INTEGER NOT NULL DEFAULT 0`.
   - Imprimir `[PROGRESO] Visitadas: X | Guardadas: Y | Actualizadas: U | Sin cambios: S | Cola: Z | Delay: {delay}s` con `flush=True`. `Guardadas` representa solo altas nuevas; las actualizaciones y coincidencias sin cambio se informan separadamente.
7. SINTAXIS PYTHON ESTRICTA:
   - PROHIBIDO usar el operador walrus (`:=`) o asignaciones encadenadas como `x += t = 1`. Usa siempre incrementos simples en una línea (`visitadas += 1`).


REGLAS REFORZADAS CONTRA ERRORES HISTÓRICOS:
8. La cola debe implementar prioridad REAL y deduplicación verificable: usar `ColaURLsDeduplicada` del proyecto, sembrar URLs de muestra con `appendleft()` y descubrimientos/paginación con `append()` sobre la misma instancia. El validador AST rechaza `deque` sin deduplicación pendiente (`QUEUE_DEDUP_REQUIRED`).
9. Justificar selectores con evidencias de radiografía. Priorizar Product/Offer/brand/gtin en JSON-LD, meta itemprop, data-* y nodos cercanos al EAN. No asumir estructuras por plataforma.
10. La presencia global de un EAN en el HTML NO demuestra que pertenezca a la ficha principal: puede aparecer en recomendaciones, carruseles o productos relacionados. Solo tratar `ean_esperado_muestra_1` como referencia obligatoria cuando `ean_ref_contextual_producto=true`. Si `ean_ref_contextual_producto=false`, el EAN de entrada aparece fuera del contexto del producto y NO debe forzarse ni inventarse; identificar el producto por URL + H1 + su bloque principal y extraer el GTIN real asociado a ese producto. Priorizar meta `product:gtin`/`itemprop=gtin` y JSON-LD Product cuyo `url` coincida con la página o cuyo `name` coincida con el H1. Nunca sobrescribir un EAN de alta confianza con el primer Product genérico de JSON-LD; si las fuentes del mismo producto discrepan y no se puede resolver por identidad, devolver None.
11. Buscar marca en JSON-LD, meta/itemprop, nodo explícito o especificaciones. No inferirla del nombre sin evidencia.
12. CATEGORÍAS CON EVIDENCIA DE FICHA: aceptar `Product.category` o `BreadcrumbList`/breadcrumb HTML solo cuando esté ligado a la ficha actual, el último elemento identifique el producto actual y los anteriores demuestren una ruta real padre-hijo. PROHIBIDO usar `.cbp-category-tree`, menú global, sidebars, filtros, navegación, footer o enlaces de categorías hermanas. `cat2` debe ser distinta y una subcategoría demostrablemente hija de `cat1`; nunca duplicar `cat1` para rellenar el campo. Si no se puede probar la relación, devolver `None` y descartar la fila. El H1 igual a un rubro/categoría no es un nombre de producto válido: exigir `Product.name` o título específico de producto.
13. Respetar --db literalmente, crear las tablas necesarias y comprobar que el EAN esperado queda guardado solo cuando `ean_ref_contextual_producto=true`; si no hay EAN de referencia contextual, comprobar que se persiste el GTIN real de la ficha principal, nunca el de productos recomendados.
14. Reutilizar requests.Session(), timeouts, reintentos con backoff para 429/5xx y cierre ordenado. No paralelizar sin límite dentro de una tienda.
15. Si la memoria registra una causa recurrente, explicar en ===ANALISIS=== qué decisión concreta la previene; no repetir una solución fallida sin hipótesis nueva.
16. VALIDACIÓN SEMÁNTICA DE CADA FILA: nunca mapear el nombre del comercio, su ciudad, dominio, encabezado, footer o plataforma (PrestaShop, Shopify, WooCommerce, Tienda Nube, Magento, VTEX, etc.) a `marca`. La marca solo se extrae de evidencia de producto (Product.brand, fabricante, meta/itemprop o bloque de especificaciones). Si no existe evidencia explícita, devolver None.
17. `cat1` y `cat2` deben ser categorías del producto y formar una jerarquía real. PROHIBIDO extraer `Marcas`, menús, filtros, breadcrumbs globales, títulos del sitio, EAN/GTIN o el nombre del producto como categoría. No emparejar categorías hermanas (ej. Aceites > Sal). Si no se puede demostrar la relación padre-hijo, devolver None y no guardar esa fila.
18. Antes de insertar en SQLite, validar cada dict/list item de forma independiente: EAN GS1, nombre comercial, marca real, cat1 y cat2 coherentes. Rechazar la fila completa ante cualquier campo desplazado o dudoso; nunca completar campos con valores de otra columna ni inventarlos.

19. CONTRATO CLI DEL RUNTIME:
    - Las únicas opciones CLI requeridas son --max-productos (int, default 0) y --db (str, default derivado del slug).
    - PROHIBIDO declarar --base-url, --muestra-url u otras opciones adicionales como obligatorias (required=True).
    - Si el código acepta --base-url o --muestra-url, deben ser opcionales y tener defaults derivados de RADIOGRAFIA. El scraper debe poder ejecutarse en producción con solo --db y --max-productos.
   - Los nombres de atributos de argparse convierten guiones en guiones bajos: para `--muestra-url` usar siempre `args.muestra_url`, nunca `args.muestra-url` (Python lo interpreta como una resta). Lo mismo aplica a `--base-url` → `args.base_url`.

20. ALMACENAMIENTO SQLITE SIN REEMPLAZO DE EAN:
    - Inicializar `AlmacenProductosSQLite(conn)` después de crear las tablas y reutilizar esa instancia durante toda la corrida.
    - Persistir cada producto con `almacen_productos.guardar(item)`; el helper devuelve `INSERTED`, `UPDATED` o `UNCHANGED`.
    - El helper conserva el `rowid` de los EAN existentes; los cambios comerciales actualizan la fila en sitio y ponen `sincronizado_supabase=0`; los productos sin cambios conservan su flag de sync.
    - Está prohibido `INSERT OR REPLACE` en `productos`: no usar delete+insert para actualizar un EAN existente. No cambiar los umbrales ni la validación semántica de producto.

FORMATO DE RESPUESTA OBLIGATORIO:
===ESTRATEGIA===
(1 línea)
===ANALISIS===
(2-3 líneas)
===CODIGO===
(Código Python completo y válido, sin bloques ```)
"""


def cargar_memoria_patrones() -> Dict[str, Any]:
    with LOCK_ESTADO:
        return _leer_o_hidratar_json(MEMORIA_PATRONES_FILE, "memoria_patrones", DEFAULT_MEMORIA)


def construir_contexto_memoria_compacto(plataforma: str) -> str:
    memoria = cargar_memoria_patrones()
    sensores = cargar_sensores_evolutivos()
    plat_key = (plataforma or "Desconocida").strip()
    bloques: List[str] = []

    patrones_plat = memoria.get("plataformas", {}).get(plat_key, {}).get("patrones", []) or []
    patrones_globales = memoria.get("patrones_globales", []) or []
    patrones = (patrones_plat[:4] + patrones_globales[:2])[:6]
    if patrones:
        resumen = []
        for i, patron in enumerate(patrones, 1):
            if not isinstance(patron, dict):
                resumen.append(f"#{i} regla global={str(patron)[:500]}")
                continue
            selectores = patron.get("selectores_css") or []
            resumen.append(
                f"#{i} dominio={patron.get('dominio_origen', '?')} score={patron.get('score', '?')} "
                f"fuentes={patron.get('fuentes_datos', [])} selectores={selectores[:8]}\n"
                f"{str(patron.get('snippet_extractor', ''))[:650]}"
            )
        bloques.append("PATRONES VALIDADOS (referencias, no copiar a ciegas):\n" + "\n---\n".join(resumen))

    evitar = (
        (memoria.get("anti_patrones", {}).get(plat_key, []) or [])[-6:]
        + (memoria.get("anti_patrones", {}).get("GENERAL", []) or [])[-5:]
        + (memoria.get("reglas_evolutivas_globales", []) or [])[-6:]
    )
    if evitar:
        bloques.append("REGLAS APRENDIDAS QUE DEBEN APLICARSE:\n" + "\n".join(f"- {r}" for r in dict.fromkeys(evitar)))

    errores = [
        e for e in (memoria.get("errores_recurrentes") or [])
        if isinstance(e, dict) and e.get("plataforma") in (plat_key, "GENERAL")
    ]
    errores.sort(key=lambda e: (int(e.get("veces", 0)), str(e.get("ultima_vez", ""))), reverse=True)
    if errores:
        lineas = [
            f"- {e.get('error_key')} x{e.get('veces', 1)}; detalle={str(e.get('detalle', ''))[:180]}; "
            f"prevención={str(e.get('prevencion', ''))[:220]}"
            for e in errores[:6]
        ]
        bloques.append("ERRORES RECURRENTES: prevení estos fallos y no repitas reparaciones fallidas:\n" + "\n".join(lineas))

    basura = sensores.get("params_basura_globales", []) or []
    if basura:
        bloques.append("PARAMS TRAMPA APRENDIDOS: " + ", ".join(basura[:35]))

    presupuesto = sensores.get("presupuesto_caracteres", {}) or {}
    pesos = sensores.get("keywords_nodos", {}) or {}
    meta = sensores.get("keywords_meta", {}) or {}
    bread = sensores.get("keywords_breadcrumbs", {}) or {}
    bloques.append("SENSORES EVOLUTIVOS: " + json.dumps({
        "presupuesto": presupuesto,
        "keywords_nodos_top": sorted(pesos.items(), key=lambda x: x[1], reverse=True)[:12],
        "keywords_meta_top": sorted(meta.items(), key=lambda x: x[1], reverse=True)[:8],
        "keywords_breadcrumbs_top": sorted(bread.items(), key=lambda x: x[1], reverse=True)[:8],
        "fuentes_exitosas": sensores.get("fuentes_exitosas_por_plataforma", {}).get(plat_key, {}),
    }, ensure_ascii=False, separators=(",", ":")))
    return "\n\n".join(bloques)[:9000]

def parsear_respuesta_delimitada(texto_raw: str) -> Tuple[str, str, str]:
    m_est = re.search(r"===ESTRATEGIA===\s*(.*?)\s*===ANALISIS===", texto_raw, flags=re.DOTALL)
    m_ana = re.search(r"===ANALISIS===\s*(.*?)\s*===CODIGO===", texto_raw, flags=re.DOTALL)
    m_cod = re.search(r"===CODIGO===\s*(.*?)(?:\n===FIN===|\Z)", texto_raw, flags=re.DOTALL)

    estrategia = m_est.group(1).strip() if m_est else "Crawling AIMD + Anti-Facetas + JSON-LD/HTML"
    analisis = m_ana.group(1).strip() if m_ana else "Extracción de 5 campos con validación GS1"
    codigo_raw = m_cod.group(1).strip() if m_cod else texto_raw.strip()

    if "```" in codigo_raw:
        bloques = re.findall(r"```(?:python)?\n(.*?)```", codigo_raw, flags=re.DOTALL | re.IGNORECASE)
        if bloques:
            codigo_raw = bloques[0].strip()
        else:
            codigo_raw = re.sub(r"^```[a-zA-Z]*\n", "", codigo_raw)
            codigo_raw = re.sub(r"\n```$", "", codigo_raw).strip()

    lineas = codigo_raw.replace("\t", "    ").splitlines()
    while lineas and not re.match(
        r"^\s*(?:from\s+\S+\s+import|import\s+|def\s+|class\s+|#)", lineas[0]
    ):
        lineas.pop(0)

    codigo_limpio = "\n".join(lineas).strip()
    return estrategia, analisis, (codigo_limpio + "\n" if codigo_limpio else "")


def generar_codigo_scraper(
    radiografia: Dict[str, Any],
    feedback_error: str = "",
) -> Tuple[str, str, str, str]:
    ctx_mem = construir_contexto_memoria_compacto(str(radiografia.get("plataforma_detectada", "")))
    partes = [REGLAS_SCRAPER_PROMPT]
    if ctx_mem:
        partes.append(ctx_mem)
    partes.append(f"RADIOGRAFIA:\n{json.dumps(radiografia, ensure_ascii=False, separators=(',', ':'))}")
    if feedback_error:
        partes.append(
            "CORRECCIÓN SOBRE FALLO ANTERIOR (debe lograr >=10 productos válidos con --max-productos 10):\n"
            f"{feedback_error}"
        )

    prompt = "\n\n".join(partes)
    # La caché depende del prompt completo: los cambios de memoria/radiografía la invalidan.
    huella_prompt = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]
    clave_cache = "" if feedback_error else (
        f"gen:{radiografia.get('dominio')}:{radiografia.get('ean_esperado_muestra_1')}:{huella_prompt}"
    )

    texto_resp, modelo_usado = consultar_gemini_con_pool(
        prompt=prompt,
        clave_cache=clave_cache,
        ttl_cache_seg=900,
        log_fn=lambda m: print(f"     -> {m}", flush=True),
    )
    estrategia, analisis, codigo = parsear_respuesta_delimitada(texto_resp)
    try:
        compile(codigo, "<scraper_generado>", "exec")
    except SyntaxError as se:
        raise ValueError(f"SyntaxError en código generado (línea {se.lineno}): {se.msg}") from se
    return estrategia, analisis, codigo, modelo_usado
