import json
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from core import supabase_sync


class GlobalSyncScopeTests(unittest.TestCase):
    def test_global_sweep_marks_scope_and_skips_orphan_test_databases(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = os.path.join(directory, "datos_tienda.db")
            orphan_db_path = os.path.join(directory, "datos_gemini.db")
            for path in (db_path, orphan_db_path):
                with open(path, "wb") as file:
                    file.write(b"sqlite-placeholder")

            with open(os.path.join(directory, "scraper_tienda.py"), "w", encoding="utf-8") as file:
                file.write('BASE_URL = "https://tienda.example.com.ar/"\\n')

            with (
                patch.object(supabase_sync, "OUT_DIR", directory),
                patch(
                    "core.procesos.construir_mapa_slug_a_dominio",
                    return_value={
                        "tienda": "tienda.example.com.ar",
                        # Incluso una entrada heredada para un DB de test no
                        # lo autoriza si no existe scraper_gemini.py.
                        "gemini": "tienda.example.com.ar",
                    },
                ),
                patch("core.procesos.obtener_scrapers_activos", return_value={}),
                patch.object(supabase_sync, "sincronizar_db_sqlite_a_supabase", return_value=0) as sync_db,
                patch.object(supabase_sync, "exportar_observaciones_mercado_pendientes"),
            ):
                supabase_sync.sincronizar_todas_las_dbs()

            sync_db.assert_called_once()
            self.assertEqual(sync_db.call_args.args[0], db_path)
            self.assertEqual(sync_db.call_args.kwargs["sync_scope"], "global_sweep")

    def test_market_observation_export_skips_orphan_test_databases(self):
        with tempfile.TemporaryDirectory() as directory:
            good_db = os.path.join(directory, "datos_tienda.db")
            orphan_db = os.path.join(directory, "datos_quality.db")

            for path, ean in ((good_db, "7791234500001"), (orphan_db, "7791234500002")):
                conn = sqlite3.connect(path)
                conn.execute("CREATE TABLE productos (ean TEXT)")
                supabase_sync._asegurar_columna_sync(conn)
                conn.execute(
                    """
                    INSERT INTO observaciones_mercado_pendientes
                        (ean, mercado, dominio_origen, payload_json, estado, actualizado_en)
                    VALUES (?, 'AR', 'tienda.example.com.ar', ?, 'PENDIENTE', '2026-12-28')
                    """,
                    (ean, json.dumps({"ean": ean, "mercado": "AR"})),
                )
                conn.commit()
                conn.close()

            with open(os.path.join(directory, "scraper_tienda.py"), "w", encoding="utf-8") as file:
                file.write('BASE_URL = "https://tienda.example.com.ar/"\\n')

            with patch(
                "core.procesos.construir_mapa_slug_a_dominio",
                return_value={"tienda": "tienda.example.com.ar", "quality": "quality.example.com.ar"},
            ):
                output = supabase_sync.exportar_observaciones_mercado_pendientes(
                    directory,
                    mapa_slugs={"tienda": "tienda.example.com.ar", "quality": "quality.example.com.ar"},
                )

            with open(output, "r", encoding="utf-8") as file:
                rows = [json.loads(line) for line in file if line.strip()]

            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["observacion"]["ean"], "7791234500001")


if __name__ == "__main__":
    unittest.main()
