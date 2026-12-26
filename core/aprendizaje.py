from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Tuple


def evaluar_candidato_aprendizaje(intento: Dict[str, Any]) -> Tuple[str, str]:
    """Decide si un intento puede enseñar algo al generador; nunca infiere éxito desde SQLite."""
    candidato = intento.get("learning_candidate")
    if not isinstance(candidato, dict) or not candidato:
        return "NO_CANDIDATE", "No hay un candidato de aprendizaje asociado al intento."

    candidate_id = str(intento.get("learning_candidate_id") or "").strip()
    if not candidate_id or candidate_id != str(candidato.get("candidate_id") or "").strip():
        return "UNATTRIBUTED", "El ID del candidato no coincide con el payload persistido."

    dominio = str(intento.get("domain_name") or "").strip().lower()
    if dominio.startswith("www."):
        dominio = dominio[4:]
    dominio_candidato = str(candidato.get("domain") or "").strip().lower()
    if dominio_candidato.startswith("www."):
        dominio_candidato = dominio_candidato[4:]
    if not dominio or dominio != dominio_candidato:
        return "UNATTRIBUTED", "El candidato no pertenece al dominio de este intento."

    platform = str(intento.get("platform") or "").strip()
    strategy = str(intento.get("strategy") or "").strip()
    if not platform or platform != str(candidato.get("platform") or "").strip():
        return "UNATTRIBUTED", "La plataforma del candidato no coincide con el ledger."
    if not strategy or strategy != str(candidato.get("strategy") or "").strip():
        return "UNATTRIBUTED", "La estrategia del candidato no coincide con el ledger."

    scraper_hash = str(intento.get("scraper_sha256") or "").strip()
    candidate_hash = str(candidato.get("scraper_sha256") or "").strip()
    if not scraper_hash or scraper_hash != candidate_hash:
        return "UNATTRIBUTED", "El hash del scraper ejecutado no coincide con el candidato validado."

    if str(intento.get("sync_status") or "").upper() != "COMPLETE":
        estado_sync = str(intento.get("sync_status") or "UNKNOWN").upper()
        if estado_sync == "UNATTRIBUTED":
            return "UNATTRIBUTED", "El rango SQLite no pudo atribuirse de forma íntegra."
        return "PENDING", f"La sincronización todavía no está completa ({estado_sync})."

    if str(intento.get("status") or "").lower() != "completed" or intento.get("exit_code") != 0:
        return "UNATTRIBUTED", (
            "La ejecución no finalizó normalmente; no se usa un proceso interrumpido "
            "o fallido como evidencia de aprendizaje."
        )

    calidad = str(intento.get("quality_measurement") or "UNKNOWN").upper()
    if calidad == "UNKNOWN":
        return "UNATTRIBUTED", "La medición de calidad de producción es desconocida."
    if calidad == "KNOWN_ZERO":
        return "NO_GAIN", "La ejecución terminó, pero no produjo productos válidos de ingesta."
    if calidad != "KNOWN_POSITIVE":
        return "UNATTRIBUTED", f"Medición de calidad no reconocida: {calidad}."

    productos_catalogo = intento.get("products_catalog_valid")
    nuevos = intento.get("new_unique_ean_confirmed")
    actualizados = intento.get("products_updated_confirmed")
    if not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0
               for v in (productos_catalogo, nuevos, actualizados)):
        return "UNATTRIBUTED", "Faltan métricas de calidad o confirmación de catálogo."

    if productos_catalogo <= 0:
        return "NO_GAIN", "No hubo productos válidos de catálogo en la ejecución."
    if nuevos + actualizados <= 0:
        return "NO_GAIN", (
            "La sincronización terminó, pero no confirmó altas únicas ni actualizaciones "
            "del catálogo."
        )
    return "PROMOTED", "Resultado productivo confirmado por sincronización COMPLETE."


def _subir_estado(sb: Any, clave: str, payload: Dict[str, Any]) -> None:
    from config import SUPABASE_TABLA_ESTADO

    sb.table(SUPABASE_TABLA_ESTADO).upsert(
        {
            "clave": clave,
            "payload": payload,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        },
        on_conflict="clave",
        returning="minimal",
    ).execute()


def _persistir_aprendizaje_confirmado(sb: Any, intento: Dict[str, Any]) -> None:
    """Guarda patrón + sensores idempotentemente antes de marcar PROMOTED en el ledger."""
    from config import MEMORIA_PATRONES_FILE
    from core.memoria_evolutiva import (
        LOCK_ESTADO,
        _escribir_json_atomico,
        _leer_o_hidratar_json,
    )
    from generador.radiografia import (
        DEFAULT_SENSORES,
        guardar_sensores_evolutivos,
    )
    from generador.sintetizador import DEFAULT_MEMORIA

    candidato = dict(intento["learning_candidate"])
    candidate_id = str(intento["learning_candidate_id"])
    plataforma = str(intento["platform"])
    dominio = str(intento["domain_name"])
    fuentes = [str(x) for x in candidato.get("fuentes_datos", []) if str(x).strip()]
    fuentes = fuentes or ["HTML_BS4"]
    nuevos = int(intento.get("new_unique_ean_confirmed") or 0)
    actualizados = int(intento.get("products_updated_confirmed") or 0)
    base = float(candidato.get("score_smoke") or 60.0)
    score = round(base + min(25.0, nuevos * 1.5 + actualizados * 0.4), 1)
    patron = {
        "learning_candidate_id": candidate_id,
        "attempt_id": str(intento.get("attempt_id") or ""),
        "dominio_origen": dominio,
        "fecha": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "score": score,
        "score_smoke": round(base, 1),
        "estrategia": str(intento.get("strategy") or "")[:160],
        "fuentes_datos": fuentes,
        "selectores_css": list(candidato.get("selectores_css") or [])[:10],
        "snippet_extractor": str(candidato.get("snippet_extractor") or "")[:1000],
        "productos_catalogo_validos": int(intento.get("products_catalog_valid") or 0),
        "ean_nuevos_confirmados": nuevos,
        "productos_actualizados_confirmados": actualizados,
        "sync_status": "COMPLETE",
        "evidencia": "produccion_confirmada",
    }

    with LOCK_ESTADO:
        memoria = _leer_o_hidratar_json(
            MEMORIA_PATRONES_FILE, "memoria_patrones", DEFAULT_MEMORIA
        )
        ids = list(memoria.get("promoted_learning_candidate_ids") or [])
        if candidate_id not in ids:
            bucket = memoria.setdefault("plataformas", {}).setdefault(
                plataforma, {"exitos": 0, "patrones": []}
            )
            bucket["exitos"] = int(bucket.get("exitos", 0)) + 1
            patrones = [
                p for p in bucket.get("patrones", [])
                if not (
                    isinstance(p, dict)
                    and p.get("learning_candidate_id") == candidate_id
                )
            ]
            patrones = [
                p for p in patrones
                if not (
                    isinstance(p, dict)
                    and p.get("dominio_origen") == dominio
                )
            ]
            patrones.append(patron)
            patrones.sort(key=lambda p: float(p.get("score", 0) or 0), reverse=True)
            bucket["patrones"] = patrones[:8]
            memoria["total_exitos"] = int(memoria.get("total_exitos", 0)) + 1
            ids.append(candidate_id)
            memoria["promoted_learning_candidate_ids"] = ids[-2000:]
            memoria["version"] = max(3, int(memoria.get("version", 3)))
            _escribir_json_atomico(MEMORIA_PATRONES_FILE, memoria)

        # Reintentar la escritura remota aunque el ID ya esté en el archivo local:
        # el ledger puede haber fallado después del primer guardado.
        _subir_estado(sb, "memoria_patrones", memoria)

        sensores = _leer_o_hidratar_json(
            _ruta_sensores(), "sensores_radiografia", DEFAULT_SENSORES
        )
        sensores_ids = list(sensores.get("promoted_learning_candidate_ids") or [])
        if candidate_id not in sensores_ids:
            sensores["corridas_analizadas"] = int(sensores.get("corridas_analizadas", 0)) + 1
            fuentes_plataforma = sensores.setdefault(
                "fuentes_exitosas_por_plataforma", {}
            ).setdefault(plataforma, {})
            for fuente in fuentes:
                fuentes_plataforma[fuente] = int(fuentes_plataforma.get(fuente, 0)) + 1
            sensores_ids.append(candidate_id)
            sensores["promoted_learning_candidate_ids"] = sensores_ids[-2000:]
            sensores["version"] = max(3, int(sensores.get("version", 3)))
            guardar_sensores_evolutivos(sensores, sync_nube=False)
        _subir_estado(sb, "sensores_radiografia", sensores)


def _ruta_sensores() -> str:
    from config import SENSORES_RADIOGRAFIA_FILE
    return SENSORES_RADIOGRAFIA_FILE


def procesar_candidatos_aprendizaje_complete(
    sb: Any,
    db_key: str,
) -> Dict[str, int]:
    """Promueve candidatos solo después de reconciliar el intento como COMPLETE."""
    resultado = {
        "candidatos_encontrados": 0,
        "promovidos": 0,
        "sin_ganancia": 0,
        "no_atribuibles": 0,
        "errores": 0,
    }
    try:
        respuesta = (
            sb.table("scraper_attempts")
            .select(
                "attempt_id,domain_name,scraper_sha256,status,exit_code,"
                "products_catalog_valid,new_unique_ean_confirmed,"
                "products_updated_confirmed,quality_measurement,sync_status,"
                "learning_candidate_id,platform,strategy,learning_candidate,learning_status"
            )
            .eq("db_key", db_key)
            .eq("learning_status", "PENDING")
            .execute()
        )
        # COMPLETE puede promoverse; UNATTRIBUTED cierra el candidato sin
        # aprender; PENDING/PARTIAL siguen esperando reconciliación.
        intentos = [
            row for row in (respuesta.data or [])
            if str(row.get("sync_status") or "").upper() in {"COMPLETE", "UNATTRIBUTED"}
        ]
    except Exception as exc:
        print(
            f"[APRENDIZAJE] No se pudieron leer candidatos COMPLETE de {db_key}: "
            f"{type(exc).__name__}: {str(exc)[:180]}",
            flush=True,
        )
        resultado["errores"] += 1
        return resultado

    resultado["candidatos_encontrados"] = len(intentos)
    for intento in intentos:
        estado, detalle = evaluar_candidato_aprendizaje(intento)
        if estado == "PENDING":
            continue
        if estado == "PROMOTED":
            try:
                _persistir_aprendizaje_confirmado(sb, intento)
            except Exception as exc:
                resultado["errores"] += 1
                print(
                    f"[APRENDIZAJE] No se pudo guardar candidato "
                    f"{intento.get('learning_candidate_id')}: "
                    f"{type(exc).__name__}: {str(exc)[:180]}",
                    flush=True,
                )
                continue

        try:
            sb.table("scraper_attempts").update(
                {
                    "learning_status": estado,
                    "learning_error_text": None if estado == "PROMOTED" else detalle[:1000],
                }
            ).eq("attempt_id", str(intento.get("attempt_id") or "")).execute()
        except Exception as exc:
            resultado["errores"] += 1
            print(
                f"[APRENDIZAJE] No se pudo actualizar ledger "
                f"{intento.get('attempt_id')}: {type(exc).__name__}: {str(exc)[:180]}",
                flush=True,
            )
            continue

        if estado == "PROMOTED":
            resultado["promovidos"] += 1
            print(
                f"[APRENDIZAJE PROMOVIDO] {intento.get('domain_name')} | "
                f"EAN nuevos={intento.get('new_unique_ean_confirmed')} | "
                f"actualizados={intento.get('products_updated_confirmed')}.",
                flush=True,
            )
        elif estado == "NO_GAIN":
            resultado["sin_ganancia"] += 1
        elif estado == "UNATTRIBUTED":
            resultado["no_atribuibles"] += 1

    return resultado
