import glob
import os
import re
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from supabase import Client, create_client

from config import (
    OUT_DIR,
    SUPABASE_BATCH_SIZE,
    SUPABASE_KEY,
    SUPABASE_TABLA_ESTADO,
    SUPABASE_TABLA_PRODUCTOS,
    SUPABASE_URL,
)


def _quitar_www(dominio: str) -> str:
    d = str(dominio or "").strip().lower()
    return d[4:] if d.startswith("www.") else d


quitar_www = _quitar_www

CATEGORIAS_INVALIDAS_SYNC = {
    "", "inicio", "home", "tienda", "shop", "store", "productos", "producto",
    "catalogo", "catálogo", "categorias", "categorías", "menu", "menú",
    "ver todo", "todos", "all", "general", "generica", "genérica",
    "sin categoria", "sin categoría", "n/a", "otros", "varios", "default", "principal",
}

MAX_REPETIDOS_PROPIOS = 300

_CLIENTE_SB: Optional[Client] = None
_STATS_SB = {"filas_subidas": 0, "filas_repetidas": 0, "lotes_enviados": 0}
_REPETIDOS_PROPIOS_CONSECUTIVOS: Dict[str, int] = defaultdict(int)
_MARGEN_TIENDA_CACHE: Dict[str, int] = {}


def obtener_cliente_supabase() -> Optional[Client]:
    global _CLIENTE_SB
    if not SUPABASE_URL or not SUPABASE_KEY:
        print("[SUPABASE AVISO] Faltan SUPABASE_URL o SUPABASE_KEY en el entorno.", flush=True)
        return None
    if _CLIENTE_SB is None:
        _CLIENTE_SB = create_client(SUPABASE_URL, SUPABASE_KEY)
    return _CLIENTE_SB


def obtener_estadisticas_supabase() -> Dict[str, int]:
    return dict(_STATS_SB)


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


def _asegurar_columna_sync(conn: sqlite3.Connection) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(productos)").fetchall()}
    if "sincronizado_supabase" not in cols:
        conn.execute("ALTER TABLE productos ADD COLUMN sincronizado_supabase INTEGER DEFAULT 0")
        conn.commit()


def _obtener_umbral_repetidos_tienda(sb: Client, tienda_norm: str) -> int:
    if tienda_norm not in _MARGEN_TIENDA_CACHE:
        try:
            resp = (
                sb.table(SUPABASE_TABLA_PRODUCTOS)
                .select("ean", count="exact", head=True)
                .eq("tienda", tienda_norm)
                .execute()
            )
            ya_guardados = int(resp.count or 0)
        except Exception:
            ya_guardados = 0
        _MARGEN_TIENDA_CACHE[tienda_norm] = ya_guardados + MAX_REPETIDOS_PROPIOS
    return _MARGEN_TIENDA_CACHE[tienda_norm]


def _rotar_tienda_repetida(slug_tienda: str, umbral_usado: int) -> None:
    """Detiene un scraper que está re-escaneando su propio catálogo sin novedades."""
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
        completados = prog.setdefault("completados", [])
        if dom_clean not in {_quitar_www(d) for d in completados}:
            completados.append(dom_clean)
        prog["cola_ejecucion"] = [
            d for d in prog.get("cola_ejecucion", []) if _quitar_www(d) != dom_clean
        ]
        guardar_progreso(prog, sync_nube=True)
        print(
            f"[COLA ROTACIÓN] {dom_clean} superó {umbral_usado} EANs propios sin cambios. "
            f"Marcado como completado y liberando slot...",
            flush=True,
        )
        if not cierre_en_curso():
            gestionar_cola_slots()
    except Exception as e:
        print(f"[COLA ROTACIÓN AVISO] No se pudo rotar {slug_tienda}: {e}", flush=True)


def sincronizar_db_sqlite_a_supabase(
    db_path: str,
    tienda_origen: str = "",
    permitir_rotacion: bool = True,
) -> int:
    sb = obtener_cliente_supabase()
    if sb is None or not os.path.exists(db_path):
        return 0

    total_nuevos_reales = 0
    tienda_norm = _quitar_www(tienda_origen)[:80]
    umbral_tienda = _obtener_umbral_repetidos_tienda(sb, tienda_norm) if tienda_norm else MAX_REPETIDOS_PROPIOS

    try:
        conn = sqlite3.connect(db_path, timeout=5.0)
        _asegurar_columna_sync(conn)
        cur = conn.cursor()

        while True:
            filas = cur.execute(
                """
                SELECT ean, nombre, marca, cat1, cat2, precio, url, scraped_at
                FROM productos
                WHERE COALESCE(sincronizado_supabase, 0) = 0
                LIMIT ?
                """,
                (SUPABASE_BATCH_SIZE,),
            ).fetchall()

            if not filas:
                break

            candidatos: Dict[str, Dict[str, Any]] = {}
            eans_procesados: List[str] = []

            for ean, nombre, marca, cat1, cat2, precio, url, scraped_at in filas:
                ean_raw = str(ean or "").strip()
                eans_procesados.append(ean_raw)
                ean_ok = _validar_ean_gs1(ean_raw)
                nom_ok = str(nombre or "").strip()
                mar_ok = str(marca or "").strip()
                c1_raw = str(cat1 or "").strip()
                c2_raw = str(cat2 or "").strip()
                c1_ok = "" if c1_raw.lower() in CATEGORIAS_INVALIDAS_SYNC else c1_raw
                c2_ok = "" if c2_raw.lower() in CATEGORIAS_INVALIDAS_SYNC else c2_raw
                if c1_ok and not c2_ok:
                    c2_ok = c1_ok

                if not (ean_ok and nom_ok and mar_ok and c1_ok and c2_ok):
                    continue

                candidatos[ean_ok] = {
                    "ean": ean_ok,
                    "nombre": nom_ok[:240],
                    "marca": mar_ok[:100],
                    "cat1": c1_ok[:100],
                    "cat2": c2_ok[:100],
                    "precio": _parsear_precio_seguro(precio),
                    "url": str(url or "")[:400],
                    "tienda": tienda_norm,
                    "scraped_at": scraped_at or datetime.now(timezone.utc).isoformat(),
                }

            if candidatos:
                resp_ex = (
                    sb.table(SUPABASE_TABLA_PRODUCTOS)
                    .select("ean,precio,tienda")
                    .in_("ean", list(candidatos.keys()))
                    .execute()
                )
                existentes = {
                    r["ean"]: {
                        "precio": r.get("precio"),
                        "tienda": _quitar_www(r.get("tienda") or ""),
                    }
                    for r in (resp_ex.data or [])
                }

                lote_nuevos: List[Dict[str, Any]] = []
                lote_precios: List[Dict[str, Any]] = []
                nuevos_en_lote = 0
                repetidos_propios_en_lote = 0

                for ean_k, item in candidatos.items():
                    if ean_k not in existentes:
                        item["auditado"] = False
                        lote_nuevos.append(item)
                        nuevos_en_lote += 1
                    else:
                        info_ex = existentes[ean_k]
                        p_nuevo = item["precio"]
                        p_viejo = _parsear_precio_seguro(info_ex["precio"])
                        precio_cambio = p_nuevo is not None and p_nuevo != p_viejo

                        if precio_cambio:
                            lote_precios.append(item)

                        if info_ex["tienda"] == tienda_norm and not precio_cambio:
                            repetidos_propios_en_lote += 1

                if lote_nuevos:
                    sb.table(SUPABASE_TABLA_PRODUCTOS).upsert(
                        lote_nuevos,
                        on_conflict="ean",
                        returning="minimal",
                    ).execute()
                    _STATS_SB["lotes_enviados"] += 1

                if lote_precios:
                    sb.table(SUPABASE_TABLA_PRODUCTOS).upsert(
                        lote_precios,
                        on_conflict="ean",
                        returning="minimal",
                    ).execute()
                    _STATS_SB["lotes_enviados"] += 1

                if nuevos_en_lote > 0:
                    total_nuevos_reales += nuevos_en_lote
                    _STATS_SB["filas_subidas"] += nuevos_en_lote
                    _REPETIDOS_PROPIOS_CONSECUTIVOS[tienda_norm] = 0
                    _MARGEN_TIENDA_CACHE.pop(tienda_norm, None)
                    umbral_tienda = _obtener_umbral_repetidos_tienda(sb, tienda_norm) if tienda_norm else MAX_REPETIDOS_PROPIOS
                elif repetidos_propios_en_lote > 0:
                    _REPETIDOS_PROPIOS_CONSECUTIVOS[tienda_norm] += repetidos_propios_en_lote
                    _STATS_SB["filas_repetidas"] += repetidos_propios_en_lote

            placeholders = ",".join("?" for _ in eans_procesados)
            cur.execute(
                f"UPDATE productos SET sincronizado_supabase = 1 WHERE ean IN ({placeholders})",
                eans_procesados,
            )
            conn.commit()

            if tienda_norm and _REPETIDOS_PROPIOS_CONSECUTIVOS[tienda_norm] >= umbral_tienda:
                conn.close()
                _REPETIDOS_PROPIOS_CONSECUTIVOS[tienda_norm] = 0
                if permitir_rotacion:
                    _rotar_tienda_repetida(tienda_norm, umbral_tienda)
                else:
                    print(
                        f"[COLA ROTACIÓN OMITIDA] Sin relanzamientos durante sincronización de cierre: {tienda_norm}.",
                        flush=True,
                    )
                return total_nuevos_reales

        conn.close()
    except Exception as e:
        print(f"[SUPABASE ERROR productos ({tienda_norm})]: {e}", flush=True)
        return total_nuevos_reales

    return total_nuevos_reales


def sincronizar_todas_las_dbs(permitir_rotacion: bool = True) -> int:
    if not os.path.isdir(OUT_DIR):
        return 0
    total = 0
    for db_path in sorted(glob.glob(os.path.join(OUT_DIR, "datos_*.db"))):
        tienda = os.path.basename(db_path).replace("datos_", "").replace(".db", "")
        total += sincronizar_db_sqlite_a_supabase(
            db_path,
            tienda_origen=tienda,
            permitir_rotacion=permitir_rotacion,
        )
    return total


def cargar_estado_cloud(clave: str) -> Optional[Dict[str, Any]]:
    sb = obtener_cliente_supabase()
    if sb is None:
        return None
    try:
        resp = sb.table(SUPABASE_TABLA_ESTADO).select("payload").eq("clave", clave).limit(1).execute()
        if resp.data and isinstance(resp.data[0].get("payload"), dict):
            return resp.data[0]["payload"]
    except Exception as e:
        print(f"[SUPABASE ERROR cargar_estado ({clave})]: {e}", flush=True)
    return None


def guardar_estado_cloud(clave: str, payload: Dict[str, Any]) -> None:
    sb = obtener_cliente_supabase()
    if sb is None:
        return
    try:
        sb.table(SUPABASE_TABLA_ESTADO).upsert(
            {
                "clave": clave,
                "payload": payload,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            },
            on_conflict="clave",
            returning="minimal",
        ).execute()
    except Exception as e:
        print(f"[SUPABASE ERROR guardar_estado ({clave})]: {e}", flush=True)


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
        print(f"[SUPABASE ERROR restaurar_scrapers]: {e}", flush=True)
        return 0
