import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from core import supabase_sync


class SqliteSyncContentionTests(unittest.TestCase):
    def setUp(self):
        self._old_health = {
            key: (list(value) if isinstance(value, list) else value)
            for key, value in supabase_sync._ESTADO_INTEGRACION_SUPABASE.items()
        }

    def tearDown(self):
        supabase_sync._ESTADO_INTEGRACION_SUPABASE.clear()
        supabase_sync._ESTADO_INTEGRACION_SUPABASE.update(self._old_health)

    def test_sync_connection_uses_explicit_busy_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sync.db")
            conn = supabase_sync._conectar_sqlite_sync(path)
            try:
                timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
                self.assertEqual(timeout, 30000)
            finally:
                conn.close()

    def test_clean_shutdown_drains_all_batches_when_rotation_threshold_is_reached(self):
        from types import SimpleNamespace

        tienda = "tienda.example.com.ar"

        class ExistingProductsQuery:
            def __init__(self, client, table_name):
                self.client = client
                self.table_name = table_name
                self.eans = []

            def select(self, *_args, **_kwargs):
                return self

            def in_(self, column, values):
                if column == "ean":
                    self.eans = list(values)
                return self

            def upsert(self, payload, **_kwargs):
                self.client.upserts.append(payload)
                return self

            def execute(self):
                if self.table_name == "productos" and self.eans:
                    return SimpleNamespace(data=[
                        self.client.products[ean]
                        for ean in self.eans
                        if ean in self.client.products
                    ])
                return SimpleNamespace(data=[])

        class ExistingProductsSupabase:
            def __init__(self, products):
                self.products = products
                self.upserts = []

            def table(self, table_name):
                return ExistingProductsQuery(self, table_name)

        products = {}
        rows = []
        for i in range(5):
            ean = f"10000000000{i:02d}"
            url = f"https://{tienda}/producto/{i}"
            products[ean] = {"ean": ean, "precio": 100, "tienda": tienda, "url": url}
            rows.append((
                ean, f"Auriculares Bluetooth Modelo {i}", "Sony",
                "Electrónica", "Audio", 100, url, "2026-12-22T00:00:00Z"
            ))
        fake = ExistingProductsSupabase(products)

        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "datos_tienda.db")
            conn = sqlite3.connect(db_path)
            conn.execute("""
                CREATE TABLE productos (
                    ean TEXT PRIMARY KEY, nombre TEXT, marca TEXT,
                    cat1 TEXT, cat2 TEXT, precio REAL, url TEXT, scraped_at TEXT
                )
            """)
            conn.executemany("INSERT INTO productos VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
            conn.commit()
            conn.close()

            previo = supabase_sync._REPETIDOS_PROPIOS_CONSECUTIVOS.get(tienda, 0)
            supabase_sync._REPETIDOS_PROPIOS_CONSECUTIVOS[tienda] = 0
            try:
                with (
                    patch("core.supabase_sync.obtener_cliente_supabase", return_value=fake),
                    patch("core.supabase_sync.cargar_mapa_mercados", return_value={"schema_version": 1, "dominios": {}}),
                    patch("core.supabase_sync.clasificar_url_o_tienda", return_value={"mercado": "AR", "dominio": tienda}),
                    patch("core.supabase_sync._validar_ean_gs1", side_effect=lambda value: value),
                    patch("core.supabase_sync.validar_producto_ingesta", return_value=(True, [])),
                    patch(
                        "core.supabase_sync.limpiar_campos_secundarios",
                        side_effect=lambda fields, **_kwargs: {
                            "marca": fields["marca"], "cat1": fields["cat1"], "cat2": fields["cat2"]
                        },
                    ),
                    patch("core.supabase_sync._sincronizar_observaciones_pendientes", return_value=0),
                    patch("core.supabase_sync.SUPABASE_BATCH_SIZE", 2),
                    patch("core.supabase_sync._obtener_umbral_repetidos_tienda", return_value=2),
                ):
                    enviados = supabase_sync.sincronizar_db_sqlite_a_supabase(
                        db_path, tienda_origen=tienda, permitir_rotacion=False
                    )
            finally:
                supabase_sync._REPETIDOS_PROPIOS_CONSECUTIVOS[tienda] = previo

            conn = sqlite3.connect(db_path)
            pendientes = conn.execute(
                "SELECT COUNT(*) FROM productos WHERE COALESCE(sincronizado_supabase, 0) = 0"
            ).fetchone()[0]
            conn.close()

            self.assertEqual(enviados, 0)
            self.assertEqual(pendientes, 0)
            self.assertEqual(fake.upserts, [])

    def test_same_database_path_reuses_one_process_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "datos_store.db")
            equivalent = os.path.join(tmp, ".", "datos_store.db")
            self.assertIs(
                supabase_sync._obtener_lock_sync_db(path),
                supabase_sync._obtener_lock_sync_db(equivalent),
            )

    def test_live_scraper_database_is_skipped_by_periodic_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            active_slug = "store_active_com_ar"
            completed_slug = "store_done_com_ar"
            open(os.path.join(tmp, f"datos_{active_slug}.db"), "wb").close()
            open(os.path.join(tmp, f"datos_{completed_slug}.db"), "wb").close()
            with open(os.path.join(tmp, f"scraper_{active_slug}.py"), "w", encoding="utf-8") as file:
                file.write('BASE_URL = "https://store-active.com.ar/"\\n')
            with open(os.path.join(tmp, f"scraper_{completed_slug}.py"), "w", encoding="utf-8") as file:
                file.write('BASE_URL = "https://store-done.com.ar/"\\n')

            with (
                patch.object(supabase_sync, "OUT_DIR", tmp),
                patch(
                    "core.procesos.construir_mapa_slug_a_dominio",
                    return_value={
                        active_slug: "store-active.com.ar",
                        completed_slug: "store-done.com.ar",
                    },
                ),
                patch(
                    "core.procesos.obtener_scrapers_activos",
                    return_value={"store-active.com.ar": 12345},
                ),
                patch.object(supabase_sync, "sincronizar_db_sqlite_a_supabase") as sync_db,
                patch.object(supabase_sync, "exportar_observaciones_mercado_pendientes"),
            ):
                supabase_sync.sincronizar_todas_las_dbs(permitir_rotacion=True)

            self.assertEqual(sync_db.call_count, 1)
            self.assertEqual(sync_db.call_args.args[0], os.path.join(tmp, f"datos_{completed_slug}.db"))

    def test_sqlite_lock_error_is_not_misreported_as_remote_supabase_failure(self):
        supabase_sync._ESTADO_INTEGRACION_SUPABASE.update({
            "error_configuracion": False,
            "error_observaciones": False,
            "error_productos": False,
            "error_estado": False,
            "error_respaldo": False,
            "error_sqlite": False,
            "errores": [],
        })
        supabase_sync._registrar_error_integracion_supabase(
            "error_sqlite", sqlite3.OperationalError("database is locked")
        )
        health = supabase_sync.obtener_estado_integracion_supabase()

        self.assertTrue(health["saludable"])
        self.assertFalse(health["sqlite_saludable"])
        self.assertTrue(health["error_sqlite"])


if __name__ == "__main__":
    unittest.main()
