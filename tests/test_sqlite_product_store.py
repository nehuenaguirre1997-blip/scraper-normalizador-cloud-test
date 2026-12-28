import os
import sqlite3
import tempfile
import unittest

from core.sqlite_product_store import AlmacenProductosSQLite
from core.scraper_telemetria import contar_cambios_producto_attempt
from generador.sintetizador import REGLAS_SCRAPER_PROMPT
from generador.validador import (
    requiere_regeneracion_por_contrato_sqlite,
    validar_scraper_en_vivo,
    verificar_almacen_productos_sqlite,
    verificar_validador_ean_gs1_compartido,
    verificar_contrato_completo_scraper,
    verificar_soporte_paginacion,
)
from supervisor.reparador import (
    REGLAS_REPARACION_SCRAPER_PROMPT,
    _validar_seguridad,
)


def producto(**overrides):
    item = {
        "ean": "4006381333931",
        "nombre": "Set de arte Kurecolor",
        "marca": "Kurecolor",
        "cat1": "ARTISTICA",
        "cat2": "LAPICES Y MARCADORES ARTISTICOS",
        "precio": 1250.50,
        "url": "https://tienda.example.com.ar/producto/set-arte",
        "scraped_at": "2026-12-27T12:00:00+00:00",
    }
    item.update(overrides)
    return item


def nueva_conexion(con_sync=True):
    conn = sqlite3.connect(":memory:")
conn.execute("CREATE TABLE productos (ean TEXT PRIMARY KEY, nombre TEXT, marca TEXT, cat1 TEXT, cat2 TEXT, precio REAL, url TEXT, scraped_at TEXT)")
    sync = ", sincronizado_supabase INTEGER NOT NULL DEFAULT 0" if con_sync else ""
    conn.execute(
        f"""
        CREATE TABLE productos (
            ean TEXT PRIMARY KEY,
            nombre TEXT,
            marca TEXT,
            cat1 TEXT,
            cat2 TEXT,
            precio REAL,
            url TEXT,
            scraped_at TEXT
            {sync}
        )
        """
    )
    return conn


class SharedGs1ValidatorAstContractTests(unittest.TestCase):
    def test_accepts_wrapper_that_delegates_to_shared_gs1_helper(self):
        source = """
from core.validacion_producto import validar_ean_gs1
def validar_ean(ean):
    return validar_ean_gs1(str(ean or '').strip())
"""
        self.assertEqual(verificar_validador_ean_gs1_compartido(source), (True, "OK"))

    def test_rejects_handwritten_checksum_implementation(self):
        source = """
def validar_ean(ean):
    digits = list(map(int, ean))
    check = digits.pop()
    digits.reverse()
    total = sum(d if i % 2 == 0 else d * 3 for i, d in enumerate(digits))
    return (10 - total % 10) % 10 == check
"""
        ok, message = verificar_validador_ean_gs1_compartido(source)
        self.assertFalse(ok)
        self.assertIn("EAN_GS1_SHARED_VALIDATOR_REQUIRED", message)

class AlmacenProductosSQLiteTests(unittest.TestCase):
    def test_new_ean_is_inserted_once_and_marked_for_sync(self):
        conn = nueva_conexion()
        try:
            almacen = AlmacenProductosSQLite(conn)
            self.assertEqual(almacen.guardar(producto()), "INSERTED")
            conn.commit()
            row = conn.execute(
                "SELECT rowid, ean, sincronizado_supabase FROM productos"
            ).fetchone()
            self.assertEqual(row[1], "4006381333931")
            self.assertEqual(row[2], 0)
            self.assertEqual(almacen.guardar(producto()), "UNCHANGED")
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM productos").fetchone()[0],
                1,
            )
        finally:
            conn.close()

    def test_changed_existing_ean_updates_in_place_and_resets_sync_flag(self):
        conn = nueva_conexion()
        try:
            almacen = AlmacenProductosSQLite(conn)
            self.assertEqual(almacen.guardar(producto()), "INSERTED")
            conn.commit()
            before = conn.execute(
                "SELECT rowid FROM productos WHERE ean = ?",
                ("4006381333931",),
            ).fetchone()[0]
            conn.execute(
                "UPDATE productos SET sincronizado_supabase = 1 WHERE ean = ?",
                ("4006381333931",),
            )
            conn.commit()

            self.assertEqual(
                almacen.guardar(producto(precio=1399.90)),
                "UPDATED",
            )
            conn.commit()
            after, price, sync_flag = conn.execute(
                "SELECT rowid, precio, sincronizado_supabase "
                "FROM productos WHERE ean = ?",
                ("4006381333931",),
            ).fetchone()
            self.assertEqual(after, before)
            self.assertAlmostEqual(price, 1399.90)
            self.assertEqual(sync_flag, 0)
        finally:
            conn.close()

    def test_unchanged_existing_ean_preserves_rowid_and_sync_flag(self):
        conn = nueva_conexion()
        try:
            almacen = AlmacenProductosSQLite(conn)
            almacen.guardar(producto())
            conn.commit()
            rowid_before = conn.execute(
                "SELECT rowid FROM productos WHERE ean = ?",
                ("4006381333931",),
            ).fetchone()[0]
            conn.execute(
                "UPDATE productos SET sincronizado_supabase = 1 WHERE ean = ?",
                ("4006381333931",),
            )
            conn.commit()

            self.assertEqual(
                almacen.guardar(producto(scraped_at="2026-12-27T13:00:00+00:00")),
                "UNCHANGED",
            )
            conn.commit()
            rowid_after, sync_flag = conn.execute(
                "SELECT rowid, sincronizado_supabase FROM productos WHERE ean = ?",
                ("4006381333931",),
            ).fetchone()
            self.assertEqual(rowid_after, rowid_before)
            self.assertEqual(sync_flag, 1)
        finally:
            conn.close()

    def test_missing_optional_fields_do_not_erase_existing_price_or_url(self):
        conn = nueva_conexion()
        try:
            almacen = AlmacenProductosSQLite(conn)
            almacen.guardar(producto())
            conn.commit()
            conn.execute(
                "UPDATE productos SET sincronizado_supabase = 1 WHERE ean = ?",
                ("4006381333931",),
            )
            conn.commit()

            self.assertEqual(
                almacen.guardar(producto(
                    precio=None,
                    url="",
                    nombre="Set de arte Kurecolor edición nueva",
                )),
                "UPDATED",
            )
            conn.commit()
            price, url, sync_flag = conn.execute(
                "SELECT precio, url, sincronizado_supabase FROM productos "
                "WHERE ean = ?",
                ("4006381333931",),
            ).fetchone()
            self.assertAlmostEqual(price, 1250.50)
            self.assertEqual(url, "https://tienda.example.com.ar/producto/set-arte")
            self.assertEqual(sync_flag, 0)
        finally:
            conn.close()

    def test_attempt_change_ledger_counts_inserts_and_updates_without_rowid_replacement(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "datos_store.db")
            conn = sqlite3.connect(db)
            conn.execute(
                """
                CREATE TABLE productos (
                    ean TEXT PRIMARY KEY,
                    nombre TEXT,
                    marca TEXT,
                    cat1 TEXT,
                    cat2 TEXT,
                    precio REAL,
                    url TEXT,
                    scraped_at TEXT,
                    sincronizado_supabase INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            existing = producto()
            existing_unchanged = producto(
                ean="5901234123457",
                nombre="Set de arte ya existente",
            )
            for item in (existing, existing_unchanged):
                conn.execute(
                    """
                    INSERT INTO productos
                        (ean,nombre,marca,cat1,cat2,precio,url,scraped_at,sincronizado_supabase)
                    VALUES (?,?,?,?,?,?,?,?,1)
                    """,
                    tuple(item[key] for key in (
                        "ean", "nombre", "marca", "cat1", "cat2",
                        "precio", "url", "scraped_at",
                    )),
                )
            conn.commit()
            rowid_before = conn.execute(
                "SELECT rowid FROM productos WHERE ean = ?",
                (existing["ean"],),
            ).fetchone()[0]

            almacen = AlmacenProductosSQLite(conn, attempt_id="attempt-ledger-01")
            self.assertEqual(
                almacen.guardar(producto(precio=1499.90)),
                "UPDATED",
            )
            self.assertEqual(
                almacen.guardar(existing_unchanged),
                "UNCHANGED",
            )
            nuevo = producto(ean="9780306406157", nombre="Libro nuevo ISBN")
            self.assertEqual(almacen.guardar(nuevo), "INSERTED")
            self.assertEqual(
                almacen.guardar(producto(
                    ean="9780306406157",
                    nombre="Libro nuevo ISBN actualizado",
                )),
                "UPDATED",
            )
            conn.commit()

            rowid_after = conn.execute(
                "SELECT rowid FROM productos WHERE ean = ?",
                (existing["ean"],),
            ).fetchone()[0]
            self.assertEqual(rowid_after, rowid_before)
            changes = conn.execute(
                """
                SELECT ean, operation
                FROM scraper_product_changes
                WHERE attempt_id = ?
                ORDER BY ean
                """,
                ("attempt-ledger-01",),
            ).fetchall()
            self.assertEqual(len(changes), 3)
            self.assertEqual(
                {ean: operation for ean, operation in changes},
                {
                    "4006381333931": "UPDATED",
                    "5901234123457": "UNCHANGED",
                    "9780306406157": "INSERTED",
                },
            )
            resumen = contar_cambios_producto_attempt(db, "attempt-ledger-01")
            self.assertEqual(
                resumen,
                {
                    "tracked": True,
                    "rows": 2,
                    "observed": 3,
                    "inserted": 1,
                    "updated": 1,
                    "unchanged": 1,
                },
            )
            conn.close()

    def test_legacy_database_gets_sync_column_without_replacing_rows(self):
        conn = nueva_conexion(con_sync=False)
        try:
            conn.execute(
                """
                INSERT INTO productos
                    (ean, nombre, marca, cat1, cat2, precio, url, scraped_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "4006381333931",
                    "Set de arte Kurecolor",
                    "Kurecolor",
                    "ARTISTICA",
                    "LAPICES Y MARCADORES ARTISTICOS",
                    1250.50,
                    "https://tienda.example.com.ar/producto/set-arte",
                    "2026-12-27T12:00:00+00:00",
                ),
            )
            conn.commit()
            rowid_before = conn.execute(
                "SELECT rowid FROM productos"
            ).fetchone()[0]

            almacen = AlmacenProductosSQLite(conn)
            self.assertEqual(
                almacen.guardar(producto(precio=1299.90)),
                "UPDATED",
            )
            conn.commit()
            rowid_after, sync_flag = conn.execute(
                "SELECT rowid, sincronizado_supabase FROM productos"
            ).fetchone()
            self.assertEqual(rowid_after, rowid_before)
            self.assertEqual(sync_flag, 0)
        finally:
            conn.close()

    def test_incomplete_product_is_rejected_before_sql_write(self):
        conn = nueva_conexion()
        try:
            almacen = AlmacenProductosSQLite(conn)
            with self.assertRaisesRegex(ValueError, "marca"):
                almacen.guardar(producto(marca=""))
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM productos").fetchone()[0],
                0,
            )
        finally:
            conn.close()

    def test_contract_wrapper_and_live_retest_reject_missing_shared_store(self):
        source = """
from core.crawler_queue import ColaURLsDeduplicada, cargar_urls_visitadas

def extraer_producto(url, html):
    return None

cursor = None
visitadas = cargar_urls_visitadas(
    cursor.execute("SELECT url FROM urls_visitadas").fetchall()
)
cola = ColaURLsDeduplicada(visitadas=visitadas, max_pendientes=100)

def sembrar(cola, url):
    cola.appendleft(url)
    cola.append(url)
    return cola.popleft()

page = 1
"""
        with tempfile.TemporaryDirectory() as tmp:
            script = os.path.join(tmp, "scraper_sin_store.py")
            with open(script, "w", encoding="utf-8") as archivo:
                archivo.write(source)

            # La cola cumple el contrato histórico, pero falta el almacén común.
            ok, mensaje = verificar_soporte_paginacion(script)
            self.assertFalse(ok)
            self.assertIn("SQLITE_STORE_IMPORT_REQUIRED", mensaje)

            ok_live, mensaje_live, productos, logs, duracion = validar_scraper_en_vivo(
                script,
                "tienda",
                "https://store.example.com.ar/producto/uno",
                "<html></html>",
            )
            self.assertFalse(ok_live)
            self.assertIn("SQLITE_STORE_IMPORT_REQUIRED", mensaje_live)
            self.assertEqual(productos, [])
            self.assertEqual(logs, "")
            self.assertEqual(duracion, 0)

    def test_ast_gate_accepts_shared_store_and_save_call(self):
        source = """
import sqlite3
from core.sqlite_product_store import AlmacenProductosSQLite
conn = sqlite3.connect(":memory:")
conn.execute("CREATE TABLE productos (ean TEXT PRIMARY KEY, nombre TEXT, marca TEXT, cat1 TEXT, cat2 TEXT, precio REAL, url TEXT, scraped_at TEXT)")
almacen_productos = AlmacenProductosSQLite(conn)
while True:
    almacen_productos.guardar(item)
    conn.commit()
"""
        self.assertEqual(verificar_almacen_productos_sqlite(source), (True, "OK"))

    def test_ast_gate_rejects_missing_products_table_before_store_initialization(self):
        source = """
import sqlite3
from core.sqlite_product_store import AlmacenProductosSQLite
conn = sqlite3.connect(":memory:")
almacen_productos = AlmacenProductosSQLite(conn)
while True:
    almacen_productos.guardar(item)
    conn.commit()
"""
        ok, mensaje = verificar_almacen_productos_sqlite(source)
        self.assertFalse(ok)
        self.assertIn("SQLITE_PRODUCTS_SCHEMA_REQUIRED", mensaje)

    def test_ast_gate_rejects_products_table_created_after_store_initialization(self):
        source = """
import sqlite3
from core.sqlite_product_store import AlmacenProductosSQLite
conn = sqlite3.connect(":memory:")
almacen_productos = AlmacenProductosSQLite(conn)
conn.execute("CREATE TABLE productos (ean TEXT PRIMARY KEY, nombre TEXT, marca TEXT, cat1 TEXT, cat2 TEXT, precio REAL, url TEXT, scraped_at TEXT)")
while True:
    almacen_productos.guardar(item)
    conn.commit()
"""
        ok, mensaje = verificar_almacen_productos_sqlite(source)
        self.assertFalse(ok)
        self.assertIn("SQLITE_PRODUCTS_SCHEMA_REQUIRED", mensaje)

    def test_ast_gate_rejects_commit_deferred_until_after_url_loop(self):
        source = """
import sqlite3
from core.sqlite_product_store import AlmacenProductosSQLite
conn = sqlite3.connect(":memory:")
conn.execute("CREATE TABLE productos (ean TEXT PRIMARY KEY, nombre TEXT, marca TEXT, cat1 TEXT, cat2 TEXT, precio REAL, url TEXT, scraped_at TEXT)")
almacen_productos = AlmacenProductosSQLite(conn)
while True:
    almacen_productos.guardar(item)
conn.commit()
"""
        ok, mensaje = verificar_almacen_productos_sqlite(source)
        self.assertFalse(ok)
        self.assertIn("SQLITE_COMMIT_REQUIRED", mensaje)

    def test_ast_gate_rejects_missing_store_import(self):
        source = """
almacen_productos = object()
almacen_productos.guardar(item)
"""
        ok, mensaje = verificar_almacen_productos_sqlite(source)
        self.assertFalse(ok)
        self.assertIn("SQLITE_STORE_IMPORT_REQUIRED", mensaje)

    def test_ast_gate_rejects_direct_replace_even_if_store_is_imported(self):
        source = '''
import sqlite3
from core.sqlite_product_store import AlmacenProductosSQLite
conn = sqlite3.connect(":memory:")
conn.execute("CREATE TABLE productos (ean TEXT PRIMARY KEY, nombre TEXT, marca TEXT, cat1 TEXT, cat2 TEXT, precio REAL, url TEXT, scraped_at TEXT)")
almacen_productos = AlmacenProductosSQLite(conn)
while True:
    almacen_productos.guardar(item)
    conn.commit()
cursor.execute("INSERT OR REPLACE INTO productos (ean) VALUES (?)", (item["ean"],))
'''
        ok, mensaje = verificar_almacen_productos_sqlite(source)
        self.assertFalse(ok)
        self.assertIn("SQLITE_DIRECT_PRODUCT_WRITE", mensaje)

    def test_ast_gate_rejects_direct_executescript_write(self):
        source = '''
import sqlite3
from core.sqlite_product_store import AlmacenProductosSQLite
conn = sqlite3.connect(":memory:")
conn.execute("CREATE TABLE productos (ean TEXT PRIMARY KEY, nombre TEXT, marca TEXT, cat1 TEXT, cat2 TEXT, precio REAL, url TEXT, scraped_at TEXT)")
almacen_productos = AlmacenProductosSQLite(conn)
while True:
    almacen_productos.guardar(item)
    conn.commit()
conn.executescript("""
    DELETE FROM productos WHERE ean = '7791234567890';
""")
'''
        ok, mensaje = verificar_almacen_productos_sqlite(source)
        self.assertFalse(ok)
        self.assertIn("SQLITE_DIRECT_PRODUCT_WRITE", mensaje)

    def test_guardian_retest_contract_failure_requests_full_regeneration(self):
        for mensaje in (
            "SQLITE_STORE_IMPORT_REQUIRED: falta helper",
            "SQLITE_STORE_INSTANCE_REQUIRED: falta instancia",
            "SQLITE_STORE_SAVE_REQUIRED: falta guardar",
            "SQLITE_COMMIT_REQUIRED: falta commit",
            "SQLITE_PRODUCTS_SCHEMA_REQUIRED: falta CREATE TABLE productos",
            "EAN_GS1_SHARED_VALIDATOR_REQUIRED: checksum local incorrecto",
            "SQLITE_DIRECT_PRODUCT_WRITE: escritura directa",
            "SQLITE_STORE_AST_ERROR: syntax",
        ):
            with self.subTest(mensaje=mensaje):
                self.assertTrue(requiere_regeneracion_por_contrato_sqlite(mensaje))

    def test_guardian_retest_product_quality_failure_keeps_normal_repair_path(self):
        self.assertFalse(
            requiere_regeneracion_por_contrato_sqlite(
                "PRODUCT_QUALITY_REJECTED: marca genérica"
            )
        )
        self.assertFalse(
            requiere_regeneracion_por_contrato_sqlite(
                "NO_PRIORITY_QUEUE: falta appendleft"
            )
        )

    def test_prompt_requires_in_place_product_storage(self):
        self.assertIn("AlmacenProductosSQLite", REGLAS_SCRAPER_PROMPT)
        self.assertIn("CREATE TABLE productos", REGLAS_SCRAPER_PROMPT)
        self.assertIn("INSERTED", REGLAS_SCRAPER_PROMPT)
        self.assertIn("UPDATED", REGLAS_SCRAPER_PROMPT)
        self.assertIn("INSERT OR REPLACE INTO productos", REGLAS_SCRAPER_PROMPT)
        self.assertIn("sincronizado_supabase", REGLAS_SCRAPER_PROMPT)
        self.assertIn("conn.commit()", REGLAS_SCRAPER_PROMPT)
        self.assertIn("conn.commit()", REGLAS_REPARACION_SCRAPER_PROMPT)
        self.assertIn("validar_ean_gs1", REGLAS_SCRAPER_PROMPT)
        self.assertIn("validar_ean_gs1", REGLAS_REPARACION_SCRAPER_PROMPT)



class RepairContractAlignmentTests(unittest.TestCase):
    def _scraper_source(self, include_store: bool) -> str:
        store_block = ""
        if include_store:
            store_block = (
                "from core.sqlite_product_store import AlmacenProductosSQLite\n"
                "almacen_productos = AlmacenProductosSQLite(conn)\n"
            )
        save_block = (
            "        almacen_productos.guardar(item)\n"
            "        conn.commit()\n"
        ) if include_store else ""
        source = (
            "import argparse\n"
            "import sqlite3\n"
            "from core.crawler_queue import ColaURLsDeduplicada, cargar_urls_visitadas\n"
            "from core.validacion_producto import validar_ean_gs1\n"
            "def validar_ean(ean):\n"
            "    return validar_ean_gs1(str(ean or '').strip())\n"
            "conn = sqlite3.connect(':memory:')\n"
            "conn.execute('CREATE TABLE productos (ean TEXT PRIMARY KEY, nombre TEXT, marca TEXT, cat1 TEXT, cat2 TEXT, precio REAL, url TEXT, scraped_at TEXT)')\n"
            "conn.execute('CREATE TABLE urls_visitadas (url TEXT PRIMARY KEY)')\n"
            "cursor = conn.cursor()\n"
            "visitadas_set = cargar_urls_visitadas(cursor.execute('SELECT url FROM urls_visitadas').fetchall())\n"
            "cola = ColaURLsDeduplicada(visitadas=visitadas_set, max_pendientes=100)\n"
            "cola.appendleft('https://tienda.example/producto/muestra')\n"
            "cola.append('https://tienda.example/page/2')\n"
            "parser = argparse.ArgumentParser()\n"
            "parser.add_argument('--db', default='datos.db')\n"
            "parser.add_argument('--max-productos', type=int, default=0)\n"
            "def extraer_producto(url, html):\n"
            "    return None\n"
            "{STORE_BLOCK}"
            "def recorrer():\n"
            "    page = 2\n"
            "    while cola:\n"
            "        url_actual = cola.popleft()\n"
            "{SAVE_BLOCK}"
        )
        return source.replace("{STORE_BLOCK}", store_block).replace("{SAVE_BLOCK}", save_block)

    def test_repair_gate_rejects_priority_queue_without_shared_sqlite_store(self):
        source = self._scraper_source(include_store=False)
        ok, message = _validar_seguridad(
            "scrapers_generados/scraper_test.py",
            source,
        )
        self.assertFalse(ok)
        self.assertIn("SQLITE_STORE_IMPORT_REQUIRED", message)

    def test_repair_gate_accepts_scraper_with_both_shared_contracts(self):
        source = self._scraper_source(include_store=True)
        ok, message = _validar_seguridad(
            "scrapers_generados/scraper_test.py",
            source,
        )
        self.assertTrue(ok, message)

    def test_repair_prompt_requires_same_queue_and_sqlite_store_contract(self):
        self.assertIn("ColaURLsDeduplicada", REGLAS_REPARACION_SCRAPER_PROMPT)
        self.assertIn("cargar_urls_visitadas", REGLAS_REPARACION_SCRAPER_PROMPT)
        self.assertIn("popleft()", REGLAS_REPARACION_SCRAPER_PROMPT)
        self.assertIn("AlmacenProductosSQLite", REGLAS_REPARACION_SCRAPER_PROMPT)
        self.assertIn("almacen_productos.guardar(item)", REGLAS_REPARACION_SCRAPER_PROMPT)
        self.assertIn("INSERT OR REPLACE", REGLAS_REPARACION_SCRAPER_PROMPT)
        self.assertIn("validar_ean_gs1", REGLAS_REPARACION_SCRAPER_PROMPT)

    def test_contract_helper_rejects_queue_compliant_code_without_store(self):
        source = self._scraper_source(include_store=False)
        ok, message = verificar_contrato_completo_scraper(source)
        self.assertFalse(ok)
        self.assertIn("SQLITE_STORE_IMPORT_REQUIRED", message)


if __name__ == "__main__":
    unittest.main()
