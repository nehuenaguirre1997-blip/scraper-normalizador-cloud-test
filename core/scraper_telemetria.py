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


def contar_cambios_producto_attempt(
    db_path: str,
    attempt_id: str,
) -> Dict[str, Any]:
    """Devuelve cambios locales atribuidos al intento actual, sin usar rangos rowid."""
    resultado: Dict[str, Any] = {
        "tracked": False,
        "rows": 0,
        "inserted": 0,
        "updated": 0,
    }
    if not db_path or not os.path.isfile(db_path) or not attempt_id:
        return resultado
    conexion = None
    try:
        import sqlite3

        uri = "file:" + str(Path(db_path).resolve()) + "?mode=ro"
        conexion = sqlite3.connect(uri, uri=True, timeout=2.0)
        tablas = {
            str(fila[0])
            for fila in conexion.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if not {
            "scraper_product_changes",
            "scraper_product_change_attempts",
        }.issubset(tablas):
            return resultado
        intento_registrado = conexion.execute(
            "SELECT 1 FROM scraper_product_change_attempts WHERE attempt_id = ?",
            (str(attempt_id),),
        ).fetchone()
        if not intento_registrado:
            return resultado
        filas = conexion.execute(
            """
            SELECT operation, COUNT(*)
            FROM scraper_product_changes
            WHERE attempt_id = ?
            GROUP BY operation
            """,
            (str(attempt_id),),
        ).fetchall()
        conteos = {str(operacion): int(cantidad or 0) for operacion, cantidad in filas}
        inserted = conteos.get("INSERTED", 0)
        updated = conteos.get("UPDATED", 0)
        unchanged = conteos.get("UNCHANGED", 0)
        resultado.update({
            "tracked": True,
            "rows": inserted + updated,
            "observed": inserted + updated + unchanged,
            "inserted": inserted,
            "updated": updated,
            "unchanged": unchanged,
        })
        return resultado
    except Exception as exc:
        resultado["error"] = f"{type(exc).__name__}: {str(exc)[:180]}"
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
    """
    Evalúa el resultado sin sustituir métricas de calidad ausentes por filas brutas.

    productos_delta sigue disponible como dato operativo, pero nunca demuestra
    extracción válida. Si falta la medición de ingesta, el resultado es UNKNOWN.
    """
    inicio = estado.get("db_inicio") or {}
    fin = estado.get("db_fin") or {}
    productos_inicio = inicio.get("productos")
    productos_fin = fin.get("productos")
    urls_inicio = inicio.get("urls_visitadas")
    urls_fin = fin.get("urls_visitadas")

    delta_productos = None
    delta_urls = None
    if isinstance(productos_inicio, int) and not isinstance(productos_inicio, bool) and isinstance(productos_fin, int) and not isinstance(productos_fin, bool):
        delta_productos = max(0, productos_fin - productos_inicio)
    if isinstance(urls_inicio, int) and not isinstance(urls_inicio, bool) and isinstance(urls_fin, int) and not isinstance(urls_fin, bool):
        delta_urls = max(0, urls_fin - urls_inicio)

    productos_validos_delta = fin.get("productos_ingesta_validos_nuevos")
    productos_actualizados_delta = 0
    productos_sin_cambios_delta = 0
    ledger = fin.get("cambios_producto_intento") or {}
    if isinstance(ledger, dict) and ledger.get("tracked"):
        actualizados = ledger.get("updated", 0)
        sin_cambios = ledger.get("unchanged", 0)
        if isinstance(actualizados, int) and not isinstance(actualizados, bool) and actualizados >= 0:
            productos_actualizados_delta = actualizados
        if isinstance(sin_cambios, int) and not isinstance(sin_cambios, bool) and sin_cambios >= 0:
            productos_sin_cambios_delta = sin_cambios
        productos_validos_delta = fin.get(
            "productos_validos_observados",
            (
                int(fin.get("productos_ingesta_validos_nuevos") or 0)
                + productos_actualizados_delta
                + productos_sin_cambios_delta
            ),
        )
    if not isinstance(productos_validos_delta, int) or isinstance(productos_validos_delta, bool) or productos_validos_delta < 0:
        productos_validos_delta = None

    if productos_validos_delta is None:
        estado_medicion = "UNKNOWN"
    elif productos_validos_delta == 0:
        estado_medicion = "KNOWN_ZERO"
    else:
        estado_medicion = "KNOWN_POSITIVE"

    http = estado.get("http") or {}
    requests_n = int(http.get("requests") or 0)
    anomalia = ""
    status = str(estado.get("status") or "")

    if status == "failed":
        anomalia = "SCRAPER_EXIT_ERROR"
    elif status == "interrupted":
        anomalia = ""
    elif status == "completed" and requests_n == 0:
        anomalia = "COMPLETED_WITHOUT_HTTP_REQUESTS"
    elif status == "completed" and requests_n > 0 and estado_medicion == "KNOWN_ZERO":
        anomalia = "COMPLETED_WITHOUT_VALID_PRODUCTS"
    elif (
        status == "completed"
        and delta_urls is not None
        and delta_urls >= 100
        and estado_medicion == "KNOWN_POSITIVE"
        and productos_validos_delta < 3
    ):
        anomalia = "VERY_LOW_VALID_PRODUCT_YIELD"

    return {
        "productos_delta": delta_productos,
        "productos_validos_delta": productos_validos_delta,
        "productos_actualizados_delta": productos_actualizados_delta,
        "productos_sin_cambios_delta": productos_sin_cambios_delta,
        "urls_delta": delta_urls,
        "estado_medicion_calidad": estado_medicion,
        "anomalia": anomalia,
    }


def persistir_resultado_intento_supabase(estado: Dict[str, Any]) -> tuple[bool, str]:
    """Persiste una fila por intento. El fallo del ledger no interrumpe el scraper."""
    attempt_id = str(estado.get("attempt_id") or "").strip()
    domain = str(estado.get("domain") or "").strip()
    if not attempt_id or not domain:
        return False, "Falta attempt_id o domain; no se crea una fila incompleta."

    try:
        from datetime import datetime

        from core.supabase_sync import obtener_cliente_supabase

        cliente = obtener_cliente_supabase()
        if cliente is None:
            return False, "Supabase no disponible."
        rendimiento = evaluar_rendimiento_intento(estado)
        db_fin = estado.get("db_fin") or {}
        http = estado.get("http") or {}
        inicio = str(estado.get("started_at") or "")
        fin = str(estado.get("finished_at") or "")
        duracion = None
        try:
            inicio_dt = datetime.fromisoformat(inicio.replace("Z", "+00:00"))
            fin_dt = datetime.fromisoformat(fin.replace("Z", "+00:00"))
            duracion = max(0.0, (fin_dt - inicio_dt).total_seconds())
        except (TypeError, ValueError):
            pass

        candidato = estado.get("learning_candidate")
        candidato = candidato if isinstance(candidato, dict) else {}
        candidate_id = str(candidato.get("candidate_id") or "").strip()
        platform = str(candidato.get("platform") or "").strip()
        strategy = str(candidato.get("strategy") or "").strip()
        candidate_domain = str(candidato.get("domain") or "").strip().lower().removeprefix("www.")
        current_domain = domain.strip().lower().removeprefix("www.")
        candidate_hash = str(candidato.get("scraper_sha256") or "").strip()
        current_hash = str(estado.get("scraper_sha256") or "").strip()
        candidato_invalido = bool(candidato) and not (
            candidate_id and platform and strategy
            and candidate_domain == current_domain
            and candidate_hash and candidate_hash == current_hash
        )
        if not candidato:
            learning_status = "NO_CANDIDATE"
            learning_error = None
        elif candidato_invalido:
            learning_status = "UNATTRIBUTED"
            learning_error = "El candidato no coincide con dominio, estrategia o hash del scraper ejecutado."
        else:
            learning_status = "PENDING"
            learning_error = None

        db_inicio = estado.get("db_inicio") or {}
        rowid_inicio = db_inicio.get("rowid_max")
        rowid_fin = db_fin.get("rowid_max")
        ledger = db_fin.get("cambios_producto_intento") or {}
        ledger_tracked = isinstance(ledger, dict) and bool(ledger.get("tracked"))
        filas_evaluadas = (
            int(ledger.get("rows") or 0)
            if ledger_tracked
            else db_fin.get("filas_nuevas_evaluadas")
        )
        db_path = str(estado.get("db_path") or "")
        db_key = Path(db_path).name if db_path else ""
        rowid_start = (
            int(rowid_inicio) + 1
            if isinstance(rowid_inicio, int) and not isinstance(rowid_inicio, bool)
            else None
        )
        rowid_end = (
            int(rowid_fin)
            if isinstance(rowid_fin, int) and not isinstance(rowid_fin, bool)
            else None
        )
        tiene_rango = (
            rowid_start is not None and rowid_end is not None
            and rowid_end >= rowid_start
        )
        if ledger_tracked:
            # El ledger usa IDs de intento y rowid de producto individual;
            # no se debe presentar como un rango consecutivo de rowids.
            rowid_start = None
            rowid_end = None
            tiene_rango = False
        filas_evaluadas_validas = (
            isinstance(filas_evaluadas, int)
            and not isinstance(filas_evaluadas, bool)
            and filas_evaluadas >= 0
        )
        sin_filas_nuevas = (
            filas_evaluadas_validas
            and filas_evaluadas == 0
            and (ledger_tracked or not tiene_rango)
        )
        rango_pendiente = (
            filas_evaluadas_validas
            and filas_evaluadas > 0
            and (ledger_tracked or tiene_rango)
        )
        if sin_filas_nuevas:
            sync_status = "COMPLETE"
            rowid_start = None
            rowid_end = None
            eans_nuevos_confirmados = 0
        elif rango_pendiente:
            sync_status = "PENDING"
            eans_nuevos_confirmados = None
        else:
            sync_status = "UNATTRIBUTED"
            rowid_start = None
            rowid_end = None
            eans_nuevos_confirmados = None

        fila = {
            "attempt_id": attempt_id,
            "learning_candidate_id": candidate_id or None,
            "platform": platform or None,
            "strategy": strategy or None,
            "learning_candidate": candidato,
            "learning_status": learning_status,
            "learning_error_text": learning_error,
            "run_id": str(estado.get("run_id") or ""),
            "domain_name": domain,
            "script_name": str(estado.get("script") or ""),
            "scraper_sha256": str(estado.get("scraper_sha256") or "") or None,
            "db_key": db_key or None,
            "rowid_start": rowid_start,
            "rowid_end": rowid_end,
            "started_at": inicio or None,
            "finished_at": fin or None,
            "status": str(estado.get("status") or "unknown"),
            "exit_code": estado.get("exit_code"),
            "duration_seconds": duracion,
            "http_requests": int(http.get("requests") or 0),
            "http_2xx": int(http.get("http_2xx") or 0),
            "http_4xx": int(http.get("http_4xx") or 0),
            "http_5xx": int(http.get("http_5xx") or 0),
            "http_exceptions": int(http.get("exceptions") or 0),
            "html_responses": int(http.get("html_responses") or 0),
            "product_candidates": int(http.get("product_candidates") or 0),
            "sqlite_rows_delta": rendimiento.get("productos_delta"),
            "urls_delta": rendimiento.get("urls_delta"),
            "products_ingest_valid": db_fin.get(
                "productos_validos_observados",
                db_fin.get("productos_ingesta_validos_nuevos"),
            ),
            "products_catalog_valid": (
                int(db_fin.get("productos_catalogo_validos_nuevos") or 0)
                + int(db_fin.get("productos_actualizados_intento") or 0)
                if ledger_tracked
                else db_fin.get("productos_catalogo_validos_nuevos")
            ),
            "products_ingest_rejected": db_fin.get("productos_rechazados_ingesta_nuevos"),
            "new_unique_ean_confirmed": eans_nuevos_confirmados,
            "rows_evaluated": filas_evaluadas,
            "sync_status": sync_status,
            "sync_completed_at": datetime.now().astimezone().isoformat()
            if sync_status == "COMPLETE" else None,
            "quality_measurement": rendimiento.get("estado_medicion_calidad", "UNKNOWN"),
            "quality_metrics": {
                "ingest_valid": db_fin.get(
                    "productos_validos_observados",
                    db_fin.get("productos_ingesta_validos_nuevos"),
                ),
                "catalog_valid": (
                    int(db_fin.get("productos_catalogo_validos_nuevos") or 0)
                    + int(db_fin.get("productos_actualizados_intento") or 0)
                    if ledger_tracked
                    else db_fin.get("productos_catalogo_validos_nuevos")
                ),
                "ingest_rejected": db_fin.get("productos_rechazados_ingesta_nuevos"),
                "rows_evaluated": filas_evaluadas,
                "products_updated_local": int(ledger.get("updated") or 0) if ledger_tracked else 0,
                "products_unchanged_local": int(ledger.get("unchanged") or 0) if ledger_tracked else 0,
                "measurement_status": rendimiento.get("estado_medicion_calidad", "UNKNOWN"),
            },
            "http_metrics": {
                **dict(http),
                **({
                    "product_change_ledger": dict(ledger),
                    "scraper_progress": dict(estado.get("progreso_scraper") or {}),
                } if ledger_tracked else {}),
            },
            "error_text": str(estado.get("error") or "")[:1200] or None,
            "updated_at": datetime.now().astimezone().isoformat(),
        }
        cliente.table("scraper_attempts").upsert(
            fila, on_conflict="attempt_id", returning="minimal"
        ).execute()
        return True, "OK"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {str(exc)[:220]}"
