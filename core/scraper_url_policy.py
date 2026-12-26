from __future__ import annotations

from typing import Optional
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup


# Hosts usados como botones de compartir, redes sociales o páginas de salto.
# No son destinos de catálogo y no deben entrar en la frontera de rastreo.
_DOMINIOS_COMPARTIR_BLOQUEADOS = frozenset({
    "whatsapp.com",
    "wa.me",
    "facebook.com",
    "fb.me",
    "instagram.com",
    "threads.net",
    "threads.com",
    "whatsappbusiness.com",
    "tiktok.com",
    "youtube.com",
    "youtu.be",
    "twitter.com",
    "x.com",
    "pinterest.com",
    "linkedin.com",
    "telegram.me",
    "t.me",
})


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


def filtrar_enlaces_compartir_html(html: str, url_base: str) -> tuple[str, int]:
    """Quita href sociales de HTML antes de que el scraper los agregue a su cola.

    Solo analiza HTML que contiene alguna firma de los dominios bloqueados. Conserva
    intactos los enlaces relativos y los destinos del propio comercio.
    """
    contenido = str(html or "")
    if not contenido:
        return contenido, 0

    contenido_lower = contenido.lower()
    if not any(dominio in contenido_lower for dominio in _DOMINIOS_COMPARTIR_BLOQUEADOS):
        return contenido, 0

    soup = BeautifulSoup(contenido, "html.parser")
    filtrados = 0
    for anchor in soup.find_all("a", href=True):
        href = str(anchor.get("href") or "").strip()
        if not href:
            continue
        destino = urljoin(str(url_base or ""), href)
        if dominio_compartir_bloqueado(destino):
            del anchor["href"]
            filtrados += 1

    return (str(soup), filtrados) if filtrados else (contenido, 0)
