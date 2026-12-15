import json
import re
from typing import Any, Dict, List, Tuple

from config import MEMORIA_PATRONES_FILE
from core.gemini_pool import consultar_gemini_con_pool
from core.memoria_evolutiva import LOCK_ESTADO, _leer_o_hidratar_json
from generador.radiografia import cargar_sensores_evolutivos

DEFAULT_MEMORIA: Dict[str, Any] = {
    "version": 2,
    "total_exitos": 0,
    "plataformas": {},
    "patrones_globales": [],
    "anti_patrones": {},
    "reglas_evolutivas_globales": [],
}

REGLAS_SCRAPER_PROMPT = """
Eres un ingeniero senior de Web Scraping en Python. Genera un scraper completo, rápido, profundo y anti-trampas para esta tienda NO-VTEX.

REGLAS OBLIGATORIAS:
1. Librerías permitidas: `requests`, `bs4` (BeautifulSoup), `sqlite3`, `re`, `json`, `time`, `datetime` (`datetime.now(timezone.utc).isoformat()`), `urllib.parse`, `argparse`, `collections`.
2. Implementar `def extraer_producto(url: str, html: str) -> list[dict] | dict | None:` devolviendo un dict o una LISTA de dicts (si la ficha tiene múltiples variantes/tonos/presentaciones con distintos EAN en JSON-LD `hasVariant`/`offers`, `__NEXT_DATA__` o estado JS). Cada variante debe tener:
   - `ean`: string numérico REAL extraído del HTML/JSON-LD/meta de la tienda y válido por GS1 Módulo 10 (8, 12, 13 o 14 dígitos). Excluir balanza/internos (EAN-13 que empiece con 20..29, o EAN-8/12 que empiece con 2). Conservar ISBN (`978`/`979`). PROHIBIDO calcular o fabricar EANs sintéticos a partir de IDs/SKUs; si el producto no trae EAN real en la página, devolver `None`.
   - `nombre`: nombre limpio del producto (incluyendo variante/tono/gramaje si hay varias).
   - `marca`: marca real (JSON-LD, meta, `.brand`, especificaciones). PROHIBIDO inventar `'Genérica'` o `'Sin Marca'`; si falta marca real, devolver `None`.
   - `cat1`: categoría principal real. PROHIBIDO usar `'Inicio'`, `'Home'`, `'Tienda'`, `'Productos'`, `'Catálogo'`, `'Otros'`, `'General'`; si no hay categoría real, devolver `None`.
   - `cat2`: subcategoría real; si la tienda solo tiene 1 nivel de categoría, repetir `cat1` en `cat2` (nunca dejar `cat2` vacío).
   - Opcionales: `precio` (float), `url` (str).
   - Al guardar en SQLite, soportar tanto `dict` como `list[dict]`: si devuelve lista, iterar cada variante e insertar cada EAN válido.
3. COBERTURA COMPLETA Y DISYUNTOR ANTI-BUCLE:
   - No te limites a la categoría de `url_muestra_1`: sembrar `todas_urls_muestra_conocidas` al frente (`appendleft`), y al final (`append`) agregar URLs de `sitemaps` (`<loc>`) más enlaces de categorías, subcategorías y marcas del menú/navegación del dominio.
   - Si `visitadas >= 150` y `guardadas == 0`, imprimir `[ANOMALIA_CERO_GUARDADAS]` y hacer `break`.
4. SITEMAPS Y PAGINACIÓN:
   - En URLs `.xml` o contenido `<?xml`/`<urlset`/`<sitemapindex`, extraer `<loc>` con `re.findall(r'<loc>\\s*(https?://[^<\\s]+)\\s*</loc>', resp.text, re.I)`, nunca con `html.parser`.
   - `normalizar_url(u)` eliminando `#` y params basura (`utm_*`, `fbclid`, `gclid`, `orderby`, `order`, `dir`, `sort`, `limit`, `view`, `mode`, `filter*`, `filtro*`, `color`, `talle`, `size`, `min_price`, `max_price`), conservando solo estructurales (`p`, `page`, `pagina`, `offset`, `start`, `id`, `Pr`, `sku`, `categoria`).
   - Limitar paginación <= 400 y tope 100.000 URLs. Sembrar fichas/muestras al frente (`appendleft`) y navegación/sitemaps al final (`append`).
5. VELOCIDAD AIMD:
   - Con `--max-productos > 0`: `delay = 0.20` y cortar al llegar a `max_productos`.
   - Con `--max-productos == 0`: iniciar `delay = 0.45`, acelerar `max(0.06, round(delay * 0.85, 3))` cada 35 HTTP 200 seguidos; ante 429/403/503/timeout frenar `min(3.5, round(delay * 2.2, 3))` y esperar 10s.
6. SQLITE Y CLI:
   - Soportar `--max-productos` (int, default `0`) y `--db` (str, default `"datos_{slug}.db"`).
   - Tablas: `productos (ean TEXT PRIMARY KEY, nombre TEXT, marca TEXT, cat1 TEXT, cat2 TEXT, precio REAL, url TEXT, scraped_at TEXT)` y `urls_visitadas (url TEXT PRIMARY KEY)`.
   - Imprimir `[PROGRESO] Visitadas: X | Guardadas: Y | Cola: Z | Delay: {delay}s` con `flush=True`.
7. SINTAXIS PYTHON ESTRICTA:
   - PROHIBIDO usar el operador walrus (`:=`) o asignaciones encadenadas como `x += t = 1`. Usa siempre incrementos simples en una línea (`visitadas += 1`).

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

    patrones = memoria.get("plataformas", {}).get(plat_key, {}).get("patrones", [])[:3]
    if patrones:
        resumen = [
            f"#{i} ({p.get('dominio_origen')}): Fuentes={p.get('fuentes_datos')} | Selectores={p.get('selectores_css')[:8]}\n"
            f"{p.get('snippet_extractor', '')[:900]}"
            for i, p in enumerate(patrones, 1)
        ]
        bloques.append(f"PATRONES VALIDADOS '{plat_key}':\n" + "\n---\n".join(resumen))

    evitar = (
        memoria.get("anti_patrones", {}).get(plat_key, [])[-4:]
        + memoria.get("anti_patrones", {}).get("GENERAL", [])[-3:]
        + memoria.get("reglas_evolutivas_globales", [])[-4:]
    )
    if evitar:
        bloques.append("EVITAR:\n" + "\n".join(f"- {r}" for r in evitar))

    basura = sensores.get("params_basura_globales", [])
    if basura:
        bloques.append("PARAMS TRAMPA: " + ", ".join(basura[:25]))

    return "\n\n".join(bloques)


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
    clave_cache = "" if feedback_error else f"gen:{radiografia.get('dominio')}:{radiografia.get('ean_esperado_muestra_1')}"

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
