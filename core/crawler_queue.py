from __future__ import annotations

from collections import deque
from typing import Deque, Iterable, Optional


class ColaURLsDeduplicada:
    """Cola priorizada con deduplicación de URLs visitadas y pendientes.

    Las URLs deben llegar normalizadas y absolutas. El conjunto `visitadas`
    se comparte con el scraper para que las nuevas URLs no repitan trabajo
    entre páginas ni entre ejecuciones restauradas desde SQLite.
    """

    def __init__(
        self,
        visitadas: Optional[set[str]] = None,
        max_pendientes: int = 10_000,
        iniciales: Optional[Iterable[str]] = None,
    ) -> None:
        self.visitadas = visitadas if visitadas is not None else set()
        try:
            limite = int(max_pendientes)
        except (TypeError, ValueError):
            limite = 10_000
        self.max_pendientes = max(1, min(limite, 50_000))
        self._cola: Deque[str] = deque()
        self._pendientes: set[str] = set()
        self.duplicadas = 0
        self.descartadas_por_limite = 0
        for url in iniciales or ():
            self.append(url)

    @staticmethod
    def _normalizar_clave(url: object) -> str:
        return str(url or "").strip()

    def _agregar(self, url: object, prioridad: bool) -> bool:
        clave = self._normalizar_clave(url)
        if not clave:
            return False
        if clave in self.visitadas or clave in self._pendientes:
            self.duplicadas += 1
            return False
        if len(self._cola) >= self.max_pendientes:
            self.descartadas_por_limite += 1
            return False

        self._pendientes.add(clave)
        if prioridad:
            self._cola.appendleft(clave)
        else:
            self._cola.append(clave)
        return True

    def append(self, url: object) -> bool:
        """Agrega al final (descubrimientos, sitemap y paginación)."""
        return self._agregar(url, prioridad=False)

    def appendleft(self, url: object) -> bool:
        """Agrega al frente (URLs de muestra prioritarias)."""
        return self._agregar(url, prioridad=True)

    def popleft(self) -> str:
        url = self._cola.popleft()
        self._pendientes.discard(url)
        return url

    def __len__(self) -> int:
        return len(self._cola)

    def __bool__(self) -> bool:
        return bool(self._cola)

    def __iter__(self):
        return iter(self._cola)

    @property
    def pendientes(self) -> frozenset[str]:
        return frozenset(self._pendientes)

    def metricas(self) -> dict[str, int]:
        return {
            "en_cola": len(self._cola),
            "duplicadas": self.duplicadas,
            "descartadas_por_limite": self.descartadas_por_limite,
            "max_pendientes": self.max_pendientes,
        }

def cargar_urls_visitadas(filas: Iterable[object]) -> set[str]:
    """Convierte filas SQLite (tuplas) a un set de URLs string normalizadas."""
    resultado: set[str] = set()
    for fila in filas:
        if isinstance(fila, dict):
            valor = fila.get("url")
        elif isinstance(fila, (tuple, list)):
            valor = fila[0] if fila else None
        else:
            valor = fila
        url = str(valor or "").strip()
        if url:
            resultado.add(url)
    return resultado
