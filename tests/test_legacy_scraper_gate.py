import hashlib
import os
import tempfile
import unittest
from unittest.mock import call, patch

from core import procesos


class LegacyScraperContractGateTests(unittest.TestCase):
    def _script(self, directory, domain, content="from collections import deque\n"):
        path = os.path.join(
            directory,
            f"scraper_{procesos.slug_dominio(domain)}.py",
        )
        with open(path, "w", encoding="utf-8") as file:
            file.write(content)
        return path

    def test_compliant_script_keeps_its_queue_entry_and_learning_candidate(self):
        domain = "new.example.com.ar"
        candidate = {"candidate_id": "candidate-current"}
        progress = {
            "cola_ejecucion": [domain],
            "candidatos_aprendizaje_pendientes": {domain: candidate},
        }
        with tempfile.TemporaryDirectory() as directory:
            path = self._script(directory, domain, "# current contract scraper\n")
            with patch.object(
                procesos,
                "calcular_fingerprint_motor_scrapers",
                return_value="sha256:engine-v-current",
            ), patch(
                "generador.validador.verificar_soporte_paginacion",
                return_value=(True, "OK"),
            ):
                valid, reason, changed = procesos._validar_contrato_scraper_actual(
                    progress, domain, path
                )

            self.assertTrue(valid, reason)
            self.assertFalse(changed)
            self.assertEqual(progress["cola_ejecucion"], [domain])
            self.assertEqual(
                progress["candidatos_aprendizaje_pendientes"][domain],
                candidate,
            )
            self.assertFalse(progress.get("scrapers_migracion_contrato"))

    def test_legacy_script_is_blocked_and_recorded_without_deleting_file(self):
        domain = "store.example.com.ar"
        progress = {
            "cola_ejecucion": [domain],
            "candidatos_aprendizaje_pendientes": {
                domain: {"candidate_id": "candidate-legacy"}
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            path = self._script(directory, domain)
            with open(path, "rb") as file:
                sha = hashlib.sha256(file.read()).hexdigest()
            with patch.object(
                procesos,
                "calcular_fingerprint_motor_scrapers",
                return_value="sha256:engine-v-current",
            ), patch(
                "generador.validador.verificar_soporte_paginacion",
                return_value=(False, "QUEUE_DEDUP_REQUIRED"),
            ) as validate:
                valid, reason, changed = procesos._validar_contrato_scraper_actual(
                    progress, domain, path
                )
                valid_second, reason_second, changed_second = procesos._validar_contrato_scraper_actual(
                    progress, domain, path
                )

            self.assertFalse(valid)
            self.assertIn("QUEUE_DEDUP_REQUIRED", reason)
            self.assertTrue(changed)
            self.assertFalse(valid_second)
            self.assertEqual(reason_second, reason)
            self.assertFalse(changed_second)
            validate.assert_called_once()
            self.assertEqual(progress["cola_ejecucion"], [])
            self.assertNotIn(domain, progress["candidatos_aprendizaje_pendientes"])
            record = progress["scrapers_migracion_contrato"][domain]
            self.assertEqual(record["status"], "PENDING_MIGRATION")
            self.assertEqual(record["code_sha256"], sha)
            self.assertTrue(os.path.isfile(path))
            self.assertEqual(progress["scrapers_migracion_historial"][-1]["evento"], "PENDING_MIGRATION")

    def test_changed_legacy_file_can_be_revalidated_and_removed_from_migration(self):
        domain = "store.example.com.ar"
        progress = {"cola_ejecucion": [], "candidatos_aprendizaje_pendientes": {}}
        with tempfile.TemporaryDirectory() as directory:
            path = self._script(directory, domain, "# legacy\n")
            with patch.object(
                procesos,
                "calcular_fingerprint_motor_scrapers",
                return_value="sha256:engine-v-current",
            ), patch(
                "generador.validador.verificar_soporte_paginacion",
                side_effect=[
                    (False, "QUEUE_DEDUP_REQUIRED"),
                    (True, "OK"),
                ],
            ):
                first, _, _ = procesos._validar_contrato_scraper_actual(progress, domain, path)
                with open(path, "w", encoding="utf-8") as file:
                    file.write("# migrated current-contract scraper\n")
                second, reason, changed = procesos._validar_contrato_scraper_actual(
                    progress, domain, path
                )

            self.assertFalse(first)
            self.assertTrue(second, reason)
            self.assertTrue(changed)
            self.assertNotIn(domain, progress["scrapers_migracion_contrato"])
            self.assertEqual(progress["scrapers_migracion_historial"][-1]["evento"], "REVALIDATED")

    def test_engine_fingerprint_change_rechecks_unchanged_legacy_file(self):
        domain = "store.example.com.ar"
        progress = {"cola_ejecucion": [], "candidatos_aprendizaje_pendientes": {}}
        with tempfile.TemporaryDirectory() as directory:
            path = self._script(directory, domain, "# unchanged legacy script\n")
            with patch.object(
                procesos,
                "calcular_fingerprint_motor_scrapers",
                side_effect=["sha256:engine-v1", "sha256:engine-v2"],
            ), patch(
                "generador.validador.verificar_soporte_paginacion",
                side_effect=[
                    (False, "QUEUE_DEDUP_REQUIRED"),
                    (True, "OK"),
                ],
            ) as validate:
                first, _, _ = procesos._validar_contrato_scraper_actual(progress, domain, path)
                second, reason, changed = procesos._validar_contrato_scraper_actual(
                    progress, domain, path
                )

            self.assertFalse(first)
            self.assertTrue(second, reason)
            self.assertTrue(changed)
            self.assertNotIn(domain, progress["scrapers_migracion_contrato"])
            validate.assert_has_calls([call(path), call(path)])

    def test_enqueue_never_places_legacy_script_in_execution_queue(self):
        domain = "store.example.com.ar"
        progress = {
            "scrapers_validados": [domain],
            "cola_ejecucion": [domain],
            "saltados": [],
            "descartados_triaje": [],
            "scrapers_cuarentena": {},
        }
        with tempfile.TemporaryDirectory() as directory:
            self._script(directory, domain)
            with patch.object(procesos, "OUT_DIR", directory), \
                 patch.object(procesos, "cargar_progreso", return_value=progress), \
                 patch.object(procesos, "guardar_progreso") as save, \
                 patch.object(procesos, "obtener_scrapers_activos", return_value={}), \
                 patch.object(procesos, "cargar_mapa_mercados", return_value={}), \
                 patch.object(procesos, "clasificar_dominio", return_value={"mercado": "AR", "estado": "AR_ACTIVO"}), \
                 patch.object(procesos, "calcular_fingerprint_motor_scrapers", return_value="sha256:engine-v-current"), \
                 patch("generador.validador.verificar_soporte_paginacion", return_value=(False, "QUEUE_DEDUP_REQUIRED")):
                result = procesos.encolar_scrapers_validados_pendientes()

            self.assertEqual(result["migracion_contrato"], 1)
            self.assertEqual(result["encolados"], 0)
            self.assertEqual(progress["cola_ejecucion"], [])
            self.assertIn(domain, progress["scrapers_migracion_contrato"])
            save.assert_called_once()

    def test_missing_legacy_file_is_recorded_without_removing_validation_history(self):
        domain = "missing.example.com.ar"
        progress = {"cola_ejecucion": [domain], "candidatos_aprendizaje_pendientes": {}}
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "scraper_missing_example_com_ar.py")
            with patch.object(
                procesos,
                "calcular_fingerprint_motor_scrapers",
                return_value="sha256:engine-v-current",
            ):
                valid, reason, changed = procesos._validar_contrato_scraper_actual(
                    progress, domain, path
                )

            self.assertFalse(valid)
            self.assertEqual(reason, "SCRAPER_FILE_MISSING")
            self.assertTrue(changed)
            self.assertEqual(progress["cola_ejecucion"], [])
            record = progress["scrapers_migracion_contrato"][domain]
            self.assertEqual(record["status"], "MISSING_FILE")
            self.assertEqual(record["code_sha256"], "")
            self.assertEqual(progress["scrapers_migracion_historial"][-1]["evento"], "MISSING_FILE")

    def test_direct_launch_blocks_legacy_script_before_popen(self):
        domain = "store.example.com.ar"
        progress = {"cola_ejecucion": [domain], "candidatos_aprendizaje_pendientes": {}}
        with tempfile.TemporaryDirectory() as directory:
            self._script(directory, domain)
            with patch.object(procesos, "OUT_DIR", directory), \
                 patch.object(procesos, "cargar_progreso", return_value=progress), \
                 patch.object(procesos, "guardar_progreso") as save, \
                 patch.object(procesos, "cierre_en_curso", return_value=False), \
                 patch.object(procesos, "cargar_mapa_mercados", return_value={}), \
                 patch.object(procesos, "clasificar_dominio", return_value={"mercado": "AR", "estado": "AR_ACTIVO"}), \
                 patch.object(procesos, "obtener_scrapers_activos", return_value={}), \
                 patch.object(procesos, "calcular_fingerprint_motor_scrapers", return_value="sha256:engine-v-current"), \
                 patch("generador.validador.verificar_soporte_paginacion", return_value=(False, "QUEUE_DEDUP_REQUIRED")), \
                 patch.object(procesos.subprocess, "Popen") as popen:
                launched = procesos.lanzar_scraper_dominio(domain)

            self.assertFalse(launched)
            popen.assert_not_called()
            self.assertEqual(progress["cola_ejecucion"], [])
            self.assertIn(domain, progress["scrapers_migracion_contrato"])
            save.assert_called_once()

    def test_already_active_legacy_scraper_is_stopped(self):
        domain = "active.example.com.ar"
        progress = {"cola_ejecucion": [], "candidatos_aprendizaje_pendientes": {}}
        with tempfile.TemporaryDirectory() as directory:
            self._script(directory, domain)
            with patch.object(procesos, "OUT_DIR", directory), \
                 patch.object(procesos, "cargar_progreso", return_value=progress), \
                 patch.object(procesos, "guardar_progreso") as save, \
                 patch.object(procesos, "cierre_en_curso", return_value=False), \
                 patch.object(procesos, "cargar_mapa_mercados", return_value={}), \
                 patch.object(procesos, "clasificar_dominio", return_value={"mercado": "AR", "estado": "AR_ACTIVO"}), \
                 patch.object(procesos, "obtener_scrapers_activos", side_effect=[{domain: 12345}, {}]), \
                 patch.object(procesos, "calcular_fingerprint_motor_scrapers", return_value="sha256:engine-v-current"), \
                 patch("generador.validador.verificar_soporte_paginacion", return_value=(False, "QUEUE_DEDUP_REQUIRED")), \
                 patch.object(procesos, "detener_scraper_dominio") as stop:
                procesos.gestionar_cola_slots()

            stop.assert_called_once_with(domain)
            self.assertIn(domain, progress["scrapers_migracion_contrato"])
            self.assertEqual(progress["cola_ejecucion"], [])
            save.assert_called_once()

    def test_slot_manager_drops_legacy_script_instead_of_requeueing_it(self):
        domain = "store.example.com.ar"
        progress = {"cola_ejecucion": [domain], "candidatos_aprendizaje_pendientes": {}}
        with tempfile.TemporaryDirectory() as directory:
            self._script(directory, domain)
            with patch.object(procesos, "OUT_DIR", directory), \
                 patch.object(procesos, "cargar_progreso", return_value=progress), \
                 patch.object(procesos, "guardar_progreso") as save, \
                 patch.object(procesos, "cierre_en_curso", return_value=False), \
                 patch.object(procesos, "cargar_mapa_mercados", return_value={}), \
                 patch.object(procesos, "clasificar_dominio", return_value={"mercado": "AR", "estado": "AR_ACTIVO"}), \
                 patch.object(procesos, "obtener_scrapers_activos", return_value={}), \
                 patch.object(procesos, "calcular_fingerprint_motor_scrapers", return_value="sha256:engine-v-current"), \
                 patch("generador.validador.verificar_soporte_paginacion", return_value=(False, "QUEUE_DEDUP_REQUIRED")), \
                 patch.object(procesos, "lanzar_scraper_dominio") as launch:
                procesos.gestionar_cola_slots()

            launch.assert_not_called()
            self.assertEqual(progress["cola_ejecucion"], [])
            self.assertIn(domain, progress["scrapers_migracion_contrato"])
            save.assert_called_once()


    def test_successful_generated_scraper_clears_migration_and_generation_backoff_before_slot_check(self):
        domain = "store.example.com.ar"
        progress = {
            "scrapers_migracion_contrato": {
                domain: {
                    "status": "PENDING_MIGRATION",
                    "reason": "QUEUE_DEDUP_REQUIRED",
                    "code_sha256": "old-code-sha",
                    "engine_fingerprint": "sha256:engine-v-current",
                }
            },
            "scrapers_migracion_historial": [],
            "scrapers_generacion_bloqueadas": {
                domain: {
                    "engine_fingerprint": "sha256:engine-v-current",
                    "fallos_consecutivos": 2,
                    "reintentar_despues": "2099-01-01T00:00:00Z",
                }
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            path = self._script(directory, domain, "# newly generated and smoke-tested scraper\n")
            with patch.object(
                procesos,
                "calcular_fingerprint_motor_scrapers",
                return_value="sha256:engine-v-current",
            ), patch(
                "generador.validador.verificar_soporte_paginacion",
                return_value=(True, "OK"),
            ) as validate:
                valid, reason, changed = procesos.validar_contrato_scraper_generado(
                    progress, domain, path
                )

        self.assertTrue(valid, reason)
        self.assertTrue(changed)
        validate.assert_called_once_with(path)
        self.assertNotIn(domain, progress["scrapers_migracion_contrato"])
        self.assertNotIn(domain, progress["scrapers_generacion_bloqueadas"])
        self.assertEqual(
            progress["scrapers_migracion_historial"][-1]["evento"],
            "REVALIDATED",
        )

    def test_generated_scraper_revalidation_is_fail_closed(self):
        domain = "store.example.com.ar"
        progress = {
            "scrapers_migracion_contrato": {
                domain: {
                    "status": "PENDING_MIGRATION",
                    "reason": "QUEUE_DEDUP_REQUIRED",
                    "code_sha256": "old-code-sha",
                    "engine_fingerprint": "sha256:engine-v-current",
                }
            },
            "scrapers_generacion_bloqueadas": {
                domain: {
                    "engine_fingerprint": "sha256:engine-v-current",
                    "fallos_consecutivos": 1,
                    "reintentar_despues": "2099-01-01T00:00:00Z",
                }
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            path = self._script(directory, domain, "# still broken legacy-compatible source\n")
            with patch.object(
                procesos,
                "calcular_fingerprint_motor_scrapers",
                return_value="sha256:engine-v-current",
            ), patch(
                "generador.validador.verificar_soporte_paginacion",
                return_value=(False, "QUEUE_DEDUP_REQUIRED"),
            ):
                valid, reason, changed = procesos.validar_contrato_scraper_generado(
                    progress, domain, path
                )

        self.assertFalse(valid)
        self.assertIn("QUEUE_DEDUP_REQUIRED", reason)
        self.assertTrue(changed)
        self.assertEqual(
            progress["scrapers_migracion_contrato"][domain]["status"],
            "PENDING_MIGRATION",
        )
        self.assertIn(domain, progress["scrapers_generacion_bloqueadas"])


if __name__ == "__main__":
    unittest.main()
