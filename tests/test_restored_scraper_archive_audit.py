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



if __name__ == "__main__":
    unittest.main()
