import os
import tempfile
import unittest
from unittest.mock import patch

from core import supabase_sync


class GlobalSyncScopeTests(unittest.TestCase):
    def test_global_sweep_marks_each_database_sync_scope(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = os.path.join(directory, "datos_tienda.db")
            with open(db_path, "wb") as file:
                file.write(b"sqlite-placeholder")

            with (
                patch.object(supabase_sync, "OUT_DIR", directory),
                patch("core.procesos.construir_mapa_slug_a_dominio", return_value={"tienda": "tienda.example.com.ar"}),
                patch("core.procesos.obtener_scrapers_activos", return_value={}),
                patch(
                    "core.procesos.slug_dominio",
                    side_effect=lambda value: "tienda",
                ),
                patch.object(supabase_sync, "sincronizar_db_sqlite_a_supabase", return_value=0) as sync_db,
                patch.object(supabase_sync, "exportar_observaciones_mercado_pendientes"),
            ):
                supabase_sync.sincronizar_todas_las_dbs()

        sync_db.assert_called_once()
        self.assertEqual(sync_db.call_args.kwargs["sync_scope"], "global_sweep")


if __name__ == "__main__":
    unittest.main()
