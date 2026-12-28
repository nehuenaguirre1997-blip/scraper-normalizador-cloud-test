from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Tuple
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from config import SENSORES_RADIOGRAFIA_FILE
from core.memoria_evolutiva import LOCK_ESTADO, _leer_o_hidratar_json
from core.supabase_sync import guardar_estado_cloud
from core.validacion_producto import validar_ean_gs1

HEADERS_HTTP = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "es-AR,es;q=0.9,en;q=0.8",
}

DEFAULT_SENSORES: Dict[str, Any] = {
    "version": 3,
    "corridas_analizadas": 0,
    "promoted_learning_candidate_ids": [],
    "keywords_nodos": {
        "brand": 10, "marca": 10, "ean": 10, "gtin": 10, "barcode": 9,
        "codigo": 8, "sku": 7, "manufacturer": 8, "fabricante": 8,
        "ficha": 6, "spec": 6, "atributo": 6,
    },
    "keywords_breadcrumbs": {
        "breadcrumb": 10, "migas": 9, "ruta": 8, "path": 7, "category": 7, "categoria": 7,
    },
    "keywords_meta": {
        "title": 8, "brand": 10, "price": 7, "gtin": 10, "ean": 10,
        "sku": 7, "category": 8, "product": 8, "og:": 7,
    },
    "presupuesto_caracteres": {
        "json_ld_max": 1400,
        "max_nodos_clave": 6,
        "ventana_ean_radio": 320,
        "max_links_internos": 20,
    },
    "params_basura_globales": [
        "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
        "fbclid", "gclid", "orderby", "order", "dir", "sort", "limit",
        "view", "mode", "filter", "filtro", "color", "talle", "size",
        "min_price", "max_price", "precio_min", "precio_max",
    ],
}


def cargar_sensores_evolutivos() -> Dict[str, Any]:
    with LOCK_ESTADO:
        return _leer_o_hidratar_json(SENSORES_RADIOGRAFIA_FILE, "sensores_radiografia", DEFAULT_SENSORES)


def guardar_sensores_evolutivos(sensores: Dict[str, Any], sync_nube: bool = True) -> None:
    import os
    ruta_tmp = SENSORES_RADIOGRAFIA_FILE + ".tmp"
    with LOCK_ESTADO:
        with open(ruta_tmp, "w", encoding="utf-8") as f:
            json.dump(sensores, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(ruta_tmp, SENSORES_RADIOGRAFIA_FILE)
    if sync_nube:
        guardar_estado_cloud("sensores_radiografia", sensores)


def registrar_fallo_sensor(plataforma: str, error_key: str, detalle: str = "") -> None:
    """Ajusta de forma acotada los sensores de radiografía según fallos comprobados."""
    sensores = cargar_sensores_evolutivos()
    sensores.setdefault("aprendizaje_fallos", {})
    plat = (plataforma or "GENERAL").strip() or "GENERAL"
    fila = sensores["aprendizaje_fallos"].setdefault(plat, {})
    fila[error_key] = int(fila.get(error_key, 0)) + 1
    fila["ultima_vez"] = datetime.now(timezone.utc).isoformat()
    if detalle:
        fila["ultimo_detalle"] = str(detalle)[:220]

    nodos = sensores.setdefault("keywords_nodos", {})
    metas = sensores.setdefault("keywords_meta", {})
    presupuesto = sensores.setdefault("presupuesto_caracteres", {})
    if error_key == "MISSING_BRAND":
        for k in ("brand", "marca", "manufacturer", "fabricante"):
            nodos[k] = min(20, int(nodos.get(k, 10)) + 1)
        presupuesto["max_nodos_clave"] = min(12, int(presupuesto.get("max_nodos_clave", 6)) + 1)
    elif error_key == "EAN_NOT_FOUND":
        for k in ("ean", "gtin", "barcode", "codigo"):
            nodos[k] = min(20, int(nodos.get(k, 10)) + 1)
        presupuesto["ventana_ean_radio"] = min(600, int(presupuesto.get("ventana_ean_radio", 320)) + 80)
    elif error_key == "BAD_CATEGORY":
        for k in ("category", "categoria"):
            metas[k] = min(20, int(metas.get(k, 8)) + 1)
        for k in ("breadcrumb", "migas", "ruta", "category", "categoria"):
            sensores.setdefault("keywords_breadcrumbs", {})[k] = min(
                20, int(sensores["keywords_breadcrumbs"].get(k, 7)) + 1
            )
    elif error_key in ("PAGINATION", "ZERO_SAVED", "STAGNATION"):
        presupuesto["max_links_internos"] = min(40, int(presupuesto.get("max_links_internos", 20)) + 5)
        if error_key == "ZERO_SAVED":
            presupuesto["ventana_ean_radio"] = min(600, int(presupuesto.get("ventana_ean_radio", 320)) + 40)

    sensores["version"] = 3
    guardar_sensores_evolutivos(sensores, sync_nube=True)


def registrar_exito_sensor(plataforma: str, fuentes: List[str]) -> None:
    sensores = cargar_sensores_evolutivos()
    plat = (plataforma or "GENERAL").strip() or "GENERAL"
    obs = sensores.setdefault("fuentes_exitosas_por_plataforma", {}).setdefault(plat, {})
    for fuente in fuentes:
        if fuente:
            obs[fuente] = int(obs.get(fuente, 0)) + 1
    guardar_sensores_evolutivos(sensores, sync_nube=True)


def _compactar_espacios(texto: str) -> str:
    return re.sub(r"\s+", " ", texto).strip()


def obtener_pistas_sitemap(base_url: str) -> Dict[str, Any]:
    sitemaps: List[str] = []
    muestras_urls: List[str] = []
    total_locs = 0

    try:
        r_rob = requests.get(f"{base_url}/robots.txt", headers=HEADERS_HTTP, timeout=7)
        if r_rob.status_code == 200:
            for line in r_rob.text.splitlines():
                if line.lower().startswith("sitemap:"):
                    sm = line.split(":", 1)[1].strip()
                    if sm not in sitemaps:
                        sitemaps.append(sm)
    except Exception:
        pass

    if not sitemaps:
        sitemaps.append(f"{base_url}/sitemap.xml")

    for sm_url in sitemaps[:2]:
        try:
            r_sm = requests.get(sm_url, headers=HEADERS_HTTP, timeout=8)
            if r_sm.status_code == 200 and "<loc>" in r_sm.text:
                locs = re.findall(r"<loc>\s*(.*?)\s*</loc>", r_sm.text, flags=re.IGNORECASE)
                total_locs += len(locs)
                for loc in locs[:30]:
                    loc = loc.strip()
                    if loc.endswith(".xml") and loc not in sitemaps:
                        sitemaps.append(loc)
                    elif len(muestras_urls) < 10:
                        muestras_urls.append(loc)
        except Exception:
            continue

    return {
        "sitemaps_detectados": sitemaps[:4],
        "urls_ejemplo_sitemap": muestras_urls[:10],
        "total_urls_estimadas_sitemap": total_locs,
    }



def _normalizar_texto_producto(valor: Any) -> str:
    import unicodedata

    texto = unicodedata.normalize("NFKD", str(valor or ""))
    texto = texto.encode("ascii", "ignore").decode("ascii").lower()
    return " ".join(re.findall(r"[a-z0-9]+", texto))


def _coincide_producto_con_titulo(referencia: Any, titulo: Any) -> bool:
    ref = _normalizar_texto_producto(referencia)
    h1 = _normalizar_texto_producto(titulo)
    if len(ref) < 8 or len(h1) < 8:
        return False
    if ref in h1 or h1 in ref:
        return True

    ignorar = {"de", "del", "la", "las", "los", "el", "para", "con", "por", "x"}
    tokens_ref = {t for t in ref.split() if len(t) > 2 and t not in ignorar}
    tokens_h1 = {t for t in h1.split() if len(t) > 2 and t not in ignorar}
    if not tokens_ref or not tokens_h1:
        return False
    comunes = tokens_ref & tokens_h1
    cobertura_ref = len(comunes) / len(tokens_ref)
    cobertura_h1 = len(comunes) / len(tokens_h1)
    return cobertura_ref >= 0.78 and cobertura_h1 >= 0.58


def _recorrer_productos_jsonld(valor: Any):
    if isinstance(valor, list):
        for elemento in valor:
            yield from _recorrer_productos_jsonld(elemento)
        return
    if not isinstance(valor, dict):
        return

    tipo = valor.get("@type")
    tipos = tipo if isinstance(tipo, list) else [tipo]
    es_producto = any(
        str(t or "").rstrip("/").split("/")[-1].split(":")[-1].lower() == "product"
        for t in tipos
    )
    if es_producto:
        yield valor

    for clave in ("@graph", "mainEntity", "hasVariant", "itemListElement", "offers", "itemOffered"):
        hijo = valor.get(clave)
        if isinstance(hijo, (dict, list)):
            yield from _recorrer_productos_jsonld(hijo)


def _normalizar_ruta_producto(url: str) -> str:
    parsed = urlparse(str(url or ""))
    return (parsed.path or "/").rstrip("/").lower() or "/"


def _gtins_de_nodo_producto(nodo: Dict[str, Any]) -> set[str]:
    codigos: set[str] = set()
    for clave in ("gtin", "gtin8", "gtin12", "gtin13", "gtin14", "ean", "barcode"):
        valor = nodo.get(clave)
        valores = valor if isinstance(valor, list) else [valor]
        for item in valores:
            if isinstance(item, (str, int)):
                limpio = re.sub(r"\D", "", str(item))
                if limpio:
                    codigos.add(limpio)
    return codigos



def _host_producto_normalizado(url: str) -> str:
    host = (urlparse(str(url or "")).hostname or "").lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def _url_jsonld_coincide_con_pagina(url_producto: Any, url_pagina: str) -> bool:
    if not url_producto:
        return False
    try:
        url_resuelta = urljoin(url_pagina, str(url_producto))
        host_pagina = _host_producto_normalizado(url_pagina)
        host_producto = _host_producto_normalizado(url_resuelta)
        return bool(
            host_pagina
            and host_producto
            and host_pagina == host_producto
            and _normalizar_ruta_producto(url_resuelta)
            == _normalizar_ruta_producto(url_pagina)
        )
    except Exception:
        return False


def _valor_texto_jsonld(valor: Any, max_len: int = 180) -> str:
    if isinstance(valor, dict):
        valor = valor.get("name") or valor.get("@id") or valor.get("url") or ""
    elif isinstance(valor, list):
        valor = next((x for x in valor if isinstance(x, (str, int))), "")
    return _compactar_espacios(str(valor or ""))[:max_len]


def _extraer_contexto_productos_jsonld(
    soup: BeautifulSoup,
    url_pagina: str,
    titulo_pagina: str = "",
    max_productos: int = 24,
) -> Dict[str, Any]:
    """Extrae todos los nodos Product como evidencia compacta, sin truncar el JSON-LD antes de identificar el producto."""
    productos: List[Dict[str, Any]] = []
    vistos = set()
    total = 0
    max_incluir = max(1, int(max_productos))

    for indice_script, script in enumerate(
        soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)}),
        start=1,
    ):
        texto = script.string or script.get_text() or ""
        if not texto.strip():
            continue
        try:
            datos = json.loads(texto)
        except Exception:
            continue

        for producto in _recorrer_productos_jsonld(datos):
            nombre = _valor_texto_jsonld(producto.get("name"))
            urls = [
                _valor_texto_jsonld(producto.get("url")),
                _valor_texto_jsonld(producto.get("@id")),
            ]
            urls = [u for u in urls if u]
            gtins = sorted(_gtins_de_nodo_producto(producto))
            clave = (
                _normalizar_texto_producto(nombre),
                tuple(urls),
                tuple(gtins),
            )
            if clave in vistos:
                continue
            vistos.add(clave)
            total += 1

            url_coincide = any(
                _url_jsonld_coincide_con_pagina(valor, url_pagina)
                for valor in urls
            )
            nombre_coincide = bool(
                nombre and titulo_pagina
                and _coincide_producto_con_titulo(nombre, titulo_pagina)
            )
            marca = _valor_texto_jsonld(producto.get("brand"), max_len=100)
            resumen = {
                "indice_script": indice_script,
                "indice_producto": total,
                "nombre": nombre,
                "url": urls[0] if urls else "",
                "id": urls[1] if len(urls) > 1 else "",
                "gtins": gtins[:12],
                "marca": marca,
                "sku": _valor_texto_jsonld(producto.get("sku"), max_len=80),
                "url_coincide_pagina": url_coincide,
                "nombre_coincide_h1": nombre_coincide,
                "candidato_producto_principal": bool(url_coincide or nombre_coincide),
            }
            if len(productos) < max_incluir:
                productos.append(resumen)

    return {
        "total_productos_detectados": total,
        "productos_incluidos": len(productos),
        "productos_omitidos_por_limite": max(0, total - len(productos)),
        "productos": productos,
    }


def _es_bloque_recomendado(nodo: Any) -> bool:
    # BeautifulSoup decompose() clears attrs on removed tags. The fallback
    # keeps a snapshot of descendants, so tolerate already-decomposed nodes.
    atributos = getattr(nodo, "attrs", None) or {}
    clases = atributos.get("class") or []
    if isinstance(clases, str):
        clases = [clases]
    firma = (
        " ".join(str(x) for x in clases)
        + " " + str(atributos.get("id") or "")
    ).lower()
    return bool(
        re.search(
            r"(related|recomend|similar|complement|carousel|sugerid|cross.?sell|upsell)",
            firma,
        )
    )


def _itemprop_tokens(nodo: Any) -> set[str]:
    return {
        token.strip().lower()
        for token in re.split(r"\s+", str(nodo.get("itemprop") or ""))
        if token.strip()
    }


def _valor_itemprop(nodo: Any) -> str:
    return str(
        nodo.get("href") or nodo.get("content") or nodo.get("value")
        or nodo.get("data-url") or nodo.get_text(" ", strip=True) or ""
    ).strip()


def _scope_microdata_es_producto_principal(
    nodo_gtin: Any,
    url: str,
    titulo: str,
) -> bool:
    scope = None
    for ancestro in [nodo_gtin, *nodo_gtin.parents]:
        if not ancestro.has_attr("itemscope"):
            continue
        tipos = str(ancestro.get("itemtype") or "").split()
        if any(
            tipo.rstrip("/").split("/")[-1].split(":")[-1].lower() == "product"
            for tipo in tipos
        ):
            scope = ancestro
            break
    if scope is None:
        return False

    # Any related/recommended ancestor invalidates this product scope.
    for ancestro in [scope, *scope.parents]:
        if _es_bloque_recomendado(ancestro):
            return False
        if getattr(ancestro, "name", "") in {"body", "html"}:
            break

    ruta_actual = _normalizar_ruta_producto(url)
    nombre_scope = ""
    url_scope = ""
    for campo in scope.find_all(attrs={"itemprop": True}):
        tokens = _itemprop_tokens(campo)
        if "name" in tokens and not nombre_scope:
            nombre_scope = _valor_itemprop(campo)
        if "url" in tokens and not url_scope:
            url_scope = _valor_itemprop(campo)
    url_coincide = bool(
        url_scope
        and _normalizar_ruta_producto(urljoin(url, url_scope)) == ruta_actual
    )
    nombre_coincide = bool(
        nombre_scope
        and _normalizar_texto_producto(nombre_scope)
        == _normalizar_texto_producto(titulo)
    )
    return url_coincide or nombre_coincide


def _texto_contenedor_sin_recomendaciones(nodo: Any) -> str:
    # Some templates put the related-products carousel inside the same large
    # product wrapper. Remove those descendants before scanning for the GTIN.
    copia = BeautifulSoup(str(nodo), "html.parser")
    for descendiente in list(copia.find_all(True)):
        if _es_bloque_recomendado(descendiente):
            descendiente.decompose()
    return copia.get_text(" ", strip=True)


def _ean_en_contexto_producto(
    soup: BeautifulSoup,
    url: str,
    ean: str,
    titulo_producto: str = "",
) -> str:
    """Vincula el GTIN al Product principal; coincidencias globales no alcanzan."""
    esperado = re.sub(r"\D", "", str(ean or ""))
    if not esperado:
        return ""

    h1_tag = soup.find("h1")
    h1 = h1_tag.get_text(" ", strip=True) if h1_tag else str(titulo_producto or "")
    claves_meta = {"product:gtin", "product:ean", "gtin", "gtin8", "gtin12", "gtin13", "gtin14", "ean"}
    for meta in soup.find_all("meta"):
        # Open Graph/name metadata belongs to the page head. Do not treat an
        # itemprop meta in an unrelated microdata Product as page-level metadata.
        clave = str(meta.get("property") or meta.get("name") or "").strip().lower()
        contenido = re.sub(r"\D", "", str(meta.get("content") or ""))
        if (clave in claves_meta or clave.endswith(":gtin")) and contenido == esperado:
            return "meta_producto"

    for nodo in soup.find_all(attrs={"itemprop": True}):
        itemprops = _itemprop_tokens(nodo)
        if not any(re.search(r"(?:gtin|ean|barcode)", token) for token in itemprops):
            continue
        valor = (
            nodo.get("content") or nodo.get("value")
            or nodo.get("data-gtin") or nodo.get("data-ean")
            or nodo.get_text(" ", strip=True)
        )
        if re.sub(r"\D", "", str(valor or "")) != esperado:
            continue
        if _scope_microdata_es_producto_principal(nodo, url, h1):
            return "itemprop_producto"

    ruta_actual = _normalizar_ruta_producto(url)
    for script in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)}):
        texto = script.string or script.get_text() or ""
        if not texto.strip():
            continue
        try:
            datos = json.loads(texto)
        except Exception:
            continue
        for producto in _recorrer_productos_jsonld(datos):
            if esperado not in _gtins_de_nodo_producto(producto):
                continue
            rutas = [producto.get("url"), producto.get("@id")]
            url_coincide = any(
                valor and _normalizar_ruta_producto(urljoin(url, str(valor))) == ruta_actual
                for valor in rutas
            )
            nombre_coincide = _coincide_producto_con_titulo(producto.get("name"), h1)
            if url_coincide:
                return "jsonld_url_producto"
            if nombre_coincide:
                return "jsonld_nombre_producto"

    if h1_tag:
        patron = re.compile(r"(?<!\d)" + re.escape(esperado) + r"(?!\d)")
        for padre in h1_tag.parents:
            if getattr(padre, "name", "") in {"body", "html"}:
                break
            if _es_bloque_recomendado(padre):
                continue
            if len(padre.find_all("h1")) > 1:
                continue
            texto_padre = _texto_contenedor_sin_recomendaciones(padre)
            if len(texto_padre) > 5000:
                break
            if patron.search(texto_padre):
                return "contenedor_h1_producto"

    return ""


def seleccionar_urls_muestra_prioritarias(
    muestras: List[Dict[str, Any]],
    limite: int = 30,
) -> List[str]:
    """Selecciona URLs verificadas, sin repetir el mismo EAN, preservando el orden."""
    try:
        maximo = max(0, min(30, int(limite)))
    except (TypeError, ValueError):
        maximo = 30
    if maximo == 0:
        return []

    urls: List[str] = []
    urls_vistas: set[str] = set()
    eans_vistos: set[str] = set()
    for muestra in muestras or []:
        if not isinstance(muestra, dict):
            continue
        url = str(muestra.get("url") or "").strip()
        if not url or url in urls_vistas:
            continue
        ean_crudo = re.sub(r"\D", "", str(muestra.get("ean") or muestra.get("ean_buscado") or ""))
        ean = validar_ean_gs1(ean_crudo)
        if not ean or ean in eans_vistos:
            continue
        urls.append(url)
        urls_vistas.add(url)
        eans_vistos.add(ean)
        if len(urls) >= maximo:
            break
    return urls


def extraer_radiografia_pagina(tienda: Dict[str, Any]) -> Tuple[str, str, Dict[str, Any]]:
    sensores = cargar_sensores_evolutivos()
    pres = sensores["presupuesto_caracteres"]
    kw_nodos = sorted(sensores["keywords_nodos"].items(), key=lambda x: x[1], reverse=True)
    kw_bread = sorted(sensores["keywords_breadcrumbs"].items(), key=lambda x: x[1], reverse=True)
    kw_meta = [k for k, _ in sorted(sensores["keywords_meta"].items(), key=lambda x: x[1], reverse=True)]

    muestras = tienda.get("urls_muestra") or []
    if not muestras:
        raise ValueError(f"La tienda {tienda.get('dominio')} no tiene urls_muestra.")


    primera = None
    resp = None
    html_raw = ""
    ean_ref = ""
    ean_ref_original = ""
    ean_ref_metodo = ""
    ean_entrada_presente_html = False
    muestras_probadas: List[Dict[str, Any]] = []

    # La presencia global de un EAN no demuestra que pertenezca a la ficha:
    # puede aparecer en recomendaciones o productos relacionados.
    for indice, candidata in enumerate(muestras[:4]):
        url_candidata = str(candidata.get("url") or "").strip()
        ean_candidato = re.sub(r"\D", "", str(candidata.get("ean") or ""))
        if not url_candidata:
            continue
        try:
            respuesta = requests.get(
                url_candidata,
                headers=HEADERS_HTTP,
                timeout=15 if indice == 0 else 8,
            )
            respuesta.raise_for_status()
            html_candidato = respuesta.text or ""
            ean_presente_global = bool(
                ean_candidato and re.search(
                    r"(?<!\d)" + re.escape(ean_candidato) + r"(?!\d)",
                    html_candidato,
                )
            )
            soup_candidata = BeautifulSoup(html_candidato, "html.parser")
            h1_tag = soup_candidata.find("h1")
            h1_candidata = _compactar_espacios(
                h1_tag.get_text(" ", strip=True)
            ) if h1_tag else ""
            metodo_ean_contextual = _ean_en_contexto_producto(
                soup_candidata, url_candidata, ean_candidato, h1_candidata
            )
            producto_ref_coincide = _coincide_producto_con_titulo(
                candidata.get("producto", ""), h1_candidata
            )
            seleccionable = bool(metodo_ean_contextual or producto_ref_coincide)
            muestras_probadas.append({
                "url": url_candidata,
                "ean_entrada": ean_candidato,
                "http_status": int(respuesta.status_code),
                "content_type": str(respuesta.headers.get("Content-Type") or "")[:100],
                "html_chars": len(html_candidato),
                "ean_presente_html_global": ean_presente_global,
                "ean_contextual_producto": bool(metodo_ean_contextual),
                "ean_contexto_metodo": metodo_ean_contextual or None,
                "producto_ref_coincide_h1": producto_ref_coincide,
                "h1": h1_candidata[:120],
                "seleccionable": seleccionable,
            })
            if not seleccionable:
                continue

            primera = candidata
            resp = respuesta
            html_raw = html_candidato
            ean_ref_original = ean_candidato
            ean_entrada_presente_html = ean_presente_global
            if metodo_ean_contextual:
                ean_ref = ean_candidato
                ean_ref_metodo = metodo_ean_contextual
            else:
                # El H1 confirma la ficha, pero el EAN de entrada no está en
                # el contexto del producto; no imponerlo como referencia obligatoria.
                ean_ref = ""
                ean_ref_metodo = "producto_h1_sin_ean_referencial"
            break
        except Exception as exc:
            muestras_probadas.append({
                "url": url_candidata,
                "ean_entrada": ean_candidato,
                "error": f"{type(exc).__name__}: {str(exc)[:120]}",
            })

    if resp is None or primera is None:
        detalle = " | ".join(
            f"{m.get('url', '')}: {m.get('error') or 'EAN sin contexto del producto y nombre no coincidente con H1'}"
            for m in muestras_probadas
        )
        raise RuntimeError(
            f"No se encontró una muestra vinculable al producto principal. {detalle[:700]}"
        )

    url_muestra = str(primera["url"])
    parsed = urlparse(url_muestra)
    base_url = f"{parsed.scheme}://{parsed.netloc}"
    soup = BeautifulSoup(html_raw, "html.parser")

    json_ld_list: List[str] = []
    max_jld = int(pres.get("json_ld_max", 1400))
    for tag in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)}):
        txt = _compactar_espacios(tag.string or tag.get_text() or "")
        if txt:
            json_ld_list.append(txt[:max_jld])
        if len(json_ld_list) >= 2:
            break

    metas: Dict[str, str] = {}
    for m in soup.find_all("meta"):
        clave = m.get("property") or m.get("name") or m.get("itemprop")
        contenido = m.get("content")
        if clave and contenido and any(k in str(clave).lower() for k in kw_meta):
            metas[str(clave)] = _compactar_espacios(str(contenido))[:140]

    breadcrumbs_html: List[str] = []
    lista_kw_bread = [k for k, _ in kw_bread]
    for el in soup.find_all(
        lambda t: t.name in ("nav", "ol", "ul", "div")
        and any(
            kw in " ".join(t.get("class") or []).lower() + " " + str(t.get("id") or "").lower()
            for kw in lista_kw_bread
        )
    ):
        bloque = _compactar_espacios(str(el))
        if 20 < len(bloque) < 1400:
            breadcrumbs_html.append(bloque[:1200])
            break

    h1_list = [_compactar_espacios(h.get_text(" ", strip=True)) for h in soup.find_all("h1")[:2]]

    contexto_productos_jsonld = _extraer_contexto_productos_jsonld(
        soup,
        url_muestra,
        h1_list[0] if h1_list else str(primera.get("producto") or ""),
    )

    candidatos_nodos: List[Tuple[int, str]] = []
    for el in soup.find_all(lambda t: t.name in ("span", "div", "p", "li", "td", "dd", "a", "img")):
        firma = (
            " ".join(el.get("class") or []).lower()
            + " " + str(el.get("id") or "").lower()
            + " " + str(el.get("itemprop") or "").lower()
            + " " + " ".join(str(k).lower() for k in el.attrs.keys() if str(k).startswith("data-"))
        )
        peso = sum(p for kw, p in kw_nodos if kw in firma)
        if peso > 0:
            s = _compactar_espacios(str(el))
            if len(s) < 340:
                candidatos_nodos.append((peso, s))

    candidatos_nodos.sort(key=lambda x: x[0], reverse=True)
    nodos_clave: List[str] = []
    max_nodos = int(pres.get("max_nodos_clave", 6))
    for _, s in candidatos_nodos:
        if s not in nodos_clave:
            nodos_clave.append(s)
        if len(nodos_clave) >= max_nodos:
            break

    ventanas_ean: List[str] = []
    radio_ean = int(pres.get("ventana_ean_radio", 320))
    for match in re.finditer(re.escape(ean_ref), html_raw):
        ini = max(0, match.start() - radio_ean)
        fin = min(len(html_raw), match.end() + radio_ean)
        ventanas_ean.append(_compactar_espacios(html_raw[ini:fin]))
        if len(ventanas_ean) >= 2:
            break

    links_internos: List[str] = []
    max_links = int(pres.get("max_links_internos", 20))
    for a in soup.find_all("a", href=True):
        href = urljoin(base_url, a["href"].strip()).split("#")[0]
        if urlparse(href).netloc == parsed.netloc and href != url_muestra:
            if href not in links_internos and not any(
                x in href.lower() for x in ("login", "cuenta", "cart", "carrito", "contacto", "ayuda", "mailto:", "tel:")
            ):
                links_internos.append(href)
        if len(links_internos) >= max_links:
            break

    radiografia = {
        "dominio": tienda["dominio"],
        "base_url": base_url,
        "plataforma_detectada": tienda.get("plataforma", "Desconocida"),
        "url_muestra_1": url_muestra,
        "todas_urls_muestra_conocidas": seleccionar_urls_muestra_prioritarias(muestras, limite=30),
        "ean_esperado_muestra_1": ean_ref,
        "ean_entrada_original_muestra_1": ean_ref_original,
        "ean_ref_presente_html": ean_entrada_presente_html,
        "ean_ref_contextual_producto": bool(ean_ref),
        "ean_ref_metodo_contexto": ean_ref_metodo,
        "producto_referencia": primera.get("producto", ""),
        "http_status": int(resp.status_code),
        "content_type": str(resp.headers.get("Content-Type") or "")[:100],
        "url_final": str(resp.url),
        "html_chars": len(html_raw),
        "muestras_probadas": muestras_probadas[:4],
        "h1": h1_list,
        "meta_tags": metas,
        "json_ld_blocks": json_ld_list,
        "json_ld_productos_contexto": contexto_productos_jsonld,
        "breadcrumbs_html": breadcrumbs_html,
        "nodos_marca_ean_html": nodos_clave,
        "contexto_codigo_alrededor_ean": ventanas_ean,
        "links_internos_muestra": links_internos,
        "sitemap_info": obtener_pistas_sitemap(base_url),
    }
    return url_muestra, html_raw, radiografia