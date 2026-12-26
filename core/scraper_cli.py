from __future__ import annotations

import ast
import os
from pathlib import Path
from typing import Mapping, Sequence
from urllib.parse import urlsplit


OPCIONES_CONTEXTO = {
    "--base-url": "base_url",
    "--muestra-url": "sample_url",
}


def construir_entorno_python(
    env_base: Mapping[str, str] | None = None,
    root_dir: str | os.PathLike[str] | None = None,
) -> dict[str, str]:
    """Asegura que los scrapers generados puedan importar los módulos del repo."""
    env = dict(os.environ if env_base is None else env_base)
    root = str(Path(root_dir or Path(__file__).resolve().parents[1]).resolve())
    entradas = [
        item for item in env.get("PYTHONPATH", "").split(os.pathsep)
        if item and str(Path(item).resolve()) != root
    ]
    env["PYTHONPATH"] = os.pathsep.join([root, *entradas])
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def detectar_opciones_contexto(ruta_py: str | os.PathLike[str]) -> set[str]:
    """Detecta opciones de argparse declaradas por el scraper, sin ejecutar su código."""
    try:
        source = Path(ruta_py).read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(ruta_py))
    except (OSError, SyntaxError, UnicodeError):
        return set()

    encontradas: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr != "add_argument":
            continue
        for arg in node.args:
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                if arg.value in OPCIONES_CONTEXTO:
                    encontradas.add(arg.value)
    return encontradas


def construir_argumentos_contexto(
    ruta_py: str | os.PathLike[str],
    url_muestra: str,
    argumentos_existentes: Sequence[str] = (),
) -> list[str]:
    """Satisface flags de contexto heredados solo cuando el script los declara."""
    try:
        parsed = urlsplit(str(url_muestra or "").strip())
    except ValueError:
        return []
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return []

    base_url = f"{parsed.scheme}://{parsed.netloc}/"
    valores = {
        "--base-url": base_url,
        "--muestra-url": str(url_muestra).strip(),
    }
    existentes = set(str(x) for x in argumentos_existentes)
    declaradas = detectar_opciones_contexto(ruta_py)
    resultado: list[str] = []
    for flag in ("--base-url", "--muestra-url"):
        if flag in declaradas and flag not in existentes:
            resultado.extend((flag, valores[flag]))
    return resultado
