from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Dict
from urllib.parse import urlsplit

from config import MAX_PROCESOS_SIMULTANEOS, OUT_DIR, PROGRESO_FILE, REPORTE_FILE
from core.generation_backoff import limpiar_bloqueo_generacion
from core.memoria_evolutiva import (
    calcular_fingerprint_motor_scrapers,
    cargar_progreso,
    guardar_progreso,
    motivo_revalidacion_cuarentena,
    registrar_revalidacion_scraper_cuarentena,
)
from core.mercados import cargar_mapa_mercados, clasificar_dominio
from core.scraper_telemetria import (
    directorio_intento,
    obtener_run_id,
    reiniciar_historial_urls_para_corrida,
)

_LOCK_PROC = threading.Lock()
_PROCESOS_HIJOS: Dict[str, subprocess.Popen] = {}

# Revalidar una cantidad acotada por workflow evita reactivar de golpe todas
# las tiendas bloqueadas; el supervisor mantiene el límite real de concurrencia.
MAX_REVALIDACIONES_CUARENTENA_POR_WORKFLOW = 8
# The runner must finish its SQLite delta scan, atomic telemetry write and
# Supabase attempt upsert after SIGTERM. The 7s window cut off active finalizers.
# This is deliberately longer than the bounded HTTP read timeout.
GRACIA_CIERRE_SCRAPER_SEG = 75.0

_CIERRE_EN_CURSO = threading.Event()


def activar_modo_cierre() -> None:
    """Bloquea nuevos lanzamientos/rotaciones durante el cierre de la corrida."""
    _CIERRE_EN_CURSO.set()


def cierre_en_curso() -> bool:
    return _CIERRE_EN_CURSO.is_set()
PIDS_FILE = os.path.join(OUT_DIR, ".pids_activos.json")


def quitar_www(dominio: str) -> str:
    d = str(dominio or "").strip().lower()
    return d[4:] if d.startswith("www.") else d


def slug_dominio(dominio: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", quitar_www(dominio)).strip("_")




def _dominio_desde_slug_host(host: str, slug_archivo: str) -> str:
    """Devuelve el sufijo del host que coincide con el slug del archivo."""
    host_limpio = quitar_www(str(host or "").strip().lower()).strip(".")
    slug_objetivo = str(slug_archivo or "").strip("_").lower()
    if not host_limpio or not slug_objetivo:
        return ""

    etiquetas = [parte for parte in host_limpio.split(".") if parte]
    slug_compacto = re.sub(r"[^a-z0-9]", "", slug_objetivo)
    # Evaluar sufijos de dos o más etiquetas: evita asignar dominios locales,
    # TLDs aislados o hosts genéricos que no identifican un sitio.
    for inicio in range(max(0, len(etiquetas) - 1)):
        candidato = ".".join(etiquetas[inicio:])
        slug_candidato = slug_dominio(candidato)
        compacto_candidato = re.sub(r"[^a-z0-9]", "", slug_candidato)
        if slug_candidato == slug_objetivo or compacto_candidato == slug_compacto:
            return candidato
    return ""


def _inferir_dominio_desde_codigo(ruta_py: str, slug_archivo: str) -> str:
    """Infer a scraper host only from a unique static URL matching its filename.

    The AST reader never executes scraper code. URL literals must contain a
    hostname whose normalized registrable suffix matches the filename slug.
    Ambiguous or dynamically assembled hosts fail closed and remain unmapped.
    """
    try:
        with open(ruta_py, "r", encoding="utf-8", errors="replace") as archivo:
            arbol = ast.parse(archivo.read(), filename=str(ruta_py))
    except (OSError, SyntaxError, ValueError):
        return ""

    dominios = set()
    patron_url = re.compile(r"""https?://[^\s'"<>]+""", re.IGNORECASE)
    for nodo in ast.walk(arbol):
        valores = []
        if isinstance(nodo, ast.Constant) and isinstance(nodo.value, str):
            valores.append(nodo.value)
        elif isinstance(nodo, ast.JoinedStr):
            valores.extend(
                valor.value for valor in nodo.values
                if isinstance(valor, ast.Constant) and isinstance(valor.value, str)
            )
        for valor in valores:
            for coincidencia in patron_url.findall(valor):
                url = coincidencia.rstrip(".,;:)]}")
                try:
                    hostname = urlsplit(url).hostname or ""
                except ValueError:
                    continue
                dominio = _dominio_desde_slug_host(hostname, slug_archivo)
                if dominio:
                    dominios.add(dominio)
                    if len(dominios) > 1:
                        return ""
    return next(iter(dominios)) if len(dominios) == 1 else ""


def _pid_vivo(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name != "nt":
        if os.path.exists(f"/proc/{pid}/stat"):
            try:
                with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="ignore") as f:
                    estado = f.read().split(")")[1].strip().split()[0]
                return estado != "Z"
            except Exception:
                pass
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _leer_pids_disco() -> Dict[str, int]:
    if not os.path.exists(PIDS_FILE):
        return {}
    try:
        with open(PIDS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return {quitar_www(k): int(v) for k, v in data.items() if int(v) > 0}
    except Exception:
        pass
    return {}


def _guardar_pids_disco(mapa: Dict[str, int]) -> None:
    os.makedirs(OUT_DIR, exist_ok=True)
    tmp = PIDS_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(mapa, f, ensure_ascii=False, indent=2)
        os.replace(tmp, PIDS_FILE)
    except Exception:
        pass


def construir_mapa_slug_a_dominio() -> Dict[str, str]:
    mapa: Dict[str, str] = {}
    for archivo in (PROGRESO_FILE, REPORTE_FILE, "urls_con_ean_verificado.json"):
        if not os.path.exists(archivo):
            continue
        try:
            with open(archivo, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for dom in (
                    data.get("scrapers_validados", [])
                    + data.get("completados", [])
                    + data.get("cola_ejecucion", [])
                ):
                    d_clean = quitar_www(dom)
                    if d_clean:
                        mapa[slug_dominio(d_clean)] = d_clean
                for t in data.get("tiendas_agrupadas", []):
                    d_clean = quitar_www(t.get("dominio", ""))
                    if d_clean:
                        mapa[slug_dominio(d_clean)] = d_clean
        except Exception:
            continue

    # Completa el mapa con scrapers persistidos/restaurados cuyo dominio ya no
    # aparece en las listas volátiles de progreso. La inferencia usa AST y solo
    # acepta URLs estáticas cuyo host coincide con el slug del archivo.
    try:
        for nombre in sorted(os.listdir(OUT_DIR)):
            if not (nombre.startswith("scraper_") and nombre.endswith(".py")):
                continue
            slug = nombre[len("scraper_"):-3]
            if not slug or slug in mapa:
                continue
            ruta = os.path.join(OUT_DIR, nombre)
            dominio = _inferir_dominio_desde_codigo(ruta, slug)
            if dominio:
                mapa[slug] = dominio
    except OSError:
        # Un directorio inaccesible no debe invalidar los dominios ya leídos
        # desde progreso/reporte; el sincronizador aplicará su propio fail-closed.
        pass

    return mapa


def obtener_scrapers_activos() -> Dict[str, int]:
    """Devuelve {dominio: pid} combinando hijos locales y el registro compartido en disco."""
    activos: Dict[str, int] = {}
    with _LOCK_PROC:
        registrados = _leer_pids_disco()
        for dom, proc in list(_PROCESOS_HIJOS.items()):
            if proc.poll() is None:
                registrados[quitar_www(dom)] = int(proc.pid)
            else:
                _PROCESOS_HIJOS.pop(dom, None)

        cambio = False
        for dom, pid in list(registrados.items()):
            if _pid_vivo(pid):
                activos[dom] = pid
            else:
                cambio = True

        if cambio or len(activos) != len(registrados):
            _guardar_pids_disco(activos)
    return activos


def _esperar_salida_pid(pid: int, timeout_seg: float) -> bool:
    """Wait for the runner's finally block to persist telemetry after SIGTERM."""
    limite = time.monotonic() + max(0.0, float(timeout_seg))
    while _pid_vivo(pid):
        restante = limite - time.monotonic()
        if restante <= 0:
            return False
        time.sleep(min(0.1, restante))
    return True


def _terminar_grupo_pid(
    pid: int,
    timeout_gracia: float = GRACIA_CIERRE_SCRAPER_SEG,
) -> None:
    if pid <= 0:
        return
    if os.name != "nt" and hasattr(os, "killpg"):
        try:
            pgid = os.getpgid(pid)
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except Exception:
            pass
        else:
            if not _esperar_salida_pid(pid, timeout_gracia):
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except Exception:
                    pass
            return
    try:
        os.kill(pid, signal.SIGTERM)
        if not _esperar_salida_pid(pid, timeout_gracia):
            os.kill(pid, signal.SIGKILL if hasattr(signal, "SIGKILL") else signal.SIGTERM)
    except ProcessLookupError:
        pass
    except Exception:
        pass


def _validar_contrato_scraper_actual(
    progreso: Dict,
    dominio: str,
    ruta_py: str,
    fingerprint_motor: str | None = None,
) -> tuple[bool, str, bool]:
    """
    Fail closed: only scripts accepted by the current AST contract may execute.
    Rejected legacy files are preserved and recorded for an explicit migration.
    Returns (is_valid, reason, progress_changed).
    """
    host = quitar_www(str(dominio or ""))
    if not host:
        return False, "EMPTY_DOMAIN", False
    # Forzar re-validación si detectamos estancamiento persistente
    if progreso.get('ciclos_consecutivos_sin_crecimiento', 0) > 100:
        registrar_revalidacion_scraper_cuarentena(progreso, host, 'estancamiento_critico')

    migracion = progreso.setdefault("scrapers_migracion_contrato", {})
    if not isinstance(migracion, dict):
        migracion = {}
        progreso["scrapers_migracion_contrato"] = migracion

    historial = progreso.setdefault("scrapers_migracion_historial", [])
    if not isinstance(historial, list):
        historial = []
        progreso["scrapers_migracion_historial"] = historial

    cambio = False

    def bloquear_ejecucion_pendiente() -> None:
        nonlocal cambio
        cola = progreso.setdefault("cola_ejecucion", [])
        if not isinstance(cola, list):
            cola = []
        cola_filtrada = [
            item for item in cola
            if quitar_www(str(item or "")) != host
        ]
        if cola_filtrada != cola:
            progreso["cola_ejecucion"] = cola_filtrada
            cambio = True

        candidatos = progreso.setdefault("candidatos_aprendizaje_pendientes", {})
        if not isinstance(candidatos, dict):
            candidatos = {}
            progreso["candidatos_aprendizaje_pendientes"] = candidatos
        if host in candidatos:
            candidatos.pop(host, None)
            cambio = True

    existe = os.path.isfile(ruta_py)
    try:
        if existe:
            with open(ruta_py, "rb") as archivo:
                codigo_sha = hashlib.sha256(archivo.read()).hexdigest()
        else:
            codigo_sha = ""
    except OSError:
        existe = False
        codigo_sha = ""

    fingerprint_motor = fingerprint_motor or calcular_fingerprint_motor_scrapers()
    anterior = migracion.get(host)
    if (
        isinstance(anterior, dict)
        and anterior.get("code_sha256", "") == codigo_sha
        and anterior.get("engine_fingerprint") == fingerprint_motor
        and anterior.get("status") in {"PENDING_MIGRATION", "MISSING_FILE"}
    ):
        bloquear_ejecucion_pendiente()
        return False, str(anterior.get("reason") or "CONTRACT_MIGRATION_PENDING"), cambio

    if not existe:
        valido = False
        motivo = "SCRAPER_FILE_MISSING"
        estado = "MISSING_FILE"
    else:
        try:
            # Local import avoids the generator -> procesos import cycle at module load.
            from generador.validador import verificar_soporte_paginacion

            valido, motivo = verificar_soporte_paginacion(ruta_py)
        except Exception as exc:
            valido = False
            motivo = f"CONTRACT_VALIDATOR_ERROR:{type(exc).__name__}:{str(exc)[:180]}"
        estado = "REVALIDATED" if valido else "PENDING_MIGRATION"

    ahora = datetime.now(timezone.utc).isoformat()
    if valido:
        if isinstance(anterior, dict):
            migracion.pop(host, None)
            historial.append({
                "dominio": host,
                "evento": "REVALIDATED",
                "code_sha256": codigo_sha,
                "engine_fingerprint": fingerprint_motor,
                "motivo_anterior": str(anterior.get("reason") or ""),
                "fecha": ahora,
            })
            progreso["scrapers_migracion_historial"] = historial[-1000:]
            print(
                f"[SCRAPER REVALIDADO CONTRATO] {host} | sha256={codigo_sha[:16]}",
                flush=True,
            )
            cambio = True

        # La verificación contractual puede tener lugar antes de disponer de
        # un slot de ejecución. Una migración válida debe liberar el backoff
        # en ese mismo punto, aunque el lanzamiento quede encolado.
        if limpiar_bloqueo_generacion(progreso, host):
            cambio = True
        return True, str(motivo or "OK"), cambio

    registro = {
        "status": estado,
        "reason": str(motivo or "CONTRACT_REJECTED")[:500],
        "code_sha256": codigo_sha,
        "engine_fingerprint": fingerprint_motor,
        "script_file": os.path.basename(ruta_py),
        "detected_at": ahora,
    }
    if anterior != registro:
        migracion[host] = registro
        historial.append({
            "dominio": host,
            "evento": estado,
            "code_sha256": codigo_sha,
            "engine_fingerprint": fingerprint_motor,
            "motivo": registro["reason"],
            "fecha": ahora,
        })
        progreso["scrapers_migracion_historial"] = historial[-1000:]
        print(
            f"[SCRAPER BLOQUEADO CONTRATO] {host} | estado={estado} | "
            f"motivo={registro['reason'][:180]} | archivo_preservado={'si' if existe else 'no'}",
            flush=True,
        )
        cambio = True
    bloquear_ejecucion_pendiente()
    return False, registro["reason"], cambio


def validar_contrato_scraper_generado(
    progreso: Dict,
    dominio: str,
    ruta_py: str,
    fingerprint_motor: str | None = None,
) -> tuple[bool, str, bool]:
    """Revalida el contrato AST del scraper nuevo antes de promoverlo/encolarlo."""
    return _validar_contrato_scraper_actual(
        progreso,
        dominio,
        ruta_py,
        fingerprint_motor=fingerprint_motor,
    )


def auditar_scrapers_archivados(limite_archivos: int = 150) -> Dict[str, int]:
    """
    Audits restored scraper_*.py files independently of the volatile execution queue.

    The archive may contain hundreds of scripts no longer present in scrapers_validados.
    Audit is static-only, bounded per workflow, and cached by code SHA + engine fingerprint.
    No source or SQLite file is changed or deleted.
    """
    progreso = cargar_progreso()
    auditoria = progreso.setdefault("scrapers_auditoria_contrato_archivos", {})
    if not isinstance(auditoria, dict):
        auditoria = {}
        progreso["scrapers_auditoria_contrato_archivos"] = auditoria

    if not os.path.isdir(OUT_DIR):
        resultado = {
            "inventario": 0,
            "auditados": 0,
            "pendientes": 0,
            "conformes": 0,
            "requieren_migracion": 0,
            "sin_dominio": 0,
            "procesados_lote": 0,
            "completo": 0,
            "error": "ARCHIVE_DIRECTORY_MISSING",
        }
        progreso["scrapers_auditoria_contrato"] = resultado
        guardar_progreso(progreso, sync_nube=True)
        return resultado

    # Use the same canonical market map as the runtime classifier. The progress
    # payload's older mercados_tiendas member is only a fallback/supplement.
    dominios_por_slug: Dict[str, str] = {}
    fuente_por_slug: Dict[str, str] = {}
    try:
        mapa_clasificacion = cargar_mapa_mercados()
    except Exception as exc:
        mapa_clasificacion = {}
        print(
            f"[AUDITORÍA CONTRATO] No se pudo leer mapa_mercados_tiendas: "
            f"{type(exc).__name__}: {str(exc)[:160]}",
            flush=True,
        )
    dominios_clasificacion = (
        mapa_clasificacion.get("dominios", {})
        if isinstance(mapa_clasificacion, dict)
        else {}
    )
    if isinstance(dominios_clasificacion, dict):
        for dominio in dominios_clasificacion.keys():
            host = quitar_www(str(dominio or ""))
            if host:
                dominios_por_slug[slug_dominio(host)] = host
                fuente_por_slug[slug_dominio(host)] = "mapa_mercados_tiendas"

    mapa_progreso = progreso.get("mercados_tiendas", {})
    if isinstance(mapa_progreso, dict):
        dominios_conocidos = list(mapa_progreso.keys())
    else:
        dominios_conocidos = []
    for clave in ("scrapers_validados", "completados", "cola_ejecucion"):
        valores = progreso.get(clave, [])
        if isinstance(valores, list):
            dominios_conocidos.extend(valores)
    tiendas = progreso.get("tiendas_agrupadas", [])
    if isinstance(tiendas, list):
        dominios_conocidos.extend(
            tienda.get("dominio", "")
            for tienda in tiendas
            if isinstance(tienda, dict)
        )
    for dominio in dominios_conocidos:
        host = quitar_www(str(dominio or ""))
        if host:
            dominios_por_slug[slug_dominio(host)] = host
            fuente_por_slug[slug_dominio(host)] = "progreso_scrapers"

    dominios_fuente_clasificacion = (
        len(dominios_clasificacion) if isinstance(dominios_clasificacion, dict) else 0
    )
    dominios_fuente_progreso = len(mapa_progreso) if isinstance(mapa_progreso, dict) else 0

    try:
        nombres = sorted(
            nombre for nombre in os.listdir(OUT_DIR)
            if nombre.startswith("scraper_") and nombre.endswith(".py")
            and os.path.isfile(os.path.join(OUT_DIR, nombre))
        )
    except OSError as exc:
        resultado = {
            "inventario": 0,
            "auditados": 0,
            "pendientes": 0,
            "conformes": 0,
            "requieren_migracion": 0,
            "sin_dominio": 0,
            "procesados_lote": 0,
            "completo": 0,
            "error": f"NO_SE_PUDO_LISTAR_OUT_DIR:{type(exc).__name__}",
        }
        progreso["scrapers_auditoria_contrato"] = resultado
        guardar_progreso(progreso, sync_nube=True)
        return resultado

    fingerprint_motor = calcular_fingerprint_motor_scrapers() if nombres else ""
    migracion = progreso.setdefault("scrapers_migracion_contrato", {})
    if not isinstance(migracion, dict):
        migracion = {}
        progreso["scrapers_migracion_contrato"] = migracion

    pendientes_auditoria = []
    hashes_actuales: Dict[str, str] = {}
    dominios_archivo: Dict[str, str] = {}
    for nombre in nombres:
        ruta = os.path.join(OUT_DIR, nombre)
        try:
            digest = hashlib.sha256()
            with open(ruta, "rb") as archivo:
                for bloque in iter(lambda: archivo.read(1024 * 1024), b""):
                    digest.update(bloque)
            codigo_sha = digest.hexdigest()
        except OSError:
            codigo_sha = ""
        slug_archivo = nombre[len("scraper_"):-3]
        dominio = dominios_por_slug.get(slug_archivo, "")
        if not dominio:
            # A legacy archive can be missing from both domain maps while its
            # own source still declares one unambiguous static URL base. Resolve
            # that identity without executing it or assigning a market.
            dominio = _inferir_dominio_desde_codigo(ruta, slug_archivo)
            if dominio:
                dominios_por_slug[slug_archivo] = dominio
                fuente_por_slug[slug_archivo] = "url_base_codigo"
        hashes_actuales[nombre] = codigo_sha
        dominios_archivo[nombre] = dominio

        previo = auditoria.get(nombre)
        cache_valida = (
            isinstance(previo, dict)
            and previo.get("code_sha256") == codigo_sha
            and previo.get("engine_fingerprint") == fingerprint_motor
            and (previo.get("dominio") or "") == (dominio or "")
        )
        if cache_valida and previo.get("status") in {
            "CONFORME_CONTRATO",
            "SIN_DOMINIO_CONFORME",
            "PENDIENTE_MIGRACION",
            "SIN_DOMINIO_PENDIENTE_MIGRACION",
            "ERROR_VALIDACION",
        }:
            # A blocked mapped domain must still be removed from any stale queue.
            if dominio and (
                previo.get("status") == "PENDIENTE_MIGRACION"
                or dominio in migracion
            ):
                _validar_contrato_scraper_actual(
                    progreso, dominio, ruta, fingerprint_motor
                )
            continue
        pendientes_auditoria.append(nombre)

    # Continue after the previous batch instead of restarting from the
    # alphabetically first invalidated file on every workflow. This persisted
    # cursor prevents starvation when code, engine or domain changes invalidate
    # cache entries across more than one batch.
    resumen_previo = progreso.get("scrapers_auditoria_contrato", {})
    cursor_previo = ""
    cursor_origen = "sin_cursor"
    if isinstance(resumen_previo, dict):
        cursor_previo = str(
            resumen_previo.get("cursor_ultimo_archivo") or ""
        ).strip()
        if cursor_previo:
            cursor_origen = "resumen_cursor"
        if not cursor_previo:
            lote_previo = resumen_previo.get("ultimo_lote", [])
            if isinstance(lote_previo, list) and lote_previo:
                cursor_previo = str(lote_previo[-1] or "").strip()
                if cursor_previo:
                    cursor_origen = "resumen_ultimo_lote"

    # The per-file manifest is the durable source of truth. Recover continuity
    # from its newest audited_at timestamp when a concurrent/stale progress
    # write leaves the aggregate summary missing or incomplete.
    if not cursor_previo and isinstance(auditoria, dict):
        marcas_auditoria = [
            (str(registro.get("audited_at") or "").strip(), str(nombre))
            for nombre, registro in auditoria.items()
            if isinstance(registro, dict) and str(registro.get("audited_at") or "").strip()
        ]
        if marcas_auditoria:
            ultima_marca = max(marca for marca, _ in marcas_auditoria)
            cursor_previo = max(
                nombre for marca, nombre in marcas_auditoria if marca == ultima_marca
            )
            cursor_origen = "manifiesto_audited_at"

    cursor_inicio_lote = ""
    if pendientes_auditoria and cursor_previo:
        indice_siguiente = next(
            (i for i, nombre in enumerate(nombres) if nombre > cursor_previo),
            0,
        )
        orden_rotado = nombres[indice_siguiente:] + nombres[:indice_siguiente]
        pendientes_set = set(pendientes_auditoria)
        pendientes_auditoria = [
            nombre for nombre in orden_rotado if nombre in pendientes_set
        ]
        if pendientes_auditoria:
            cursor_inicio_lote = pendientes_auditoria[0]

    try:
        limite = max(1, min(500, int(limite_archivos)))
    except (TypeError, ValueError, OverflowError):
        limite = 150
    procesar = pendientes_auditoria[:limite]
    ahora = datetime.now(timezone.utc).isoformat()
    archivos_procesados = []

    for nombre in procesar:
        ruta = os.path.join(OUT_DIR, nombre)
        dominio = dominios_archivo[nombre]
        codigo_sha = hashes_actuales[nombre]
        if dominio:
            valido, motivo, cambio_migracion = _validar_contrato_scraper_actual(
                progreso, dominio, ruta, fingerprint_motor
            )
            estado = "CONFORME_CONTRATO" if valido else "PENDIENTE_MIGRACION"
        else:
            try:
                from generador.validador import verificar_soporte_paginacion

                valido, motivo = verificar_soporte_paginacion(ruta)
                estado = "SIN_DOMINIO_CONFORME" if valido else "SIN_DOMINIO_PENDIENTE_MIGRACION"
            except Exception as exc:
                valido = False
                motivo = f"CONTRACT_VALIDATOR_ERROR:{type(exc).__name__}:{str(exc)[:180]}"
                estado = "ERROR_VALIDACION"

        auditoria[nombre] = {
            "dominio": dominio or None,
            "fuente_dominio": fuente_por_slug.get(
                nombre[len("scraper_"):-3], "sin_mapeo"
            ) if dominio else "sin_mapeo",
            "status": estado,
            "reason": str(motivo or "OK")[:500],
            "code_sha256": codigo_sha,
            "engine_fingerprint": fingerprint_motor,
            "audited_at": ahora,
        }
        archivos_procesados.append(nombre)

    # Count only file records whose code and engine fingerprints match this snapshot.
    auditados = sum(
        1 for nombre in nombres
        if isinstance(auditoria.get(nombre), dict)
        and auditoria[nombre].get("code_sha256") == hashes_actuales[nombre]
        and auditoria[nombre].get("engine_fingerprint") == fingerprint_motor
    )
    estados_vigentes = [
        auditoria[nombre]["status"]
        for nombre in nombres
        if nombre in auditoria
        and auditoria[nombre].get("code_sha256") == hashes_actuales[nombre]
        and auditoria[nombre].get("engine_fingerprint") == fingerprint_motor
    ]
    conformes = sum(
        estado in {"CONFORME_CONTRATO", "SIN_DOMINIO_CONFORME"}
        for estado in estados_vigentes
    )
    requieren_migracion = sum(
        estado in {
            "PENDIENTE_MIGRACION",
            "SIN_DOMINIO_PENDIENTE_MIGRACION",
            "ERROR_VALIDACION",
        }
        for estado in estados_vigentes
    )
    sin_dominio = sum(not dominios_archivo[nombre] for nombre in nombres)
    pendientes = max(0, len(nombres) - auditados)
    resultado = {
        "inventario": len(nombres),
        "auditados": auditados,
        "pendientes": pendientes,
        "conformes": conformes,
        "requieren_migracion": requieren_migracion,
        "sin_dominio": sin_dominio,
        "dominios_mapa_clasificacion": dominios_fuente_clasificacion,
        "dominios_mapa_progreso": dominios_fuente_progreso,
        "procesados_lote": len(archivos_procesados),
        "lote_limite": limite,
        "completo": int(bool(nombres) and pendientes == 0),
        "engine_fingerprint": fingerprint_motor,
        "cursor_origen": cursor_origen,
        "cursor_previo": cursor_previo or None,
        "cursor_inicio_lote": cursor_inicio_lote or None,
        "cursor_ultimo_archivo": (
            archivos_procesados[-1] if archivos_procesados else cursor_previo or None
        ),
        "ultimo_lote": archivos_procesados,
        "auditado_at": ahora,
    }
    progreso["scrapers_auditoria_contrato"] = resultado
    guardar_progreso(progreso, sync_nube=True)
    print(
        "[AUDITORÍA CONTRATO ARCHIVO] "
        f"inventario={resultado['inventario']} | auditados={auditados} | "
        f"pendientes={pendientes} | conformes={conformes} | "
        f"requieren_migración={requieren_migracion} | sin_dominio={sin_dominio} | "
        f"lote={len(archivos_procesados)}/{limite} | cursor_origen={cursor_origen} "
        f"| cursor_previo={cursor_previo or '-'} | cursor={cursor_inicio_lote or '-'}"
        f"->{resultado['cursor_ultimo_archivo'] or '-'} | completo={bool(resultado['completo'])}",
        flush=True,
    )
    return resultado


def detener_scraper_dominio(dominio: str) -> None:
    dom_clean = quitar_www(dominio)
    with _LOCK_PROC:
        proc = _PROCESOS_HIJOS.pop(dom_clean, None)
        registrados = _leer_pids_disco()
        pid_disco = registrados.pop(dom_clean, 0)
        _guardar_pids_disco(registrados)

    pid_objetivo = int(proc.pid) if proc is not None else pid_disco
    _terminar_grupo_pid(pid_objetivo)
    if proc is not None:
        try:
            proc.wait(timeout=2)
        except Exception:
            pass


def detener_todos_los_scrapers() -> int:
    """Stop all active runners concurrently and allow their orderly finalization."""
    activos = list(obtener_scrapers_activos().keys())
    if not activos:
        return 0

    hilos = [
        threading.Thread(
            target=detener_scraper_dominio,
            args=(dom,),
            name=f"shutdown-scraper-{slug_dominio(dom)}",
            daemon=True,
        )
        for dom in activos
    ]
    for hilo in hilos:
        hilo.start()

    # Stop requests run in parallel: the close deadline must not grow with the
    # number of active slots. Normal concurrency is capped at eight runners.
    limite = time.monotonic() + GRACIA_CIERRE_SCRAPER_SEG + 2.0
    for hilo in hilos:
        hilo.join(timeout=max(0.0, limite - time.monotonic()))
    return len(activos)


def lanzar_scraper_dominio(
    dominio: str,
    respetar_tope: bool = True,
    candidato_aprendizaje: Dict | None = None,
) -> bool:
    dom_clean = quitar_www(dominio)
    progreso = cargar_progreso()
    candidatos = progreso.setdefault("candidatos_aprendizaje_pendientes", {})
    if not isinstance(candidatos, dict):
        candidatos = {}
        progreso["candidatos_aprendizaje_pendientes"] = candidatos
    if isinstance(candidato_aprendizaje, dict) and candidato_aprendizaje.get("candidate_id"):
        candidatos[dom_clean] = dict(candidato_aprendizaje)
        # Persistir antes de intentar Popen: una excepción o cierre no debe
        # desacoplar el candidato de la próxima ejecución del dominio.
        guardar_progreso(progreso, sync_nube=False)
    candidato = candidatos.get(dom_clean)

    def conservar_en_cola() -> None:
        cola_actual = progreso.setdefault("cola_ejecucion", [])
        if dom_clean not in {quitar_www(str(x)) for x in cola_actual}:
            cola_actual.append(dom_clean)
        guardar_progreso(progreso, sync_nube=False)

    if cierre_en_curso():
        if candidato:
            conservar_en_cola()
        return False
    clasificacion = clasificar_dominio(dom_clean, cargar_mapa_mercados(remoto=True))
    if clasificacion["mercado"] != "AR":
        candidatos.pop(dom_clean, None)
        print(
            f"[CUARENTENA MERCADO] No se lanza {dom_clean}: "
            f"{clasificacion['mercado']} / {clasificacion['estado']}.",
            flush=True,
        )
        if candidato:
            guardar_progreso(progreso, sync_nube=False)
        return False
    activos = obtener_scrapers_activos()
    if dom_clean in activos:
        if candidato:
            conservar_en_cola()
            return False
        return True

    if respetar_tope and len(activos) >= MAX_PROCESOS_SIMULTANEOS:
        conservar_en_cola()
        return False

    slug = slug_dominio(dom_clean)
    out_abs = os.path.abspath(OUT_DIR)
    os.makedirs(out_abs, exist_ok=True)
    ruta_py = os.path.join(out_abs, f"scraper_{slug}.py")
    final_db = os.path.join(out_abs, f"datos_{slug}.db")
    log_file = os.path.join(out_abs, f"log_{slug}.txt")

    if not os.path.exists(ruta_py):
        _, motivo, cambio_migracion = _validar_contrato_scraper_actual(
            progreso, dom_clean, ruta_py
        )
        if cambio_migracion:
            guardar_progreso(progreso, sync_nube=False)
        print(
            f"[SCRAPER BLOQUEADO CONTRATO] {dom_clean} | "
            f"motivo={motivo} | archivo_preservado=no",
            flush=True,
        )
        return False

    contrato_ok, motivo_contrato, cambio_migracion = _validar_contrato_scraper_actual(
        progreso, dom_clean, ruta_py
    )
    if cambio_migracion:
        guardar_progreso(progreso, sync_nube=False)
    if not contrato_ok:
        print(
            f"[SCRAPER BLOQUEADO CONTRATO] {dom_clean} | "
            f"motivo={motivo_contrato} | archivo_preservado=si",
            flush=True,
        )
        return False

    env_sub = os.environ.copy()
    env_sub.pop("SCRAPER_LEARNING_CANDIDATE", None)
    env_sub["PYTHONIOENCODING"] = "utf-8"
    run_id = obtener_run_id()
    attempt_id = uuid.uuid4().hex[:12]
    telemetria_dir = directorio_intento(dom_clean, attempt_id, base_dir=out_abs, run_id=run_id)
    telemetria_dir.mkdir(parents=True, exist_ok=True)
    env_sub["SCRAPER_DOMAIN"] = dom_clean
    env_sub["SCRAPER_ATTEMPT_ID"] = attempt_id
    env_sub["SCRAPER_RUN_ID"] = run_id
    env_sub["SCRAPER_OUT_DIR"] = out_abs
    env_sub["SCRAPER_DB_PATH"] = final_db
    env_sub["SCRAPER_TELEMETRY_DIR"] = str(telemetria_dir)
    if isinstance(candidato, dict) and candidato:
        env_sub["SCRAPER_LEARNING_CANDIDATE"] = json.dumps(
            candidato, ensure_ascii=False, separators=(",", ":")
        )

    with _LOCK_PROC:
        if cierre_en_curso():
            if candidato:
                conservar_en_cola()
            return False
        registrados = {d: p for d, p in _leer_pids_disco().items() if _pid_vivo(p)}
        if dom_clean in registrados:
            if candidato:
                conservar_en_cola()
                return False
            return True
        if respetar_tope and len(registrados) >= MAX_PROCESOS_SIMULTANEOS:
            conservar_en_cola()
            return False

        try:
            urls_reiniciadas = reiniciar_historial_urls_para_corrida(final_db)
        except Exception as exc:
            urls_reiniciadas = -1
            print(
                f"[SCRAPER NUEVA CORRIDA] {dom_clean}: no se pudo limpiar urls_visitadas "
                f"({type(exc).__name__}: {str(exc)[:180]}). Se lanza igualmente; productos preservados.",
                flush=True,
            )
        if urls_reiniciadas > 0:
            print(
                f"[SCRAPER NUEVA CORRIDA] {dom_clean}: se reabren {urls_reiniciadas} URLs visitadas "
                "para volver a extraer y actualizar el catálogo; productos preservados.",
                flush=True,
            )
        f_log = open(log_file, "a", encoding="utf-8")
        try:
            runner_py = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scraper_runner.py")
            comando = (
                [sys.executable, "-u", runner_py, ruta_py, "--db", final_db]
                if os.path.isfile(runner_py)
                else [sys.executable, "-u", ruta_py, "--db", final_db]
            )
            proc = subprocess.Popen(
                comando,
                cwd=out_abs,
                stdin=subprocess.DEVNULL,
                stdout=f_log,
                stderr=subprocess.STDOUT,
                env=env_sub,
                start_new_session=True,
                close_fds=True,
            )
        except Exception as exc:
            if candidato:
                conservar_en_cola()
            print(
                f"[SCRAPER LAUNCH ERROR] {dom_clean} | "
                f"{type(exc).__name__}: {str(exc)[:180]}. "
                "El candidato queda pendiente para reintento.",
                flush=True,
            )
            return False
        finally:
            f_log.close()

        _PROCESOS_HIJOS[dom_clean] = proc
        registrados[dom_clean] = int(proc.pid)
        print(
            f"[SCRAPER LAUNCH] {dom_clean} | pid={proc.pid} | intento={attempt_id} | "
            f"telemetria={telemetria_dir}",
            flush=True,
        )
        _guardar_pids_disco(registrados)
        if candidato:
            candidatos.pop(dom_clean, None)
            guardar_progreso(progreso, sync_nube=False)
        time.sleep(0.3)
        return True


def _registrar_cuarentena_mercado(
    progreso: dict,
    dominio: str,
    clasificacion: dict,
) -> None:
    dominio = quitar_www(dominio)
    mercado = str(clasificacion.get("mercado") or "UNKNOWN")
    clave = "cola_internacional" if mercado != "UNKNOWN" else "cola_revision_mercado"
    otra_clave = "cola_revision_mercado" if mercado != "UNKNOWN" else "cola_internacional"
    otra_lista = progreso.setdefault(otra_clave, [])
    progreso[otra_clave] = [d for d in otra_lista if quitar_www(str(d)) != dominio]
    lista = progreso.setdefault(clave, [])
    if dominio and dominio not in lista:
        lista.append(dominio)
    progreso.setdefault("mercados_tiendas", {})[dominio] = {
        "mercado": mercado,
        "estado": clasificacion.get("estado", "REVISION"),
        "confianza": clasificacion.get("confianza", 0.0),
        "fuente": clasificacion.get("fuente", "sin_evidencia"),
        "evidencias": list(clasificacion.get("evidencias") or []),
    }


def encolar_scrapers_validados_pendientes() -> Dict[str, int]:
    """
    Recupera trabajo validado y reabre cuarentenas solo cuando cambió el motor
    compartido o cuando una cuarentena legacy ya superó su período de espera.

    La revalidación es limitada por workflow, preserva el historial y mantiene
    las reglas de mercado y los topes normales de ejecución.
    """
    progreso = cargar_progreso()
    cola_actual = [
        quitar_www(str(dominio))
        for dominio in progreso.get("cola_ejecucion", [])
        if quitar_www(str(dominio))
    ]
    cola_normalizada = set(cola_actual)
    activos = set(obtener_scrapers_activos())
    cuarentena = progreso.get("scrapers_cuarentena") or {}
    if not isinstance(cuarentena, dict):
        cuarentena = {}
    dominios_cuarentena = {
        quitar_www(str(dominio))
        for dominio in cuarentena.keys()
        if quitar_www(str(dominio))
    }
    omitidos = {
        quitar_www(str(dominio))
        for clave in ("saltados", "descartados_triaje")
        for dominio in progreso.get(clave, [])
        if quitar_www(str(dominio))
    }
    mapa_mercados = cargar_mapa_mercados(remoto=True)
    fingerprint_motor = calcular_fingerprint_motor_scrapers()
    revalidaciones_restantes = max(0, int(MAX_REVALIDACIONES_CUARENTENA_POR_WORKFLOW))
    cambio_progreso = False

    resultado = {
        "validados": 0,
        "encolados": 0,
        "ya_en_cola": 0,
        "ya_activos": 0,
        "sin_archivo": 0,
        "fuera_mercado": 0,
        "omitidos": 0,
        "en_cuarentena": 0,
        "revalidaciones_por_motor": 0,
        "migracion_contrato": 0,
    }

    for dominio_original in progreso.get("scrapers_validados", []):
        dominio = quitar_www(str(dominio_original))
        if not dominio:
            continue
        resultado["validados"] += 1

        if dominio in omitidos:
            resultado["omitidos"] += 1
            continue
        if dominio in dominios_cuarentena:
            if dominio in activos:
                if dominio in cola_normalizada:
                    cola_actual = [d for d in cola_actual if d != dominio]
                    cola_normalizada.discard(dominio)
                    cambio_progreso = True
                resultado["ya_activos"] += 1
                resultado["en_cuarentena"] += 1
                continue
            if dominio in cola_normalizada:
                cola_actual = [d for d in cola_actual if d != dominio]
                cola_normalizada.discard(dominio)
                cambio_progreso = True
            if revalidaciones_restantes <= 0:
                resultado["en_cuarentena"] += 1
                continue

            ruta_scraper = os.path.join(
                os.path.abspath(OUT_DIR),
                f"scraper_{slug_dominio(dominio)}.py",
            )
            if not os.path.isfile(ruta_scraper):
                resultado["en_cuarentena"] += 1
                resultado["sin_archivo"] += 1
                continue

            clasificacion = clasificar_dominio(dominio, mapa_mercados)
            if clasificacion.get("mercado") != "AR":
                _registrar_cuarentena_mercado(progreso, dominio, clasificacion)
                cambio_progreso = True
                resultado["fuera_mercado"] += 1
                continue

            registro_cuarentena = next(
                (
                    registro for clave, registro in cuarentena.items()
                    if quitar_www(str(clave)) == dominio
                ),
                None,
            )
            motivo_revalidacion = motivo_revalidacion_cuarentena(
                registro_cuarentena,
                fingerprint_motor,
            )
            if not motivo_revalidacion:
                resultado["en_cuarentena"] += 1
                continue

            historico = registrar_revalidacion_scraper_cuarentena(
                progreso,
                dominio,
                fingerprint_motor,
                motivo_revalidacion,
            )
            if not historico:
                resultado["en_cuarentena"] += 1
                continue

            dominios_cuarentena.discard(dominio)
            revalidaciones_restantes -= 1
            cambio_progreso = True
            resultado["revalidaciones_por_motor"] += 1
            print(
                f"[CUARENTENA REVALIDADA] {dominio} | motivo={motivo_revalidacion} | "
                f"fingerprint={fingerprint_motor[:20]}",
                flush=True,
            )

        ruta_scraper = os.path.join(
            os.path.abspath(OUT_DIR),
            f"scraper_{slug_dominio(dominio)}.py",
        )
        clasificacion = clasificar_dominio(dominio, mapa_mercados)
        if clasificacion.get("mercado") != "AR":
            _registrar_cuarentena_mercado(progreso, dominio, clasificacion)
            cambio_progreso = True
            resultado["fuera_mercado"] += 1
            continue

        contrato_ok, _, cambio_migracion = _validar_contrato_scraper_actual(
            progreso, dominio, ruta_scraper, fingerprint_motor
        )
        if cambio_migracion:
            cambio_progreso = True
        if not contrato_ok:
            cola_actual = [d for d in cola_actual if quitar_www(str(d)) != dominio]
            cola_normalizada.discard(dominio)
            resultado["migracion_contrato"] += 1
            if not os.path.isfile(ruta_scraper):
                resultado["sin_archivo"] += 1
            if dominio in activos:
                detener_scraper_dominio(dominio)
                activos.discard(dominio)
                resultado["ya_activos"] += 1
            continue

        if dominio in activos:
            resultado["ya_activos"] += 1
            continue
        if dominio in cola_normalizada:
            resultado["ya_en_cola"] += 1
            continue

        cola_actual.append(dominio)
        cola_normalizada.add(dominio)
        resultado["encolados"] += 1

    if (
        resultado["encolados"]
        or resultado["revalidaciones_por_motor"]
        or cambio_progreso
        or cola_actual != progreso.get("cola_ejecucion", [])
    ):
        progreso["cola_ejecucion"] = cola_actual
        guardar_progreso(progreso, sync_nube=False)

    return resultado


def gestionar_cola_slots() -> Dict[str, int]:
    mapa = cargar_mapa_mercados(remoto=True)
    activos = obtener_scrapers_activos()
    if cierre_en_curso():
        return activos

    progreso = cargar_progreso()
    cambio = False
    fingerprint_motor = calcular_fingerprint_motor_scrapers() if activos else ""

    # Revisa todos los procesos recuperados del disco antes de gestionar slots:
    # legacy activo no debe quedar ejecutándose por estar fuera de cola/cuarentena.
    for dominio in list(activos):
        clasificacion = clasificar_dominio(dominio, mapa)
        if clasificacion["mercado"] != "AR":
            print(
                f"[CUARENTENA MERCADO] Deteniendo {dominio}: "
                f"{clasificacion['mercado']} / {clasificacion['estado']}.",
                flush=True,
            )
            _registrar_cuarentena_mercado(progreso, dominio, clasificacion)
            detener_scraper_dominio(dominio)
            cambio = True
            continue

        ruta_activa = os.path.join(
            os.path.abspath(OUT_DIR),
            f"scraper_{slug_dominio(dominio)}.py",
        )
        contrato_ok, motivo_contrato, cambio_migracion = _validar_contrato_scraper_actual(
            progreso, dominio, ruta_activa, fingerprint_motor
        )
        if cambio_migracion:
            cambio = True
        if not contrato_ok:
            print(
                f"[SCRAPER ACTIVO BLOQUEADO] {dominio} | motivo={motivo_contrato}",
                flush=True,
            )
            detener_scraper_dominio(dominio)
            cambio = True

    activos = obtener_scrapers_activos()
    cola = progreso.get("cola_ejecucion", [])
    pendientes: list[str] = []
    if not fingerprint_motor and cola:
        fingerprint_motor = calcular_fingerprint_motor_scrapers()

    candidatos_aprendizaje = progreso.get("candidatos_aprendizaje_pendientes") or {}
    for dominio in cola:
        dominio_limpio = quitar_www(dominio)
        clasificacion = clasificar_dominio(dominio_limpio, mapa)
        if clasificacion["mercado"] != "AR":
            _registrar_cuarentena_mercado(progreso, dominio_limpio, clasificacion)
            candidatos_aprendizaje.pop(dominio_limpio, None)
            cambio = True
            continue

        ruta_scraper = os.path.join(
            os.path.abspath(OUT_DIR),
            f"scraper_{slug_dominio(dominio_limpio)}.py",
        )
        contrato_ok, _, cambio_migracion = _validar_contrato_scraper_actual(
            progreso, dominio_limpio, ruta_scraper, fingerprint_motor
        )
        if cambio_migracion:
            cambio = True
        if not contrato_ok:
            if dominio_limpio in activos:
                detener_scraper_dominio(dominio_limpio)
                activos = obtener_scrapers_activos()
            cambio = True
            continue

        if dominio_limpio in activos:
            if dominio_limpio in candidatos_aprendizaje:
                pendientes.append(dominio_limpio)
            cambio = True
            continue

        if len(activos) < MAX_PROCESOS_SIMULTANEOS:
            if lanzar_scraper_dominio(dominio_limpio, respetar_tope=True):
                candidatos_aprendizaje.pop(dominio_limpio, None)
                activos = obtener_scrapers_activos()
                cambio = True
            else:
                activos = obtener_scrapers_activos()
                if dominio_limpio not in activos or dominio_limpio in candidatos_aprendizaje:
                    pendientes.append(dominio_limpio)
                cambio = True
        else:
            pendientes.append(dominio_limpio)

    if cambio or pendientes != cola:
        progreso["cola_ejecucion"] = pendientes
        guardar_progreso(progreso, sync_nube=False)

    return activos

