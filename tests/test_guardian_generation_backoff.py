import unittest
from unittest.mock import patch

import supervisor_guardian


class GuardianGenerationBackoffTests(unittest.TestCase):
    def test_skipping_pending_migration_persists_generation_backoff(self):
        progress = {
            "saltados": [],
            "scrapers_migracion_contrato": {
                "supercoco.com.ar": {
                    "status": "PENDING_MIGRATION",
                    "reason": "NO_PRIORITY_QUEUE",
                }
            },
        }

        with (
            patch.object(supervisor_guardian, "cargar_progreso", return_value=progress),
            patch.object(supervisor_guardian, "guardar_progreso") as save,
            patch.object(
                supervisor_guardian,
                "calcular_fingerprint_motor_scrapers",
                return_value="sha256:engine-v1",
            ),
            patch.object(supervisor_guardian, "registrar_log") as log,
        ):
            supervisor_guardian._marcar_tienda_saltada(
                "www.SuperCoco.com.ar",
                motivo="NO_PRIORITY_QUEUE",
            )

        self.assertEqual(progress["saltados"], ["supercoco.com.ar"])
        record = progress["scrapers_generacion_bloqueadas"]["supercoco.com.ar"]
        self.assertEqual(record["engine_fingerprint"], "sha256:engine-v1")
        self.assertEqual(record["cooldown_segundos"], 1800)
        save.assert_called_once_with(progress, sync_nube=True)
        self.assertTrue(
            any("Backoff de migración" in str(call.args[0]) for call in log.call_args_list)
        )

    def test_skipping_domain_without_contract_migration_does_not_create_backoff(self):
        progress = {"saltados": []}

        with (
            patch.object(supervisor_guardian, "cargar_progreso", return_value=progress),
            patch.object(supervisor_guardian, "guardar_progreso") as save,
            patch.object(
                supervisor_guardian,
                "calcular_fingerprint_motor_scrapers",
            ) as fingerprint,
        ):
            supervisor_guardian._marcar_tienda_saltada("dipa.ar", motivo="BAD_CATEGORY")

        self.assertEqual(progress["saltados"], ["dipa.ar"])
        self.assertNotIn("scrapers_generacion_bloqueadas", progress)
        fingerprint.assert_not_called()
        save.assert_called_once_with(progress, sync_nube=True)


if __name__ == "__main__":
    unittest.main()
