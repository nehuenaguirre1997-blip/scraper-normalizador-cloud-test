import hashlib
import os
import tempfile
import unittest
from unittest.mock import patch

from core import procesos


class RestoredScraperArchiveAuditTests(unittest.TestCase):
    def _write_scraper(self, directory, domain_or_slug, source="# archived scraper\n", as_slug=False):
        slug = domain_or_slug if as_slug else procesos.slug_dominio(domain_or_slug)
        path = os.path.join(directory, f"scraper_{slug}.py")
        with open(path, "w", encoding="utf-8") as file:
            file.write(source)
        return path

    def test_audit_processes_restored_archive_in_batches_and_records_unmatched_files(self):
        progress = {
            "mercados_tiendas": {
                "legacy.example.com": {"mercado": "AR"},
                "modern.example.com": {"mercado": "AR"},
            },
            "cola_ejecucion": ["legacy.example.com"],
            "candidatos_aprendizaje_pendientes": {
                "legacy.example.com": {"candidate_id": "old-candidate"}
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            legacy_path = self._write_scraper(directory, "legacy.example.com")
            modern_path = self._write_scraper(directory, "modern.example.com")
            unknown_path = self._write_scraper(directory, "unknown_archive", as_slug=True)
            with patch.object(procesos, "OUT_DIR", directory), \
                 patch.object(procesos, "cargar_mapa_mercados", return_value={"dominios": {}}), \
                 patch.object(procesos, "cargar_progreso", return_value=progress), \
                 patch.object(procesos, "guardar_progreso") as save, \
                 patch.object(procesos, "calcular_fingerprint_motor_scrapers", return_value="engine-v1"), \
                 patch(
                     "generador.validador.verificar_soporte_paginacion",
                     side_effect=[
                         (False, "QUEUE_DEDUP_REQUIRED"),
                         (True, "OK"),
                         (True, "OK"),
                     ],
                 ) as validate:
                first = procesos.auditar_scrapers_archivados(limite_archivos=2)
                second = procesos.auditar_scrapers_archivados(limite_archivos=2)

            self.assertEqual(first["inventario"], 3)
            self.assertEqual(first["auditados"], 2)
            self.assertEqual(first["pendientes"], 1)
            self.assertEqual(first["procesados_lote"], 2)
            self.assertEqual(first["completo"], 0)
            self.assertEqual(second["inventario"], 3)
            self.assertEqual(second["auditados"], 3)
            self.assertEqual(second["pendientes"], 0)
            self.assertEqual(second["conformes"], 2)
            self.assertEqual(second["requieren_migracion"], 1)
            self.assertEqual(second["sin_dominio"], 1)
            self.assertEqual(second["completo"], 1)
            self.assertEqual(validate.call_count, 3)
            self.assertIn("legacy.example.com", progress["scrapers_migracion_contrato"])
            self.assertEqual(progress["cola_ejecucion"], [])
            self.assertNotIn("legacy.example.com", progress["candidatos_aprendizaje_pendientes"])
            manifest = progress["scrapers_auditoria_contrato_archivos"]
            self.assertEqual(manifest[os.path.basename(legacy_path)]["status"], "PENDIENTE_MIGRACION")
            self.assertEqual(manifest[os.path.basename(modern_path)]["status"], "CONFORME_CONTRATO")
            self.assertEqual(manifest[os.path.basename(unknown_path)]["status"], "SIN_DOMINIO_CONFORME")
            self.assertTrue(os.path.isfile(legacy_path))
            self.assertTrue(os.path.isfile(modern_path))
            self.assertTrue(os.path.isfile(unknown_path))
            self.assertEqual(save.call_count, 2)

    def test_empty_archive_is_not_reported_as_a_completed_audit(self):
        progress = {"mercados_tiendas": {}}
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(procesos, "OUT_DIR", directory), \
                 patch.object(procesos, "cargar_mapa_mercados", return_value={"dominios": {}}), \
                 patch.object(procesos, "cargar_progreso", return_value=progress), \
                 patch.object(procesos, "guardar_progreso"):
                result = procesos.auditar_scrapers_archivados()

            self.assertEqual(result["inventario"], 0)
            self.assertEqual(result["auditados"], 0)
            self.assertEqual(result["pendientes"], 0)
            self.assertEqual(result["completo"], 0)

    def test_audit_cache_reuses_same_code_and_engine_fingerprint(self):
        domain = "cached.example.com"
        progress = {"mercados_tiendas": {domain: {"mercado": "AR"}}}
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_scraper(directory, domain)
            with open(path, "rb") as file:
                digest = hashlib.sha256(file.read()).hexdigest()
            progress["scrapers_auditoria_contrato_archivos"] = {
                os.path.basename(path): {
                    "dominio": domain,
                    "status": "CONFORME_CONTRATO",
                    "reason": "OK",
                    "code_sha256": digest,
                    "engine_fingerprint": "engine-v1",
                }
            }
            with patch.object(procesos, "OUT_DIR", directory), \
                 patch.object(procesos, "cargar_mapa_mercados", return_value={"dominios": {}}), \
                 patch.object(procesos, "cargar_progreso", return_value=progress), \
                 patch.object(procesos, "guardar_progreso"), \
                 patch.object(procesos, "calcular_fingerprint_motor_scrapers", return_value="engine-v1"), \
                 patch("generador.validador.verificar_soporte_paginacion") as validate:
                result = procesos.auditar_scrapers_archivados()

            self.assertEqual(result["inventario"], 1)
            self.assertEqual(result["auditados"], 1)
            self.assertEqual(result["pendientes"], 0)
            self.assertEqual(result["completo"], 1)
            validate.assert_not_called()

    def test_engine_change_invalidates_cached_archive_audit(self):
        domain = "cached.example.com"
        progress = {"mercados_tiendas": {domain: {"mercado": "AR"}}}
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_scraper(directory, domain)
            with open(path, "rb") as file:
                digest = hashlib.sha256(file.read()).hexdigest()
            progress["scrapers_auditoria_contrato_archivos"] = {
                os.path.basename(path): {
                    "dominio": domain,
                    "status": "CONFORME_CONTRATO",
                    "reason": "OK",
                    "code_sha256": digest,
                    "engine_fingerprint": "engine-v1",
                }
            }
            with patch.object(procesos, "OUT_DIR", directory), \
                 patch.object(procesos, "cargar_mapa_mercados", return_value={"dominios": {}}), \
                 patch.object(procesos, "cargar_progreso", return_value=progress), \
                 patch.object(procesos, "guardar_progreso"), \
                 patch.object(procesos, "calcular_fingerprint_motor_scrapers", return_value="engine-v2"), \
                 patch(
                     "generador.validador.verificar_soporte_paginacion",
                     return_value=(True, "OK"),
                 ) as validate:
                result = procesos.auditar_scrapers_archivados()

            self.assertEqual(result["inventario"], 1)
            self.assertEqual(result["procesados_lote"], 1)
            self.assertEqual(result["completo"], 1)
            validate.assert_called_once_with(path)
            self.assertEqual(
                progress["scrapers_auditoria_contrato_archivos"][os.path.basename(path)]["engine_fingerprint"],
                "engine-v2",
            )


    def test_canonical_classifier_map_resolves_domains_without_progress_market_map(self):
        domain = "canonical.example.com"
        progress = {}
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_scraper(directory, domain)
            with patch.object(procesos, "OUT_DIR", directory), \
                 patch.object(procesos, "cargar_progreso", return_value=progress), \
                 patch.object(procesos, "guardar_progreso"), \
                 patch.object(procesos, "cargar_mapa_mercados", return_value={"dominios": {domain: {"mercado": "AR"}}}), \
                 patch.object(procesos, "calcular_fingerprint_motor_scrapers", return_value="engine-v1"), \
                 patch("generador.validador.verificar_soporte_paginacion", return_value=(True, "OK")):
                result = procesos.auditar_scrapers_archivados()

            self.assertEqual(result["inventario"], 1)
            self.assertEqual(result["sin_dominio"], 0)
            self.assertEqual(result["dominios_mapa_clasificacion"], 1)
            record = progress["scrapers_auditoria_contrato_archivos"][os.path.basename(path)]
            self.assertEqual(record["dominio"], domain)
            self.assertEqual(record["fuente_dominio"], "mapa_mercados_tiendas")

    def test_updated_domain_map_reaudits_previously_unmatched_archive_file(self):
        domain = "late-map.example.com"
        progress = {}
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_scraper(directory, domain)
            with patch.object(procesos, "OUT_DIR", directory), \
                 patch.object(procesos, "cargar_progreso", return_value=progress), \
                 patch.object(procesos, "guardar_progreso"), \
                 patch.object(
                     procesos,
                     "cargar_mapa_mercados",
                     side_effect=[{"dominios": {}}, {"dominios": {domain: {"mercado": "AR"}}}],
                 ), \
                 patch.object(procesos, "calcular_fingerprint_motor_scrapers", return_value="engine-v1"), \
                 patch("generador.validador.verificar_soporte_paginacion", return_value=(True, "OK")) as validate:
                first = procesos.auditar_scrapers_archivados()
                second = procesos.auditar_scrapers_archivados()

            self.assertEqual(first["sin_dominio"], 1)
            self.assertEqual(second["sin_dominio"], 0)
            self.assertEqual(second["auditados"], 1)
            self.assertEqual(second["procesados_lote"], 1)
            self.assertEqual(
                progress["scrapers_auditoria_contrato_archivos"][os.path.basename(path)]["fuente_dominio"],
                "mapa_mercados_tiendas",
            )
            self.assertEqual(validate.call_count, 2)



    def test_audit_rotates_after_previous_batch_when_cached_hashes_are_stale(self):
        domains = [
            "alpha.example.com",
            "bravo.example.com",
            "charlie.example.com",
            "delta.example.com",
        ]
        progress = {
            "scrapers_auditoria_contrato": {
                "ultimo_lote": [
                    "scraper_alpha_example_com.py",
                    "scraper_bravo_example_com.py",
                ]
            },
            "scrapers_auditoria_contrato_archivos": {
                "scraper_alpha_example_com.py": {
                    "dominio": domains[0],
                    "status": "CONFORME_CONTRATO",
                    "code_sha256": "stale-alpha",
                    "engine_fingerprint": "engine-v1",
                },
                "scraper_bravo_example_com.py": {
                    "dominio": domains[1],
                    "status": "CONFORME_CONTRATO",
                    "code_sha256": "stale-bravo",
                    "engine_fingerprint": "engine-v1",
                },
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            paths = [self._write_scraper(directory, domain) for domain in domains]
            with patch.object(procesos, "OUT_DIR", directory), \
                 patch.object(
                     procesos,
                     "cargar_mapa_mercados",
                     return_value={"dominios": {domain: {"mercado": "AR"} for domain in domains}},
                 ), \
                 patch.object(procesos, "cargar_progreso", return_value=progress), \
                 patch.object(procesos, "guardar_progreso"), \
                 patch.object(procesos, "calcular_fingerprint_motor_scrapers", return_value="engine-v1"), \
                 patch("generador.validador.verificar_soporte_paginacion", return_value=(True, "OK")) as validate:
                first = procesos.auditar_scrapers_archivados(limite_archivos=2)
                second = procesos.auditar_scrapers_archivados(limite_archivos=2)
                third = procesos.auditar_scrapers_archivados(limite_archivos=2)

            self.assertEqual(first["ultimo_lote"], [
                os.path.basename(paths[2]),
                os.path.basename(paths[3]),
            ])
            self.assertEqual(first["cursor_inicio_lote"], os.path.basename(paths[2]))
            self.assertEqual(first["cursor_ultimo_archivo"], os.path.basename(paths[3]))
            self.assertEqual(second["ultimo_lote"], [
                os.path.basename(paths[0]),
                os.path.basename(paths[1]),
            ])
            self.assertEqual(second["auditados"], 4)
            self.assertEqual(second["pendientes"], 0)
            self.assertEqual(second["completo"], 1)
            self.assertEqual(third["procesados_lote"], 0)
            self.assertEqual(third["completo"], 1)
            self.assertEqual(validate.call_count, 4)

    def test_unmapped_pending_migration_result_is_cached_until_inputs_change(self):
        progress = {}
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_scraper(directory, "unknown_archive", as_slug=True)
            with patch.object(procesos, "OUT_DIR", directory), \
                 patch.object(procesos, "cargar_mapa_mercados", return_value={"dominios": {}}), \
                 patch.object(procesos, "cargar_progreso", return_value=progress), \
                 patch.object(procesos, "guardar_progreso"), \
                 patch.object(procesos, "calcular_fingerprint_motor_scrapers", return_value="engine-v1"), \
                 patch(
                     "generador.validador.verificar_soporte_paginacion",
                     return_value=(False, "QUEUE_DEDUP_REQUIRED"),
                 ) as validate:
                first = procesos.auditar_scrapers_archivados(limite_archivos=150)
                second = procesos.auditar_scrapers_archivados(limite_archivos=150)

            self.assertEqual(first["requieren_migracion"], 1)
            self.assertEqual(first["procesados_lote"], 1)
            self.assertEqual(second["procesados_lote"], 0)
            self.assertEqual(second["auditados"], 1)
            self.assertEqual(second["pendientes"], 0)
            self.assertEqual(second["completo"], 1)
            validate.assert_called_once_with(path)


    def test_audit_recovers_cursor_from_manifest_when_summary_is_missing(self):
        domains = [
            "alpha.example.com",
            "bravo.example.com",
            "charlie.example.com",
            "delta.example.com",
        ]
        progress = {
            "scrapers_auditoria_contrato_archivos": {
                "scraper_alpha_example_com.py": {
                    "dominio": domains[0],
                    "status": "CONFORME_CONTRATO",
                    "code_sha256": "stale-alpha",
                    "engine_fingerprint": "engine-v1",
                    "audited_at": "2026-12-27T01:00:00+00:00",
                },
                "scraper_bravo_example_com.py": {
                    "dominio": domains[1],
                    "status": "CONFORME_CONTRATO",
                    "code_sha256": "stale-bravo",
                    "engine_fingerprint": "engine-v1",
                    "audited_at": "2026-12-27T01:00:00+00:00",
                },
            }
        }
        with tempfile.TemporaryDirectory() as directory:
            paths = [self._write_scraper(directory, domain) for domain in domains]
            with patch.object(procesos, "OUT_DIR", directory), \
                 patch.object(
                     procesos,
                     "cargar_mapa_mercados",
                     return_value={"dominios": {domain: {"mercado": "AR"} for domain in domains}},
                 ), \
                 patch.object(procesos, "cargar_progreso", return_value=progress), \
                 patch.object(procesos, "guardar_progreso"), \
                 patch.object(procesos, "calcular_fingerprint_motor_scrapers", return_value="engine-v1"), \
                 patch("generador.validador.verificar_soporte_paginacion", return_value=(True, "OK")):
                result = procesos.auditar_scrapers_archivados(limite_archivos=1)

            self.assertEqual(result["cursor_origen"], "manifiesto_audited_at")
            self.assertEqual(result["cursor_previo"], os.path.basename(paths[1]))
            self.assertEqual(result["cursor_inicio_lote"], os.path.basename(paths[2]))
            self.assertEqual(result["ultimo_lote"], [os.path.basename(paths[2])])
            self.assertEqual(result["auditados"], 1)
            self.assertEqual(result["pendientes"], 3)
            self.assertEqual(len(progress["scrapers_auditoria_contrato_archivos"]), 3)


    def test_infers_domain_from_unique_static_url_matching_filename_slug(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_scraper(
                directory,
                "digit_eyes_com",
                source='BASE_URL = "https://www.digit-eyes.com/catalog"\n',
                as_slug=True,
            )
            self.assertEqual(
                procesos._inferir_dominio_desde_codigo(path, "digit_eyes_com"),
                "digit-eyes.com",
            )

    def test_infers_registrable_suffix_from_store_subdomain(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_scraper(
                directory,
                "mayszl_com",
                source='BASE_URL = "https://artesanales.catalogo.mayszl.com"\n',
                as_slug=True,
            )
            self.assertEqual(
                procesos._inferir_dominio_desde_codigo(path, "mayszl_com"),
                "mayszl.com",
            )

    def test_infers_compact_com_ar_filename_only_from_matching_url_host(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_scraper(
                directory,
                "ferreteradellitoralsrlcomar",
                source='BASE_URL = "https://www.ferreteradellitoralsrl.com.ar"\n',
                as_slug=True,
            )
            self.assertEqual(
                procesos._inferir_dominio_desde_codigo(path, "ferreteradellitoralsrlcomar"),
                "ferreteradellitoralsrl.com.ar",
            )

    def test_refuses_ambiguous_source_hosts_with_same_filename_slug(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_scraper(
                directory,
                "shop_example_com",
                source=(
                    'BASE_URL = "https://shop.example.com"\n'
                    'MIRROR_URL = "https://shop-example.com"\n'
                ),
                as_slug=True,
            )
            self.assertEqual(
                procesos._inferir_dominio_desde_codigo(path, "shop_example_com"),
                "",
            )

    def test_archive_audit_uses_source_url_only_when_domain_maps_miss(self):
        progress = {}
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_scraper(
                directory,
                "canonical_example_com",
                source='BASE_URL = "https://www.canonical.example.com/store"\n',
                as_slug=True,
            )
            with (
                patch.object(procesos, "OUT_DIR", directory),
                patch.object(procesos, "cargar_mapa_mercados", return_value={"dominios": {}}),
                patch.object(procesos, "cargar_progreso", return_value=progress),
                patch.object(procesos, "guardar_progreso"),
                patch.object(procesos, "calcular_fingerprint_motor_scrapers", return_value="engine-v1"),
                patch.object(procesos, "_validar_contrato_scraper_actual", return_value=(True, "OK", False)) as validate,
            ):
                result = procesos.auditar_scrapers_archivados()

            self.assertEqual(result["sin_dominio"], 0)
            self.assertEqual(result["conformes"], 1)
            record = progress["scrapers_auditoria_contrato_archivos"][os.path.basename(path)]
            self.assertEqual(record["dominio"], "canonical.example.com")
            self.assertEqual(record["fuente_dominio"], "url_base_codigo")
            validate.assert_called_once()



if __name__ == "__main__":
    unittest.main()
