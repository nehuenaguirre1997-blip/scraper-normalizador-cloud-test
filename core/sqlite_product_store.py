from __future__ import annotations

import math
import os
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping


_REQUIRED_COLUMNS = {
    "ean",
    "nombre",
    "marca",
    "cat1",
    "cat2",
    "precio",
    "url",
    "scraped_at",
}
_SYNC_COLUMN = "sincronizado_supabase"


def _texto(valor: Any) -> str:
    return str(valor or "").strip()


def _precio(valor: Any) -> float | None:
    if valor is None or valor == "":
        return None
    if isinstance(valor, bool):
        raise ValueError("precio no puede ser booleano")
    try:
        numero = float(valor)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"precio no numérico: {valor!r}") from exc
    if not math.isfinite(numero) or numero < 0:
        raise ValueError(f"precio debe ser finito y no negativo: {valor!r}")
    return numero


def _clave_precio(valor: Any) -> Decimal | str | None:
    if valor is None or valor == "":
        return None
    try:
        numero = Decimal(str(valor))
        if numero.is_finite():
            return numero.normalize()
    except (InvalidOperation, TypeError, ValueError):
        pass
    return str(valor).strip()


class AlmacenProductosSQLite:
    """Persiste productos por EAN sin borrar/recrear filas existentes.

    INSERTED: EAN que no existía en la base local.
    UPDATED: EAN existente cuyos campos comerciales cambiaron.
    UNCHANGED: EAN existente sin cambios comerciales; solo se refresca scraped_at.

    Los cambios e inserciones dejan sincronizado_supabase=0. Una fila sin
    cambios conserva su estado de sincronización y su rowid.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        attempt_id: str | None = None,
    ) -> None:
        if not isinstance(conn, sqlite3.Connection):
            raise TypeError("conn debe ser una sqlite3.Connection")
        self.conn = conn
        self.attempt_id = str(
            attempt_id or os.environ.get("SCRAPER_ATTEMPT_ID") or ""
        ).strip()
        self._asegurar_esquema()

    def _asegurar_esquema(self) -> None:
        columnas = self.conn.execute("PRAGMA table_info(productos)").fetchall()
        if not columnas:
            raise RuntimeError("No existe la tabla productos; crearla antes de inicializar el almacén")

        nombres = {str(fila[1]) for fila in columnas}
        faltantes = sorted(_REQUIRED_COLUMNS - nombres)
        if faltantes:
            raise RuntimeError(
                "La tabla productos no cumple el esquema requerido; faltan: "
                + ", ".join(faltantes)
            )

        ean_es_pk = any(str(fila[1]) == "ean" and int(fila[5] or 0) > 0 for fila in columnas)
        if not ean_es_pk:
            raise RuntimeError("La columna productos.ean debe ser PRIMARY KEY")

        if _SYNC_COLUMN not in nombres:
            self.conn.execute(
                "ALTER TABLE productos ADD COLUMN sincronizado_supabase INTEGER NOT NULL DEFAULT 0"
            )
            self.conn.commit()

        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS scraper_product_changes (
                change_id INTEGER PRIMARY KEY AUTOINCREMENT,
                attempt_id TEXT NOT NULL,
                product_rowid INTEGER NOT NULL,
                ean TEXT NOT NULL,
                operation TEXT NOT NULL CHECK (operation IN ('INSERTED', 'UPDATED', 'UNCHANGED')),
                changed_at TEXT NOT NULL,
                UNIQUE (attempt_id, product_rowid)
            )
            """
        )
        self.conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_scraper_product_changes_attempt
            ON scraper_product_changes (attempt_id, operation)
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS scraper_product_change_attempts (
                attempt_id TEXT PRIMARY KEY,
                started_at TEXT NOT NULL
            )
            """
        )
        if self.attempt_id:
            self.conn.execute(
                """
                INSERT OR IGNORE INTO scraper_product_change_attempts
                    (attempt_id, started_at)
                VALUES (?, ?)
                """,
                (self.attempt_id, datetime.now(timezone.utc).isoformat()),
            )
        self.conn.commit()

    def _registrar_cambio(
        self,
        rowid_producto: int,
        ean: str,
        operation: str,
    ) -> None:
        if not self.attempt_id:
            return
        if operation not in {"INSERTED", "UPDATED", "UNCHANGED"}:
            raise ValueError(f"Operación de cambio no válida: {operation}")
        self.conn.execute(
            """
            INSERT INTO scraper_product_changes (
                attempt_id, product_rowid, ean, operation, changed_at
            )
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(attempt_id, product_rowid) DO UPDATE SET
                ean = excluded.ean,
                operation = CASE
                    WHEN scraper_product_changes.operation = 'INSERTED'
                         OR excluded.operation = 'INSERTED'
                    THEN 'INSERTED'
                    WHEN scraper_product_changes.operation = 'UPDATED'
                         OR excluded.operation = 'UPDATED'
                    THEN 'UPDATED'
                    ELSE 'UNCHANGED'
                END,
                changed_at = excluded.changed_at
            """,
            (
                self.attempt_id,
                int(rowid_producto),
                ean,
                operation,
                datetime.now(timezone.utc).isoformat(),
            ),
        )

    @staticmethod
    def _normalizar_producto(producto: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(producto, Mapping):
            raise TypeError("producto debe ser un mapping")

        ean = _texto(producto.get("ean"))
        nombre = _texto(producto.get("nombre"))
        marca = _texto(producto.get("marca"))
        cat1 = _texto(producto.get("cat1"))
        cat2 = _texto(producto.get("cat2"))
        url = _texto(producto.get("url"))
        precio = _precio(producto.get("precio"))
        scraped_at = _texto(producto.get("scraped_at")) or datetime.now(
            timezone.utc
        ).isoformat()

        requeridos = {
            "ean": ean,
            "nombre": nombre,
            "marca": marca,
            "cat1": cat1,
            "cat2": cat2,
        }
        vacios = [campo for campo, valor in requeridos.items() if not valor]
        if vacios:
            raise ValueError("Producto incompleto; campos obligatorios vacíos: " + ", ".join(vacios))

        return {
            "ean": ean,
            "nombre": nombre,
            "marca": marca,
            "cat1": cat1,
            "cat2": cat2,
            "precio": precio,
            "url": url,
            "scraped_at": scraped_at,
        }

    def guardar(self, producto: Mapping[str, Any]) -> str:
        item = self._normalizar_producto(producto)
        previo = self.conn.execute(
            """
            SELECT rowid, nombre, marca, cat1, cat2, precio, url
            FROM productos
            WHERE ean = ?
            """,
            (item["ean"],),
        ).fetchone()

        if previo is None:
            cursor = self.conn.execute(
                """
                INSERT INTO productos (
                    ean, nombre, marca, cat1, cat2, precio, url,
                    scraped_at, sincronizado_supabase
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    item["ean"],
                    item["nombre"],
                    item["marca"],
                    item["cat1"],
                    item["cat2"],
                    item["precio"],
                    item["url"],
                    item["scraped_at"],
                ),
            )
            self._registrar_cambio(int(cursor.lastrowid), item["ean"], "INSERTED")
            return "INSERTED"

        _rowid, nombre, marca, cat1, cat2, precio, url = previo
        # Los campos opcionales ausentes no deben borrar datos ya conocidos.
        precio_nuevo = item["precio"] if item["precio"] is not None else precio
        url_nueva = item["url"] or str(url or "")
        campos_actuales = (nombre, marca, cat1, cat2, precio, url)
        campos_nuevos = (
            item["nombre"],
            item["marca"],
            item["cat1"],
            item["cat2"],
            precio_nuevo,
            url_nueva,
        )
        cambios = (
            str(campos_actuales[0] or "").strip() != campos_nuevos[0]
            or str(campos_actuales[1] or "").strip() != campos_nuevos[1]
            or str(campos_actuales[2] or "").strip() != campos_nuevos[2]
            or str(campos_actuales[3] or "").strip() != campos_nuevos[3]
            or _clave_precio(campos_actuales[4]) != _clave_precio(campos_nuevos[4])
            or str(campos_actuales[5] or "").strip() != campos_nuevos[5]
        )

        if cambios:
            self.conn.execute(
                """
                UPDATE productos
                SET nombre = ?, marca = ?, cat1 = ?, cat2 = ?, precio = ?,
                    url = ?, scraped_at = ?, sincronizado_supabase = 0
                WHERE ean = ?
                """,
                (
                    item["nombre"],
                    item["marca"],
                    item["cat1"],
                    item["cat2"],
                    precio_nuevo,
                    url_nueva,
                    item["scraped_at"],
                    item["ean"],
                ),
            )
            self._registrar_cambio(int(_rowid), item["ean"], "UPDATED")
            return "UPDATED"

        self.conn.execute(
            "UPDATE productos SET scraped_at = ? WHERE ean = ?",
            (item["scraped_at"], item["ean"]),
        )
        self._registrar_cambio(int(_rowid), item["ean"], "UNCHANGED")
        return "UNCHANGED"
