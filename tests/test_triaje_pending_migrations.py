import unittest
from unittest.mock import patch

from generador import triaje


class PendingContractMigrationTriageTests(unittest.TestCase):
    def _run(self, progress, domain="www.farmacia.example.com.ar"):
        tienda = {
            "dominio": domain,
            "plataforma": "WooCommerce",
            "urls_muestra": [
                {"url": f"https://{domain}/producto/muestra"}
            ],
        }
        with (
            patch.object(triaje, "cargar_progreso", return_value=progress),
            patch.object(
                triaje,
                "cargar_mapa_mercados",
                return_value={"schema_version": 1, "dominios": {}},
            ),
            patch.object(
                triaje,
                "clasificar_dominio",
                return_value={
                    "mercado": "AR",
                    "estado": "AR_ACTIVO",
                    "confianza": 1.0,
                    "fuente": "tld",
                    "evidencias": [".com.ar"],
                },
            ),
            patch.object(
                triaje,
                "calcular_score_conveniencia",
                return_value=(70, "test score"),
            ),
            patch.object(triaje, "guardar_progreso"),
        ):
            pendientes = triaje.obtener_pendientes_ordenadas([tienda], {})
        return pendientes

    def test_quarantine_reopens_after_shared_engine_fingerprint_changes(self):
        domain = "farmacia.example.com.ar"
        progress = {
            "scrapers_validados": [domain],
            "saltados": [domain],
            "scrapers_migracion_contrato": {},
            "completados": [],
            "descartados_triaje": [],
            "scrapers_cuarentena": {
                domain: {
                    "motivo": "fallos consecutivos",
                    "engine_fingerprint": "sha256:engine-v1",
                }
            },
            "scrapers_cuarentena_historial": [],
            "scrapers_reparaciones": {
                domain: {
                    "fallos_consecutivos": 2,
                    "cuarentena_recomendada": True,
                    "pendiente_verificacion": False,
                }
            },
        }

        with patch.object(
            triaje,
            "calcular_fingerprint_motor_scrapers",
            return_value="sha256:engine-v2",
        ):
            pendientes = self._run(progress, domain)

        self.assertEqual(len(pendientes), 1)
        self.assertEqual(pendientes[0][2]["dominio"], domain)
        self.assertNotIn(domain, progress["scrapers_cuarentena"])
        self.assertEqual(
            progress["scrapers_cuarentena_historial"][-1]["motivo_revalidacion"],
            "MOTOR_COMPARTIDO_ACTUALIZADO",
        )
        self.assertEqual(progress["scrapers_reparaciones"][domain]["fallos_consecutivos"], 0)
        self.assertNotIn(domain, progress["scrapers_validados"])
        self.assertNotIn(domain, progress["saltados"])

    def test_quarantine_with_same_fingerprint_stays_blocked(self):
        domain = "farmacia.example.com.ar"
        progress = {
            "scrapers_validados": [],
            "saltados": [],
            "scrapers_migracion_contrato": {},
            "completados": [],
            "descartados_triaje": [],
            "scrapers_cuarentena": {
                domain: {"engine_fingerprint": "sha256:engine-v2"}
            },
        }

        with patch.object(
            triaje,
            "calcular_fingerprint_motor_scrapers",
            return_value="sha256:engine-v2",
        ):
            pendientes = self._run(progress, domain)

        self.assertEqual(pendientes, [])
        self.assertIn(domain, progress["scrapers_cuarentena"])

    def test_terminal_completed_state_still_blocks_revalidated_quarantine(self):
        domain = "farmacia.example.com.ar"
        progress = {
            "scrapers_validados": [domain],
            "saltados": [],
            "scrapers_migracion_contrato": {},
            "completados": [domain],
            "descartados_triaje": [],
            "scrapers_cuarentena": {
                domain: {"engine_fingerprint": "sha256:engine-v1"}
            },
            "scrapers_cuarentena_historial": [],
        }

        with patch.object(
            triaje,
            "calcular_fingerprint_motor_scrapers",
            return_value="sha256:engine-v2",
        ):
            pendientes = self._run(progress, domain)

        self.assertEqual(pendientes, [])
        self.assertNotIn(domain, progress["scrapers_cuarentena"])
        self.assertEqual(
            progress["scrapers_cuarentena_historial"][-1]["motivo_revalidacion"],
            "MOTOR_COMPARTIDO_ACTUALIZADO",
        )

    def test_reconciles_legacy_skip_mark_after_quarantine_was_already_revalidated(self):
        domain = "dipa.ar"
        timestamp = "2026-12-28T02:51:42Z"
        fingerprint = "sha256:engine-v2"
        progress = {
            "scrapers_validados": ["dipa.ar"],
            "saltados": ["DIPA.AR"],
            "scrapers_migracion_contrato": {},
            "completados": [],
            "descartados_triaje": [],
            "scrapers_cuarentena": {},
            "scrapers_cuarentena_historial": [{
                "dominio": domain,
                "motivo_revalidacion": "MOTOR_COMPARTIDO_ACTUALIZADO",
                "revalidado_en": timestamp,
                "fingerprint_actual": fingerprint,
            }],
            "scrapers_reparaciones": {
                domain: {
                    "ultimo_resultado": "REVALIDACION_MOTOR",
                    "revalidacion_motor_en": timestamp,
                    "revalidacion_motor_fingerprint": fingerprint,
                }
            },
        }

        with patch.object(
            triaje,
            "calcular_fingerprint_motor_scrapers",
            return_value=fingerprint,
        ):
            pendientes = self._run(progress, domain)

        self.assertEqual(len(pendientes), 1)
        self.assertEqual(pendientes[0][2]["dominio"], domain)
        self.assertEqual(progress["scrapers_validados"], [])
        self.assertEqual(progress["saltados"], [])
        self.assertEqual(
            progress["scrapers_reparaciones"][domain]["revalidacion_historica_consumida_en"],
            timestamp,
        )
        self.assertEqual(
            progress["scrapers_reparaciones"][domain]["revalidacion_historica_consumida_fingerprint"],
            fingerprint,
        )

    def test_same_historical_revalidation_does_not_reopen_after_new_skip(self):
        domain = "farmaciasnatal.com.ar"
        timestamp = "2026-12-28T02:51:42Z"
        fingerprint = "sha256:engine-v2"
        progress = {
            "scrapers_validados": ["dipa.ar"],
            "saltados": ["dipa.ar"],
            "scrapers_migracion_contrato": {},
            "completados": [],
            "descartados_triaje": [],
            "scrapers_cuarentena": {},
            "scrapers_cuarentena_historial": [{
                "dominio": domain,
                "motivo_revalidacion": "MOTOR_COMPARTIDO_ACTUALIZADO",
                "revalidado_en": timestamp,
                "fingerprint_actual": fingerprint,
            }],
            "scrapers_reparaciones": {
                domain: {
                    "ultimo_resultado": "REVALIDACION_MOTOR",
                    "revalidacion_motor_en": timestamp,
                    "revalidacion_motor_fingerprint": fingerprint,
                }
            },
        }

        with patch.object(
            triaje,
            "calcular_fingerprint_motor_scrapers",
            return_value=fingerprint,
        ):
            first = self._run(progress, domain)

        self.assertEqual(len(first), 1)
        progress["saltados"].append(domain)
        progress["scrapers_validados"] = []

        with patch.object(
            triaje,
            "calcular_fingerprint_motor_scrapers",
            return_value=fingerprint,
        ):
            second = self._run(progress, domain)

        self.assertEqual(second, [])
        self.assertEqual(progress["saltados"], [domain])

    def test_historical_revalidation_does_not_override_later_repair_failure(self):
        domain = "dipa.ar"
        timestamp = "2026-12-28T02:51:42Z"
        fingerprint = "sha256:engine-v2"
        progress = {
            "scrapers_validados": [],
            "saltados": [domain],
            "scrapers_migracion_contrato": {},
            "completados": [],
            "descartados_triaje": [],
            "scrapers_cuarentena": {},
            "scrapers_cuarentena_historial": [{
                "dominio": domain,
                "motivo_revalidacion": "MOTOR_COMPARTIDO_ACTUALIZADO",
                "revalidado_en": timestamp,
                "fingerprint_actual": fingerprint,
            }],
            "scrapers_reparaciones": {
                domain: {
                    "ultimo_resultado": "SIN_MEJORA",
                    "revalidacion_motor_en": timestamp,
                    "revalidacion_motor_fingerprint": fingerprint,
                }
            },
        }

        pendientes = self._run(progress, domain)

        self.assertEqual(pendientes, [])
        self.assertEqual(progress["saltados"], [domain])

    def test_historical_revalidation_does_not_override_terminal_discard(self):
        domain = "dipa.ar"
        timestamp = "2026-12-28T02:51:42Z"
        fingerprint = "sha256:engine-v2"
        progress = {
            "scrapers_validados": [],
            "saltados": [domain],
            "scrapers_migracion_contrato": {},
            "completados": [],
            "descartados_triaje": [domain],
            "scrapers_cuarentena": {},
            "scrapers_cuarentena_historial": [{
                "dominio": domain,
                "motivo_revalidacion": "MOTOR_COMPARTIDO_ACTUALIZADO",
                "revalidado_en": timestamp,
                "fingerprint_actual": fingerprint,
            }],
            "scrapers_reparaciones": {
                domain: {
                    "ultimo_resultado": "REVALIDACION_MOTOR",
                    "revalidacion_motor_en": timestamp,
                    "revalidacion_motor_fingerprint": fingerprint,
                }
            },
        }

        with patch.object(
            triaje,
            "calcular_fingerprint_motor_scrapers",
            return_value=fingerprint,
        ):
            pendientes = self._run(progress, domain)

        self.assertEqual(pendientes, [])
        self.assertEqual(progress["saltados"], [domain])

    def test_pending_migration_reopens_previously_validated_scraper(self):
        domain = "farmacia.example.com.ar"
        progress = {
            "scrapers_validados": [domain],
            "scrapers_migracion_contrato": {
                domain: {
                    "status": "PENDING_MIGRATION",
                    "reason": "SQLITE_STORE_IMPORT_REQUIRED",
                }
            },
            "completados": [],
            "saltados": [],
            "descartados_triaje": [],
            "scrapers_cuarentena": {},
        }

        pendientes = self._run(progress)

        self.assertEqual(len(pendientes), 1)
        self.assertEqual(pendientes[0][2]["dominio"], "www.farmacia.example.com.ar")

    def test_missing_file_migration_reopens_previously_validated_scraper(self):
        domain = "farmacia.example.com.ar"
        progress = {
            "scrapers_validados": [domain],
            "scrapers_migracion_contrato": {
                domain: {"status": "MISSING_FILE", "reason": "SCRAPER_FILE_MISSING"}
            },
            "completados": [],
            "saltados": [],
            "descartados_triaje": [],
            "scrapers_cuarentena": {},
        }

        pendientes = self._run(progress, domain)

        self.assertEqual(len(pendientes), 1)

    def test_revalidated_contract_does_not_reopen_validated_scraper(self):
        domain = "farmacia.example.com.ar"
        progress = {
            "scrapers_validados": [domain],
            "scrapers_migracion_contrato": {
                domain: {"status": "REVALIDATED", "reason": "OK"}
            },
            "completados": [],
            "saltados": [],
            "descartados_triaje": [],
            "scrapers_cuarentena": {},
        }

        pendientes = self._run(progress, domain)

        self.assertEqual(pendientes, [])

    def test_pending_migration_overrides_legacy_saltados_marker(self):
        domain = "farmacia.example.com.ar"
        progress = {
            "scrapers_validados": [],
            "scrapers_migracion_contrato": {
                domain: {"status": "PENDING_MIGRATION", "reason": "legacy"}
            },
            "completados": [],
            "saltados": [domain],
            "descartados_triaje": [],
            "scrapers_cuarentena": {},
        }

        pendientes = self._run(progress, domain)

        self.assertEqual(len(pendientes), 1)

    def test_saltados_without_pending_migration_remains_excluded(self):
        domain = "farmacia.example.com.ar"
        progress = {
            "scrapers_validados": [],
            "scrapers_migracion_contrato": {},
            "completados": [],
            "saltados": [domain],
            "descartados_triaje": [],
            "scrapers_cuarentena": {},
        }

        pendientes = self._run(progress, domain)

        self.assertEqual(pendientes, [])

    def test_explicit_terminal_states_override_pending_migration(self):
        domain = "farmacia.example.com.ar"
        base = {
            "scrapers_validados": [domain],
            "scrapers_migracion_contrato": {
                domain: {"status": "PENDING_MIGRATION", "reason": "legacy"}
            },
            "completados": [],
            "saltados": [],
            "descartados_triaje": [],
            "scrapers_cuarentena": {},
        }

        for terminal_key in (
            "completados",
            "descartados_triaje",
            "scrapers_cuarentena",
        ):
            with self.subTest(terminal_key=terminal_key):
                progress = {
                    **base,
                    "scrapers_cuarentena": dict(base["scrapers_cuarentena"]),
                }
                if terminal_key == "scrapers_cuarentena":
                    progress[terminal_key] = {domain: {"motivo": "manual quarantine"}}
                else:
                    progress[terminal_key] = [domain]

                pendientes = self._run(progress, domain)

                self.assertEqual(pendientes, [])

    def test_www_and_case_variants_match_migration_registry(self):
        progress = {
            "scrapers_validados": ["WWW.FARMACIA.EXAMPLE.COM.AR"],
            "scrapers_migracion_contrato": {
                "farmacia.example.com.ar": {
                    "status": "PENDING_MIGRATION",
                    "reason": "legacy",
                }
            },
            "completados": [],
            "saltados": [],
            "descartados_triaje": [],
            "scrapers_cuarentena": {},
        }

        pendientes = self._run(progress, "farmacia.example.com.ar")

        self.assertEqual(len(pendientes), 1)


    def test_pending_migration_backoff_blocks_saltado_until_retry_window_expires(self):
        domain = "farmacia.example.com.ar"
        progress = {
            "scrapers_validados": [],
            "scrapers_migracion_contrato": {
                domain: {"status": "PENDING_MIGRATION", "reason": "legacy"}
            },
            "completados": [],
            "saltados": [domain],
            "descartados_triaje": [],
            "scrapers_cuarentena": {},
            "scrapers_generacion_bloqueadas": {
                domain: {
                    "engine_fingerprint": "sha256:engine-v1",
                    "fallos_consecutivos": 2,
                    "reintentar_despues": "2099-01-01T00:00:00Z",
                }
            },
        }

        with patch.object(
            triaje,
            "calcular_fingerprint_motor_scrapers",
            return_value="sha256:engine-v1",
        ):
            pendientes = self._run(progress, domain)

        self.assertEqual(pendientes, [])
        self.assertIn(domain, progress["saltados"])

    def test_pending_migration_backoff_reopens_when_engine_fingerprint_changes(self):
        domain = "farmacia.example.com.ar"
        progress = {
            "scrapers_validados": [],
            "scrapers_migracion_contrato": {
                domain: {"status": "PENDING_MIGRATION", "reason": "legacy"}
            },
            "completados": [],
            "saltados": [domain],
            "descartados_triaje": [],
            "scrapers_cuarentena": {},
            "scrapers_generacion_bloqueadas": {
                domain: {
                    "engine_fingerprint": "sha256:engine-v1",
                    "fallos_consecutivos": 3,
                    "reintentar_despues": "2099-01-01T00:00:00Z",
                }
            },
        }

        with patch.object(
            triaje,
            "calcular_fingerprint_motor_scrapers",
            return_value="sha256:engine-v2",
        ):
            pendientes = self._run(progress, domain)

        self.assertEqual(len(pendientes), 1)
        self.assertEqual(pendientes[0][2]["dominio"], domain)
        self.assertEqual(progress["scrapers_generacion_bloqueadas"], {})

    def test_expired_migration_backoff_reopens_pending_scraper(self):
        domain = "farmacia.example.com.ar"
        progress = {
            "scrapers_validados": [],
            "scrapers_migracion_contrato": {
                domain: {"status": "PENDING_MIGRATION", "reason": "legacy"}
            },
            "completados": [],
            "saltados": [domain],
            "descartados_triaje": [],
            "scrapers_cuarentena": {},
            "scrapers_generacion_bloqueadas": {
                domain: {
                    "engine_fingerprint": "sha256:engine-v1",
                    "fallos_consecutivos": 2,
                    "reintentar_despues": "2000-01-01T00:00:00Z",
                }
            },
        }

        with patch.object(
            triaje,
            "calcular_fingerprint_motor_scrapers",
            return_value="sha256:engine-v1",
        ):
            pendientes = self._run(progress, domain)

        self.assertEqual(len(pendientes), 1)
        self.assertEqual(pendientes[0][2]["dominio"], domain)


if __name__ == "__main__":
    unittest.main()
