import glob
import json
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from supabase import Client, create_client

from core.mercados import cargar_mapa_mercados, clasificar_url_o_tienda, normalizar_dominio
from core.validacion_producto import (
    CATEGORIAS_INVALIDAS,
    auditar_lote_semantico_gemini,
    limpiar_campos_secundarios,
    validar_producto_catalogo,
    validar_producto_ingesta,
)

from core.metricas_corrida import (
    incrementar_metricas_corrida,
    obtener_metricas_corrida,
    registrar_resultado_sync_db,
)

from config import (
    OUT_DIR,
    SUPABASE_BATCH_SIZE,
    SUPABASE_KEY,
    SUPABASE_TABLA_ESTADO,
    SUPABASE_TABLA_OBSERVACIONES,
    SUPABASE_TABLA_PRODUCTOS,
    SUPABASE_URL,
)


def _quitar_www(dominio: str) -> str:
    d = str(dominio or "").strip().lower()
    return d[4:] if d.startswith("www.") else d


quitar_www = _quitar_www

CATEGORIAS_INVALIDAS_SYNC = CATEGORIAS_INVALIDAS

MAX_REPETIDOS_PROPIOS = 120

_CLIENTE_SB: Optional[Client] = None
_LOCK_CLIENTE_SB = threading.Lock()
_MAX_REINTENTOS_ESTADO_SB = 3
_BACKOFF_ESTADO_SB_SEG = (0.5, 1.5)
_STATS_SB = {"filas_subidas": 0, "filas_repetidas": 0, "lotes_enviados": 0}
_REPETIDOS_PROPIOS_CONSECUTIVOS: Dict[str, int] = defaultdict(int)
_MARGEN_TIENDA_CACHE: Dict[str, int] = {}
_OBSERVACIONES_SYNC_DESHABILITADA = False

_LOCKS_DB_MASTER = threading.Lock()
_LOCKS_SYNC_DB: Dict[str, threading.RLock] = {}

_ESTADO_INTEGRACION_SUPABASE = {
    "error_configuracion": False,
    "error_observaciones": False,
    "error_productos": False,
    "error_estado": False,
    "error_respaldo": False,
    "error_sqlite": False,
    "errores": [],
}


def _registrar_error_integracion_supabase(tipo: str, mensaje: Any) -> None:
    if tipo not in {
        "error_configuracion",
        "error_observaciones",
        "error_productos",
        "error_estado",
        "error_respaldo",
        "error_sqlite",
    }:
        return
    _ESTADO_INTEGRACION_SUPABASE[tipo] = True
    texto = re.sub(r"(?i)(bearer\s+)[^\s]+", r"\1[REDACTED]", str(mensaje or ""))
    texto = texto[:220]
    errores = _ESTADO_INTEGRACION_SUPABASE["errores"]
    if texto and texto not in errores:
        errores.append(texto)
        del errores[:-8]


def obtener_estado_integracion_supabase() -> Dict[str, Any]:
    estado = {
        clave: valor
        for clave, valor in _ESTADO_INTEGRACION_SUPABASE.items()
        if clave != "errores"
    }
    estado["errores"] = list(_ESTADO_INTEGRACION_SUPABASE["errores"])
    estado["saludable"] = not any(
        estado[k]
        for k in (
            "error_configuracion",
            "error_observaciones",
            "error_productos",
            "error_estado",
            "error_respaldo",
        )
    )
    estado["sqlite_saludable"] = not estado["error_sqlite"]
    return estado


def obtener_cliente_supabase() -> Optional[Client]:
    global _CLIENTE_SB
    if not SUPABASE_URL or not SUPABASE_KEY:
        _registrar_error_integracion_supabase(
            "error_configuracion",
            "Faltan SUPABASE_URL o credencial de servidor en el entorno.",
        )
        print("[SUPABASE AVISO] Faltan SUPABASE_URL o SUPABASE_KEY en el entorno.", flush=True)
        return None
    if _CLIENTE_SB is not None:
        return _CLIENTE_SB
    with _LOCK_CLIENTE_SB:
        if _CLIENTE_SB is not None:
            return _CLIENTE_SB
        try:
            _CLIENTE_SB = create_client(SUPABASE_URL, SUPABASE_KEY)
        except Exception as exc:
            _registrar_error_integracion_supabase("error_configuracion", exc)
            print(f"[SUPABASE ERROR cliente]: {str(exc)[:220]}", flush=True)
            return None
        return _CLIENTE_SB


def _invalidar_cliente_supabase() -> None:
    """Descarta el cliente tras un error de transporte para recrear su pool."""
    global _CLIENTE_SB
    with _LOCK_CLIENTE_SB:
        _CLIENTE_SB = None


def _esperar_reintento_estado_supabase(intento: int) -> None:
    """Backoff corto y determinista; intento es el número que acaba de fallar."""
    if 1 <= intento <= len(_BACKOFF_ESTADO_SB_SEG):
        time.sleep(_BACKOFF_ESTADO_SB_SEG[intento - 1])


def obtener_estadisticas_supabase() -> Dict[str, Any]:
    metricas = obtener_metricas_corrida()
    persistidas = metricas.get("supabase", {})
    return {
        "filas_subidas": int(persistidas.get("filas_subidas", 0)),
        "filas_repetidas": int(persistidas.get("filas_repetidas", 0)),
        "lotes_enviados": int(persistidas.get("lotes_enviados", 0)),
        "scraping": dict(metricas.get("scraping", {})),
        "catalogo": dict(metricas.get("catalogo", {})),
    }


def _validar_ean_gs1(codigo: Any) -> Optional[str]:
    digitos = re.sub(r"\D", "", str(codigo or ""))
    if len(digitos) not in (8, 12, 13, 14) or len(set(digitos)) == 1:
        return None
    if len(digitos) == 13 and digitos[:2] in {str(i) for i in range(20, 30)}:
        return None
    if len(digitos) in (8, 12) and digitos.startswith("2"):
        return None
    cuerpo = digitos[:-1]
    verificador = int(digitos[-1])
    suma = sum(int(ch) * (3 if idx % 2 == 0 else 1) for idx, ch in enumerate(reversed(cuerpo)))
    return digitos if ((10 - (suma % 10)) % 10) == verificador else None


def _parsear_precio_seguro(valor: Any) -> Optional[float]:
    if valor is None:
        return None
    if isinstance(valor, (int, float)):
        return float(valor)
    limpio = re.sub(r"[^\d.,]", "", str(valor)).strip()
    if not limpio:
        return None
    if "," in limpio and "." in limpio:
        limpio = limpio.replace(".", "").replace(",", ".")
    elif "," in limpio:
        limpio = limpio.replace(",", ".")
    try:
        return float(limpio)
    except ValueError:
        return None


def _obtener_lock_sync_db(db_path: str) -> threading.RLock:
    clave = os.path.realpath(db_path)
    with _LOCKS_DB_MASTER:
        lock = _LOCKS_SYNC_DB.get(clave)
        if lock is None:
            lock = threading.RLock()
            _LOCKS_SYNC_DB[clave] = lock
        return lock


def _conectar_sqlite_sync(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


@contextmanager
def _bloquear_sync_db(db_path: str):
    lock_thread = _obtener_lock_sync_db(db_path)
    with lock_thread:
        lock_path = os.path.realpath(db_path) + ".sync.lock"
        os.makedirs(os.path.dirname(lock_path), exist_ok=True)
        with open(lock_path, "a+b") as lock_file:
            backend = None
            try:
                if os.name == "nt":
                    import msvcrt
                    lock_file.seek(0)
                    if os.path.getsize(lock_path) == 0:
                        lock_file.write(b"0")
                        lock_file.flush()
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
                    backend = ("msvcrt", msvcrt)
                else:
                    import fcntl
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                    backend = ("fcntl", fcntl)
                yield
            finally:
                if backend:
                    nombre, modulo = backend
                    try:
                        lock_file.seek(0)
                        if nombre == "msvcrt":
                            modulo.locking(lock_file.fileno(), modulo.LK_UNLCK, 1)
                        else:
                            modulo.flock(lock_file.fileno(), modulo.LOCK_UN)
                    except OSError:
                        pass


def _asegurar_columna_sync(conn: sqlite3.Connection) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(productos)").fetchall()}
    if "sincronizado_supabase" not in cols:
        conn.execute("ALTER TABLE productos ADD COLUMN sincronizado_supabase INTEGER DEFAULT 0")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS observaciones_mercado_pendientes (
            ean TEXT NOT NULL,
            mercado TEXT NOT NULL,
            dominio_origen TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            estado TEXT NOT NULL,
            actualizado_en TEXT NOT NULL,
            PRIMARY KEY (ean, mercado, dominio_origen)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS auditoria_productos_sync (
            rowid_producto INTEGER PRIMARY KEY,
            ean TEXT NOT NULL DEFAULT '',
            estado_catalogo TEXT NOT NULL,
            estado_observacion TEXT NOT NULL,
            motivos_json TEXT NOT NULL DEFAULT '[]',
            actualizado_en TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_auditoria_productos_sync_catalogo
        ON auditoria_productos_sync (estado_catalogo)
    """)
    # No backfillear todo el histórico: una DB puede contener cientos de miles
    # de filas. Las filas históricas sin ledger se reportan como legacy en el
    # diagnóstico; solo se auditan fila por fila al pasar por el sync actual.
    conn.commit()


def _guardar_observacion_local(
    conn: sqlite3.Connection,
    payload: Dict[str, Any],
    estado: str = "PENDIENTE",
) -> None:
    conn.execute(
        """
        INSERT OR REPLACE INTO observaciones_mercado_pendientes
            (ean, mercado, dominio_origen, payload_json, estado, actualizado_en)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            str(payload.get("ean") or ""),
            str(payload.get("mercado") or "UNKNOWN"),
            str(payload.get("dominio_origen") or "UNKNOWN"),
            json.dumps(payload, ensure_ascii=False),
            estado,
            datetime.now(timezone.utc).isoformat(),
        ),
    )


def _sincronizar_observaciones_pendientes(sb: Client, conn: sqlite3.Connection) -> int:
    global _OBSERVACIONES_SYNC_DESHABILITADA
    if _OBSERVACIONES_SYNC_DESHABILITADA:
        return 0

    filas = conn.execute(
        """
        SELECT ean, mercado, dominio_origen, payload_json
        FROM observaciones_mercado_pendientes
        WHERE estado = 'PENDIENTE'
        ORDER BY actualizado_en
        LIMIT ?
        """,
        (SUPABASE_BATCH_SIZE,),
    ).fetchall()
    payloads = []
    claves = []
    for ean, mercado, dominio, payload_json in filas:
        try:
            payloads.append(json.loads(payload_json))
            claves.append((ean, mercado, dominio))
        except json.JSONDecodeError:
            continue
    if not payloads:
        return 0
    # Verificar si el lote ya existe para evitar re-procesamiento infinito
    try:
        sb.table(SUPABASE_TABLA_OBSERVACIONES).upsert(
            payloads,
            on_conflict="ean,mercado,dominio_origen",
            returning="minimal",
        ).execute()
        # Incrementar contador de ciclos sin crecimiento si no hubo cambios reales
        global _REPETIDOS_PROPIOS_CONSECUTIVOS
        _REPETIDOS_PROPIOS_CONSECUTIVOS['global'] += 1
    except Exception as exc:
        _OBSERVACIONES_SYNC_DESHABILITADA = True
        _registrar_error_integracion_supabase("error_observaciones", exc)
        print(
            f"[MERCADOS] {len(payloads)} observaciones conservadas localmente; "
            f"se pausa la sincronización remota de observaciones hasta la próxima ejecución. "
            f"Error en {SUPABASE_TABLA_OBSERVACIONES}: {str(exc)[:220]}",
            flush=True,
        )
        return 0

    ahora = datetime.now(timezone.utc).isoformat()
    conn.executemany(
        """
        UPDATE observaciones_mercado_pendientes
        SET estado = 'SINCRONIZADA', actualizado_en = ?
        WHERE ean = ? AND mercado = ? AND dominio_origen = ?
        """,
        [(ahora, *clave) for clave in claves],
    )
    conn.commit()
    try:
        incrementar_metricas_corrida(
            "catalogo", {"observaciones_sincronizadas": len(payloads)}
        )
    except Exception as exc:
        print(
            f"[METRICAS] No se pudieron contar observaciones sincronizadas: {str(exc)[:140]}",
            flush=True,
        )
    return len(payloads)


def _guardar_auditoria_producto_sync(
    conn: sqlite3.Connection,
    rowid_producto: int,
    ean: Any,
    estado_catalogo: str,
    estado_observacion: str,
    motivos: Optional[List[str]] = None,
) -> None:
    conn.execute(
        """
        INSERT INTO auditoria_productos_sync
            (rowid_producto, ean, estado_catalogo, estado_observacion, motivos_json, actualizado_en)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(rowid_producto) DO UPDATE SET
            ean = excluded.ean,
            estado_catalogo = excluded.estado_catalogo,
            estado_observacion = excluded.estado_observacion,
            motivos_json = excluded.motivos_json,
            actualizado_en = excluded.actualizado_en
        """,
        (
            int(rowid_producto), str(ean or ""), str(estado_catalogo or "PENDIENTE"),
            str(estado_observacion or "PENDIENTE"),
            json.dumps(list(motivos or []), ensure_ascii=False),
            datetime.now(timezone.utc).isoformat(),
        ),
    )


def _obtener_estado_observacion_local(
    conn: sqlite3.Connection, ean: Any, mercado: Any, dominio_origen: Any
) -> str:
    fila = conn.execute(
        """
        SELECT estado FROM observaciones_mercado_pendientes
        WHERE ean = ? AND mercado = ? AND dominio_origen = ?
        """,
        (str(ean or ""), str(mercado or "UNKNOWN"), str(dominio_origen or "UNKNOWN")),
    ).fetchone()
    return str(fila[0]) if fila else "NO_APLICA"


def _verificar_eans_en_supabase(sb: Client, eans: List[str]) -> set[str]:
    """Lee de vuelta EANs después del upsert: solo los visibles cuentan como confirmados."""
    verificados: set[str] = set()
    if not eans:
        return verificados
    tam_lote = max(1, SUPABASE_BATCH_SIZE)
    for inicio in range(0, len(eans), tam_lote):
        lote = eans[inicio:inicio + tam_lote]
        respuesta = (
            sb.table(SUPABASE_TABLA_PRODUCTOS).select("ean").in_("ean", lote).execute()
        )
        for fila in respuesta.data or []:
            ean = str(fila.get("ean") or "").strip()
            if ean:
                verificados.add(ean)
    return verificados


def _reconciliar_intentos_sync(
    sb: Client,
    conn: sqlite3.Connection,
    db_path: str,
) -> Dict[str, int]:
    """
    Reconcilia rangos rowid de intentos contra la auditoría local de sync.

    Solo marca COMPLETE cuando todos los rowids esperados tienen un resultado
    persistido y sus decisiones están confirmadas por el marcador de sync. Los
    conteos de intentos parciales son provisionales; los consumidores de
    aprendizaje deben usar new_unique_ean_confirmed solo con sync_status COMPLETE.
    """
    resultado = {
        "intentos_encontrados": 0,
        "intentos_completados": 0,
        "intentos_parciales": 0,
        "intentos_no_atribuibles": 0,
        "aprendizajes_promovidos": 0,
        "aprendizajes_sin_ganancia": 0,
        "aprendizajes_no_atribuibles": 0,
        "errores_aprendizaje": 0,
    }
    db_key = os.path.basename(os.path.abspath(db_path))
    try:
        respuesta = (
            sb.table("scraper_attempts")
            .select(
                "attempt_id,rowid_start,rowid_end,rows_evaluated,sync_status,http_metrics"
            )
            .eq("db_key", db_key)
            .in_("sync_status", ["PENDING", "PARTIAL"])
            .execute()
        )
        intentos = respuesta.data or []
    except Exception as exc:
        print(
            f"[SCRAPER ATTEMPTS] No se pudieron leer intentos pendientes de "
            f"{db_key}: {type(exc).__name__}: {str(exc)[:180]}",
            flush=True,
        )
        return resultado

    resultado["intentos_encontrados"] = len(intentos)
    for intento in intentos:
        attempt_id = str(intento.get("attempt_id") or "").strip()
        esperado = intento.get("rows_evaluated")
        rowid_start = intento.get("rowid_start")
        rowid_end = intento.get("rowid_end")
        http_metrics = intento.get("http_metrics") or {}
        ledger_info = (
            http_metrics.get("product_change_ledger")
            if isinstance(http_metrics, dict) else None
        )
        ledger_mode = (
            isinstance(ledger_info, dict)
            and ledger_info.get("tracked") is True
        )

        if ledger_mode:
            try:
                agregado = conn.execute(
                    """
                    SELECT
                        COUNT(DISTINCT c.product_rowid) AS total_rows,
                        COUNT(DISTINCT a.rowid_producto) AS audited_rows,
                        COALESCE(SUM(
                            CASE WHEN p.rowid IS NOT NULL
                                      AND COALESCE(p.sincronizado_supabase, 0) = 0
                                 THEN 1 ELSE 0 END
                        ), 0) AS unresolved_rows,
                        COALESCE(SUM(
                            CASE WHEN a.estado_catalogo = 'NUEVO'
                                      AND COALESCE(p.sincronizado_supabase, 0) = 1
                                 THEN 1 ELSE 0 END
                        ), 0) AS new_confirmed,
                        COALESCE(SUM(
                            CASE WHEN a.estado_catalogo = 'ACTUALIZADO'
                                      AND COALESCE(p.sincronizado_supabase, 0) = 1
                                 THEN 1 ELSE 0 END
                        ), 0) AS updated_confirmed,
                        COALESCE(SUM(
                            CASE WHEN a.estado_catalogo = 'EXISTENTE'
                                      AND COALESCE(p.sincronizado_supabase, 0) = 1
                                 THEN 1 ELSE 0 END
                        ), 0) AS existing_no_change,
                        COALESCE(SUM(
                            CASE WHEN a.estado_catalogo = 'RECHAZADO_CALIDAD'
                                      AND COALESCE(p.sincronizado_supabase, 0) = 1
                                 THEN 1 ELSE 0 END
                        ), 0) AS quality_rejected,
                        COALESCE(SUM(
                            CASE WHEN a.estado_catalogo = 'REVISION_MERCADO'
                                      AND COALESCE(p.sincronizado_supabase, 0) = 1
                                 THEN 1 ELSE 0 END
                        ), 0) AS market_review,
                        COALESCE(SUM(
                            CASE WHEN a.estado_catalogo = 'FUERA_MERCADO'
                                      AND COALESCE(p.sincronizado_supabase, 0) = 1
                                 THEN 1 ELSE 0 END
                        ), 0) AS out_of_market,
                        COALESCE(SUM(
                            CASE WHEN a.estado_catalogo = 'ERROR_SYNC'
                                 THEN 1 ELSE 0 END
                        ), 0) AS sync_errors,
                        COALESCE(SUM(
                            CASE WHEN p.rowid IS NULL
                                      OR a.rowid_producto IS NULL
                                      OR a.estado_catalogo = 'PENDIENTE'
                                 THEN 1 ELSE 0 END
                        ), 0) AS unaudited_rows
                    FROM scraper_product_changes AS c
                    LEFT JOIN productos AS p
                      ON p.rowid = c.product_rowid
                    LEFT JOIN auditoria_productos_sync AS a
                      ON a.rowid_producto = c.product_rowid
                    WHERE c.attempt_id = ?
                      AND c.operation IN ('INSERTED', 'UPDATED')
                    """,
                    (attempt_id,),
                ).fetchone()
            except sqlite3.Error as exc:
                print(
                    f"[SCRAPER ATTEMPTS] No se pudo reconciliar ledger {attempt_id} "
                    f"en {db_key}: {type(exc).__name__}: {str(exc)[:180]}",
                    flush=True,
                )
                continue

            total_rows = int(agregado[0] or 0)
            audited_rows = int(agregado[1] or 0)
            unresolved_rows = int(agregado[2] or 0)
            new_confirmed = int(agregado[3] or 0)
            updated_confirmed = int(agregado[4] or 0)
            existing_no_change = int(agregado[5] or 0)
            quality_rejected = int(agregado[6] or 0)
            market_review = int(agregado[7] or 0)
            out_of_market = int(agregado[8] or 0)
            sync_errors = int(agregado[9] or 0)
            unaudited_rows = int(agregado[10] or 0)

            if total_rows != esperado:
                estado_final = "UNATTRIBUTED"
                update = {
                    "sync_status": estado_final,
                    "sync_completed_at": None,
                    "new_unique_ean_confirmed": None,
                    "products_updated_confirmed": None,
                    "products_existing_no_change": None,
                    "products_quality_rejected": None,
                    "products_market_review": None,
                    "products_out_of_market": None,
                    "products_sync_errors": sync_errors,
                    "sync_error_text": (
                        f"CHANGE_LEDGER_MISMATCH expected={esperado} actual={total_rows} "
                        f"audited={audited_rows} attempt={attempt_id}"
                    )[:1200],
                }
            else:
                completo = (
                    audited_rows == esperado
                    and unaudited_rows == 0
                    and unresolved_rows == 0
                    and sync_errors == 0
                )
                estado_final = "COMPLETE" if completo else "PARTIAL"
                update = {
                    "sync_status": estado_final,
                    "sync_completed_at": (
                        datetime.now(timezone.utc).isoformat() if completo else None
                    ),
                    "new_unique_ean_confirmed": new_confirmed,
                    "products_updated_confirmed": updated_confirmed,
                    "products_existing_no_change": existing_no_change,
                    "products_quality_rejected": quality_rejected,
                    "products_market_review": market_review,
                    "products_out_of_market": out_of_market,
                    "products_sync_errors": sync_errors,
                    "sync_error_text": None if completo else (
                        f"SYNC_PENDING unresolved={unresolved_rows} unaudited={unaudited_rows} "
                        f"errors={sync_errors} expected={esperado}"
                    )[:1200],
                }
        elif (
            not attempt_id
            or not isinstance(esperado, int)
            or isinstance(esperado, bool)
            or esperado <= 0
            or not isinstance(rowid_start, int)
            or isinstance(rowid_start, bool)
            or not isinstance(rowid_end, int)
            or isinstance(rowid_end, bool)
            or rowid_end < rowid_start
        ):
            estado_final = "UNATTRIBUTED"
            update = {
                "sync_status": estado_final,
                "sync_completed_at": None,
                "new_unique_ean_confirmed": None,
                "products_updated_confirmed": None,
                "products_existing_no_change": None,
                "products_quality_rejected": None,
                "products_market_review": None,
                "products_out_of_market": None,
                "products_sync_errors": None,
                "sync_error_text": "No hay un rango rowid íntegro para reconciliar este intento.",
            }
        else:
            try:
                agregado = conn.execute(
                    """
                    SELECT
                        COUNT(p.rowid) AS total_rows,
                        COUNT(a.rowid_producto) AS audited_rows,
                        COALESCE(SUM(
                            CASE WHEN COALESCE(p.sincronizado_supabase, 0) = 0
                                 THEN 1 ELSE 0 END
                        ), 0) AS unresolved_rows,
                        COALESCE(SUM(
                            CASE WHEN a.estado_catalogo = 'NUEVO'
                                      AND COALESCE(p.sincronizado_supabase, 0) = 1
                                 THEN 1 ELSE 0 END
                        ), 0) AS new_confirmed,
                        COALESCE(SUM(
                            CASE WHEN a.estado_catalogo = 'ACTUALIZADO'
                                      AND COALESCE(p.sincronizado_supabase, 0) = 1
                                 THEN 1 ELSE 0 END
                        ), 0) AS updated_confirmed,
                        COALESCE(SUM(
                            CASE WHEN a.estado_catalogo = 'EXISTENTE'
                                      AND COALESCE(p.sincronizado_supabase, 0) = 1
                                 THEN 1 ELSE 0 END
                        ), 0) AS existing_no_change,
                        COALESCE(SUM(
                            CASE WHEN a.estado_catalogo = 'RECHAZADO_CALIDAD'
                                      AND COALESCE(p.sincronizado_supabase, 0) = 1
                                 THEN 1 ELSE 0 END
                        ), 0) AS quality_rejected,
                        COALESCE(SUM(
                            CASE WHEN a.estado_catalogo = 'REVISION_MERCADO'
                                      AND COALESCE(p.sincronizado_supabase, 0) = 1
                                 THEN 1 ELSE 0 END
                        ), 0) AS market_review,
                        COALESCE(SUM(
                            CASE WHEN a.estado_catalogo = 'FUERA_MERCADO'
                                      AND COALESCE(p.sincronizado_supabase, 0) = 1
                                 THEN 1 ELSE 0 END
                        ), 0) AS out_of_market,
                        COALESCE(SUM(
                            CASE WHEN a.estado_catalogo = 'ERROR_SYNC'
                                 THEN 1 ELSE 0 END
                        ), 0) AS sync_errors,
                        COALESCE(SUM(
                            CASE WHEN a.rowid_producto IS NULL
                                      OR a.estado_catalogo = 'PENDIENTE'
                                 THEN 1 ELSE 0 END
                        ), 0) AS unaudited_rows
                    FROM productos AS p
                    LEFT JOIN auditoria_productos_sync AS a
                      ON a.rowid_producto = p.rowid
                    WHERE p.rowid BETWEEN ? AND ?
                    """,
                    (int(rowid_start), int(rowid_end)),
                ).fetchone()
            except sqlite3.Error as exc:
                print(
                    f"[SCRAPER ATTEMPTS] No se pudo reconciliar {attempt_id} "
                    f"en {db_key}: {type(exc).__name__}: {str(exc)[:180]}",
                    flush=True,
                )
                continue

            total_rows = int(agregado[0] or 0)
            audited_rows = int(agregado[1] or 0)
            unresolved_rows = int(agregado[2] or 0)
            new_confirmed = int(agregado[3] or 0)
            updated_confirmed = int(agregado[4] or 0)
            existing_no_change = int(agregado[5] or 0)
            quality_rejected = int(agregado[6] or 0)
            market_review = int(agregado[7] or 0)
            out_of_market = int(agregado[8] or 0)
            sync_errors = int(agregado[9] or 0)
            unaudited_rows = int(agregado[10] or 0)

            if total_rows != esperado:
                estado_final = "UNATTRIBUTED"
                update = {
                    "sync_status": estado_final,
                    "sync_completed_at": None,
                    "new_unique_ean_confirmed": None,
                    "products_updated_confirmed": None,
                    "products_existing_no_change": None,
                    "products_quality_rejected": None,
                    "products_market_review": None,
                    "products_out_of_market": None,
                    "products_sync_errors": sync_errors,
                    "sync_error_text": (
                        f"ROWID_RANGE_MISMATCH expected={esperado} actual={total_rows} "
                        f"audited={audited_rows} db={db_key} range={rowid_start}:{rowid_end}"
                    )[:1200],
                }
            else:
                completo = (
                    audited_rows == esperado
                    and unaudited_rows == 0
                    and unresolved_rows == 0
                    and sync_errors == 0
                )
                estado_final = "COMPLETE" if completo else "PARTIAL"
                update = {
                    "sync_status": estado_final,
                    "sync_completed_at": (
                        datetime.now(timezone.utc).isoformat() if completo else None
                    ),
                    "new_unique_ean_confirmed": new_confirmed,
                    "products_updated_confirmed": updated_confirmed,
                    "products_existing_no_change": existing_no_change,
                    "products_quality_rejected": quality_rejected,
                    "products_market_review": market_review,
                    "products_out_of_market": out_of_market,
                    "products_sync_errors": sync_errors,
                    "sync_error_text": None if completo else (
                        f"SYNC_PENDING unresolved={unresolved_rows} unaudited={unaudited_rows} "
                        f"errors={sync_errors} expected={esperado}"
                    )[:1200],
                }

        try:
            sb.table("scraper_attempts").update(update).eq(
                "attempt_id", attempt_id
            ).execute()
        except Exception as exc:
            print(
                f"[SCRAPER ATTEMPTS] No se pudo actualizar {attempt_id}: "
                f"{type(exc).__name__}: {str(exc)[:180]}",
                flush=True,
            )
            continue

        if estado_final == "COMPLETE":
            resultado["intentos_completados"] += 1
        elif estado_final == "PARTIAL":
            resultado["intentos_parciales"] += 1
        else:
            resultado["intentos_no_atribuibles"] += 1

    # La promoción también revisa intentos que ya nacieron COMPLETE
    # (por ejemplo, una ejecución válida sin filas SQLite nuevas).
    try:
        from core.aprendizaje import procesar_candidatos_aprendizaje_complete

        aprendizaje = procesar_candidatos_aprendizaje_complete(sb, db_key)
        resultado["aprendizajes_promovidos"] = aprendizaje["promovidos"]
        resultado["aprendizajes_sin_ganancia"] = aprendizaje["sin_ganancia"]
        resultado["aprendizajes_no_atribuibles"] = aprendizaje["no_atribuibles"]
        resultado["errores_aprendizaje"] = aprendizaje["errores"]
    except Exception as exc:
        resultado["errores_aprendizaje"] += 1
        print(
            f"[APRENDIZAJE] No se procesaron candidatos de {db_key}: "
            f"{type(exc).__name__}: {str(exc)[:180]}",
            flush=True,
        )

    if resultado["intentos_encontrados"]:
        print(
            f"[SCRAPER ATTEMPTS] {db_key} | reconciliados="
            f"{resultado['intentos_completados']} completos / "
            f"{resultado['intentos_parciales']} parciales / "
            f"{resultado['intentos_no_atribuibles']} no atribuibles.",
            flush=True,
        )
    return resultado


def _estado_observacion_auditoria(estado_local: str) -> str:
    return {
        "SINCRONIZADA": "SINCRONIZADA",
        "PENDIENTE": "PENDIENTE",
        "REVISION": "REVISION",
        "RECHAZADO_CALIDAD": "RECHAZADA_CALIDAD",
        "RECHAZADO_CALIDAD_GEMINI": "RECHAZADA_CALIDAD",
        "REVISION_GEMINI": "REVISION",
    }.get(estado_local, "NO_APLICA")


def _resolver_dominio_tienda(tienda: str, mapa_slugs: Optional[Dict[str, str]] = None) -> str:
    valor = str(tienda or "").strip()
    host = normalizar_dominio(valor)
    if host and "." in host:
        return host
    slug = valor.lower().removeprefix("www.")
    if mapa_slugs:
        dominio = mapa_slugs.get(slug)
        if dominio:
            return normalizar_dominio(dominio)
    return ""


def _obtener_umbral_repetidos_tienda(sb: Client, tienda_norm: str) -> int:
    return MAX_REPETIDOS_PROPIOS


def _rotar_tienda_repetida(slug_tienda: str, umbral_usado: int) -> None:
    try:
        from core.memoria_evolutiva import cargar_progreso, guardar_progreso
        from core.procesos import (
            construir_mapa_slug_a_dominio,
            detener_scraper_dominio,
            gestionar_cola_slots,
            cierre_en_curso,
        )

        if cierre_en_curso():
            print(f"[COLA ROTACIÓN OMITIDA] Cierre de corrida activo; no se relanza {slug_tienda}.", flush=True)
            return

        mapa = construir_mapa_slug_a_dominio()
        dominio = mapa.get(slug_tienda, slug_tienda.replace("_", "."))
        dom_clean = _quitar_www(dominio)

        detener_scraper_dominio(dom_clean)
        prog = cargar_progreso()
        validados = prog.setdefault("scrapers_validados", [])
        if dom_clean not in {_quitar_www(d) for d in validados}:
            validados.append(dom_clean)
        prog["cola_ejecucion"] = [
            d for d in prog.get("cola_ejecucion", []) if _quitar_www(d) != dom_clean
        ]
        guardar_progreso(prog, sync_nube=True)
        print(
            f"[COLA ROTACIÓN] {dom_clean} superó {umbral_usado} EANs propios sin cambios. "
            f"Marcado como scraper validado/rotado y liberando slot...",
            flush=True,
        )
        if not cierre_en_curso():
            gestionar_cola_slots()
    except Exception as e:
        print(f"[COLA ROTACIÓN AVISO] No se pudo rotar {slug_tienda}: {e}", flush=True)


def _sincronizar_db_sqlite_a_supabase_impl(
    db_path: str,
    tienda_origen: str = "",
    permitir_rotacion: bool = True,
    dominio_origen: str = "",
    mapa_slugs: Optional[Dict[str, str]] = None,
    sync_scope: str = "direct",
) -> int:
    sb = obtener_cliente_supabase()
    if sb is None or not os.path.exists(db_path):
        return 0

    total_nuevos_reales = 0
    total_rechazados_calidad = 0
    tienda_norm = _quitar_www(tienda_origen)[:80]
    dominio_tienda = _resolver_dominio_tienda(dominio_origen or tienda_origen, mapa_slugs)
    umbral_tienda = _obtener_umbral_repetidos_tienda(sb, tienda_norm) if tienda_norm else MAX_REPETIDOS_PROPIOS
    mapa = cargar_mapa_mercados(remoto=True)
    conn = None

    try:
        conn = _conectar_sqlite_sync(db_path)
        _asegurar_columna_sync(conn)
        cur = conn.cursor()
        _sincronizar_observaciones_pendientes(sb, conn)

        while True:
            filas = cur.execute(
                """
                SELECT rowid, ean, nombre, marca, cat1, cat2, precio, url, scraped_at
                FROM productos
                WHERE COALESCE(sincronizado_supabase, 0) = 0
                LIMIT ?
                """,
                (SUPABASE_BATCH_SIZE,),
            ).fetchall()
            if not filas:
                break

            candidatos_ar: Dict[str, Dict[str, Any]] = {}
            auditoria_filas: Dict[int, Dict[str, Any]] = {}
            estado_catalogo_por_ean: Dict[str, str] = {}
            rechazados_lote = 0

            for rowid, ean, nombre, marca, cat1, cat2, precio, url, scraped_at in filas:
                rowid = int(rowid)
                ean_raw = str(ean or "").strip()
                clasificacion = clasificar_url_o_tienda(url, dominio_tienda, mapa)
                mercado = clasificacion["mercado"]
                dominio_observado = (
                    clasificacion.get("dominio")
                    or dominio_tienda
                    or normalizar_dominio(url)
                    or tienda_norm
                )

                ean_ok = _validar_ean_gs1(ean_raw)
                nombre_ok = str(nombre or "").strip()
                saneados = limpiar_campos_secundarios(
                    {
                        "nombre": nombre_ok,
                        "marca": marca,
                        "cat1": cat1,
                        "cat2": cat2,
                        "url": url,
                    },
                    tienda_origen=tienda_norm,
                    dominio_origen=dominio_tienda or dominio_observado,
                )
                marca_ok = saneados["marca"]
                cat1_ok = saneados["cat1"]
                cat2_ok = saneados["cat2"]

                registro_calidad = {
                    "ean": ean_raw,
                    "nombre": nombre_ok,
                    "marca": marca_ok,
                    "cat1": cat1_ok,
                    "cat2": cat2_ok,
                    "precio": precio,
                    "url": str(url or ""),
                }
                calidad_ok, motivos_calidad = validar_producto_ingesta(registro_calidad)

                observacion = {
                    "ean": ean_ok or ean_raw or f"SIN_EAN_ROWID_{rowid}",
                    "mercado": mercado,
                    "dominio_origen": dominio_observado,
                    "tienda": tienda_norm,
                    "nombre": nombre_ok[:240],
                    "marca": marca_ok[:100],
                    "cat1": cat1_ok[:100],
                    "cat2": cat2_ok[:100],
                    "precio": _parsear_precio_seguro(precio),
                    "moneda": None,
                    "url": str(url or "")[:400],
                    "scraped_at": scraped_at or datetime.now(timezone.utc).isoformat(),
                }

                if not calidad_ok:
                    observacion["errores_validacion"] = motivos_calidad
                    _guardar_observacion_local(conn, observacion, estado="RECHAZADO_CALIDAD")
                    auditoria_filas[rowid] = {
                        "ean": ean_raw,
                        "mercado": mercado,
                        "dominio": dominio_observado,
                        "estado_catalogo": "RECHAZADO_CALIDAD",
                        "motivos": motivos_calidad,
                    }
                    rechazados_lote += 1
                    continue

                observacion["ean"] = ean_ok
                if mercado == "UNKNOWN":
                    _guardar_observacion_local(conn, observacion, estado="REVISION")
                    auditoria_filas[rowid] = {
                        "ean": ean_ok,
                        "mercado": mercado,
                        "dominio": dominio_observado,
                        "estado_catalogo": "REVISION_MERCADO",
                        "motivos": ["MERCADO_SIN_CLASIFICAR"],
                    }
                    continue

                _guardar_observacion_local(conn, observacion, estado="PENDIENTE")
                if mercado != "AR":
                    auditoria_filas[rowid] = {
                        "ean": ean_ok,
                        "mercado": mercado,
                        "dominio": dominio_observado,
                        "estado_catalogo": "FUERA_MERCADO",
                        "motivos": [],
                    }
                    continue

                auditoria_filas[rowid] = {
                    "ean": ean_ok,
                    "mercado": mercado,
                    "dominio": dominio_observado,
                    "estado_catalogo": "PENDIENTE",
                    "motivos": [],
                }
                candidatos_ar[ean_ok] = {
                    "ean": ean_ok,
                    "nombre": nombre_ok[:240],
                    "marca": marca_ok[:100],
                    "cat1": cat1_ok[:100],
                    "cat2": cat2_ok[:100],
                    "precio": _parsear_precio_seguro(precio),
                    "url": str(url or "")[:400],
                    "tienda": tienda_norm,
                    "scraped_at": scraped_at or datetime.now(timezone.utc).isoformat(),
                }

            conn.commit()
            _sincronizar_observaciones_pendientes(sb, conn)

            errores_sync = 0
            eans_verificados: set[str] = set()
            existentes: Dict[str, Dict[str, Any]] = {};
            if candidatos_ar:
                respuesta_existentes = (
                    sb.table(SUPABASE_TABLA_PRODUCTOS)
                    .select("ean,nombre,marca,cat1,cat2,precio,tienda,url")
                    .in_("ean", list(candidatos_ar.keys()))
                    .execute()
                )
                for registro in respuesta_existentes.data or []:
                    dominio_existente = _resolver_dominio_tienda(
                        registro.get("tienda") or "",
                        mapa_slugs,
                    )
                    clasif_existente = clasificar_url_o_tienda(
                        registro.get("url"),
                        dominio_existente,
                        mapa,
                    )
                    info_existente = {
                        "precio": registro.get("precio"),
                        "tienda": _quitar_www(registro.get("tienda") or ""),
                        "mercado": clasif_existente["mercado"],
                    }
                    for campo in ("nombre", "marca", "cat1", "cat2", "url"):
                        # Algunas respuestas/compatibilidad pueden omitir campos.
                        # Solo comparar los que realmente devolvió Supabase.
                        if campo in registro:
                            info_existente[campo] = str(registro.get(campo) or "").strip()
                    existentes[registro["ean"]] = info_existente

                lote_nuevos: List[Dict[str, Any]] = []
                lote_actualizaciones: List[Dict[str, Any]] = []
                repetidos_propios_en_lote = 0

                for ean_k, item in candidatos_ar.items():
                    if ean_k not in existentes:
                        item["auditado"] = False
                        lote_nuevos.append(item)
                        estado_catalogo_por_ean[ean_k] = "NUEVO"
                        continue

                    info_ex = existentes[ean_k]
                    if info_ex["mercado"] != "AR":
                        item["auditado"] = False
                        lote_actualizaciones.append(item)
                        estado_catalogo_por_ean[ean_k] = "ACTUALIZADO"
                        continue

                    precio_nuevo = item["precio"]
                    precio_viejo = _parsear_precio_seguro(info_ex["precio"])
                    cambio_precio = precio_nuevo is not None and precio_nuevo != precio_viejo
                    cambio_campos = any(
                        campo in info_ex
                        and str(info_ex[campo] or "").strip()
                        != str(item.get(campo) or "").strip()
                        for campo in ("nombre", "marca", "cat1", "cat2", "url")
                    )
                    cambio_producto = cambio_precio or cambio_campos
                    if cambio_producto:
                        lote_actualizaciones.append(item)
                        estado_catalogo_por_ean[ean_k] = "ACTUALIZADO"
                    else:
                        estado_catalogo_por_ean[ean_k] = "EXISTENTE"
                    if info_ex["tienda"] == tienda_norm and not cambio_producto:
                        repetidos_propios_en_lote += 1

                if lote_nuevos:
                    sb.table(SUPABASE_TABLA_PRODUCTOS).upsert(
                        lote_nuevos,
                        on_conflict="ean",
                        returning="minimal",
                    ).execute()
                    _STATS_SB["lotes_enviados"] += 1
                    incrementar_metricas_corrida("supabase", {"lotes_enviados": 1})

                if lote_actualizaciones:
                    sb.table(SUPABASE_TABLA_PRODUCTOS).upsert(
                        lote_actualizaciones,
                        on_conflict="ean",
                        returning="minimal",
                    ).execute()
                    _STATS_SB["lotes_enviados"] += 1
                    incrementar_metricas_corrida("supabase", {"lotes_enviados": 1})

                eans_escritos = [
                    item["ean"] for item in (lote_nuevos + lote_actualizaciones)
                ]
                eans_verificados = _verificar_eans_en_supabase(sb, eans_escritos)
                for ean_k, estado_previsto in list(estado_catalogo_por_ean.items()):
                    if estado_previsto in {"NUEVO", "ACTUALIZADO"} and ean_k not in eans_verificados:
                        estado_catalogo_por_ean[ean_k] = "ERROR_SYNC"

                nuevos_confirmados = sum(
                    1 for estado in estado_catalogo_por_ean.values() if estado == "NUEVO"
                )
                actualizados_confirmados = sum(
                    1 for estado in estado_catalogo_por_ean.values() if estado == "ACTUALIZADO"
                )
                existentes_sin_cambio = sum(
                    1 for estado in estado_catalogo_por_ean.values() if estado == "EXISTENTE"
                )
                errores_sync = sum(
                    1 for estado in estado_catalogo_por_ean.values() if estado == "ERROR_SYNC"
                )

                if nuevos_confirmados:
                    total_nuevos_reales += nuevos_confirmados
                    _STATS_SB["filas_subidas"] += nuevos_confirmados
                    incrementar_metricas_corrida("supabase", {"filas_subidas": nuevos_confirmados})
                    _REPETIDOS_PROPIOS_CONSECUTIVOS[tienda_norm] = 0
                    _MARGEN_TIENDA_CACHE.pop(tienda_norm, None)
                    umbral_tienda = (
                        _obtener_umbral_repetidos_tienda(sb, tienda_norm)
                        if tienda_norm else MAX_REPETIDOS_PROPIOS
                    )
                elif repetidos_propios_en_lote > 0:
                    _REPETIDOS_PROPIOS_CONSECUTIVOS[tienda_norm] += repetidos_propios_en_lote
                    _STATS_SB["filas_repetidas"] += repetidos_propios_en_lote
                    incrementar_metricas_corrida("supabase", {"filas_repetidas": repetidos_propios_en_lote})

                metricas_catalogo = {
                    "filas_evaluadas_sync": len(filas),
                    "productos_nuevos_confirmados": nuevos_confirmados,
                    "productos_actualizados_confirmados": actualizados_confirmados,
                    "productos_ya_existentes": existentes_sin_cambio,
                    "productos_error_sync": errores_sync,
                }
            else:
                metricas_catalogo = {"filas_evaluadas_sync": len(filas)}

            conteos_estado: Dict[str, int] = defaultdict(int)
            estados_finales_por_rowid: Dict[int, str] = {}
            for rowid, item in auditoria_filas.items():
                ean_item = str(item.get("ean") or "")
                estado_catalogo = str(item.get("estado_catalogo") or "PENDIENTE")
                if estado_catalogo == "PENDIENTE":
                    estado_catalogo = estado_catalogo_por_ean.get(ean_item, "ERROR_SYNC")
                estados_finales_por_rowid[rowid] = estado_catalogo
                estado_local_obs = _obtener_estado_observacion_local(
                    conn, ean_item, item.get("mercado"), item.get("dominio")
                )
                estado_obs = _estado_observacion_auditoria(estado_local_obs)

                _guardar_auditoria_producto_sync(
                    conn,
                    rowid,
                    ean_item,
                    estado_catalogo,
                    estado_obs,
                    item.get("motivos") or (
                        ["NO_SE_PUDO_CONFIRMAR_UPSERT"] if estado_catalogo == "ERROR_SYNC" else []
                    ),
                )
                conteos_estado[estado_catalogo] += 1
                conteos_estado["OBS_" + estado_obs] += 1

            metricas_catalogo.update({
                "productos_rechazados_calidad": conteos_estado["RECHAZADO_CALIDAD"],
                "productos_revision_mercado": conteos_estado["REVISION_MERCADO"],
                "productos_fuera_mercado": conteos_estado["FUERA_MERCADO"],
                "observaciones_pendientes_sync": conteos_estado["OBS_PENDIENTE"],
                "observaciones_rechazadas": conteos_estado["OBS_RECHAZADA_CALIDAD"],
            })
            incrementar_metricas_corrida("catalogo", metricas_catalogo)

            # Legacy marker: classified by the sync pipeline, not proof of a
            # remote catalog insert. Keep ERROR_SYNC rows unmarked for retry.
            rowids_clasificados = [
                rowid for rowid, estado in estados_finales_por_rowid.items()
                if estado != "ERROR_SYNC"
            ]
            if rowids_clasificados:
                marcadores = ",".join("?" for _ in rowids_clasificados)
                cur.execute(
                    f"UPDATE productos SET sincronizado_supabase = 1 WHERE rowid IN ({marcadores})",
                    rowids_clasificados,
                )
            conn.commit()

            rowids_lote = [int(fila[0]) for fila in filas]
            try:
                registrar_resultado_sync_db(
                    db_key=os.path.basename(os.path.abspath(db_path)),
                    tienda=tienda_norm or dominio_tienda,
                    scope=sync_scope,
                    resumen={
                        "rows_evaluated": len(filas),
                        "new_unique_ean": conteos_estado["NUEVO"],
                        "updated": conteos_estado["ACTUALIZADO"],
                        "existing": conteos_estado["EXISTENTE"],
                        "quality_rejected": conteos_estado["RECHAZADO_CALIDAD"],
                        "market_review": conteos_estado["REVISION_MERCADO"],
                        "out_of_market": conteos_estado["FUERA_MERCADO"],
                        "sync_errors": conteos_estado["ERROR_SYNC"],
                        "rowid_start": min(rowids_lote) if rowids_lote else None,
                        "rowid_end": max(rowids_lote) if rowids_lote else None,
                    },
                )
            except Exception as metric_exc:
                print(
                    f"[METRICAS SYNC DB] No se pudo atribuir {os.path.basename(db_path)}: "
                    f"{type(metric_exc).__name__}: {str(metric_exc)[:160]}",
                    flush=True,
                )

            if errores_sync:
                mensaje_verificacion = (
                    f"SUPABASE_VERIFY_MISSING: {errores_sync} EANs no aparecen en "
                    f"{SUPABASE_TABLA_PRODUCTOS} después del upsert."
                )
                _registrar_error_integracion_supabase("error_productos", mensaje_verificacion)
                print(
                    f"[SUPABASE VERIFY] {mensaje_verificacion} Quedan pendientes de reintento.",
                    flush=True,
                )
            if rechazados_lote:
                total_rechazados_calidad += rechazados_lote
                print(
                    f"[CALIDAD CUARENTENA] {tienda_norm or dominio_tienda}: "
                    f"{rechazados_lote} filas rechazadas; conservadas en SQLite como RECHAZADO_CALIDAD.",
                    flush=True,
                )

            if errores_sync:
                # The failed rows keep their legacy marker at 0; stop this DB
                # for the current pass so the same batch is not retried in a hot loop.
                break

            if tienda_norm and _REPETIDOS_PROPIOS_CONSECUTIVOS[tienda_norm] >= umbral_tienda:
                _REPETIDOS_PROPIOS_CONSECUTIVOS[tienda_norm] = 0
                if permitir_rotacion:
                    _reconciliar_intentos_sync(sb, conn, db_path)
                    conn.close()
                    conn = None
                    _rotar_tienda_repetida(tienda_norm, umbral_tienda)
                    return total_nuevos_reales
                # During clean shutdown, rotation is forbidden but synchronization
                # must continue with the next SQLite batch instead of returning here.
                print(
                    f"[COLA ROTACIÓN OMITIDA] Sin relanzamientos durante sincronización de cierre: {tienda_norm}; se continúa con los lotes pendientes.",
                    flush=True,
                )

        if conn is not None:
            _reconciliar_intentos_sync(sb, conn, db_path)
            conn.close()
    except Exception as e:
        if isinstance(e, sqlite3.Error):
            _registrar_error_integracion_supabase("error_sqlite", e)
            print(f"[SQLITE ERROR sincronización ({tienda_norm})]: {e}", flush=True)
        else:
            _registrar_error_integracion_supabase("error_productos", e)
            print(f"[SUPABASE ERROR productos ({tienda_norm})]: {e}", flush=True)
        if conn is not None:
            try:
                # Leave unresolved product writes auditable and retryable.
                if isinstance(locals().get("auditoria_filas"), dict):
                    rowids_ok = []
                    for rowid, item in auditoria_filas.items():
                        ean_item = str(item.get("ean") or "")
                        estado_catalogo = str(item.get("estado_catalogo") or "PENDIENTE")
                        if estado_catalogo == "PENDIENTE":
                            estado_catalogo = estado_catalogo_por_ean.get(ean_item, "ERROR_SYNC")
                        if estado_catalogo in {"NUEVO", "ACTUALIZADO"}:
                            verificados = locals().get("eans_verificados", set())
                            if ean_item not in verificados:
                                estado_catalogo = "ERROR_SYNC"
                        estado_local_obs = _obtener_estado_observacion_local(
                            conn, ean_item, item.get("mercado"), item.get("dominio")
                        )
                        _guardar_auditoria_producto_sync(
                            conn,
                            rowid,
                            ean_item,
                            estado_catalogo,
                            _estado_observacion_auditoria(estado_local_obs),
                            item.get("motivos") or [f"ERROR_SYNC: {str(e)[:180]}"],
                        )
                        if estado_catalogo != "ERROR_SYNC":
                            rowids_ok.append(int(rowid))
                    if rowids_ok:
                        marcadores = ",".join("?" for _ in rowids_ok)
                        conn.execute(
                            f"UPDATE productos SET sincronizado_supabase = 1 WHERE rowid IN ({marcadores})",
                            rowids_ok,
                        )
                    conn.commit()
                _reconciliar_intentos_sync(sb, conn, db_path)
            except Exception as audit_exc:
                print(
                    f"[AUDITORIA SYNC] No se pudo persistir el resultado del fallo: "
                    f"{str(audit_exc)[:160]}",
                    flush=True,
                )
            try:
                conn.close()
            except Exception:
                pass
        return total_nuevos_reales

    if total_rechazados_calidad:
        print(f"[CALIDAD RESUMEN] {tienda_norm or dominio_tienda}: {total_rechazados_calidad} filas en cuarentena; no se enviaron a productos.", flush=True)
    return total_nuevos_reales


def sincronizar_db_sqlite_a_supabase(
    db_path: str,
    tienda_origen: str = "",
    permitir_rotacion: bool = True,
    dominio_origen: str = "",
    mapa_slugs: Optional[Dict[str, str]] = None,
    sync_scope: str = "direct",
) -> int:
    with _bloquear_sync_db(db_path):
        return _sincronizar_db_sqlite_a_supabase_impl(
            db_path,
            tienda_origen=tienda_origen,
            permitir_rotacion=permitir_rotacion,
            dominio_origen=dominio_origen,
            mapa_slugs=mapa_slugs,
            sync_scope=sync_scope,
        )


def _listar_bases_sqlite_scrapers_reconocidos(
    directorio: str,
    mapa_slugs: Optional[Dict[str, str]] = None,
) -> tuple[List[tuple[str, str, str]], int, List[str]]:
    """Devuelve solo DBs con scraper Python asociado y dominio verificable.

    Las cachés de Actions pueden restaurar SQLite de tests/diagnósticos junto
    con las DBs comerciales. Un nombre datos_*.db por sí solo nunca acredita
    que sea una tienda. Se exige scraper_<mismo_slug>.py y un dominio derivado
    del estado persistido o, como fallback, de URLs estáticas del propio scraper.
    """
    if mapa_slugs is None:
        try:
            from core.procesos import construir_mapa_slug_a_dominio

            mapa_slugs = construir_mapa_slug_a_dominio()
        except Exception as exc:
            print(
                "[SUPABASE SYNC] No se pudo construir el mapa de scrapers; "
                f"el barrido global queda en modo fail-closed: {type(exc).__name__}: {str(exc)[:140]}",
                flush=True,
            )
            mapa_slugs = {}

    try:
        from core.procesos import _inferir_dominio_desde_codigo
    except Exception:
        _inferir_dominio_desde_codigo = None

    reconocidas: List[tuple[str, str, str]] = []
    omitidas = 0
    ejemplos: List[str] = []

    for db_path in sorted(glob.glob(os.path.join(directorio, "datos_*.db"))):
        nombre_db = os.path.basename(db_path)
        slug = nombre_db[len("datos_"):-len(".db")]
        if not slug:
            omitidas += 1
            if len(ejemplos) < 5:
                ejemplos.append(nombre_db)
            continue

        scraper_path = os.path.join(directorio, f"scraper_{slug}.py")
        if not os.path.isfile(scraper_path):
            omitidas += 1
            if len(ejemplos) < 5:
                ejemplos.append(nombre_db)
            continue

        dominio_estado = str((mapa_slugs or {}).get(slug) or "").strip()
        dominio_codigo = ""
        if _inferir_dominio_desde_codigo is not None:
            try:
                dominio_codigo = str(
                    _inferir_dominio_desde_codigo(scraper_path, slug) or ""
                ).strip()
            except Exception:
                dominio_codigo = ""

        if dominio_estado and dominio_codigo:
            if _quitar_www(dominio_estado) != _quitar_www(dominio_codigo):
                omitidas += 1
                if len(ejemplos) < 5:
                    ejemplos.append(nombre_db)
                continue

        dominio = dominio_estado or dominio_codigo
        if not dominio:
            omitidas += 1
            if len(ejemplos) < 5:
                ejemplos.append(nombre_db)
            continue

        reconocidas.append((db_path, slug, dominio))

    return reconocidas, omitidas, ejemplos


def exportar_observaciones_mercado_pendientes(
    directorio: str = OUT_DIR,
    mapa_slugs: Optional[Dict[str, str]] = None,
) -> str:
    os.makedirs(directorio, exist_ok=True)
    destino = os.path.join(directorio, "observaciones_mercado_pendientes.jsonl")
    temporal = destino + ".tmp"
    total = 0
    bases, omitidas, ejemplos = _listar_bases_sqlite_scrapers_reconocidos(
        directorio,
        mapa_slugs=mapa_slugs,
    )
    with open(temporal, "w", encoding="utf-8") as salida:
        for db_path, _tienda_slug, _dominio in bases:
            try:
                conn = sqlite3.connect(db_path, timeout=3.0)
                _asegurar_columna_sync(conn)
                filas = conn.execute(
                    """
                    SELECT payload_json, estado
                    FROM observaciones_mercado_pendientes
                    WHERE estado IN (
                        'PENDIENTE',
                        'REVISION',
                        'RECHAZADO_CALIDAD',
                        'RECHAZADO_CALIDAD_GEMINI',
                        'REVISION_GEMINI'
                    )
                    """
                ).fetchall()
                for payload_json, estado in filas:
                    salida.write(json.dumps({
                        "estado_local": estado,
                        "observacion": json.loads(payload_json),
                    }, ensure_ascii=False) + "\n")
                total += len(filas)
                conn.close()
            except Exception as exc:
                print(f"[MERCADOS] No se pudo exportar {db_path}: {exc}", flush=True)
    os.replace(temporal, destino)
    print(f"[MERCADOS] Exportadas {total} observaciones pendientes/revisión a {destino}.", flush=True)
    if omitidas:
        print(
            f"[MERCADOS] Omitidas {omitidas} DBs sin scraper/dominio comercial reconocido "
            f"(ejemplos={', '.join(ejemplos) or 'no disponibles'}).",
            flush=True,
        )
    return destino


def sincronizar_todas_las_dbs(permitir_rotacion: bool = True) -> int:
    if not os.path.isdir(OUT_DIR):
        return 0
    try:
        from core.procesos import construir_mapa_slug_a_dominio
        mapa_slugs = construir_mapa_slug_a_dominio()
    except Exception:
        mapa_slugs = {}

    activos_slugs = set()
    if permitir_rotacion:
        try:
            from core.procesos import obtener_scrapers_activos, slug_dominio
            activos_slugs = {
                slug_dominio(dominio_activo)
                for dominio_activo in obtener_scrapers_activos()
            }
        except Exception as exc:
            print(
                f"[SUPABASE SYNC] No se pudo consultar scrapers activos; "
                f"se mantiene sincronización con timeout SQLite: {str(exc)[:140]}",
                flush=True,
            )

    total = 0
    omitidas_activas = 0
    bases_reconocidas, omitidas_no_reconocidas, ejemplos_no_reconocidas = (
        _listar_bases_sqlite_scrapers_reconocidos(OUT_DIR, mapa_slugs=mapa_slugs)
    )
    for db_path, tienda_slug, dominio in bases_reconocidas:
        if tienda_slug in activos_slugs:
            omitidas_activas += 1
            continue
        total += sincronizar_db_sqlite_a_supabase(
            db_path,
            tienda_origen=tienda_slug,
            permitir_rotacion=permitir_rotacion,
            dominio_origen=dominio,
            mapa_slugs=mapa_slugs,
            sync_scope="global_sweep",
        )
    if omitidas_activas:
        print(
            f"[SUPABASE SYNC] Se omitieron {omitidas_activas} bases de scrapers activos; "
            "se sincronizarán cuando terminen o durante el cierre limpio.",
            flush=True,
        )
    if omitidas_no_reconocidas:
        print(
            f"[SUPABASE SYNC] Se omitieron {omitidas_no_reconocidas} DBs huérfanas/de test "
            f"sin scraper comercial asociado (ejemplos={', '.join(ejemplos_no_reconocidas)}).",
            flush=True,
        )
    exportar_observaciones_mercado_pendientes(OUT_DIR, mapa_slugs=mapa_slugs)
    return total


def cargar_estado_cloud(clave: str) -> Optional[Dict[str, Any]]:
    ultimo_error: Optional[Exception] = None
    for intento in range(1, _MAX_REINTENTOS_ESTADO_SB + 1):
        sb = obtener_cliente_supabase()
        if sb is None:
            return None
        try:
            resp = (
                sb.table(SUPABASE_TABLA_ESTADO)
                .select("payload")
                .eq("clave", clave)
                .limit(1)
                .execute()
            )
            if resp.data and isinstance(resp.data[0].get("payload"), dict):
                return resp.data[0]["payload"]
            return None
        except Exception as exc:
            ultimo_error = exc
            _invalidar_cliente_supabase()
            if intento < _MAX_REINTENTOS_ESTADO_SB:
                espera = _BACKOFF_ESTADO_SB_SEG[intento - 1]
                print(
                    f"[SUPABASE REINTENTO cargar_estado ({clave})] "
                    f"intento {intento}/{_MAX_REINTENTOS_ESTADO_SB}; "
                    f"se recreará el cliente en {espera:.1f}s: "
                    f"{type(exc).__name__}: {str(exc)[:160]}",
                    flush=True,
                )
                _esperar_reintento_estado_supabase(intento)
    _registrar_error_integracion_supabase("error_estado", ultimo_error)
    print(
        f"[SUPABASE ERROR cargar_estado ({clave})] "
        f"{_MAX_REINTENTOS_ESTADO_SB} intentos agotados: {ultimo_error}",
        flush=True,
    )
    return None


def guardar_estado_cloud(clave: str, payload: Dict[str, Any]) -> bool:
    """Guarda estado con reintentos; upsert por clave hace segura la repetición."""
    ultimo_error: Optional[Exception] = None
    registro = {
        "clave": clave,
        "payload": payload,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    for intento in range(1, _MAX_REINTENTOS_ESTADO_SB + 1):
        sb = obtener_cliente_supabase()
        if sb is None:
            return False
        try:
            sb.table(SUPABASE_TABLA_ESTADO).upsert(
                registro,
                on_conflict="clave",
                returning="minimal",
            ).execute()
            return True
        except Exception as exc:
            ultimo_error = exc
            _invalidar_cliente_supabase()
            if intento < _MAX_REINTENTOS_ESTADO_SB:
                espera = _BACKOFF_ESTADO_SB_SEG[intento - 1]
                print(
                    f"[SUPABASE REINTENTO guardar_estado ({clave})] "
                    f"intento {intento}/{_MAX_REINTENTOS_ESTADO_SB}; "
                    f"se recreará el cliente en {espera:.1f}s: "
                    f"{type(exc).__name__}: {str(exc)[:160]}",
                    flush=True,
                )
                _esperar_reintento_estado_supabase(intento)
    _registrar_error_integracion_supabase("error_estado", ultimo_error)
    print(
        f"[SUPABASE ERROR guardar_estado ({clave})] "
        f"{_MAX_REINTENTOS_ESTADO_SB} intentos agotados: {ultimo_error}",
        flush=True,
    )
    return False


def respaldar_scrapers_generados_cloud() -> int:
    sb = obtener_cliente_supabase()
    if sb is None or not os.path.isdir(OUT_DIR):
        return 0
    lote = []
    ahora = datetime.now(timezone.utc).isoformat()
    for ruta in sorted(glob.glob(os.path.join(OUT_DIR, "scraper_*.py"))):
        nombre = os.path.basename(ruta)
        try:
            with open(ruta, "r", encoding="utf-8") as f:
                codigo = f.read()
            if len(codigo) > 100:
                lote.append({"archivo": nombre, "codigo": codigo, "updated_at": ahora})
        except Exception:
            continue
    if not lote:
        return 0
    try:
        sb.table("scrapers_codigo").upsert(lote, on_conflict="archivo", returning="minimal").execute()
        return len(lote)
    except Exception as e:
        _registrar_error_integracion_supabase("error_respaldo", e)
        print(f"[SUPABASE ERROR respaldar_scrapers]: {e}", flush=True)
        return 0


def restaurar_scrapers_generados_cloud() -> int:
    sb = obtener_cliente_supabase()
    if sb is None:
        return 0
    os.makedirs(OUT_DIR, exist_ok=True)
    try:
        resp = sb.table("scrapers_codigo").select("archivo,codigo").execute()
        restaurados = 0
        for row in resp.data or []:
            ruta = os.path.join(OUT_DIR, row["archivo"])
            if not os.path.exists(ruta) and row.get("codigo"):
                with open(ruta, "w", encoding="utf-8") as f:
                    f.write(row["codigo"])
                restaurados += 1
        return restaurados
    except Exception as e:
        _registrar_error_integracion_supabase("error_respaldo", e)
        print(f"[SUPABASE ERROR restaurar_scrapers]: {e}", flush=True)
        return 0
