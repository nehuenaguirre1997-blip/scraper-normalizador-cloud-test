from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from core.scraper_telemetria import persistir_resultado_intento_supabase
from core.supabase_sync import _reconciliar_intentos_sync


class FakeAttemptQuery:
    def __init__(self, client):
        self.client = client
        self.filters = {}
        self.pending_update = None
        self.select_mode = False

    def select(self, *_args, **_kwargs):
        self.select_mode = True
        return self

    def eq(self, column, value):
        self.filters[column] = value
        return self

    def in_(self, column, values):
        self.filters[column] = list(values)
        return self

    def update(self, payload):
        self.pending_update = dict(payload)
        return self

    def upsert(self, payload, **_kwargs):
        self.client.upserted.append(dict(payload))
        return self

    def execute(self):
        if self.pending_update is not None:
            attempt_id = self.filters.get("attempt_id")
            self.client.updates[attempt_id] = self.pending_update
            for row in self.client.attempts:
                if row.get("attempt_id") == attempt_id:
                    row.update(self.pending_update)
            return type("Result", (), {"data": []})()

        rows = list(self.client.attempts)
        for key, value in self.filters.items():
            if isinstance(value, list):
                rows = [row for row in rows if row.get(key) in value]
            else:
                rows = [row for row in rows if row.get(key) == value]
        return type("Result", (), {"data": rows})()


class FakeAttemptSupabase:
    def __init__(self, attempts=None):
        self.attempts = [dict(row) for row in (attempts or [])]
        self.upserted = []
        self.updates = {}

    def table(self, name):
        if name != "scraper_attempts":
            raise AssertionError(f"Unexpected Supabase table: {name}")
        return FakeAttemptQuery(self)

    def insert_attempt(self, payload):
        self.upserted.append(dict(payload))
        self.attempts.append(dict(payload))


class AttemptPersistenceTests(unittest.TestCase):
    def test_persists_db_key_and_rowid_range_pending_confirmation(self):
        fake = FakeAttemptSupabase()
        estado = {
            "attempt_id": "attempt-range-01",
            "run_id": "run-100",
            "domain": "tienda.example.com.ar",
            "script": "scraper_tienda_example_com_ar.py",
            "db_path": "/workspace/scrapers_generados/datos_tienda_example_com_ar.db",
            "scraper_sha256": "a" * 64,
            "started_at": "2026-12-26T08:00:00+00:00",
            "finished_at": "2026-12-26T08:01:00+00:00",
            "status": "completed",
            "exit_code": 0,
            "db_inicio": {"productos": 10, "urls_visitadas": 20, "rowid_max": 10},
            "db_fin": {
                "productos": 15,
                "urls_visitadas": 30,
                "rowid_max": 15,
                "productos_ingesta_validos_nuevos": 3,
                "productos_catalogo_validos_nuevos": 2,
                "productos_rechazados_ingesta_nuevos": 2,
                "filas_nuevas_evaluadas": 5,
            },
            "http": {"requests": 10, "http_2xx": 9},
        }

        with patch("core.supabase_sync.obtener_cliente_supabase", return_value=fake):
            ok, detail = persistir_resultado_intento_supabase(estado)

        self.assertTrue(ok, detail)
        row = fake.upserted[0]
        self.assertEqual(row["db_key"], "datos_tienda_example_com_ar.db")
        self.assertEqual(row["rowid_start"], 11)
        self.assertEqual(row["rowid_end"], 15)
        self.assertEqual(row["rows_evaluated"], 5)
        self.assertEqual(row["sync_status"], "PENDING")
        self.assertIsNone(row["new_unique_ean_confirmed"])

    def test_change_ledger_attempt_uses_event_count_and_keeps_insert_update_metrics(self):
        fake = FakeAttemptSupabase()
        estado = {
            "attempt_id": "attempt-change-ledger-01",
            "run_id": "run-102",
            "domain": "tienda.example.com.ar",
            "script": "scraper_tienda_example_com_ar.py",
            "db_path": "/workspace/datos_tienda.db",
            "started_at": "2026-12-26T08:00:00+00:00",
            "finished_at": "2026-12-26T08:01:00+00:00",
            "status": "completed",
            "exit_code": 0,
            "db_inicio": {"productos": 20, "urls_visitadas": 50, "rowid_max": 20},
            "db_fin": {
                "productos": 20,
                "urls_visitadas": 60,
                "rowid_max": 20,
                "productos_ingesta_validos_nuevos": 0,
                "productos_catalogo_validos_nuevos": 0,
                "productos_rechazados_ingesta_nuevos": 0,
                "filas_nuevas_evaluadas": 0,
                "productos_validos_observados": 4,
                "productos_catalogo_validos_observados": 4,
                "productos_actualizados_intento": 2,
                "cambios_producto_intento": {
                    "tracked": True,
                    "rows": 3,
                    "observed": 4,
                    "inserted": 1,
                    "updated": 2,
                    "unchanged": 1,
                },
            },
            "http": {"requests": 12},
            "progreso_scraper": {"visitadas": 40, "guardadas": 1, "actualizadas": 2},
        }

        with patch("core.supabase_sync.obtener_cliente_supabase", return_value=fake):
            ok, detail = persistir_resultado_intento_supabase(estado)

        self.assertTrue(ok, detail)
        row = fake.upserted[0]
        self.assertEqual(row["rows_evaluated"], 3)
        self.assertEqual(row["sync_status"], "PENDING")
        self.assertIsNone(row["rowid_start"])
        self.assertIsNone(row["rowid_end"])
        self.assertEqual(row["products_ingest_valid"], 4)
        self.assertEqual(row["products_catalog_valid"], 4)
        self.assertEqual(row["quality_metrics"]["products_updated_local"], 2)
        self.assertEqual(row["quality_metrics"]["products_unchanged_local"], 1)
        self.assertEqual(row["http_metrics"]["product_change_ledger"]["inserted"], 1)
        self.assertEqual(row["http_metrics"]["product_change_ledger"]["updated"], 2)
        self.assertEqual(row["http_metrics"]["product_change_ledger"]["unchanged"], 1)
        self.assertEqual(row["http_metrics"]["scraper_progress"]["actualizadas"], 2)

    def test_zero_new_rows_are_complete_without_waiting_for_sync(self):
        fake = FakeAttemptSupabase()
        estado = {
            "attempt_id": "attempt-empty-01",
            "run_id": "run-101",
            "domain": "tienda.example.com.ar",
            "script": "scraper_tienda_example_com_ar.py",
            "db_path": "/workspace/datos_tienda.db",
            "started_at": "2026-12-26T08:00:00+00:00",
            "finished_at": "2026-12-26T08:01:00+00:00",
            "status": "completed",
            "exit_code": 0,
            "db_inicio": {"productos": 10, "urls_visitadas": 20, "rowid_max": 10},
            "db_fin": {
                "productos": 10,
                "urls_visitadas": 30,
                "rowid_max": 10,
                "productos_ingesta_validos_nuevos": 0,
                "productos_catalogo_validos_nuevos": 0,
                "productos_rechazados_ingesta_nuevos": 0,
                "filas_nuevas_evaluadas": 0,
            },
            "http": {"requests": 10},
        }

        with patch("core.supabase_sync.obtener_cliente_supabase", return_value=fake):
            ok, detail = persistir_resultado_intento_supabase(estado)

        self.assertTrue(ok, detail)
        row = fake.upserted[0]
        self.assertEqual(row["sync_status"], "COMPLETE")
        self.assertEqual(row["new_unique_ean_confirmed"], 0)
        self.assertIsNone(row["rowid_start"])
        self.assertIsNone(row["rowid_end"])
        self.assertIsNotNone(row["sync_completed_at"])


class AttemptSyncReconciliationTests(unittest.TestCase):
    def _db(self, tmp, rows):
        path = os.path.join(tmp, "datos_tienda.db")
        conn = sqlite3.connect(path)
        conn.execute("""
            CREATE TABLE productos (
                ean TEXT PRIMARY KEY,
                sincronizado_supabase INTEGER NOT NULL DEFAULT 0
            )
        """)
        conn.execute("""
            CREATE TABLE auditoria_productos_sync (
                rowid_producto INTEGER PRIMARY KEY,
                ean TEXT NOT NULL DEFAULT '',
                estado_catalogo TEXT NOT NULL,
                estado_observacion TEXT NOT NULL,
                motivos_json TEXT NOT NULL DEFAULT '[]',
                actualizado_en TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE scraper_product_changes (
                change_id INTEGER PRIMARY KEY AUTOINCREMENT,
                attempt_id TEXT NOT NULL,
                product_rowid INTEGER NOT NULL,
                ean TEXT NOT NULL,
                operation TEXT NOT NULL,
                changed_at TEXT NOT NULL,
                UNIQUE (attempt_id, product_rowid)
            )
        """)
        conn.execute("""
            CREATE TABLE scraper_product_change_attempts (
                attempt_id TEXT PRIMARY KEY,
                started_at TEXT NOT NULL
            )
        """)
        for rowid, ean, state, synced in rows:
            conn.execute(
                "INSERT INTO productos(rowid,ean,sincronizado_supabase) VALUES (?,?,?)",
                (rowid, ean, synced),
            )
            conn.execute(
                """
                INSERT INTO auditoria_productos_sync
                    (rowid_producto,ean,estado_catalogo,estado_observacion,actualizado_en)
                VALUES (?,?,?,?,?)
                """,
                (rowid, ean, state, "NO_APLICA", "2026-12-26T09:00:00+00:00"),
            )
        conn.commit()
        return path, conn

    def _attempt(self, expected):
        return {
            "attempt_id": "attempt-sync-01",
            "db_key": "datos_tienda.db",
            "rowid_start": 11,
            "rowid_end": 10 + expected,
            "rows_evaluated": expected,
            "sync_status": "PENDING",
            "error_text": None,
        }

    def test_all_rows_read_back_as_new_or_updated_complete_the_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, conn = self._db(tmp, [
                (11, "4006381333931", "NUEVO", 1),
                (12, "5901234123457", "ACTUALIZADO", 1),
            ])
            fake = FakeAttemptSupabase([self._attempt(2)])
            try:
                result = _reconciliar_intentos_sync(fake, conn, path)
            finally:
                conn.close()

        self.assertEqual(result["intentos_completados"], 1)
        update = fake.updates["attempt-sync-01"]
        self.assertEqual(update["sync_status"], "COMPLETE")
        self.assertEqual(update["new_unique_ean_confirmed"], 1)
        self.assertEqual(update["products_updated_confirmed"], 1)
        self.assertEqual(update["products_sync_errors"], 0)
        self.assertIsNotNone(update["sync_completed_at"])

        # COMPLETE is terminal for this attempt: repeating reconciliation does not recount it.
        fake.updates.clear()
        with tempfile.TemporaryDirectory() as tmp:
            path2, conn2 = self._db(tmp, [
                (11, "4006381333931", "NUEVO", 1),
                (12, "5901234123457", "ACTUALIZADO", 1),
            ])
            try:
                second = _reconciliar_intentos_sync(fake, conn2, path2)
            finally:
                conn2.close()
        self.assertEqual(second["intentos_encontrados"], 0)

    def test_in_place_update_outside_new_rowid_range_reconciles_via_change_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, conn = self._db(tmp, [
                (2, "4006381333931", "ACTUALIZADO", 1),
                (11, "5901234123457", "NUEVO", 1),
                (12, "9780306406157", "EXISTENTE", 1),
            ])
            conn.execute(
                "INSERT INTO scraper_product_change_attempts VALUES (?,?)",
                ("attempt-change-ledger-01", "2026-12-27T10:00:00+00:00"),
            )
            conn.executemany(
                """
                INSERT INTO scraper_product_changes
                    (attempt_id,product_rowid,ean,operation,changed_at)
                VALUES (?,?,?,?,?)
                """,
                [
                    ("attempt-change-ledger-01", 2, "4006381333931", "UPDATED", "2026-12-27T10:00:01+00:00"),
                    ("attempt-change-ledger-01", 11, "5901234123457", "INSERTED", "2026-12-27T10:00:02+00:00"),
                    ("attempt-change-ledger-01", 12, "9780306406157", "UPDATED", "2026-12-27T10:00:03+00:00"),
                ],
            )
            conn.commit()
            intento = {
                "attempt_id": "attempt-change-ledger-01",
                "db_key": "datos_tienda.db",
                "rowid_start": None,
                "rowid_end": None,
                "rows_evaluated": 3,
                "sync_status": "PENDING",
                "http_metrics": {
                    "product_change_ledger": {
                        "tracked": True,
                        "rows": 3,
                        "inserted": 1,
                        "updated": 2,
                    }
                },
            }
            fake = FakeAttemptSupabase([intento])
            try:
                result = _reconciliar_intentos_sync(fake, conn, path)
            finally:
                conn.close()

        self.assertEqual(result["intentos_completados"], 1)
        update = fake.updates["attempt-change-ledger-01"]
        self.assertEqual(update["sync_status"], "COMPLETE")
        self.assertEqual(update["new_unique_ean_confirmed"], 1)
        self.assertEqual(update["products_updated_confirmed"], 1)
        self.assertEqual(update["products_existing_no_change"], 1)
        self.assertEqual(update["products_sync_errors"], 0)

    def test_unresolved_sync_error_keeps_attempt_partial_and_retries(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, conn = self._db(tmp, [
                (11, "4006381333931", "NUEVO", 1),
                (12, "5901234123457", "ERROR_SYNC", 0),
            ])
            fake = FakeAttemptSupabase([self._attempt(2)])
            try:
                result = _reconciliar_intentos_sync(fake, conn, path)
            finally:
                conn.close()

        self.assertEqual(result["intentos_parciales"], 1)
        update = fake.updates["attempt-sync-01"]
        self.assertEqual(update["sync_status"], "PARTIAL")
        self.assertEqual(update["new_unique_ean_confirmed"], 1)
        self.assertEqual(update["products_sync_errors"], 1)
        self.assertIsNone(update["sync_completed_at"])

    def test_rowid_count_mismatch_is_unattributed_not_zero_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, conn = self._db(tmp, [
                (11, "4006381333931", "NUEVO", 1),
            ])
            fake = FakeAttemptSupabase([self._attempt(2)])
            try:
                result = _reconciliar_intentos_sync(fake, conn, path)
            finally:
                conn.close()

        self.assertEqual(result["intentos_no_atribuibles"], 1)
        update = fake.updates["attempt-sync-01"]
        self.assertEqual(update["sync_status"], "UNATTRIBUTED")
        self.assertIsNone(update["new_unique_ean_confirmed"])
        self.assertIn("ROWID_RANGE_MISMATCH", update["sync_error_text"])

    def test_rejected_rows_are_counted_but_not_as_new_catalog_eans(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, conn = self._db(tmp, [
                (11, "4006381333931", "RECHAZADO_CALIDAD", 1),
                (12, "5901234123457", "EXISTENTE", 1),
            ])
            fake = FakeAttemptSupabase([self._attempt(2)])
            try:
                result = _reconciliar_intentos_sync(fake, conn, path)
            finally:
                conn.close()

        update = fake.updates["attempt-sync-01"]
        self.assertEqual(update["sync_status"], "COMPLETE")
        self.assertEqual(update["new_unique_ean_confirmed"], 0)
        self.assertEqual(update["products_quality_rejected"], 1)
        self.assertEqual(update["products_existing_no_change"], 1)


if __name__ == "__main__":
    unittest.main()
