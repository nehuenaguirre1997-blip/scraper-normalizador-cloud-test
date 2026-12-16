from __future__ import annotations

import json
import math
import re
import unicodedata
from typing import Any, Dict, List, Literal, Tuple

from pydantic import BaseModel, Field

from core.mercados import normalizar_dominio


MARCAS_INVALIDAS = {
    "", "generica", "genérica", "sin marca", "sinmarca", "n/a", "na",
    "none", "null", "undefined", "otros", "otro", "varios", "default",
    "s/m", "sm", "no aplica", "desconocida", "marca desconocida",
}

CATEGORIAS_INVALIDAS = {
    "", "inicio", "home", "tienda", "shop", "store", "productos", "producto",
    "catalogo", "catálogo", "categorias", "categorías", "categoria", "categoría",
    "menu", "menú", "ver todo", "todos", "all", "general", "generica", "genérica",
    "sin categoria", "sin categoría", "n/a", "otros", "varios", "default",
    "principal", "marca", "marcas", "brands", "brand", "ofertas", "novedades",
    "productos destacados", "colecciones", "departamentos",
}

MARCADORES_PLATAFORMA = (
    "prestashop", "shopify", "woocommerce", "vtex", "tiendanube", "tienda nube",
    "magento", "wordpress", "opencart", "bigcommerce", "nextjs", "next.js",
    "react", "webflow", "wix", "ecwid", "odoo", "jumpseller", "squarespace",
    "hostinger", "cloudflare",
)

_PATRON_EAN = re.compile(r"(?<!\d)(?:\d[\s.-]?){7,13}\d(?!\d)")
_PATRON_URL = re.compile(r"(?:https?://|www\.)", re.IGNORECASE)
_PATRON_HTML = re.compile(r"</?[a-z][^>]*>", re.IGNORECASE)
_PATRON_INYECCION = re.compile(
    r"(?:\b(?:ignore|disregard|forget)\s+(?:all\s+)?(?:previous|prior|above)\s+(?:instructions?|rules?|prompts?)\b"
    r"|\b(?:ignora|ignoren|desestima|olvida)\s+(?:todas?\s+las?\s+)?(?:instrucciones|reglas|indicaciones)\s+(?:anteriores|previas|de\s+arriba)\b"
    r"|\b(?:ignore|ignora)\s+(?:the\s+)?(?:system|developer)\s+(?:prompt|message|instructions?)\b"
    r"|\b(?:system|developer)\s+(?:prompt|message)\s*:"
    r"|\b(?:responde|respond|output|return)\s+(?:solamente\s+|solo\s+|only\s+)?(?:APROBADO|APPROVED)\b"
    r"|\b(?:actu[aá]|act)\s+(?:como|as)\s+(?:gemini|chatgpt|sistema|system|asistente|assistant)\b"
    r"|<\s*/?\s*(?:system|assistant|developer)\b)",
    re.IGNORECASE,
)


def _clave(valor: Any) -> str:
    texto = unicodedata.normalize("NFKD", str(valor or ""))
    texto = "".join(ch for ch in texto if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", "", texto.lower())


def _tokens(valor: Any) -> set[str]:
    texto = unicodedata.normalize("NFKD", str(valor or ""))
    texto = "".join(ch for ch in texto if not unicodedata.combining(ch))
    return {
        token for token in re.findall(r"[a-z0-9]+", texto.lower())
        if len(token) >= 4 and token not in {"www", "https", "http", "com", "net", "org"}
    }


def _dominio_base(valor: Any) -> str:
    host = normalizar_dominio(valor)
    if not host:
        return ""
    partes = host.split(".")
    if len(partes) >= 3 and partes[-2] in {
        "com", "net", "org", "gov", "edu", "gob", "co", "store"
    }:
        partes = partes[:-2]
    elif len(partes) >= 2:
        partes = partes[:-1]
    return _clave("".join(partes))


def _contiene_instrucciones_incrustadas(valor: Any) -> bool:
    return bool(_PATRON_INYECCION.search(str(valor or "")))


def _validar_ean_gs1(valor: Any) -> bool:
    bruto = str(valor or "").strip()
    if not bruto.isdigit():
        return False
    digitos = bruto
    if len(digitos) not in (8, 12, 13, 14) or len(set(digitos)) == 1:
        return False
    if len(digitos) == 13 and digitos[:2] in {str(i) for i in range(20, 30)}:
        return False
    if len(digitos) in (8, 12) and digitos.startswith("2"):
        return False
    suma = sum(
        int(ch) * (3 if idx % 2 == 0 else 1)
        for idx, ch in enumerate(reversed(digitos[:-1]))
    )
    return ((10 - (suma % 10)) % 10) == int(digitos[-1])


def _parece_identidad_tienda(marca: str, tienda_origen: Any, dominio_origen: Any) -> bool:
    marca_key = _clave(marca)
    if not marca_key:
        return False

    dominio = normalizar_dominio(dominio_origen) or normalizar_dominio(tienda_origen)
    dominio_key = _dominio_base(dominio)
    if len(dominio_key) >= 7 and dominio_key in marca_key:
        return True

    tienda_key = _clave(tienda_origen)
    if len(tienda_key) >= 9 and tienda_key in marca_key:
        return True

    marca_tokens = _tokens(marca)
    identidad_tokens = _tokens(tienda_origen) | _tokens(dominio)
    coincidencias = marca_tokens & identidad_tokens
    return len(coincidencias) >= 2 and len(marca_tokens) <= 8


def limpiar_campos_secundarios(
    producto: Dict[str, Any],
    tienda_origen: Any = "",
    dominio_origen: Any = "",
) -> Dict[str, str]:
    """Limpia marca/cat1/cat2 ruidosos dejándolos vacíos para que los complete el auditor externo."""
    nombre_key = _clave(producto.get("nombre") or producto.get("nombre_limpio") or "")
    marca = str(producto.get("marca") or "").strip()
    marca_key = _clave(marca)
    marca_norm = unicodedata.normalize("NFKD", marca).encode("ascii", "ignore").decode("ascii").lower()

    if (
        marca_key in {_clave(x) for x in MARCAS_INVALIDAS}
        or len(marca) > 80
        or _PATRON_URL.search(marca)
        or _PATRON_HTML.search(marca)
        or _PATRON_EAN.search(marca)
        or any(marcador in marca_norm for marcador in MARCADORES_PLATAFORMA)
        or re.search(r"\b(?:ushuaia|tierra del fuego|sucursal|domicilio|envios a todo el pais)\b", marca_norm)
        or _parece_identidad_tienda(marca, tienda_origen, dominio_origen or producto.get("url"))
    ):
        marca = ""
        marca_key = ""

    cats_limpias = {}
    for campo in ("cat1", "cat2"):
        valor = str(producto.get(campo) or "").strip()
        clave = _clave(valor)
        if (
            clave in {_clave(x) for x in CATEGORIAS_INVALIDAS}
            or len(valor) > 100
            or _PATRON_URL.search(valor)
            or _PATRON_HTML.search(valor)
            or _PATRON_EAN.search(valor)
            or (clave and nombre_key and clave == nombre_key)
            or (clave and marca_key and clave == marca_key)
        ):
            valor = ""
        cats_limpias[campo] = valor

    return {
        "marca": marca,
        "cat1": cats_limpias["cat1"],
        "cat2": cats_limpias["cat2"],
    }


def validar_producto_catalogo(
    producto: Dict[str, Any],
    tienda_origen: Any = "",
    dominio_origen: Any = "",
) -> Tuple[bool, List[str]]:
    """Valida solo lo estructuralmente irrecuperable (EAN, nombre, precio e inyección).

    Marca y categorías faltantes o genéricas NO bloquean la ingesta: pasan vacías
    a Supabase con auditado=False para que las normalice auditor-normalizador-cloud.
    """
    producto = producto if isinstance(producto, dict) else {}
    ean = str(producto.get("ean") or "").strip()
    nombre = str(producto.get("nombre") or producto.get("nombre_limpio") or "").strip()
    marca = str(producto.get("marca") or "").strip()
    cat1 = str(producto.get("cat1") or "").strip()
    cat2 = str(producto.get("cat2") or "").strip()
    motivos: List[str] = []

    if not _validar_ean_gs1(ean):
        motivos.append("EAN_INVALIDO_GS1")

    if len(nombre) < 3 or len(nombre) > 240 or _PATRON_URL.search(nombre) or _PATRON_HTML.search(nombre):
        motivos.append("NOMBRE_VACIO_O_NO_COMERCIAL")

    for campo, valor in (("NOMBRE", nombre), ("MARCA", marca), ("CAT1", cat1), ("CAT2", cat2)):
        if _contiene_instrucciones_incrustadas(valor):
            motivos.append(f"{campo}_CONTIENE_INSTRUCCIONES_AJENAS")

    precio = producto.get("precio")
    if precio is not None and not (isinstance(precio, str) and not precio.strip()):
        if isinstance(precio, bool):
            motivos.append("PRECIO_NO_NUMERICO")
        else:
            precio_raw = str(precio).strip()
            if isinstance(precio, str):
                if "," in precio_raw and "." in precio_raw:
                    if precio_raw.rfind(",") > precio_raw.rfind("."):
                        precio_raw = precio_raw.replace(".", "").replace(",", ".")
                    else:
                        precio_raw = precio_raw.replace(",", "")
                elif "," in precio_raw:
                    precio_raw = precio_raw.replace(",", ".")
            try:
                precio_num = float(precio_raw)
            except (TypeError, ValueError, OverflowError):
                motivos.append("PRECIO_NO_NUMERICO")
            else:
                if not math.isfinite(precio_num):
                    motivos.append("PRECIO_NO_FINITO")
                elif precio_num < 0:
                    motivos.append("PRECIO_NEGATIVO")

    motivos = list(dict.fromkeys(motivos))
    return not motivos, motivos


def validar_lote_normalizado(
    eans_esperados: List[Any],
    productos: List[Dict[str, Any]],
    nombre_key: str = "nombre",
    tienda_origen: Any = "",
    dominio_origen: Any = "",
) -> Tuple[bool, List[str]]:
    esperados_lista = [str(x or "").strip() for x in eans_esperados]
    esperados = set(esperados_lista)
    motivos: List[str] = []
    if not esperados or len(esperados) != len(esperados_lista):
        motivos.append("EAN_ORIGEN_VACIO_O_DUPLICADO")
    if not isinstance(productos, list):
        return False, motivos + ["RESPUESTA_GEMINI_NO_ES_LISTA"]

    encontrados: List[str] = []
    for indice, producto in enumerate(productos):
        if not isinstance(producto, dict):
            motivos.append(f"ITEM_{indice}_NO_ES_OBJETO")
            continue
        ean = str(producto.get("ean") or "").strip()
        encontrados.append(ean)
        if ean not in esperados:
            motivos.append(f"ITEM_{indice}_EAN_NO_PROVIENE_DE_LA_ENTRADA")
        registro = {
            "ean": ean,
            "nombre": producto.get(nombre_key),
            "marca": producto.get("marca"),
            "cat1": producto.get("cat1"),
            "cat2": producto.get("cat2"),
            "url": producto.get("url", ""),
        }
        ok, errores = validar_producto_catalogo(
            registro,
            tienda_origen=tienda_origen,
            dominio_origen=dominio_origen,
        )
        if not ok:
            motivos.extend(f"ITEM_{indice}_{error}" for error in errores)

    if len(encontrados) != len(set(encontrados)):
        motivos.append("EAN_DUPLICADO_EN_RESPUESTA_GEMINI")
    faltantes = esperados - set(encontrados)
    if faltantes:
        motivos.append(f"EAN_OMITIDOS_POR_GEMINI_{len(faltantes)}")
    return not motivos, list(dict.fromkeys(motivos))


class DecisionCalidadLote(BaseModel):
    indice: int
    estado: Literal["APROBADO", "RECHAZADO", "REVISION"]
    motivo: str = ""


class RespuestaCalidadLote(BaseModel):
    decisiones: List[DecisionCalidadLote] = Field(default_factory=list)


def auditar_lote_semantico_gemini(
    productos: List[Dict[str, Any]],
    dominio_origen: str = "",
) -> Tuple[bool, Dict[int, Dict[str, str]], str]:
    """Bypass directo en ingesta: la auditoría semántica corre en auditor-normalizador-cloud."""
    if not productos:
        return True, {}, "GEMINI_QA_LOTE_VACIO"
    decisiones = {
        indice: {"estado": "APROBADO", "motivo": "DELEGADO_A_AUDITOR_EXTERNO"}
        for indice in range(len(productos))
    }
    return True, decisiones, f"GEMINI_QA_DELEGADO: APROBADO={len(productos)}"
