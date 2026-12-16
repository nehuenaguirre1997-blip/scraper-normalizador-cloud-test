from __future__ import annotations
from core.procesos import quitar_www
import hashlib
import json
import os
import sqlite3
import time
from typing import Any, Callable, Dict, List, Optional
def _quitar_www(dominio: str) -> str:
    d = str(dominio or "").strip().lower()
    return d[4:] if d.startswith("www.") else d
from config import (
    CICLOS_ESTANCAMIENTO_RESCATE,
    CICLOS_META_EVOLUCION_SISTEMA,
    ESTADO_AUDITORIA_FILE,
    INTERVALO_AUDITORIA_VIVA_SEG,
    LIVE_LOG_FILE,
    OUT_DIR,
    REPORTE_FILE,
    UMBRAL_INACTIVIDAD_CERO_GUARDADAS_SEG,
    UMBRAL_VISITADAS_CERO_GUARDADAS,
)
from core.procesos import cierre_en_curso, gestionar_cola_slots, quitar_www, slug_dominio
from core.supabase_sync import sincronizar_todas_las_dbs
from core.memoria_evolutiva import registrar_error_recurrente
from core.metricas_corrida import reservar_reparacion_guardian
from generador.radiografia import registrar_fallo_sensor
from core.telegram_notifier import tg_enviar_mensaje
from core.tiempo_cloud import debe_iniciar_cierre_limpio
from supervisor.reparador import (
    aplicar_opcion_reparacion,
    consultar_gemini_reparacion,
    ejecutar_plan_multi_archivo,
    relanzar_scraper_en_vivo,
)


def _leer_cola_archivo(ruta: str, max_chars: int = 3500) -> str:
    if not os.path.exists(ruta):
        return ""
    try:
        with open(ruta, "r", encoding="utf-8", errors="replace") as f:
            txt = f.read()
        return txt[-max_chars:]
    except Exception:
        return ""


def _snapshot_modulos_core() -> Dict[str, str]:
    """Entrega a Gemini los módulos centrales para que pueda parcharlos con precisión literal."""
    archivos = (
        "config.py",
        "generar_scrapers_no_vtex.py",
        "generador/validador.py",
        "generador/sintetizador.py",
    )
    snap: Dict[str, str] = {}
    for ruta in archivos:
        if os.path.exists(ruta):
            try:
                with open(ruta, "r", encoding="utf-8") as f:
                    snap[ruta] = f.read()[:11000]
            except Exception:
                pass
    return snap


def obtener_muestras_dominio(dominio: str) -> List[Dict[str, Any]]:
    dom_obj = quitar_www(dominio)
    for archivo in ("urls_con_ean_verificado.json", REPORTE_FILE):
        if not os.path.exists(archivo):
            continue
        try:
            with open(archivo, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for t in data.get("tiendas_agrupadas", []):
                    if quitar_www(t.get("dominio", "")) == dom_obj:
                        return (t.get("urls_muestra") or [])[:4]
        except Exception:
            continue
    return []


def inspeccionar_db_solo_lectura(db_path: str) -> Dict[str, Any]:
    if not os.path.exists(db_path):
        return {"existe": False, "total": 0, "visitadas": 0, "segundos_sin_escribir": -1}
    try:
        seg_inactivo = int(time.time() - os.path.getmtime(db_path))
        uri = f"file:{os.path.abspath(db_path)}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        cur = conn.cursor()
        total = int(cur.execute("SELECT COUNT(*) FROM productos").fetchone()[0])
        genericas = int(
            cur.execute(
                "SELECT COUNT(*) FROM productos WHERE LOWER(TRIM(marca)) IN ('generica', 'genérica', 'sin marca', 'n/a', '')"
            ).fetchone()[0]
        )
        visitadas = 0
        try:
            visitadas = int(cur.execute("SELECT COUNT(*) FROM urls_visitadas").fetchone()[0])
        except sqlite3.Error:
            pass
        conn.close()
        return {
            "existe": True,
            "total": total,
            "visitadas": visitadas,
            "segundos_sin_escribir": seg_inactivo,
            "marcas_genericas": genericas,
        }
    except Exception as e:
        return {"existe": True, "total": -1, "visitadas": -1, "error": str(e)}


def diagnosticar_terminales(
    activos: Dict[str, int],
    estado_previo: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    reporte: List[Dict[str, Any]] = []
    dominios = set(activos.keys())
    if estado_previo:
        for dom, reg in estado_previo.items():
            if reg.get("activo") and dom not in dominios:
                dominios.add(quitar_www(dom))

    for dom in sorted(dominios):
        pid = activos.get(dom, 0)
        db_path = os.path.join(OUT_DIR, f"datos_{slug_dominio(dom)}.db")
        stats = inspeccionar_db_solo_lectura(db_path)
        total = int(stats.get("total", 0))
        visitadas = int(stats.get("visitadas", 0))
        genericas = int(stats.get("marcas_genericas", 0))
        inactivo = int(stats.get("segundos_sin_escribir", -1))

        anomalia = ""
        if pid == 0 and total < 15:
            anomalia = f"CAIDO_PREMATURO ({total} guardadas)"
        elif pid > 0 and total == 0 and (visitadas >= UMBRAL_VISITADAS_CERO_GUARDADAS or inactivo >= UMBRAL_INACTIVIDAD_CERO_GUARDADAS_SEG):
            anomalia = f"CERO_GUARDADAS_TRAS_CRAWL ({visitadas} visitadas, {inactivo}s)"
        elif pid > 0 and total >= 25 and genericas > (total * 0.85):
            anomalia = f"MARCAS_GENERICAS ({genericas}/{total})"
        elif pid > 0 and total > 0 and inactivo > 360:
            anomalia = f"CONGELADO_SQLITE ({inactivo}s)"

        if pid > 0 or anomalia:
            reporte.append(
                {
                    "dominio": dom,
                    "pid": pid,
                    "estado": "ANOMALIA" if anomalia else "OK",
                    "anomalia": anomalia,
                    "guardadas": total,
                    "visitadas": visitadas,
                    "segundos_sin_escribir": inactivo,
                }
            )
    return reporte


def _rescatar_scraper(
    dominio: str,
    motivo: str,
    stats: Dict[str, Any],
    limpiar_genericas: bool,
    log_fn: Callable[[str], None],
    ui_fn: Callable[[str, str], None],
) -> None:
    if cierre_en_curso():
        log_fn(f"[AUDITOR] Rescate omitido por cierre de corrida: {dominio}")
        return
    slug = slug_dominio(dominio)
    ruta_sc = os.path.join(OUT_DIR, f"scraper_{slug}.py")
    if not os.path.exists(ruta_sc):
        return
    with open(ruta_sc, "r", encoding="utf-8") as f:
        codigo_actual = f.read()[:12000]

    log_scraper = _leer_cola_archivo(os.path.join(OUT_DIR, f"log_{slug}.txt"), max_chars=1500)
    error_key = registrar_error_recurrente(
        "GENERAL", dominio, motivo,
        prevencion="Comparar el progreso de SQLite y las URLs visitadas antes de relanzar; no repetir el mismo rescate sin evidencia nueva.",
    )
    registrar_fallo_sensor("GENERAL", error_key, motivo)

    contexto = {
        "tipo": "RESCATE_SCRAPER_EN_VIVO",
        "plataforma": "GENERAL",
        "error_key": error_key,
        "dominio": dominio,
        "archivo_scraper": ruta_sc,
        "detalle_error": motivo,
        "stats_db": stats,
        "log_scraper": log_scraper,
        "muestras": obtener_muestras_dominio(dominio),
        "codigo_scraper": codigo_actual,
    }
    huella = hashlib.sha256(
        (error_key + "\\n" + codigo_actual).encode("utf-8", errors="ignore")
    ).hexdigest()
    if not reservar_reparacion_guardian(dominio, huella, max_por_tienda=2):
        log_fn(f"[AUDITOR] Rescate omitido para {dominio}: límite de reparaciones de la corrida alcanzado.")
        return

    try:
        plan, modelo = consultar_gemini_reparacion(contexto, log_fn=log_fn)
        if cierre_en_curso():
            log_fn(f"[AUDITOR] Reparación omitida por cierre de corrida: {dominio}")
            return
        for sol in sorted(plan.soluciones, key=lambda s: s.prioridad):
            if cierre_en_curso():
                return
            ok, _msg, det = aplicar_opcion_reparacion(sol)
            if ok:
                cons, lanzado = relanzar_scraper_en_vivo(dominio, limpiar_genericas=limpiar_genericas)
                resumen = (
                    f"🧬 Auto-fix ({modelo}) en {dominio}: {sol.titulo} | "
                    f"{'reiniciado' if lanzado else 'encolado'}; "
                    f"se conservaron {cons} registros previos (no es un conteo de productos nuevos)."
                )
                log_fn(resumen)
                ui_fn("Gemini (Auto-Fix)", resumen)
                tg_enviar_mensaje(f"{resumen}\n{det}")
                return
    except Exception as e:
        log_fn(f"[AUDITOR] Error rescatando {dominio}: {e}")


def ejecutar_bucle_auditor(
    log_fn: Callable[[str], None],
    ui_fn: Callable[[str, str], None],
    on_restart_worker: Callable[[], None],
    on_restart_guardian: Callable[[], None],
) -> None:
    estado_previo: Dict[str, Dict[str, Any]] = {}
    if os.path.exists(ESTADO_AUDITORIA_FILE):
        try:
            with open(ESTADO_AUDITORIA_FILE, "r", encoding="utf-8") as f:
                estado_previo = json.load(f)
        except Exception:
            pass

    ciclo = 0
    while not cierre_en_curso() and not debe_iniciar_cierre_limpio():
        try:
            if cierre_en_curso():
                break
            ciclo += 1
            activos = gestionar_cola_slots()
            diagnostico = diagnosticar_terminales(activos, estado_previo)

            # No permitir que una sincronización concurrente libere slots durante el cierre.
            if cierre_en_curso():
                break
            subidas_ciclo = sincronizar_todas_las_dbs(permitir_rotacion=not cierre_en_curso())
            if subidas_ciclo > 0:
                log_fn(f"[SUPABASE DELTA] +{subidas_ciclo} productos nuevos sincronizados.")

            # Diagnóstico autónomo sobre el log en vivo (misma lógica que este chat, sin frenar scrapers)
            if not cierre_en_curso() and ciclo % CICLOS_META_EVOLUCION_SISTEMA == 0:
                log_vivo = _leer_cola_archivo(LIVE_LOG_FILE, max_chars=4500)
                señales_fallo = (
                    log_vivo.count("[ESCALANDO AL GUARDIÁN]")
                    + log_vivo.count("[FALLÓ")
                    + log_vivo.count("Tienda saltada")
                    + log_vivo.count("Traceback")
                )
                anomalias = [d for d in diagnostico if d["estado"] == "ANOMALIA"]

                if señales_fallo >= 4 or len(anomalias) >= 2:
                    ctx_meta = {
                        "tipo": "DIAGNOSTICO_LOG_AUTONOMO",
                        "detalle_error": f"Log con {señales_fallo} eventos de fallo/escalamiento y {len(anomalias)} anomalías vivas",
                        "anomalias": anomalias,
                        "log_en_vivo": log_vivo,
                        "modulos_core": _snapshot_modulos_core(),
                    }
                    huella_meta = hashlib.sha256(
                        log_vivo.encode("utf-8", errors="ignore")
                    ).hexdigest()
                    try:
                        if not reservar_reparacion_guardian(
                            "__SISTEMA__", huella_meta, max_por_tienda=1
                        ):
                            log_fn("[AUDITOR META] Auto-evolución global omitida: ya se alcanzó el límite de una propuesta por corrida.")
                            continue
                        plan, modelo = consultar_gemini_reparacion(ctx_meta, log_fn=log_fn)
                        if plan.requiere_aplicar_codigo and plan.soluciones:
                            # Forzar recarga limpia del worker sin tocar los scrapers activos en background
                            plan.reiniciar_worker = True
                            ap, rt = ejecutar_plan_multi_archivo(plan, on_restart_worker, on_restart_guardian)
                            if ap:
                                msg = (
                                    f"🧬 Auto-Evolución desde Log ({modelo}): {plan.causa_raiz}\n"
                                    + "\n".join(ap)
                                    + (f"\n⚙️ {', '.join(rt)}" if rt else "")
                                )
                                log_fn(msg)
                                ui_fn("Gemini (Auto-Evolución)", msg)
                                tg_enviar_mensaje(msg)
                    except Exception as e_meta:
                        log_fn(f"[AUDITOR META] {str(e_meta)[:140]}")

            for item in diagnostico:
                if cierre_en_curso():
                    break
                dom = item["dominio"]
                pid = int(item["pid"])
                total = int(item["guardadas"])
                vis = int(item["visitadas"])
                anomalia = item["anomalia"]

                reg = estado_previo.setdefault(dom, {"activo": True, "ultimo_total": total, "sin_avance": 0, "rescates": 0})
                reg["activo"] = pid > 0
                delta = total - int(reg.get("ultimo_total", 0))
                reg["ultimo_total"] = total

                sano_chico = total >= 20 and (total / max(1, vis)) >= 0.60
                reg["sin_avance"] = 0 if (delta > 1 or sano_chico) else int(reg.get("sin_avance", 0)) + 1

                if int(reg.get("rescates", 0)) >= 2:
                    continue

                db_p = os.path.join(OUT_DIR, f"datos_{slug_dominio(dom)}.db")
                stats = inspeccionar_db_solo_lectura(db_p)

                if any(k in anomalia for k in ("CERO_GUARDADAS", "MARCAS_GENERICAS", "CAIDO_PREMATURO")):
                    reg["rescates"] = int(reg.get("rescates", 0)) + 1
                    _rescatar_scraper(dom, anomalia, stats, "MARCAS_GENERICAS" in anomalia, log_fn, ui_fn)
                elif reg["sin_avance"] >= CICLOS_ESTANCAMIENTO_RESCATE and pid > 0:
                    reg["sin_avance"] = 0
                    reg["rescates"] = int(reg.get("rescates", 0)) + 1
                    _rescatar_scraper(dom, f"Estancado (+{delta} en {CICLOS_ESTANCAMIENTO_RESCATE} ciclos)", stats, False, log_fn, ui_fn)

            with open(ESTADO_AUDITORIA_FILE, "w", encoding="utf-8") as f:
                json.dump(estado_previo, f, ensure_ascii=False, indent=2)

        except Exception as e:
            import traceback
            tb = [l.strip() for l in traceback.format_exc().splitlines() if "File " in l]
            origen = tb[-1] if tb else "desconocido"
            log_fn(f"[Aviso Auditor] {e} | {origen}")

        time.sleep(INTERVALO_AUDITORIA_VIVA_SEG)
