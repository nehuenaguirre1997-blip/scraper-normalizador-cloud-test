from __future__ import annotations

import atexit
import hashlib
import json
import math
import os
import re
import threading
import runpy
import signal
import sys
import time
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.scraper_cli import construir_argumentos_contexto
from core.scraper_telemetria import (  # noqa: E402
    contar_cambios_producto_attempt,
    contar_productos_y_urls,
    contar_productos_validos_desde_rowid,
    es_candidata_producto,
    limpiar_url_para_log,
    guardar_json_atomico,
    persistir_resultado_intento_supabase,
)
from core.scraper_url_policy import (
    dominio_compartir_bloqueado,
    filtrar_enlaces_compartir_html,
)

ESTADO: Dict[str, Any] = {}
CONTADORES = {
    "requests": 0,
    "http_2xx": 0,
    "http_3xx": 0,
    "http_4xx": 0,
    "http_5xx": 0,
    "exceptions": 0,
    "html_responses": 0,
    "snapshots": 0,
    "product_candidates": 0,
    "product_candidate_snapshots": 0,
    "blocked_share_requests": 0,
    "filtered_share_links": 0,
    "rate_limit_wait_seconds": 0.0,
}
# Requests from generated scrapers must be bounded so SIGTERM can reach the
# runner's finalizer instead of waiting forever on a socket without a timeout.
HTTP_CONNECT_TIMEOUT_SEG = 10.0
HTTP_READ_TIMEOUT_SEG = 25.0
HTTP_DEFAULT_TIMEOUT = (HTTP_CONNECT_TIMEOUT_SEG, HTTP_READ_TIMEOUT_SEG)

_MAX_EVENTOS = 5000
_MAX_SNAPSHOTS = 8
_MAX_HTML_CHARS = 180000
_LOCK = None
_RUTA_EVENTOS: Path | None = None
_DIR: Path | None = None
_ORIGINAL_REQUEST = None
_ORIGINAL_SEND = None
_LOCK_INTERVALO_HTTP = threading.Lock()
_ULTIMA_SOLICITUD_MONOTONIC: float | None = None


def _intervalo_minimo_http() -> float:
    """Pacing mínimo por proceso; evita que el código generado acelere sin límite."""
    try:
        valor = float(os.environ.get("SCRAPER_MIN_HTTP_INTERVAL_SECONDS", "0.75"))
    except (TypeError, ValueError):
        valor = 0.75
    if not math.isfinite(valor):
        valor = 0.75
    return max(0.0, min(10.0, valor))


def _esperar_intervalo_minimo_http(url: str = "") -> float:
    """Garantiza el intervalo mínimo real entre requests que salen del proceso."""
    global _ULTIMA_SOLICITUD_MONOTONIC
    intervalo = _intervalo_minimo_http()
    if intervalo <= 0:
        return 0.0

    with _LOCK_INTERVALO_HTTP:
        ahora = time.monotonic()
        espera = 0.0
        if _ULTIMA_SOLICITUD_MONOTONIC is not None:
            espera = max(
                0.0,
                intervalo - (ahora - _ULTIMA_SOLICITUD_MONOTONIC),
            )
        if espera > 0:
            time.sleep(espera)
        _ULTIMA_SOLICITUD_MONOTONIC = time.monotonic()

        if espera > 0:
            CONTADORES["rate_limit_wait_seconds"] = round(
                float(CONTADORES["rate_limit_wait_seconds"]) + espera,
                3,
            )
            _escribir_evento({
                "time": _ahora(),
                "url": limpiar_url_para_log(url),
                "rate_limit_wait_seconds": round(espera, 3),
                "minimum_interval_seconds": intervalo,
            })
        return espera


def _ahora() -> str:
    return datetime.now(timezone.utc).isoformat()


def _escribir_evento(evento: Dict[str, Any]) -> None:
    if _RUTA_EVENTOS is None:
        return
    if CONTADORES["requests"] + CONTADORES["exceptions"] > _MAX_EVENTOS:
        return
    linea = json.dumps(evento, ensure_ascii=False, separators=(",", ":"))
    with _LOCK:
        with _RUTA_EVENTOS.open("a", encoding="utf-8") as archivo:
            archivo.write(linea + "\n")


def _extraer_resumen_html(html: str) -> Dict[str, Any]:
    title = re.search(r"<title\b[^>]*>(.*?)</title>", html, re.I | re.S)
    h1 = re.search(r"<h1\b[^>]*>(.*?)</h1>", html, re.I | re.S)
    product_jsonld = len(re.findall(
        r'"@type"\s*:\s*(?:\[\s*)?"Product"',
        html,
        re.I,
    ))
    ean_count = len(set(re.findall(r"(?<!\d)\d{8,14}(?!\d)", html)))
    product_microdata = len(re.findall(
        r"itemtype\s*=\s*['\"][^'\"]*schema\.org/Product",
        html,
        re.I,
    ))
    product_meta = len(re.findall(
        r'<meta\b(?=[^>]*(?:property|name)=["\']og:type["\'])'
        r'(?=[^>]*content=["\']product["\'])[^>]*>',
        html,
        re.I,
    ))
    def texto(match):
        return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", match.group(1))).strip()[:160] if match else ""
    return {
        "title": texto(title),
        "h1": texto(h1),
        "product_jsonld": product_jsonld,
        "product_microdata": product_microdata,
        "product_meta": product_meta,
        "ean_like_values": ean_count,
    }


def _capturar_respuesta(method: str, url: str, response: Any, elapsed_ms: int) -> None:
    try:
        if getattr(response, "_scraper_share_request_blocked", False):
            ESTADO["http"] = dict(CONTADORES)
            return
        status = int(response.status_code)
        headers = getattr(response, "headers", {}) or {}
        content_type = str(headers.get("Content-Type") or "")[:120]
        body = response.content or b""
        bytes_n = len(body)
        html = ""
        if "html" in content_type.lower() or body[:300].lower().find(b"<html") >= 0:
            try:
                html = response.text or ""
            except Exception:
                html = body[:_MAX_HTML_CHARS].decode("utf-8", errors="replace")
        if status < 300:
            CONTADORES["http_2xx"] += 1
        elif status < 400:
            CONTADORES["http_3xx"] += 1
        elif status < 500:
            CONTADORES["http_4xx"] += 1
        else:
            CONTADORES["http_5xx"] += 1

        meta = _extraer_resumen_html(html) if html else {}
        candidata = bool(html) and es_candidata_producto(
            str(url),
            product_jsonld=int(meta.get("product_jsonld", 0)),
            product_microdata=int(meta.get("product_microdata", 0)),
            product_meta=int(meta.get("product_meta", 0)),
            ean_like_values=int(meta.get("ean_like_values", 0)),
            h1=str(meta.get("h1") or ""),
            http_status=status,
        )
        snapshot_file = ""
        if html:
            CONTADORES["html_responses"] += 1

        if candidata:
            # La clasificación se cuenta siempre; los snapshots tienen un tope independiente.
            CONTADORES["product_candidates"] += 1

        if html and _DIR is not None:
            capturar = (
                candidata and CONTADORES["product_candidate_snapshots"] < 6
            ) or (
                not candidata and status >= 400 and sum(
                    1 for s in ESTADO.get("snapshots", []) if s.get("http_status", 200) >= 400
                ) < 2
            ) or (
                not candidata and CONTADORES["snapshots"] < 2
            )
            if capturar and CONTADORES["snapshots"] < _MAX_SNAPSHOTS:
                indice = CONTADORES["snapshots"] + 1
                digest = hashlib.sha1((str(url) + html[:400]).encode("utf-8", errors="ignore")).hexdigest()[:10]
                snapshot_file = f"pagina_{indice:02d}_{digest}.html"
                (_DIR / snapshot_file).write_text(html[:_MAX_HTML_CHARS], encoding="utf-8")
                CONTADORES["snapshots"] += 1
                if candidata:
                    CONTADORES["product_candidate_snapshots"] += 1
                ESTADO.setdefault("snapshots", []).append({
                    "file": snapshot_file,
                    "url": limpiar_url_para_log(url),
                    "http_status": status,
                    "content_type": content_type,
                    "product_candidate": candidata,
                    "product_jsonld": int(meta.get("product_jsonld", 0)),
                    "product_microdata": int(meta.get("product_microdata", 0)),
                    "product_meta": int(meta.get("product_meta", 0)),
                    "html_chars": len(html),
                    "title": meta.get("title", ""),
                    "h1": meta.get("h1", ""),
                    "ean_like_values": int(meta.get("ean_like_values", 0)),
                })

        ESTADO["http"] = dict(CONTADORES)
        if CONTADORES["requests"] % 10 == 0 or snapshot_file:
            try:
                guardar_json_atomico(_DIR / "estado.json", ESTADO)
            except Exception:
                pass

        _escribir_evento({
            "time": _ahora(),
            "method": str(method).upper(),
            "url": limpiar_url_para_log(url),
            "status": status,
            "elapsed_ms": elapsed_ms,
            "content_type": content_type,
            "bytes": bytes_n,
            "snapshot": snapshot_file,
            "title": meta.get("title", ""),
            "h1": meta.get("h1", ""),
            "product_jsonld": int(meta.get("product_jsonld", 0)),
            "product_microdata": int(meta.get("product_microdata", 0)),
            "product_meta": int(meta.get("product_meta", 0)),
            "product_candidate": candidata,
        })
    except Exception as exc:
        _escribir_evento({
            "time": _ahora(),
            "method": str(method).upper(),
            "url": limpiar_url_para_log(url),
            "telemetry_error": f"{type(exc).__name__}: {str(exc)[:180]}",
        })


def _instalar_interceptor_requests() -> bool:
    global _ORIGINAL_REQUEST, _ORIGINAL_SEND
    try:
        import requests
    except Exception as exc:
        print(f"[TELEMETRIA] requests no disponible: {exc}", flush=True)
        return False

    _ORIGINAL_REQUEST = requests.sessions.Session.request
    _ORIGINAL_SEND = requests.sessions.Session.send

    def send_interceptado(self, request, **kwargs):
        url_request = str(getattr(request, "url", "") or "")
        dominio_bloqueado = dominio_compartir_bloqueado(url_request)
        if dominio_bloqueado:
            CONTADORES["blocked_share_requests"] += 1
            _escribir_evento({
                "time": _ahora(),
                "method": str(getattr(request, "method", "GET")).upper(),
                "url": limpiar_url_para_log(url_request),
                "blocked": True,
                "blocked_reason": "external_share_domain",
                "blocked_domain": dominio_bloqueado,
            })
            response = requests.Response()
            response.status_code = 204
            response.reason = "No Content"
            response.url = url_request
            response.request = request
            response.headers["Content-Length"] = "0"
            response._content = b""
            response._content_consumed = True
            response._scraper_share_request_blocked = True
            ESTADO["http"] = dict(CONTADORES)
            return response

        _esperar_intervalo_minimo_http(url_request)
        # requests defaults to timeout=None. That allows a single stalled
        # socket to outlive the supervisor's shutdown window and leave the
        # attempt telemetry stuck in "running". Preserve explicit scraper
        # timeouts, but always bound calls that omit one (or pass None).
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = HTTP_DEFAULT_TIMEOUT
        response = _ORIGINAL_SEND(self, request, **kwargs)
        try:
            content_type = str((getattr(response, "headers", {}) or {}).get("Content-Type") or "")
            if "html" in content_type.lower():
                html = response.text or ""
                html_filtrado, cantidad = filtrar_enlaces_compartir_html(
                    html,
                    str(getattr(response, "url", "") or url_request),
                )
                if cantidad:
                    encoding = response.encoding or response.apparent_encoding or "utf-8"
                    response._content = html_filtrado.encode(encoding, errors="replace")
                    response.encoding = encoding
                    CONTADORES["filtered_share_links"] += cantidad
                    ESTADO["http"] = dict(CONTADORES)
                    _escribir_evento({
                        "time": _ahora(),
                        "method": str(getattr(request, "method", "GET")).upper(),
                        "url": limpiar_url_para_log(url_request),
                        "share_links_filtered": cantidad,
                        "filter_reason": "external_share_domain",
                    })
        except Exception as exc:
            _escribir_evento({
                "time": _ahora(),
                "method": str(getattr(request, "method", "GET")).upper(),
                "url": limpiar_url_para_log(url_request),
                "share_filter_error": f"{type(exc).__name__}: {str(exc)[:180]}",
            })
        return response

    requests.sessions.Session.send = send_interceptado

    def request_interceptado(self, method, url, *args, **kwargs):
        inicio = time.monotonic()
        CONTADORES["requests"] += 1
        try:
            response = _ORIGINAL_REQUEST(self, method, url, *args, **kwargs)
            _capturar_respuesta(
                str(method),
                str(url),
                response,
                int((time.monotonic() - inicio) * 1000),
            )
            return response
        except Exception as exc:
            CONTADORES["exceptions"] += 1
            _escribir_evento({
                "time": _ahora(),
                "method": str(method).upper(),
                "url": limpiar_url_para_log(str(url)),
                "exception": f"{type(exc).__name__}: {str(exc)[:220]}",
                "elapsed_ms": int((time.monotonic() - inicio) * 1000),
            })
            raise

    requests.sessions.Session.request = request_interceptado
    return True


def _finalizar(exit_code: int, status: str, error: str = "") -> None:
    if not ESTADO:
        return
    ESTADO["finished_at"] = _ahora()
    ESTADO["status"] = status
    ESTADO["exit_code"] = int(exit_code)
    ESTADO["error"] = str(error or "")[:1200]
    ESTADO["http"] = dict(CONTADORES)
    ESTADO["db_fin"] = contar_productos_y_urls(str(ESTADO.get("db_path") or ""))
    inicio = ESTADO.get("db_inicio") or {}
    fin = ESTADO.get("db_fin") or {}
    db_path = str(ESTADO.get("db_path") or "")
    fin.update(contar_productos_validos_desde_rowid(
        db_path,
        inicio.get("rowid_max"),
        str(ESTADO.get("domain") or ""),
    ))
    fin["cambios_producto_intento"] = contar_cambios_producto_attempt(
        db_path,
        str(ESTADO.get("attempt_id") or ""),
    )
    ledger = fin["cambios_producto_intento"]
    insertados = int(ledger.get("inserted") or 0)
    actualizados = int(ledger.get("updated") or 0)
    sin_cambios = int(ledger.get("unchanged") or 0)
    nuevos_validos = int(fin.get("productos_ingesta_validos_nuevos") or 0)
    catalogo_nuevos_validos = int(fin.get("productos_catalogo_validos_nuevos") or 0)
    if ledger.get("tracked"):
        nuevos_validos = min(nuevos_validos, insertados)
        catalogo_nuevos_validos = min(catalogo_nuevos_validos, insertados)
    fin["productos_validos_observados"] = nuevos_validos + actualizados + sin_cambios
    fin["productos_catalogo_validos_observados"] = (
        catalogo_nuevos_validos + actualizados + sin_cambios
    )
    fin["productos_actualizados_intento"] = actualizados
    fin["productos_insertados_intento"] = insertados
    fin["productos_sin_cambios_intento"] = sin_cambios
    ESTADO["db_fin"] = fin
    for clave, campo in (("productos", "productos_delta"), ("urls_visitadas", "urls_delta")):
        a, b = inicio.get(clave), fin.get(clave)
        ESTADO[campo] = max(0, b - a) if isinstance(a, int) and isinstance(b, int) else None
    try:
        from core.metricas_corrida import incrementar_metricas_corrida

        metricas_scraping = {
            "scrapers_finalizados": int(status == "completed"),
            "scrapers_interrumpidos": int(status == "interrupted"),
            "scrapers_fallidos": int(status not in {"completed", "interrupted"}),
            "filas_sqlite_nuevas": int(ESTADO.get("productos_delta") or 0),
            "urls_registradas": int(ESTADO.get("urls_delta") or 0),
            "productos_ingesta_validos": int(fin.get("productos_validos_observados") or 0),
            "productos_actualizados": int(fin.get("productos_actualizados_intento") or 0),
            "productos_insertados": int(fin.get("productos_insertados_intento") or 0),
            "productos_sin_cambios": int(fin.get("productos_sin_cambios_intento") or 0),
            "productos_catalogo_validos": int(fin.get("productos_catalogo_validos_observados") or 0),
            "productos_rechazados_ingesta": int(fin.get("productos_rechazados_ingesta_nuevos") or 0),
        }
        incrementar_metricas_corrida("scraping", metricas_scraping)
    except Exception as exc:
        print(
            f"[TELEMETRIA] No se pudieron agregar métricas globales: "
            f"{type(exc).__name__}: {str(exc)[:160]}",
            flush=True,
        )
    try:
        guardar_json_atomico(_DIR / "estado.json", ESTADO)
    except Exception as exc:
        print(f"[TELEMETRIA] No se pudo guardar estado final: {exc}", flush=True)
    guardado_supabase, detalle_supabase = persistir_resultado_intento_supabase(ESTADO)
    if guardado_supabase:
        print(
            f"[TELEMETRIA SUPABASE] Intento {ESTADO.get('attempt_id')} persistido.",
            flush=True,
        )
    else:
        print(
            f"[TELEMETRIA SUPABASE] No se pudo persistir {ESTADO.get('attempt_id')}: "
            f"{detalle_supabase}",
            flush=True,
        )
    print(
        "[TELEMETRIA RESUMEN] "
        f"dominio={ESTADO.get('domain')} | status={status} | exit={exit_code} | "
        f"HTTP={CONTADORES['requests']} | 2xx={CONTADORES['http_2xx']} | "
        f"4xx={CONTADORES['http_4xx']} | 5xx={CONTADORES['http_5xx']} | "
        f"excepciones={CONTADORES['exceptions']} | HTML={CONTADORES['html_responses']} | "
        f"share_bloqueados={CONTADORES['blocked_share_requests']} | "
        f"enlaces_share_filtrados={CONTADORES['filtered_share_links']} | "
        f"espera_min_http={CONTADORES['rate_limit_wait_seconds']:.2f}s | "
        f"muestras_HTML={CONTADORES['snapshots']} | "
        f"productos_delta={ESTADO.get('productos_delta')} | "
        f"productos_validos_ingesta={fin.get('productos_validos_observados')} | "
        f"productos_actualizados={fin.get('productos_actualizados_intento')} | "
        f"productos_sin_cambios={fin.get('productos_sin_cambios_intento')} | "
        f"filas_rechazadas={fin.get('productos_rechazados_ingesta_nuevos')} | "
        f"urls_delta={ESTADO.get('urls_delta')}",
        flush=True,
    )


class _CapturadorProgreso:
    def __init__(self, destino):
        self.destino = destino
        self.buffer = ""

    def write(self, texto):
        escrito = self.destino.write(texto)
        self.buffer += str(texto)
        while "\n" in self.buffer:
            linea, self.buffer = self.buffer.split("\n", 1)
            visitadas = re.search(r"Visitadas\s*:\s*(\d+)", linea, re.I)
            guardadas = re.search(r"Guardadas\s*:\s*(\d+)", linea, re.I)
            actualizadas = re.search(r"Actualizadas\s*:\s*(\d+)", linea, re.I)
            sin_cambios = re.search(r"Sin cambios\s*:\s*(\d+)", linea, re.I)
            if visitadas or guardadas or actualizadas or sin_cambios:
                anterior = ESTADO.get("progreso_scraper") or {}
                ESTADO["progreso_scraper"] = {
                    "visitadas": int(visitadas.group(1)) if visitadas else int(anterior.get("visitadas") or 0),
                    "guardadas": int(guardadas.group(1)) if guardadas else int(anterior.get("guardadas") or 0),
                    "actualizadas": int(actualizadas.group(1)) if actualizadas else int(anterior.get("actualizadas") or 0),
                    "sin_cambios": int(sin_cambios.group(1)) if sin_cambios else int(anterior.get("sin_cambios") or 0),
                    "linea": linea[:300],
                    "actualizado_en": _ahora(),
                }
                if _DIR is not None:
                    try:
                        guardar_json_atomico(_DIR / "estado.json", ESTADO)
                    except Exception:
                        pass
        return escrito

    def flush(self):
        return self.destino.flush()

    def fileno(self):
        return self.destino.fileno()

    def isatty(self):
        return self.destino.isatty()

    @property
    def encoding(self):
        return getattr(self.destino, "encoding", "utf-8")


def main() -> int:
    global _LOCK, _RUTA_EVENTOS, _DIR, _ULTIMA_SOLICITUD_MONOTONIC
    if len(sys.argv) < 2:
        print("[TELEMETRIA] Uso: scraper_runner.py RUTA_SCRAPER [ARGS...]", flush=True)
        return 64

    script = os.path.abspath(sys.argv[1])
    args_scraper = sys.argv[2:]
    dominio = os.environ.get("SCRAPER_DOMAIN", "")
    attempt_id = str(os.environ.get("SCRAPER_ATTEMPT_ID") or "").strip()
    if not attempt_id:
        attempt_id = f"local-{uuid.uuid4().hex}"
        os.environ["SCRAPER_ATTEMPT_ID"] = attempt_id
    directorio = os.environ.get("SCRAPER_TELEMETRY_DIR", "")
    db_path = os.environ.get("SCRAPER_DB_PATH", "")
    candidato_aprendizaje = {}
    candidato_raw = os.environ.get("SCRAPER_LEARNING_CANDIDATE", "")
    if candidato_raw:
        try:
            candidato_parseado = json.loads(candidato_raw)
            if isinstance(candidato_parseado, dict):
                candidato_aprendizaje = candidato_parseado
        except (TypeError, ValueError):
            print("[APRENDIZAJE] Candidato recibido con JSON inválido; no será promovido.", flush=True)
    if candidato_aprendizaje:
        args_scraper.extend(
            construir_argumentos_contexto(
                script,
                str(candidato_aprendizaje.get("sample_url") or ""),
                argumentos_existentes=args_scraper,
            )
        )
    _DIR = Path(directorio) if directorio else Path.cwd() / "telemetria_scraper"
    _DIR.mkdir(parents=True, exist_ok=True)
    _LOCK = threading.Lock()
    _RUTA_EVENTOS = _DIR / "requests.jsonl"
    with _LOCK_INTERVALO_HTTP:
        _ULTIMA_SOLICITUD_MONOTONIC = None

    ESTADO.update({
        "version": 1,
        "domain": dominio,
        "script": os.path.basename(script),
        "script_path": script,
        "scraper_sha256": hashlib.sha256(Path(script).read_bytes()).hexdigest()
        if Path(script).is_file() else "",
        "run_id": os.environ.get("SCRAPER_RUN_ID", "local"),
        "attempt_id": attempt_id,
        "learning_candidate": candidato_aprendizaje,
        "started_at": _ahora(),
        "status": "running",
        "db_path": db_path,
        "db_inicio": contar_productos_y_urls(db_path),
        "http": dict(CONTADORES),
        "http_rate_limit": {
            "min_interval_seconds": _intervalo_minimo_http(),
            "wait_seconds": 0.0,
        },
        "snapshots": [],
    })
    guardar_json_atomico(_DIR / "estado.json", ESTADO)
    print(
        f"[TELEMETRIA] Inicio {dominio} | intento={attempt_id} | "
        f"DB inicio={ESTADO['db_inicio']}",
        flush=True,
    )
    _instalar_interceptor_requests()

    exit_code = 0
    status = "completed"
    error = ""

    def manejar_sigterm(_signum, _frame):
        raise SystemExit(143)

    try:
        signal.signal(signal.SIGTERM, manejar_sigterm)
    except Exception:
        pass

    sys.argv = [script] + args_scraper
    stdout_original = sys.stdout
    sys.stdout = _CapturadorProgreso(stdout_original)
    try:
        runpy.run_path(script, run_name="__main__")
    except SystemExit as exc:
        valor = exc.code
        exit_code = int(valor) if isinstance(valor, int) else (0 if valor is None else 1)
        if exit_code == 143:
            status = "interrupted"
            error = "Proceso detenido mediante SIGTERM (pausa, reparación o cierre del supervisor)."
        else:
            status = "completed" if exit_code == 0 else "failed"
    except BaseException as exc:
        exit_code = 1
        status = "failed"
        error = f"{type(exc).__name__}: {str(exc)}"
        traceback.print_exc()
    finally:
        sys.stdout.flush()
        sys.stdout = stdout_original
        ESTADO["http_rate_limit"]["wait_seconds"] = CONTADORES["rate_limit_wait_seconds"]
        _finalizar(exit_code, status, error)

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
