from __future__ import annotations

import copy
import json
import os
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

import config
import core.procesos as procesos
from core.aprendizaje import (
    evaluar_candidato_aprendizaje,
    procesar_candidatos_aprendizaje_complete,
)
from core.scraper_telemetria import persistir_resultado_intento_supabase
from generador import radiografia
from generador.sintetizador import DEFAULT_MEMORIA
from generador.validador import evolucionar_tras_exito


def candidato_base():
    return {
        "candidate_id": "candidate-001",
        "domain": "tienda.example",
        "platform": "Shopify",
        "strategy": "JSON-LD + breadcrumbs",
        "scraper_sha256": "a" * 64,
        "score_smoke": 115.0,
        "fuentes_datos": ["JSON-LD", "BREADCRUMBS"],
        "selectores_css": [".product"],
        "snippet_extractor": "def extraer_producto(url, html):\n    return {}",
    }


def intento_base(**overrides):
    candidato = candidato_base()
    intento = {
        "attempt_id": "attempt-001",
        "db_key": "datos_tienda.db",
        "domain_name": "tienda.example",
        "scraper_sha256": "a" * 64,
        "status": "completed",
        "exit_code": 0,
        "products_catalog_valid": 12,
        "new_unique_ean_confirmed": 3,
        "products_updated_confirmed": 2,
        "quality_measurement": "KNOWN_POSITIVE",
        "sync_status": "COMPLETE",
        "learning_candidate_id": candidato["candidate_id"],
        "platform": candidato["platform"],
        "strategy": candidato["strategy"],
        "learning_candidate": candidato,
        "learning_status": "PENDING",
    }
    intento.update(overrides)
    return intento


class FakeQuery:
    def __init__(self, client, table):
        self.client = client
        self.table_name = table
        self.filters = {}
        self.update_payload = None
        self.upsert_payload = None

    def select(self, *_args, **_kwargs):
        return self

    def eq(self, key, value):
        self.filters[key] = value
        return self

    def update(self, payload):
        self.update_payload = dict(payload)
        return self

    def upsert(self, payload, **_kwargs):
        self.upsert_payload = dict(payload)
        return self

    def execute(self):
        if self.update_payload is not None:
            for row in self.client.attempts:
                if all(row.get(key) == value for key, value in self.filters.items()):
                    row.update(self.update_payload)
            self.client.updates.append((self.table_name, dict(self.filters), self.update_payload))
            return type("Result", (), {"data": []})()
        if self.upsert_payload is not None:
            self.client.state_writes.append((self.table_name, self.upsert_payload))
            return type("Result", (), {"data": []})()
        rows = [dict(row) for row in self.client.attempts]
        for key, value in self.filters.items():
            rows = [row for row in rows if row.get(key) == value]
        return type("Result", (), {"data": rows})()


class FakeSupabase:
    def __init__(self, attempts=None):
        self.attempts = [dict(row) for row in (attempts or [])]
        self.updates = []
        self.state_writes = []

    def table(self, name):
        return FakeQuery(self, name)


class LearningEligibilityTests(unittest.TestCase):
    def test_only_complete_successful_runs_with_confirmed_catalog_changes_can_promote(self):
        state, detail = evaluar_candidato_aprendizaje(intento_base())
        self.assertEqual(state, "PROMOTED")
        self.assertIn("COMPLETE", detail)

    def test_partial_sync_stays_pending(self):
        state, _ = evaluar_candidato_aprendizaje(intento_base(sync_status="PARTIAL"))
        self.assertEqual(state, "PENDING")

    def test_interrupted_run_is_not_learning_evidence(self):
        state, detail = evaluar_candidato_aprendizaje(
            intento_base(status="interrupted", exit_code=143)
        )
        self.assertEqual(state, "UNATTRIBUTED")
        self.assertIn("interrumpido", detail)

    def test_unknown_quality_is_not_converted_to_no_gain_or_success(self):
        state, _ = evaluar_candidato_aprendizaje(
            intento_base(quality_measurement="UNKNOWN")
        )
        self.assertEqual(state, "UNATTRIBUTED")

    def test_known_zero_quality_is_no_gain(self):
        state, _ = evaluar_candidato_aprendizaje(
            intento_base(
                quality_measurement="KNOWN_ZERO",
                products_catalog_valid=0,
                new_unique_ean_confirmed=0,
                products_updated_confirmed=0,
            )
        )
        self.assertEqual(state, "NO_GAIN")

    def test_existing_product_updates_are_confirmed_gain_even_without_new_eans(self):
        state, _ = evaluar_candidato_aprendizaje(
            intento_base(new_unique_ean_confirmed=0, products_updated_confirmed=2)
        )
        self.assertEqual(state, "PROMOTED")

    def test_hash_mismatch_is_unattributed(self):
        state, detail = evaluar_candidato_aprendizaje(
            intento_base(scraper_sha256="b" * 64)
        )
        self.assertEqual(state, "UNATTRIBUTED")
        self.assertIn("hash", detail)


class LearningPersistenceTests(unittest.TestCase):
    def test_complete_candidate_promotes_once_and_updates_memory_and_sensors(self):
        fake = FakeSupabase([intento_base()])
        with tempfile.TemporaryDirectory() as tmp:
            memory_path = os.path.join(tmp, "memoria.json")
            sensors_path = os.path.join(tmp, "sensores.json")
            memory = copy.deepcopy(DEFAULT_MEMORIA)
            with open(memory_path, "w", encoding="utf-8") as f:
                json.dump(memory, f)
            sensors = copy.deepcopy(radiografia.DEFAULT_SENSORES)
            with open(sensors_path, "w", encoding="utf-8") as f:
                json.dump(sensors, f)

            with (
                patch.object(config, "MEMORIA_PATRONES_FILE", memory_path),
                patch.object(config, "SENSORES_RADIOGRAFIA_FILE", sensors_path),
                patch.object(radiografia, "SENSORES_RADIOGRAFIA_FILE", sensors_path),
            ):
                first = procesar_candidatos_aprendizaje_complete(fake, "datos_tienda.db")
                second = procesar_candidatos_aprendizaje_complete(fake, "datos_tienda.db")

            with open(memory_path, "r", encoding="utf-8") as f:
                saved_memory = json.load(f)
            with open(sensors_path, "r", encoding="utf-8") as f:
                saved_sensors = json.load(f)

        self.assertEqual(first["promovidos"], 1)
        self.assertEqual(second["candidatos_encontrados"], 0)
        self.assertEqual(fake.attempts[0]["learning_status"], "PROMOTED")
        self.assertEqual(saved_memory["total_exitos"], 1)
        self.assertEqual(saved_memory["plataformas"]["Shopify"]["exitos"], 1)
        self.assertEqual(
            saved_memory["promoted_learning_candidate_ids"], ["candidate-001"]
        )
        self.assertEqual(saved_sensors["corridas_analizadas"], 1)
        self.assertEqual(
            saved_sensors["promoted_learning_candidate_ids"], ["candidate-001"]
        )
        self.assertEqual(len(fake.state_writes), 2)

    def test_zero_gain_and_interrupted_rows_are_not_promoted(self):
        no_gain = intento_base(
            attempt_id="attempt-no-gain",
            learning_candidate_id="candidate-001",
            new_unique_ean_confirmed=0,
            products_updated_confirmed=0,
        )
        interrupted = intento_base(
            attempt_id="attempt-interrupted",
            status="interrupted",
            exit_code=143,
        )
        fake = FakeSupabase([no_gain, interrupted])
        result = procesar_candidatos_aprendizaje_complete(fake, "datos_tienda.db")
        statuses = {row["attempt_id"]: row["learning_status"] for row in fake.attempts}
        self.assertEqual(result["sin_ganancia"], 1)
        self.assertEqual(result["no_atribuibles"], 1)
        self.assertEqual(statuses["attempt-no-gain"], "NO_GAIN")
        self.assertEqual(statuses["attempt-interrupted"], "UNATTRIBUTED")
        self.assertFalse(fake.state_writes)

    def test_unattributed_sync_closes_candidate_without_learning(self):
        row = intento_base(sync_status="UNATTRIBUTED")
        fake = FakeSupabase([row])
        result = procesar_candidatos_aprendizaje_complete(fake, "datos_tienda.db")
        self.assertEqual(result["no_atribuibles"], 1)
        self.assertEqual(fake.attempts[0]["learning_status"], "UNATTRIBUTED")
        self.assertFalse(fake.state_writes)


class CandidateCreationTests(unittest.TestCase):
    def test_smoke_success_only_builds_a_candidate_without_promoting_memory(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "scraper.py")
            with open(path, "w", encoding="utf-8") as f:
                f.write(
                    'def extraer_producto(url, html):\n'
                    '    return soup.select_one(".product")\n'
                    '# ld+json and breadcrumb\n'
                )
            candidate = evolucionar_tras_exito(
                "www.tienda.example",
                "Shopify",
                "JSON-LD",
                path,
                10,
                1,
                False,
                productos_prueba=10,
                url_muestra="https://tienda.example/productos/1234567890123/",
            )

        self.assertEqual(candidate["domain"], "tienda.example")
        self.assertEqual(candidate["sample_url"], "https://tienda.example/productos/1234567890123/")
        self.assertEqual(candidate["platform"], "Shopify")
        self.assertEqual(candidate["productos_prueba"], 10)
        self.assertEqual(candidate["fuentes_datos"], ["JSON-LD", "BREADCRUMBS"])
        self.assertEqual(len(candidate["scraper_sha256"]), 64)
        self.assertTrue(candidate["candidate_id"])



class CandidateLaunchRecoveryTests(unittest.TestCase):
    def test_os_spawn_error_preserves_candidate_and_requeues_domain(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = os.path.join(tmp, "scraper_tienda_example.py")
            with open(script, "w", encoding="utf-8") as f:
                f.write("print('scraper')\n")

            candidate = candidato_base()
            progress = {"cola_ejecucion": []}
            saved = []

            with (
                patch.object(procesos, "OUT_DIR", tmp),
                patch.object(procesos, "cargar_progreso", return_value=progress),
                patch.object(
                    procesos,
                    "guardar_progreso",
                    side_effect=lambda value, sync_nube=False: saved.append(copy.deepcopy(value)),
                ),
                patch.object(procesos, "cierre_en_curso", return_value=False),
                patch.object(procesos, "cargar_mapa_mercados", return_value={}),
                patch.object(
                    procesos,
                    "clasificar_dominio",
                    return_value={"mercado": "AR", "estado": "VALIDADO"},
                ),
                patch.object(procesos, "obtener_scrapers_activos", return_value={}),
                patch.object(procesos, "directorio_intento", return_value=Path(tmp) / "telemetria"),
                patch.object(procesos, "obtener_run_id", return_value="run-test"),
                patch.object(procesos, "reiniciar_historial_urls_para_corrida", return_value=0),
                patch.object(procesos, "_leer_pids_disco", return_value={}),
                patch("generador.validador.verificar_soporte_paginacion", return_value=(True, "OK")),
                patch.object(procesos.subprocess, "Popen", side_effect=OSError("cannot fork")),
            ):
                launched = procesos.lanzar_scraper_dominio(
                    "tienda.example",
                    respetar_tope=True,
                    candidato_aprendizaje=candidate,
                )

        self.assertFalse(launched)
        self.assertEqual(progress["candidatos_aprendizaje_pendientes"]["tienda.example"], candidate)
        self.assertIn("tienda.example", progress["cola_ejecucion"])
        self.assertGreaterEqual(len(saved), 2)


class CandidateTelemetryTests(unittest.TestCase):
    def test_telemetry_persists_candidate_linkage_as_pending(self):
        class Query:
            def __init__(self):
                self.payload = None

            def upsert(self, payload, **_kwargs):
                self.payload = dict(payload)
                return self

            def execute(self):
                return object()

        class Client:
            def __init__(self):
                self.query = Query()

            def table(self, name):
                if name != "scraper_attempts":
                    raise AssertionError(name)
                return self.query

        fake = Client()
        candidate = candidato_base()
        estado = {
            "attempt_id": "attempt-telemetry",
            "run_id": "run-test",
            "domain": "tienda.example",
            "script": "scraper_tienda.py",
            "scraper_sha256": "a" * 64,
            "learning_candidate": candidate,
            "db_path": "/tmp/datos_tienda.db",
            "started_at": "2026-12-26T08:00:00+00:00",
            "finished_at": "2026-12-26T08:01:00+00:00",
            "status": "completed",
            "exit_code": 0,
            "db_inicio": {"productos": 10, "urls_visitadas": 20, "rowid_max": 10},
            "db_fin": {
                "productos": 10,
                "urls_visitadas": 25,
                "rowid_max": 10,
                "productos_ingesta_validos_nuevos": 0,
                "productos_catalogo_validos_nuevos": 0,
                "productos_rechazados_ingesta_nuevos": 0,
                "filas_nuevas_evaluadas": 0,
            },
            "http": {"requests": 5, "http_2xx": 5},
        }
        with patch("core.supabase_sync.obtener_cliente_supabase", return_value=fake):
            ok, detail = persistir_resultado_intento_supabase(estado)

        self.assertTrue(ok, detail)
        self.assertEqual(fake.query.payload["learning_candidate_id"], "candidate-001")
        self.assertEqual(fake.query.payload["platform"], "Shopify")
        self.assertEqual(fake.query.payload["strategy"], "JSON-LD + breadcrumbs")
        self.assertEqual(fake.query.payload["learning_status"], "PENDING")
        self.assertEqual(fake.query.payload["sync_status"], "COMPLETE")


if __name__ == "__main__":
    unittest.main()
