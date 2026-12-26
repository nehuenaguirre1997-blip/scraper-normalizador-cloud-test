from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import unquote, urlsplit, urlunsplit


def normalizar_dominio(dominio: str) -> str:
    host = str(dominio or "").strip().lower()
    if host.startswith("www."):
        host = host[4:]
    return re.sub(r"[^a-z0-9.-]+", "_", host).strip("._-")


def slug_dominio(dominio: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", normalizar_dominio(dominio)).strip("_")


def obtener_run_id() -> str:
    return str(
        os.environ.get("GITHUB_RUN_ID")
        or os.environ.get("SCRAPER_RUN_ID")
        or os.environ.get("RUN_ID")
        or "local"
    )


def raiz_telemetria(base_dir: Optional[str] = None, run_id: Optional[str] = None) -> Path:
    carpeta = Path(base_dir or os.environ.get("SCRAPER_OUT_DIR") or "scrapers_generados")
    return carpeta / "telemetria_scrapers" / str(run_id or obtener_run_id())


def directorio_intento(
    dominio: str,
    attempt_id: str,
    base_dir: Optional[str] = None,
    run_id: Optional[str] = None,
) -> Path:
    return raiz_telemetria(base_dir, run_id) / slug_dominio(dominio) / str(attempt_id)


def guardar_json_atomico(ruta: Path, payload: Dict[str, Any]) -> None:
    ruta.parent.mkdir(parents=True, exist_ok=True)
    temporal = ruta.with_suffix(ruta.suffix + ".tmp")
    with temporal.open("w", encoding="utf-8") as archivo:
        json.dump(payload, archivo, ensure_ascii=False, indent=2)
        archivo.flush()
        os.fsync(archivo.fileno())
    os.replace(temporal, ruta)


def leer_json(ruta: Path) -> Dict[str, Any]:
    try:
        with ruta.open("r", encoding="utf-8") as archivo:
            contenido = json.load(archivo)
        return contenido if isinstance(contenido, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def listar_estados_corrida(
    base_dir: Optional[str] = None,
    run_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    raiz = raiz_telemetria(base_dir, run_id)
    if not raiz.is_dir():
        return []
    estados: List[Dict[str, Any]] = []
    for ruta in raiz.glob("*/*/estado.json"):
        estado = leer_json(ruta)
        if estado:
            estado["_ruta_estado"] = str(ruta)
            estado["_directorio_intento"] = str(ruta.parent)
            estados.append(estado)
    estados.sort(key=lambda item: str(item.get("started_at") or ""))
    return estados


def ultimo_estado_por_dominio(
    base_dir: Optional[str] = None,
    run_id: Optional[str] = None,
) -> Dict[str, Dict[str, Any]]:
    salida: Dict[str, Dict[str, Any]] = {}
    for estado in listar_estados_corrida(base_dir, run_id):
        dominio = normalizar_dominio(str(estado.get("domain") or ""))
        if dominio:
            salida[dominio] = estado
    return salida


def cargar_evidencias_html(
    dominio: str,
    base_dir: Optional[str] = None,
    run_id: Optional[str] = None,
    max_archivos: int = 4,
    max_chars: int = 14000,
    solo_candidatas_producto: bool = False,
) -> List[Dict[str, Any]]:
    estado = ultimo_estado_por_dominio(base_dir, run_id).get(normalizar_dominio(dominio))
    if not estado:
        return []
    directorio = Path(str(estado.get("_directorio_intento") or ""))
    evidencias: List[Dict[str, Any]] = []
    snapshots = estado.get("snapshots") or []
    for item in reversed(snapshots):
        if not isinstance(item, dict):
            continue
        if solo_candidatas_producto and not item.get("product_candidate"):
            continue
        nombre = str(item.get("file") or "")
        if not nombre or Path(nombre).name != nombre:
            continue
        ruta = directorio / nombre
        try:
            html = ruta.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        evidencias.append({
            "url": str(item.get("url") or ""),
            "http_status": item.get("http_status"),
            "content_type": str(item.get("content_type") or ""),
            "product_candidate": bool(item.get("product_candidate")),
            "product_jsonld": int(item.get("product_jsonld") or 0),
            "product_microdata": int(item.get("product_microdata") or 0),
            "product_meta": int(item.get("product_meta") or 0),
            "ean_like_values": int(item.get("ean_like_values") or 0),
            "h1": str(item.get("h1") or ""),
            "title": str(item.get("title") or ""),
            "html_chars": int(item.get("html_chars") or len(html)),
            "html": html[:max_chars],
        })
        if len(evidencias) >= max_archivos:
            break
    return evidencias


def limpiar_url_para_log(url: str) -> str:
    try:
        partes = urlsplit(str(url or ""))
        return urlunsplit((partes.scheme, partes.netloc, partes.path, "", ""))
    except Exception:
        return str(url or "")[:300]



_SEGMENTOS_NO_PRODUCTO = {
    "mi-cuenta", "my-account", "myaccount", "account", "cuenta", "login",
    "logout", "register", "registro", "contacto", "contact", "ayuda", "help",
    "oferta", "ofertas", "offers", "sale", "blog", "noticias", "news",
    "carrito", "cart", "checkout", "pedido", "orders", "wishlist",
    "lista-de-regalos", "regalos", "gift-list", "search", "busqueda",
    "category", "categoria", "categorias", "collection", "collections",
    "tag", "tags", "marca", "marcas",
}


def url_excluida_producto(url: str) -> bool:
    """Evita que páginas institucionales, cuentas, listados y navegación sean fichas."""
    try:
        segmentos = [
            unquote(parte).strip().lower()
            for parte in urlsplit(str(url or "")).path.split("/")
            if parte.strip()
        ]
    except ValueError:
        return True
    return any(
        segmento in _SEGMENTOS_NO_PRODUCTO
        or segmento.startswith(("mi-cuenta-", "my-account-", "contacto-"))
        for segmento in segmentos
    )


def es_candidata_producto(
    url: str,
    *,
    product_jsonld: int = 0,
    product_microdata: int = 0,
    product_meta: int = 0,
    ean_like_values: int = 0,
    h1: str = "",
    http_status: int = 200,
) -> bool:
    """Clasifica fichas con evidencia estructurada o una ruta explícita de producto.

    Un EAN y un H1 aislados no bastan: aparecen también en home, listados,
    contacto, blog y páginas de cuenta.
    """
    try:
        status = int(http_status)
        path = unquote(urlsplit(str(url or "")).path).lower()
    except (TypeError, ValueError):
        return False
    if status < 200 or status >= 300 or not path or url_excluida_producto(url):
        return False

    segmentos = [s for s in path.split("/") if s]
    if not segmentos:
        return False

    ruta_producto = bool(re.search(
        r"/(?:producto|productos|product|products|articulo|articulos|item|p)/[^/]+"
        r"|/(?:producto|product|articulo)-[^/]+",
        path,
        re.IGNORECASE,
    ))
    tiene_schema_producto = (
        int(product_jsonld or 0) > 0
        or int(product_microdata or 0) > 0
        or int(product_meta or 0) > 0
    )
    tiene_h1 = bool(str(h1 or "").strip())
    tiene_ean = int(ean_like_values or 0) > 0

    if ruta_producto:
        return tiene_h1 or tiene_schema_producto or tiene_ean
    return len(segmentos) >= 1 and tiene_schema_producto and tiene_h1 and tiene_ean


def contar_productos_validos_desde_rowid(
    db_path: str,
    rowid_desde: Optional[int],
    dominio_origen: str = "",
) -> Dict[str, Optional[int]]:
    """Cuenta solo filas nuevas y separa calidad de ingesta de calidad de catálogo."""
    resultado: Dict[str, Optional[int]] = {
        "productos_ingesta_validos_nuevos": None,
        "productos_catalogo_validos_nuevos": None,
        "productos_rechazados_ingesta_nuevos": None,
        "filas_nuevas_evaluadas": None,
    }
    if not db_path or not os.path.isfile(db_path) or not isinstance(rowid_desde, int):
        return resultado

    conexion = None
    try:
        import sqlite3
        from core.validacion_producto import (
            limpiar_campos_secundarios,
            validar_producto_catalogo,
            validar_producto_ingesta,
        )

        uri = "file:" + str(Path(db_path).resolve()) + "?mode=ro"
        conexion = sqlite3.connect(uri, uri=True, timeout=3.0)
        columnas = {
            fila[1] for fila in conexion.execute("PRAGMA table_info(productos)").fetchall()
        }
        if not {"ean", "nombre"}.issubset(columnas):
            return resultado

        def columna_o_vacio(nombre: str) -> str:
            return f'COALESCE("{nombre}", \'\')' if nombre in columnas else "''"

        consulta = (
            "SELECT rowid, "
            + ", ".join(
                columna_o_vacio(nombre)
                for nombre in ("ean", "nombre", "marca", "cat1", "cat2", "precio", "url")
            )
            + " FROM productos WHERE rowid > ? ORDER BY rowid"
        )
        filas = conexion.execute(consulta, (rowid_desde,)).fetchall()
        ingesta_validos = 0
        catalogo_validos = 0
        rechazados = 0

        for _rowid, ean, nombre, marca, cat1, cat2, precio, url in filas:
            producto = {
                "ean": str(ean or "").strip(),
                "nombre": str(nombre or "").strip(),
                "marca": marca,
                "cat1": cat1,
                "cat2": cat2,
                "precio": precio,
                "url": str(url or "").strip(),
            }
            saneados = limpiar_campos_secundarios(
                {
                    "nombre": producto["nombre"],
                    "marca": producto["marca"],
                    "cat1": producto["cat1"],
                    "cat2": producto["cat2"],
                    "url": producto["url"],
                },
                tienda_origen=dominio_origen,
                dominio_origen=dominio_origen,
            )
            producto.update({
                "marca": saneados["marca"],
                "cat1": saneados["cat1"],
                "cat2": saneados["cat2"],
            })
            ok_ingesta, _motivos_ingesta = validar_producto_ingesta(producto)
            if ok_ingesta:
                ingesta_validos += 1
                ok_catalogo, _motivos_catalogo = validar_producto_catalogo(
                    producto,
                    tienda_origen=dominio_origen,
                    dominio_origen=dominio_origen,
                )
                if ok_catalogo:
                    catalogo_validos += 1
            else:
                rechazados += 1

        resultado.update({
            "productos_ingesta_validos_nuevos": ingesta_validos,
            "productos_catalogo_validos_nuevos": catalogo_validos,
            "productos_rechazados_ingesta_nuevos": rechazados,
            "filas_nuevas_evaluadas": len(filas),
        })
        return resultado
    except Exception as exc:
        resultado["error_calidad"] = f"{type(exc).__name__}: {str(exc)[:180]}"
        return resultado
    finally:
        if conexion is not None:
            conexion.close()


def contar_productos_y_urls(db_path: str) -> Dict[str, Optional[int]]:
    resultado: Dict[str, Optional[int]] = {
        "productos": None,
        "urls_visitadas": None,
        "rowid_max": None,
    }
    if not db_path or not os.path.isfile(db_path):
        return resultado
    try:
        import sqlite3

        uri = "file:" + str(Path(db_path).resolve()) + "?mode=ro"
        conexion = sqlite3.connect(uri, uri=True, timeout=2.0)
        tablas = {
            fila[0]
            for fila in conexion.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "productos" in tablas:
            resultado["productos"] = int(
                conexion.execute("SELECT COUNT(*) FROM productos").fetchone()[0]
            )
            max_rowid = conexion.execute("SELECT MAX(rowid) FROM productos").fetchone()[0]
            resultado["rowid_max"] = int(max_rowid or 0)
        if "urls_visitadas" in tablas:
            resultado["urls_visitadas"] = int(
                conexion.execute("SELECT COUNT(*) FROM urls_visitadas").fetchone()[0]
            )
        conexion.close()
    except Exception as exc:
        resultado["error"] = f"{type(exc).__name__}: {str(exc)[:180]}"
    return resultado


def reiniciar_historial_urls_para_corrida(db_path: str) -> int:
    """Vacía solo urls_visitadas antes de una nueva corrida; nunca borra productos."""
    if not db_path or not os.path.isfile(db_path):
        return 0
    import sqlite3

    ultimo_error = None
    conexion = None
    for intento in range(4):
        try:
            conexion = sqlite3.connect(db_path, timeout=8.0)
            conexion.execute("PRAGMA busy_timeout=8000")
            break
        except sqlite3.OperationalError as exc:
            ultimo_error = exc
            if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                raise
            time.sleep(0.25 * (intento + 1))
    if conexion is None:
        raise ultimo_error or RuntimeError("No se pudo abrir la DB para reiniciar URLs visitadas.")
    try:
        existe = conexion.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='urls_visitadas'"
        ).fetchone()
        if not existe:
            return 0
        cantidad = int(
            conexion.execute("SELECT COUNT(*) FROM urls_visitadas").fetchone()[0]
        )
        conexion.execute("DELETE FROM urls_visitadas")
        conexion.commit()
        return cantidad
    finally:
        conexion.close()


def evaluar_rendimiento_intento(estado: Dict[str, Any]) -> Dict[str, Any]:
    inicio = estado.get("db_inicio") or {}
    fin = estado.get("db_fin") or {}
    productos_inicio = inicio.get("productos")
    productos_fin = fin.get("productos")
    urls_inicio = inicio.get("urls_visitadas")
    urls_fin = fin.get("urls_visitadas")

    delta_productos = None
    delta_urls = None
    if isinstance(productos_inicio, int) and isinstance(productos_fin, int):
        delta_productos = max(0, productos_fin - productos_inicio)
    if isinstance(urls_inicio, int) and isinstance(urls_fin, int):
        delta_urls = max(0, urls_fin - urls_inicio)

    fin = estado.get("db_fin") or {}
    productos_validos_delta = fin.get("productos_ingesta_validos_nuevos")
    if not isinstance(productos_validos_delta, int):
        productos_validos_delta = fin.get("productos_ingesta_validos")
    if not isinstance(productos_validos_delta, int):
        productos_validos_delta = None

    anomalia = ""
    http = estado.get("http") or {}
    requests_n = int(http.get("requests") or 0)
    progreso = estado.get("progreso_scraper") or {}
    guardadas_en_log = progreso.get("guardadas")
    if not isinstance(guardadas_en_log, int):
        guardadas_en_log = None

    cantidad_evaluada = (
        productos_validos_delta
        if productos_validos_delta is not None else delta_productos
    )
    sin_productos = (
        cantidad_evaluada == 0
        or (cantidad_evaluada is None and guardadas_en_log == 0)
    )
    if estado.get("status") == "failed":
        anomalia = "SCRAPER_EXIT_ERROR"
    elif estado.get("status") == "interrupted":
        anomalia = ""
    elif estado.get("status") == "completed" and requests_n == 0:
        anomalia = "COMPLETED_WITHOUT_HTTP_REQUESTS"
    elif estado.get("status") == "completed" and requests_n > 0 and sin_productos:
        anomalia = (
            "COMPLETED_WITHOUT_VALID_PRODUCTS"
            if productos_validos_delta is not None
            else "COMPLETED_WITHOUT_PRODUCTS"
        )
    elif estado.get("status") == "completed" and delta_urls is not None and delta_urls >= 30 and sin_productos:
        anomalia = (
            "FINISHED_WITHOUT_VALID_PRODUCTS"
            if productos_validos_delta is not None
            else "FINISHED_WITHOUT_PRODUCTS"
        )
    elif estado.get("status") == "completed" and delta_urls is not None and delta_urls >= 100 and cantidad_evaluada is not None and cantidad_evaluada < 3:
        anomalia = (
            "VERY_LOW_VALID_PRODUCT_YIELD"
            if productos_validos_delta is not None
            else "VERY_LOW_PRODUCT_YIELD"
        )
    return {
        "productos_delta": delta_productos,
        "productos_validos_delta": productos_validos_delta,
        "urls_delta": delta_urls,
        "anomalia": anomalia,
    }
