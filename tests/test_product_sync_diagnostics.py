import os
import sqlite3
import tempfile
import unittest

from core.diagnostico_scrapers import _contar_db


class ProductSyncDiagnosticTests(unittest.TestCase):
    def test_catalog_confirmation_is_not_inferred_from_legacy_sync_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "datos_tienda.db")
            conn = sqlite3.connect(path)
            conn.execute("""
                CREATE TABLE productos (
                    ean TEXT, sincronizado_supabase INTEGER
                )
            """)
            conn.executemany(
                "INSERT INTO productos VALUES (?, ?)",
                [
                    ("4006381333931", 1),
                    ("5901234123457", 1),
                    ("7790000000001", 1),
                    ("7790000000002", 0),
                ],
            )
            conn.execute("""
                CREATE TABLE auditoria_productos_sync (
                    rowid_producto INTEGER PRIMARY KEY,
                    ean TEXT,
                    estado_catalogo TEXT,
                    estado_observacion TEXT,
                    motivos_json TEXT,
                    actualizado_en TEXT
                )
            """)
            conn.executemany(
                "INSERT INTO auditoria_productos_sync VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (1, "4006381333931", "NUEVO", "SINCRONIZADA", "[]", "now"),
                    (2, "5901234123457", "RECHAZADO_CALIDAD", "RECHAZADA_CALIDAD", "[]", "now"),
                    (3, "7790000000001", "LEGACY_PROCESADO_SIN_DETALLE", "LEGACY_SIN_DETALLE", "[]", "now"),
                    (4, "7790000000002", "ERROR_SYNC", "PENDIENTE", "[]", "now"),
                ],
            )
            conn.execute("""
                CREATE TABLE observaciones_mercado_pendientes (
                    ean TEXT, mercado TEXT, dominio_origen TEXT,
                    payload_json TEXT, estado TEXT, actualizado_en TEXT
                )
            """)
            conn.executemany(
                "INSERT INTO observaciones_mercado_pendientes VALUES (?, ?, ?, ?, ?, ?)",
                [
                    ("4006381333931", "AR", "tienda.com.ar", "{}", "SINCRONIZADA", "now"),
                    ("7790000000002", "AR", "tienda.com.ar", "{}", "PENDIENTE", "now"),
                ],
            )
            conn.execute("CREATE TABLE urls_visitadas (url TEXT)")
            conn.executemany(
                "INSERT INTO urls_visitadas VALUES (?)",
                [(f"https://tienda.com.ar/p/{i}",) for i in range(9)],
            )
            conn.commit()
            conn.close()

            resultado = _contar_db(path)

            self.assertEqual(resultado["productos"], 4)
            self.assertEqual(resultado["filas_clasificadas_sync"], 3)
            self.assertEqual(resultado["pendientes_clasificacion_sync"], 1)
            self.assertEqual(resultado["catalogo"]["nuevos_confirmados"], 1)
            self.assertEqual(resultado["catalogo"]["confirmados"], 1)
            self.assertEqual(resultado["catalogo"]["rechazados_calidad"], 1)
            self.assertEqual(resultado["catalogo"]["legacy_sin_detalle"], 1)
            self.assertEqual(resultado["catalogo"]["errores_sync"], 1)
            self.assertEqual(resultado["observaciones"]["sincronizadas"], 1)
            self.assertEqual(resultado["observaciones"]["pendientes"], 1)
            self.assertEqual(resultado["urls_visitadas"], 9)


if __name__ == "__main__":
    unittest.main()
