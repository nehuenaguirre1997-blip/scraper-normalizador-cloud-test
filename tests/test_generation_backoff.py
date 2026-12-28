import unittest
from datetime import datetime, timedelta, timezone

from core.generation_backoff import (
    BASE_COOLDOWN_SECONDS,
    MAX_COOLDOWN_SECONDS,
    dominios_bloqueados_generacion,
    limpiar_bloqueo_generacion,
    registrar_bloqueo_generacion,
)


class GenerationBackoffTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
        self.progress = {}

    def test_backoff_grows_exponentially_and_is_capped(self):
        expected = [1800, 3600, 7200, 14400, 28800, 43200, 43200]
        for index, cooldown in enumerate(expected, start=1):
            record = registrar_bloqueo_generacion(
                self.progress,
                "www.SuperCoco.com.ar",
                "sha256:engine-v1",
                motivo="fallo de contrato",
                run_id=str(index),
                ahora=self.now + timedelta(hours=index),
            )
            self.assertEqual(record["fallos_consecutivos"], index)
            self.assertEqual(record["cooldown_segundos"], cooldown)
        self.assertEqual(
            self.progress["scrapers_generacion_bloqueadas"]["supercoco.com.ar"]["cooldown_segundos"],
            MAX_COOLDOWN_SECONDS,
        )

    def test_first_failure_uses_base_cooldown(self):
        record = registrar_bloqueo_generacion(
            self.progress,
            "farmacia.example.com.ar",
            "sha256:engine-v1",
            ahora=self.now,
        )
        self.assertEqual(record["cooldown_segundos"], BASE_COOLDOWN_SECONDS)

    def test_changed_engine_resets_consecutive_failures(self):
        registrar_bloqueo_generacion(
            self.progress, "dipa.ar", "sha256:engine-v1", ahora=self.now
        )
        registrar_bloqueo_generacion(
            self.progress,
            "DIPA.AR",
            "sha256:engine-v2",
            ahora=self.now + timedelta(minutes=1),
        )
        record = self.progress["scrapers_generacion_bloqueadas"]["dipa.ar"]
        self.assertEqual(record["fallos_consecutivos"], 1)
        self.assertEqual(record["cooldown_segundos"], BASE_COOLDOWN_SECONDS)

    def test_active_cooldown_blocks_domain_and_www_is_normalized(self):
        registrar_bloqueo_generacion(
            self.progress,
            "www.dipa.ar",
            "sha256:engine-v1",
            ahora=self.now,
        )
        blocked, changed = dominios_bloqueados_generacion(
            self.progress,
            "sha256:engine-v1",
            ahora=self.now + timedelta(minutes=10),
        )
        self.assertEqual(blocked, {"dipa.ar"})
        self.assertFalse(changed)

    def test_expired_cooldown_is_not_blocked_but_retains_failure_count(self):
        record = registrar_bloqueo_generacion(
            self.progress, "dipa.ar", "sha256:engine-v1", ahora=self.now
        )
        later = datetime.fromisoformat(record["reintentar_despues"].replace("Z", "+00:00")) + timedelta(seconds=1)
        blocked, changed = dominios_bloqueados_generacion(
            self.progress, "sha256:engine-v1", ahora=later
        )
        self.assertEqual(blocked, set())
        self.assertFalse(changed)
        self.assertIn("dipa.ar", self.progress["scrapers_generacion_bloqueadas"])

    def test_changed_engine_releases_and_cleans_old_block(self):
        registrar_bloqueo_generacion(
            self.progress, "dipa.ar", "sha256:engine-v1", ahora=self.now
        )
        blocked, changed = dominios_bloqueados_generacion(
            self.progress,
            "sha256:engine-v2",
            ahora=self.now + timedelta(minutes=1),
        )
        self.assertEqual(blocked, set())
        self.assertTrue(changed)
        self.assertEqual(self.progress["scrapers_generacion_bloqueadas"], {})

    def test_success_clears_existing_domain_block(self):
        registrar_bloqueo_generacion(
            self.progress, "dipa.ar", "sha256:engine-v1", ahora=self.now
        )
        self.assertTrue(limpiar_bloqueo_generacion(self.progress, "www.DIPA.AR"))
        self.assertEqual(self.progress["scrapers_generacion_bloqueadas"], {})


if __name__ == "__main__":
    unittest.main()
