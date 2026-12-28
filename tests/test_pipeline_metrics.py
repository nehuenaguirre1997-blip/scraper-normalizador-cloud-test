import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from core import metricas_corrida, memoria_evolutiva
from supervisor.reparador import _validar_seguridad


class PipelineMetricsTests(unittest.TestCase):
    def test_metrics_are_persisted_on_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "metrics.json")
            with patch.object(metricas_corrida, "METRICS_FILE", path):
                metricas_corrida.incrementar_metricas_corrida(
                    "gemini",
                    {"llamadas": 2, "cache_hits": 1, "tokens_in": 120, "tokens_out": 40},
                )
                metricas_corrida.incrementar_metricas_corrida(
                    "supabase",
                    {"filas_subidas": 7, "filas_repetidas": 3, "lotes_enviados": 2},
                )
                metricas_corrida.incrementar_metricas_corrida(
                    "scraping",
                    {"filas_sqlite_nuevas": 12, "productos_ingesta_validos": 8},
                )
                metricas_corrida.incrementar_metricas_corrida(
                    "catalogo",
                    {"productos_nuevos_confirmados": 5, "productos_rechazados_calidad": 2},
                )
                metricas = metricas_corrida.obtener_metricas_corrida()
            self.assertEqual(metricas["gemini"]["llamadas"], 2)
            self.assertEqual(metricas["gemini"]["tokens_in"], 120)
            self.assertEqual(metricas["supabase"]["filas_subidas"], 7)
            self.assertEqual(metricas["supabase"]["filas_repetidas"], 3)
            self.assertEqual(metricas["scraping"]["filas_sqlite_nuevas"], 12)
            self.assertEqual(metricas["scraping"]["productos_ingesta_validos"], 8)
            self.assertEqual(metricas["catalogo"]["productos_nuevos_confirmados"], 5)
            self.assertEqual(metricas["catalogo"]["productos_rechazados_calidad"], 2)


    def test_child_working_directory_uses_the_same_metrics_file(self):
        # Real scrapers run with cwd=OUT_DIR. The metrics path must remain
        # anchored to the project root instead of creating OUT_DIR/OUT_DIR/...
        with tempfile.TemporaryDirectory() as tmp:
            project_root = os.path.join(tmp, "project")
            core_dir = os.path.join(project_root, "core")
            scraper_cwd = os.path.join(project_root, "scrapers_generados")
            os.makedirs(core_dir)
            os.makedirs(scraper_cwd)

            source_root = os.path.dirname(os.path.dirname(os.path.abspath(metricas_corrida.__file__)))
            shutil.copy2(os.path.join(source_root, "config.py"), os.path.join(project_root, "config.py"))
            shutil.copy2(
                os.path.join(source_root, "core", "metricas_corrida.py"),
                os.path.join(core_dir, "metricas_corrida.py"),
            )
            with open(os.path.join(core_dir, "__init__.py"), "w", encoding="utf-8") as f:
                f.write("")

            env = os.environ.copy()
            env.pop("PIPELINE_METRICS_FILE", None)
            env["GITHUB_RUN_ID"] = "test-child-cwd"
            env["GITHUB_RUN_ATTEMPT"] = "1"
            env["PYTHONPATH"] = project_root + os.pathsep + env.get("PYTHONPATH", "")
            script = (
                "from core.metricas_corrida import METRICS_FILE, incrementar_metricas_corrida; "
                "incrementar_metricas_corrida('scraping', "
                "{'scrapers_finalizados': 1, 'productos_ingesta_validos': 7}); "
                "print(METRICS_FILE)"
            )
            completed = subprocess.run(
                [sys.executable, "-c", script],
                cwd=scraper_cwd,
                env=env,
                check=True,
                capture_output=True,
                text=True,
                timeout=15,
            )

            expected = os.path.join(
                project_root,
                "scrapers_generados",
                "metricas_corrida_github-test-child-cwd-attempt-1.json",
            )
            self.assertEqual(os.path.normpath(completed.stdout.strip()), os.path.normpath(expected))
            self.assertTrue(os.path.isfile(expected))
            with open(expected, "r", encoding="utf-8") as f:
                metrics = json.load(f)
            self.assertEqual(metrics["scraping"]["scrapers_finalizados"], 1)
            self.assertEqual(metrics["scraping"]["productos_ingesta_validos"], 7)
            nested = os.path.join(scraper_cwd, "scrapers_generados")
            self.assertFalse(os.path.exists(nested))

    def test_pipeline_metrics_file_override_isolated_from_shared_github_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            configured_path = os.path.join(tmp, "preflight-metrics.json")
            env = os.environ.copy()
            env["GITHUB_RUN_ID"] = "shared-production-run"
            env["GITHUB_RUN_ATTEMPT"] = "1"
            env["PIPELINE_METRICS_FILE"] = configured_path
            script = (
                "from core.metricas_corrida import METRICS_FILE, incrementar_metricas_corrida; "
                "incrementar_metricas_corrida('catalogo', {'productos_nuevos_confirmados': 99}); "
                "print(METRICS_FILE)"
            )
            completed = subprocess.run(
                [sys.executable, "-c", script],
                cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                env=env,
                check=True,
                capture_output=True,
                text=True,
                timeout=15,
            )

            self.assertEqual(
                os.path.normpath(completed.stdout.strip()),
                os.path.normpath(configured_path),
            )
            self.assertTrue(os.path.isfile(configured_path))
            with open(configured_path, "r", encoding="utf-8") as file:
                metrics = json.load(file)
            self.assertEqual(
                metrics["catalogo"]["productos_nuevos_confirmados"],
                99,
            )
            self.assertEqual(metrics["run_id"], "github-shared-production-run-attempt-1")

    def test_sync_db_metrics_are_aggregated_by_db_and_scope_with_recent_rowid_ranges(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "metrics.json")
            with patch.object(metricas_corrida, "METRICS_FILE", path):
                metricas_corrida.registrar_resultado_sync_db(
                    "datos_tienda.db",
                    "tienda",
                    "global_sweep",
                    {
                        "rows_evaluated": 10,
                        "new_unique_ean": 2,
                        "updated": 3,
                        "existing": 4,
                        "quality_rejected": 1,
                        "rowid_start": 101,
                        "rowid_end": 110,
                    },
                )
                metricas_corrida.registrar_resultado_sync_db(
                    "datos_tienda.db",
                    "tienda",
                    "global_sweep",
                    {
                        "rows_evaluated": 5,
                        "new_unique_ean": 0,
                        "updated": 1,
                        "existing": 3,
                        "sync_errors": 1,
                        "rowid_start": 111,
                        "rowid_end": 115,
                    },
                )
                metricas_corrida.registrar_resultado_sync_db(
                    "datos_tienda.db",
                    "tienda",
                    "direct",
                    {
                        "rows_evaluated": 2,
                        "new_unique_ean": 1,
                        "rowid_start": 116,
                        "rowid_end": 117,
                    },
                )
                metrics = metricas_corrida.obtener_metricas_corrida()

            record = metrics["sync_por_db"]["datos_tienda.db"]
            self.assertEqual(record["tienda"], "tienda")
            self.assertEqual(record["scopes"]["global_sweep"]["batches"], 2)
            self.assertEqual(record["scopes"]["global_sweep"]["rows_evaluated"], 15)
            self.assertEqual(record["scopes"]["global_sweep"]["new_unique_ean"], 2)
            self.assertEqual(record["scopes"]["global_sweep"]["updated"], 4)
            self.assertEqual(record["scopes"]["global_sweep"]["existing"], 7)
            self.assertEqual(record["scopes"]["global_sweep"]["quality_rejected"], 1)
            self.assertEqual(record["scopes"]["global_sweep"]["sync_errors"], 1)
            self.assertEqual(record["scopes"]["global_sweep"]["rowid_start_min"], 101)
            self.assertEqual(record["scopes"]["global_sweep"]["rowid_end_max"], 115)
            self.assertEqual(record["scopes"]["direct"]["batches"], 1)
            self.assertEqual(record["scopes"]["direct"]["rows_evaluated"], 2)
            self.assertEqual(
                [(batch["rowid_start"], batch["rowid_end"]) for batch in record["rowid_ranges"]],
                [(101, 110), (111, 115), (116, 117)],
            )

    def test_sync_db_rowid_ranges_keep_first_and_last_batches_with_a_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "metrics.json")
            with patch.object(metricas_corrida, "METRICS_FILE", path):
                for rowid in range(1, 56):
                    metricas_corrida.registrar_resultado_sync_db(
                        "datos_tienda.db",
                        "tienda",
                        "global_sweep",
                        {
                            "rows_evaluated": 1,
                            "rowid_start": rowid,
                            "rowid_end": rowid,
                        },
                    )
                metrics = metricas_corrida.obtener_metricas_corrida()

            record = metrics["sync_por_db"]["datos_tienda.db"]
            ranges = record["rowid_ranges"]
            self.assertEqual(len(ranges), 50)
            self.assertEqual([item["rowid_start"] for item in ranges[:10]], list(range(1, 11)))
            self.assertEqual([item["rowid_start"] for item in ranges[-40:]], list(range(16, 56)))
            self.assertEqual(record["rowid_ranges_truncated"], 5)
            self.assertEqual(record["scopes"]["global_sweep"]["batches"], 55)
            self.assertEqual(record["scopes"]["global_sweep"]["rows_evaluated"], 55)

    def test_sync_db_metrics_rejects_invalid_rowid_range(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "metrics.json")
            with patch.object(metricas_corrida, "METRICS_FILE", path):
                with self.assertRaises(ValueError):
                    metricas_corrida.registrar_resultado_sync_db(
                        "datos_tienda.db",
                        "tienda",
                        "global_sweep",
                        {"rows_evaluated": 2, "rowid_start": 20, "rowid_end": 10},
                    )

    def test_repair_reservation_blocks_same_patch_and_caps_per_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "metrics.json")
            with patch.object(metricas_corrida, "METRICS_FILE", path):
                self.assertTrue(metricas_corrida.reservar_reparacion_guardian("store.example", "same"))
                self.assertFalse(metricas_corrida.reservar_reparacion_guardian("store.example", "same"))
                self.assertTrue(metricas_corrida.reservar_reparacion_guardian("store.example", "new"))
                self.assertFalse(metricas_corrida.reservar_reparacion_guardian("store.example", "third"))

    def test_legacy_completed_list_is_migrated_to_validated_scrapers(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "progreso.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(
                    {"completados": ["old-store.example"], "cola_ejecucion": ["queued.example"]},
                    f,
                )
            with (
                patch.object(memoria_evolutiva, "PROGRESO_FILE", path),
                patch.object(memoria_evolutiva, "sincronizar_aprendizaje_desde_cloud"),
                patch.object(memoria_evolutiva, "guardar_estado_cloud"),
            ):
                progreso = memoria_evolutiva.cargar_progreso()
            self.assertEqual(progreso["scrapers_validados"], ["old-store.example"])
            self.assertEqual(progreso["completados"], [])
            self.assertEqual(progreso["cola_ejecucion"], ["queued.example"])

    def test_ai_cannot_patch_core_files(self):
        ok, message = _validar_seguridad("generador/validador.py", "x" * 200)
        self.assertFalse(ok)
        self.assertIn("AUTO_PATCH_BLOCKED", message)


if __name__ == "__main__":
    unittest.main()
