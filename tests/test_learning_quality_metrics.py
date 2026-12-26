from __future__ import annotations

import unittest
from unittest.mock import patch

from core.scraper_telemetria import (
    evaluar_rendimiento_intento,
    persistir_resultado_intento_supabase,
)
from supervisor.auditor_vivo import diagnosticar_terminales


class QualityMeasurementTests(unittest.TestCase):
    def test_missing_quality_metric_is_unknown_not_raw_row_success_or_failure(self):
        estado = {
            "status": "completed",
            "db_inicio": {"productos": 10, "urls_visitadas": 20},
            "db_fin": {
                "productos": 12,
                "urls_visitadas": 140,
                # The runner could not evaluate quality for this attempt.
                "productos_ingesta_validos_nuevos": None,
            },
            "http": {"requests": 120},
            "progreso_scraper": {"guardadas": 2},
        }

        resultado = evaluar_rendimiento_intento(estado)

        self.assertEqual(resultado["productos_delta"], 2)
        self.assertIsNone(resultado["productos_validos_delta"])
        self.assertEqual(resultado["estado_medicion_calidad"], "UNKNOWN")
        self.assertEqual(resultado["anomalia"], "")

    def test_explicit_zero_valid_products_is_not_hidden_by_raw_rows(self):
        estado = {
            "status": "completed",
            "db_inicio": {"productos": 10, "urls_visitadas": 20},
            "db_fin": {
                "productos": 15,
                "urls_visitadas": 140,
                "productos_ingesta_validos_nuevos": 0,
            },
            "http": {"requests": 120},
            "progreso_scraper": {"guardadas": 5},
        }

        resultado = evaluar_rendimiento_intento(estado)

        self.assertEqual(resultado["productos_delta"], 5)
        self.assertEqual(resultado["productos_validos_delta"], 0)
        self.assertEqual(resultado["estado_medicion_calidad"], "KNOWN_ZERO")
        self.assertEqual(resultado["anomalia"], "COMPLETED_WITHOUT_VALID_PRODUCTS")

    def test_positive_ingest_quality_measurement_is_distinct_from_catalog_quality(self):
        estado = {
            "status": "completed",
            "db_inicio": {"productos": 10, "urls_visitadas": 20},
            "db_fin": {
                "productos": 15,
                "urls_visitadas": 80,
                "productos_ingesta_validos_nuevos": 4,
                "productos_catalogo_validos_nuevos": 1,
            },
            "http": {"requests": 60},
        }

        resultado = evaluar_rendimiento_intento(estado)

        self.assertEqual(resultado["estado_medicion_calidad"], "KNOWN_POSITIVE")
        self.assertEqual(resultado["productos_validos_delta"], 4)
        self.assertEqual(resultado["anomalia"], "")

    def test_failed_process_remains_a_known_execution_failure_without_quality_metric(self):
        estado = {
            "status": "failed",
            "db_inicio": {"productos": 10, "urls_visitadas": 20},
            "db_fin": {"productos": 12, "urls_visitadas": 80},
            "http": {"requests": 60},
        }

        resultado = evaluar_rendimiento_intento(estado)

        self.assertEqual(resultado["estado_medicion_calidad"], "UNKNOWN")
        self.assertEqual(resultado["anomalia"], "SCRAPER_EXIT_ERROR")

    def test_live_guardian_does_not_use_raw_rows_when_quality_measurement_is_missing(self):
        domain = "tienda.example.com.ar"
        telemetry = {
            "run_id": "run-123",
            "attempt_id": "attempt-123",
            "status": "running",
            "db_inicio": {"productos": 10, "urls_visitadas": 10, "rowid_max": 10},
            "db_fin": {"productos_ingesta_validos_nuevos": None},
            "http": {"requests": 120},
            "progreso_scraper": {"guardadas": 2},
        }
        stats = {
            "total": 12,
            "visitadas": 130,
            "marcas_genericas": 0,
            "segundos_sin_escribir": 5,
            "productos_ingesta_validos_nuevos": None,
            "productos_rechazados_ingesta_nuevos": None,
        }

        with (
            patch("supervisor.auditor_vivo.ultimo_estado_por_dominio", return_value={domain: telemetry}),
            patch("supervisor.auditor_vivo.inspeccionar_db_solo_lectura", return_value=stats),
            patch("supervisor.auditor_vivo.OUT_DIR", "unused"),
            patch("supervisor.auditor_vivo.slug_dominio", return_value="tienda"),
        ):
            diagnosticos = diagnosticar_terminales({domain: 123})

        self.assertEqual(len(diagnosticos), 1)
        self.assertEqual(diagnosticos[0]["productos_delta"], 2)
        self.assertIsNone(diagnosticos[0]["productos_validos_delta"])
        self.assertEqual(diagnosticos[0]["anomalia"], "")


class PersistentAttemptLedgerTests(unittest.TestCase):
    def test_ledger_persists_raw_rows_and_quality_as_separate_fields(self):
        class FakeQuery:
            def __init__(self):
                self.payload = None
                self.conflict = None

            def upsert(self, payload, **kwargs):
                self.payload = payload
                self.conflict = kwargs.get("on_conflict")
                return self

            def execute(self):
                return object()

        class FakeClient:
            def __init__(self):
                self.query = FakeQuery()

            def table(self, name):
                self.table_name = name
                return self.query

        fake = FakeClient()
        estado = {
            "attempt_id": "attempt-001",
            "run_id": "run-001",
            "domain": "tienda.example.com.ar",
            "script": "scraper_tienda_example_com_ar.py",
            "scraper_sha256": "a" * 64,
            "started_at": "2026-12-26T08:00:00+00:00",
            "finished_at": "2026-12-26T08:01:00+00:00",
            "status": "completed",
            "exit_code": 0,
            "db_inicio": {"productos": 10, "urls_visitadas": 20},
            "db_fin": {
                "productos": 15,
                "urls_visitadas": 30,
                "productos_ingesta_validos_nuevos": 3,
                "productos_catalogo_validos_nuevos": 1,
                "productos_rechazados_ingesta_nuevos": 2,
                "filas_nuevas_evaluadas": 5,
            },
            "http": {
                "requests": 10,
                "http_2xx": 9,
                "http_4xx": 1,
                "http_5xx": 0,
                "exceptions": 0,
                "html_responses": 9,
                "product_candidates": 4,
            },
        }

        with patch("core.supabase_sync.obtener_cliente_supabase", return_value=fake):
            ok, detail = persistir_resultado_intento_supabase(estado)

        self.assertTrue(ok, detail)
        self.assertEqual(fake.table_name, "scraper_attempts")
        self.assertEqual(fake.query.conflict, "attempt_id")
        row = fake.query.payload
        self.assertEqual(row["attempt_id"], "attempt-001")
        self.assertEqual(row["domain_name"], "tienda.example.com.ar")
        self.assertEqual(row["sqlite_rows_delta"], 5)
        self.assertEqual(row["products_ingest_valid"], 3)
        self.assertEqual(row["products_catalog_valid"], 1)
        self.assertEqual(row["products_ingest_rejected"], 2)
        self.assertIsNone(row["new_unique_ean_confirmed"])
        self.assertEqual(row["quality_measurement"], "KNOWN_POSITIVE")


if __name__ == "__main__":
    unittest.main()
