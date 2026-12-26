from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import Optional
from urllib.parse import urljoin, urlsplit


_DOMINIOS_COMPARTIR_BLOQUEADOS = frozenset({
    "whatsapp.com", "whatsappbusiness.com", "wa.me", "facebook.com", "fb.me",
    "instagram.com", "threads.net", "threads.com", "tiktok.com", "youtube.com",
    "youtu.be", "twitter.com", "x.com", "pinterest.com", "linkedin.com",
    "telegram.me", "t.me",
})

_RE_HREF_ATTRIBUTE = re.compile(
    r"""\s+href\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)""",
    flags=re.IGNORECASE,
)


def dominio_compartir_bloqueado(url: str) -> Optional[str]:
    """Devuelve el dominio social/share bloqueado, con coincidencia por límite DNS."""
    try:
        host = (urlsplit(str(url or "").strip()).hostname or "").lower().rstrip(".")
    except (TypeError, ValueError):
        return None
    if not host:
        return None

    for dominio in _DOMINIOS_COMPARTIR_BLOQUEADOS:
        if host == dominio or host.endswith("." + dominio):
            return dominio
    return None


class _FiltradorHrefCompartir(HTMLParser):
    """Quita href sociales de anchors y conserva el resto del HTML sin reserializarlo."""

    def __init__(self, url_base: str) -> None:
        super().__init__(convert_charrefs=False)
        self.url_base = str(url_base or "")
        self.partes: list[str] = []
        self.filtrados = 0

    def _filtrar_tag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> str:
        raw = self.get_starttag_text() or ""
        if tag.lower() != "a":
            return raw
        destinos = [
            valor for clave, valor in attrs
            if clave.lower() == "href" and valor
        ]
        if any(
            dominio_compartir_bloqueado(urljoin(self.url_base, str(destino)))
            for destino in destinos
        ):
            raw = _RE_HREF_ATTRIBUTE.sub("", raw)
            self.filtrados += 1
        return raw

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        self.partes.append(self._filtrar_tag(tag, attrs))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        self.partes.append(self._filtrar_tag(tag, attrs))

    def handle_endtag(self, tag: str) -> None:
        self.partes.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        self.partes.append(data)

    def handle_entityref(self, name: str) -> None:
        self.partes.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self.partes.append(f"&#{name};")

    def handle_comment(self, data: str) -> None:
        self.partes.append(f"<!--{data}-->")

    def handle_decl(self, decl: str) -> None:
        self.partes.append(f"<!{decl}>")

    def handle_pi(self, data: str) -> None:
        self.partes.append(f"<?{data}>")

    def unknown_decl(self, data: str) -> None:
        self.partes.append(f"<![{data}]>")


def filtrar_enlaces_compartir_html(html: str, url_base: str) -> tuple[str, int]:
    """Quita href sociales preservando scripts, JSON-LD, atributos y espacios originales."""
    contenido = str(html or "")
    if not contenido:
        return contenido, 0
    contenido_lower = contenido.lower()
    if not any(dominio in contenido_lower for dominio in _DOMINIOS_COMPARTIR_BLOQUEADOS):
        return contenido, 0

    filtrador = _FiltradorHrefCompartir(url_base)
    try:
        filtrador.feed(contenido)
        filtrador.close()
    except Exception:
        return contenido, 0

    if not filtrador.filtrados:
        return contenido, 0
    return "".join(filtrador.partes), filtrador.filtrados
