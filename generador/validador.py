import ast
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from config import MEMORIA_PATRONES_FILE, OUT_DIR
from core.memoria_evolutiva import LOCK_ESTADO, _leer_o_hidratar_json, _escribir_json_atomico
from core.procesos import lanzar_scraper_dominio, obtener_scrapers_activos, slug_dominio
from core.supabase_sync import guardar_estado_cloud, sincronizar_db_sqlite_a_supabase
from generador.radiografia import cargar_sensores_evolutivos, guardar_sensores_evolutivos, registrar_exito_sensor
from generador.sintetizador import DEFAULT_MEMORIA

MIN_PRODUCTOS_VALIDACION = 10
TIMEOUT_PRUEBA_SEG = 95

MARCAS_INVALIDAS = {
    "", "generica", "genérica", "sin marca", "sinmarca", "n/a", "na",
    "none", "null", "undefined", "otros", "otro", "varios", "default",
    "s/m", "sm", "no aplica", "desconocida",
}

CATEGORIAS_INVALIDAS = {
    "", "inicio", "home", "tienda", "shop", "store", "productos", "producto",
    "catalogo", "catálogo", "categorias", "categorías", "menu", "menú",
    "ver todo", "todos", "all", "general", "generica", "genérica",
    "sin categoria", "sin categoría", "n/a", "otros", "varios", "default", "principal",
}


def validar_ean_gs1(codigo: Any) -> Optional[str]:
    if codigo is None:
        return None
    digitos = re.sub(r"\D", "", str(codigo))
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


def eliminar_archivo_seguro(ruta: str, reintentos: int = 5) -> None:
    if not os.path.exists(ruta):
        return
    for _ in range(reintentos):
        try:
            os.remove(ruta)
            return
        except PermissionError:
            time.sleep(0.3)
    try:
        os.replace(ruta, ruta + ".old")
    except Exception:
        pass


def auditar_db_prueba(db_path: str, ts_inicio: float) -> Tuple[int, List[Dict[str, Any]], str]:
    # Auditar exclusivamente el --db de esta validación; nunca tomar otra DB por mtime.
    ruta_obj = os.path.abspath(db_path)
    nota = ""
    if not os.path.exists(ruta_obj):
        return 0, [], "No se creó el SQLite de prueba."

    try:
        conn = sqlite3.connect(ruta_obj, timeout=2.0)
        filas = conn.execute("SELECT ean, nombre, marca, cat1, cat2, precio, url FROM productos").fetchall()
        conn.close()
    except sqlite3.Error as e:
        return 0, [], f"Error SQLite ({e})."

    validos: List[Dict[str, Any]] = []
    vacios = {"ean": 0, "nombre": 0, "marca": 0, "cat1": 0, "cat2": 0}
    eans_mal = 0

    for ean, nombre, marca, cat1, cat2, precio, url in filas:
        ean_ok = validar_ean_gs1(ean)
        m_str = str(marca or "").strip()
        c1_str = str(cat1 or "").strip()
        c2_str = str(cat2 or "").strip()

        c1_limpia = "" if c1_str.lower() in CATEGORIAS_INVALIDAS else c1_str
        c2_limpia = "" if c2_str.lower() in CATEGORIAS_INVALIDAS else c2_str
        if c1_limpia and not c2_limpia:
            c2_limpia = c1_limpia

        reg = {
            "ean": ean_ok or "",
            "nombre": str(nombre or "").strip(),
            "marca": "" if m_str.lower() in MARCAS_INVALIDAS else m_str,
            "cat1": c1_limpia,
            "cat2": c2_limpia,
        }
        if not ean_ok and str(ean or "").strip():
            eans_mal += 1

        faltan = [k for k, v in reg.items() if not v]
        if not faltan:
            validos.append({**reg, "precio": precio, "url": url})
        else:
            for k in faltan:
                vacios[k] += 1

    faltantes_activos = {k: v for k, v in vacios.items() if v > 0}
    diag = f"SQLite: {len(filas)} filas ({len(validos)} válidas){nota}."
    if faltantes_activos:
        diag += f" Rechazadas por campo vacío/inválido: {faltantes_activos}."
    if eans_mal:
        diag += f" EANs inválidos GS1: {eans_mal}."
    return len(validos), validos, diag


def verificar_soporte_paginacion(ruta_py: str) -> Tuple[bool, str]:
    """Valida estructura ejecutable con AST; no acepta comentarios como evidencia."""
    try:
        with open(ruta_py, "r", encoding="utf-8") as f:
            src = f.read()
        tree = ast.parse(src, filename=ruta_py)
    except (OSError, SyntaxError) as exc:
        return False, f"No se pudo analizar AST del scraper: {exc}"

    funciones = {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    if "extraer_producto" not in funciones:
        return False, "Falta def extraer_producto(url, html)."

    nombres = set()
    llamadas = set()
    literales = []
    for nodo in ast.walk(tree):
        if isinstance(nodo, ast.Name):
            nombres.add(nodo.id.lower())
        elif isinstance(nodo, ast.Attribute):
            nombres.add(nodo.attr.lower())
        elif isinstance(nodo, ast.Call):
            if isinstance(nodo.func, ast.Attribute):
                llamadas.add(nodo.func.attr.lower())
            elif isinstance(nodo.func, ast.Name):
                llamadas.add(nodo.func.id.lower())
        elif isinstance(nodo, ast.Constant) and isinstance(nodo.value, str):
            literales.append(nodo.value.lower())

    prohibidos = {"ean_sintetico", "generar_ean", "calcular_ean", "fake_ean", "synthetic_ean"}
    encontrados = sorted(prohibidos.intersection(nombres))
    if encontrados:
        return False, f"EAN sintético prohibido: {encontrados}."

    # Las llamadas tienen que existir en el código; un texto/comentario no alcanza.
    if "appendleft" not in llamadas or "append" not in llamadas:
        return False, "NO_PRIORITY_QUEUE: faltan llamadas ejecutables appendleft() y append()."

    señales_paginacion = {
        "page", "pagina", "paginacion", "pagination", "next", "next_page",
        "next_url", "offset", "start", "cursor", "sitemap", "iterparse",
    }
    hay_nombre = any(any(k in n for k in señales_paginacion) for n in nombres)
    hay_url_param = any(
        re.search(r"[?&](?:page|pagina|p|offset|start|cursor)=", literal)
        or "sitemap" in literal
        or "rel=next" in literal
        or "next-page" in literal
        for literal in literales
    )
    if not (hay_nombre or hay_url_param):
        return False, "NO_PAGINATION_SIGNAL: no se detecta lógica de paginación/sitemap en el AST."
    return True, "OK"

def _validar_dict_producto(res: Dict[str, Any]) -> Tuple[bool, str]:
    c1 = str(res.get("cat1") or "").strip()
    c2 = str(res.get("cat2") or "").strip()
    if c1 and c1.lower() not in CATEGORIAS_INVALIDAS and (not c2 or c2.lower() in CATEGORIAS_INVALIDAS):
        res["cat2"] = c1
    faltan = [k for k in ("ean", "nombre", "marca", "cat1", "cat2") if not str(res.get(k) or "").strip()]
    if faltan:
        return False, f"Faltaron campos en url_muestra_1: {faltan}."
    if not validar_ean_gs1(res.get("ean")):
        return False, f"EAN inválido GS1 en url_muestra_1: '{res.get('ean')}'."
    if str(res.get("marca", "")).strip().lower() in MARCAS_INVALIDAS:
        return False, f"Marca inválida en url_muestra_1: '{res.get('marca')}'."
    if str(res.get("cat1", "")).strip().lower() in CATEGORIAS_INVALIDAS:
        return False, f"Categoría basura en url_muestra_1 ({res.get('cat1')})."
    return True, "OK"


def validar_scraper_en_vivo(
    ruta_py: str,
    slug: str,
    url_muestra: str,
    html_muestra: str,
    ean_esperado: Optional[str] = None,
) -> Tuple[bool, str, List[Dict[str, Any]], str, int]:
    ok_pag, msg_pag = verificar_soporte_paginacion(ruta_py)
    if not ok_pag:
        return False, msg_pag, [], "", 0

    try:
        spec = importlib.util.spec_from_file_location("scraper_test_mod", ruta_py)
        if spec is None or spec.loader is None:
            return False, "No se pudo importar el módulo generado.", [], "", 0
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # type: ignore

        if not hasattr(mod, "extraer_producto"):
            return False, "Falta def extraer_producto(url, html).", [], "", 0

        res = mod.extraer_producto(url_muestra, html_muestra)
        if isinstance(res, dict):
            candidatos = [res]
        elif isinstance(res, list):
            candidatos = [x for x in res if isinstance(x, dict)]
        else:
            candidatos = []

        if not candidatos:
            return False, "extraer_producto devolvió None o vacío en url_muestra_1.", [], "", 0

        algun_ok = False
        ultimo_err = "Producto inválido en url_muestra_1."
        for cand in candidatos:
            ok_item, err_item = _validar_dict_producto(cand)
            if ok_item:
                algun_ok = True
                break
            ultimo_err = err_item

        if not algun_ok:
            return False, ultimo_err, [], "", 0

        esperado = validar_ean_gs1(ean_esperado) if ean_esperado else None
        if esperado:
            eans_encontrados = {
                validar_ean_gs1(cand.get("ean"))
                for cand in candidatos if isinstance(cand, dict)
            }
            if esperado not in eans_encontrados:
                return False, (
                    f"EAN_REFERENCE_MISMATCH: la ficha debía extraer {esperado}, "
                    f"pero devolvió {sorted(x for x in eans_encontrados if x)}."
                ), [], "", 0
    except Exception as e:
        return False, f"Error en extraer_producto ({type(e).__name__}): {e}", [], "", 0

    test_db = os.path.abspath(os.path.join(OUT_DIR, f"test_{slug}.db"))
    eliminar_archivo_seguro(test_db)

    env_sub = os.environ.copy()
    env_sub["PYTHONIOENCODING"] = "utf-8"
    inicio = time.time()

    # Redirigir a archivo evita bloquear el crawler si se llena un PIPE sin lector.
    log_test_path = os.path.abspath(os.path.join(OUT_DIR, f"test_{slug}.log"))
    inicio = time.time()
    proc = None
    logs_txt = ""
    timed_out = False
    with open(log_test_path, "w", encoding="utf-8", errors="replace") as f_log:
        proc = subprocess.Popen(
            [sys.executable, "-u", os.path.abspath(ruta_py), "--max-productos",
             str(MIN_PRODUCTOS_VALIDACION), "--db", test_db],
            cwd=os.path.abspath(OUT_DIR),
            stdin=subprocess.DEVNULL,
            stdout=f_log,
            stderr=subprocess.STDOUT,
            env=env_sub,
        )

        while True:
            cant_ok, _muestras_ok, _ = auditar_db_prueba(test_db, inicio)
            if cant_ok >= MIN_PRODUCTOS_VALIDACION:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=2)
                break

            if proc.poll() is not None:
                break

            if (time.time() - inicio) > TIMEOUT_PRUEBA_SEG:
                timed_out = True
                proc.kill()
                proc.wait(timeout=5)
                break
            time.sleep(0.8)

    duracion = int(time.time() - inicio)
    cant_ok, muestras_ok, diag_db = auditar_db_prueba(test_db, inicio)
    rc = proc.returncode if proc and proc.returncode is not None else -1
    try:
        with open(log_test_path, "r", encoding="utf-8", errors="replace") as f:
            logs_txt = "".join(deque(f, maxlen=25))
    except OSError:
        logs_txt = ""

    if cant_ok >= MIN_PRODUCTOS_VALIDACION:
        return True, f"OK ({cant_ok} productos + paginación en {duracion}s)", muestras_ok, logs_txt, duracion

    return False, f"Solo {cant_ok}/{MIN_PRODUCTOS_VALIDACION} válidos (rc={rc}, timeout={timed_out}). {diag_db}", muestras_ok, logs_txt, duracion


def evolucionar_tras_exito(
    dominio: str,
    plataforma: str,
    estrategia: str,
    ruta_scraper: str,
    tiempo_seg: int,
    intentos: int,
    rescatado_guardian: bool,
) -> None:
    if not os.path.exists(ruta_scraper):
        return
    with open(ruta_scraper, "r", encoding="utf-8") as f:
        codigo_py = f.read()

    plat_key = (plataforma or "Desconocida").strip()
    fuentes: List[str] = []
    if "ld+json" in codigo_py or "json.loads" in codigo_py:
        fuentes.append("JSON-LD")
    if "meta" in codigo_py:
        fuentes.append("META_TAGS")
    if "breadcrumb" in codigo_py.lower():
        fuentes.append("BREADCRUMBS")

    selectores = list(dict.fromkeys(re.findall(r'\.select(?:_one)?\(\s*["\']([^"\']{2,70})["\']', codigo_py)))[:10]
    m_fn = re.search(r"(def extraer_producto\(.*?)(?=\ndef |\Z)", codigo_py, flags=re.DOTALL)
    snippet = (m_fn.group(1).strip()[:1000]) if m_fn else ""

    score = 100.0 + (30.0 if intentos == 1 and not rescatado_guardian else 15.0) - min(40.0, tiempo_seg * 0.5)

    with LOCK_ESTADO:
        memoria = _leer_o_hidratar_json(MEMORIA_PATRONES_FILE, "memoria_patrones", DEFAULT_MEMORIA)
        memoria["total_exitos"] = int(memoria.get("total_exitos", 0)) + 1
        bucket = memoria["plataformas"].setdefault(plat_key, {"exitos": 0, "patrones": []})
        bucket["exitos"] += 1

        nuevo_patron = {
            "dominio_origen": dominio,
            "fecha": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "score": round(score, 1),
            "estrategia": estrategia[:160],
            "fuentes_datos": fuentes or ["HTML_BS4"],
            "selectores_css": selectores,
            "snippet_extractor": snippet,
        }
        bucket["patrones"] = [p for p in bucket["patrones"] if p.get("dominio_origen") != dominio]
        bucket["patrones"].append(nuevo_patron)
        bucket["patrones"].sort(key=lambda x: x.get("score", 0), reverse=True)
        bucket["patrones"] = bucket["patrones"][:5]

        _escribir_json_atomico(MEMORIA_PATRONES_FILE, memoria)

    guardar_estado_cloud("memoria_patrones", memoria)

    sensores = cargar_sensores_evolutivos()
    sensores["corridas_analizadas"] = int(sensores.get("corridas_analizadas", 0)) + 1
    guardar_sensores_evolutivos(sensores, sync_nube=True)
    registrar_exito_sensor(plat_key, fuentes or ["HTML_BS4"])


def promover_y_lanzar_scraper(dominio: str, slug: str) -> str:
    out_abs = os.path.abspath(OUT_DIR)
    test_db = os.path.join(out_abs, f"test_{slug}.db")
    final_db = os.path.join(out_abs, f"datos_{slug}.db")

    if os.path.exists(test_db):
        if not os.path.exists(final_db):
            shutil.move(test_db, final_db)
        else:
            eliminar_archivo_seguro(test_db)

    subidos = sincronizar_db_sqlite_a_supabase(final_db, tienda_origen=dominio)
    lanzado = lanzar_scraper_dominio(dominio, respetar_tope=True)
    activos = len(obtener_scrapers_activos())

    if lanzado:
        return f"Activo en background ({activos} corriendo) | Supabase +{subidos} iniciales"
    return f"Encolado por tope de concurrencia | Supabase +{subidos} iniciales"
