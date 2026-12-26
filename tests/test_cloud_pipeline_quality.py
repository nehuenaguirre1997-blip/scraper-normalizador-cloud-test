import unittest
from types import SimpleNamespace
from unittest.mock import patch

import test_cloud_pipeline as cloud_pipeline
from generador import triaje


class FakeQuery:
    def __init__(self, client):
        self.client = client
        self.payload = None

    def upsert(self, payload, **_kwargs):
        self.payload = payload
        self.client.payloads.append(payload)
        return self

    def execute(self):
        return SimpleNamespace(data=self.payload)


class FakeSupabase:
    def __init__(self):
        self.payloads = []

    def table(self, _name):
        return FakeQuery(self)


def producto(**overrides):
    item = {
        "ean": "4006381333931",
        "nombre_limpio": "Set de arte Kurecolor con lápices",
        "marca": "Kurecolor",
        "cat1": "ARTISTICA",
        "cat2": "LAPICES Y MARCADORES ARTISTICOS",
    }
    item.update(overrides)
    return item


class TestCloudPipelineQualityGateTests(unittest.TestCase):
    def _triage_store(self, domain):
        return {
            "dominio": domain,
            "plataforma": "Shopify",
            "urls_muestra": [{
                "url": f"https://{domain}/products/sample",
                "ean": "4006381333931",
                "tiene_precio_visible": True,
            }],
        }

    def _patch_triaje_ar(self, progreso, score=(90, "evidencia comercial")):
        return (
            patch.object(triaje, "cargar_progreso", return_value=progreso),
            patch.object(triaje, "guardar_progreso") ,
            patch.object(triaje, "cargar_mapa_mercados", return_value={}),
            patch.object(
                triaje,
                "clasificar_dominio",
                return_value={
                    "mercado": "AR",
                    "estado": "AR_ACTIVO",
                    "confianza": 1.0,
                    "fuente": "evidencia_html",
                    "evidencias": ["EAN y precio observados"],
                },
            ),
            patch.object(triaje, "calcular_score_conveniencia", return_value=score),
            patch.object(triaje, "calcular_fingerprint_motor_scrapers", return_value="sha256:engine-v2"),
        )

    def test_triage_revalidates_legacy_automatic_skips_with_new_verified_evidence(self):
        domain = "store.example.com.ar"
        progreso = {
            "scrapers_validados": [],
            "completados": [],
            "saltados": [domain],
            "saltados_detalle": {},
            "descartados_triaje": [],
            "scrapers_cuarentena": {},
            "cola_internacional": [],
            "cola_revision_mercado": [],
            "cola_ejecucion": [],
        }
        patches = self._patch_triaje_ar(progreso)
        with patch.dict("os.environ", {"GITHUB_RUN_ID": "run-triage-legacy", "GITHUB_RUN_ATTEMPT": "1"}):
            with patches[0], patches[1] as save, patches[2], patches[3], patches[4], patches[5]:
                pendientes = triaje.obtener_pendientes_ordenadas([self._triage_store(domain)], {})
        self.assertEqual(len(pendientes), 1)
        self.assertEqual(pendientes[0][2]["dominio"], domain)
        self.assertNotIn(domain, progreso["saltados"])
        self.assertEqual(len(progreso["saltados_historial"]), 1)
        self.assertEqual(
            progreso["saltados_historial"][0]["motivo_revalidacion"],
            "SALTADO_LEGACY_REVALIDADO_POR_NUEVA_EVIDENCIA",
        )
        self.assertEqual(progreso["saltados_revalidacion_workflow_count"], 1)
        save.assert_called_once()

    def test_triage_keeps_skip_when_shared_engine_fingerprint_has_not_changed(self):
        domain = "store.example.com.ar"
        progreso = {
            "scrapers_validados": [],
            "completados": [],
            "saltados": [domain],
            "saltados_detalle": {
                domain: {
                    "engine_fingerprint": "sha256:engine-v2",
                    "actualizado_en": "2026-12-26T00:00:00Z",
                    "motivo": "sin mejora",
                }
            },
            "descartados_triaje": [],
            "scrapers_cuarentena": {},
            "cola_internacional": [],
            "cola_revision_mercado": [],
            "cola_ejecucion": [],
        }
        patches = self._patch_triaje_ar(progreso)
        with patch.dict("os.environ", {"GITHUB_RUN_ID": "run-triage-same", "GITHUB_RUN_ATTEMPT": "1"}):
            with patches[0], patches[1] as save, patches[2], patches[3], patches[4], patches[5]:
                pendientes = triaje.obtener_pendientes_ordenadas([self._triage_store(domain)], {})
        self.assertEqual(pendientes, [])
        self.assertIn(domain, progreso["saltados"])
        self.assertFalse(progreso.get("saltados_historial"))
        self.assertFalse(progreso.get("saltados_revalidacion_workflow_count"))
        save.assert_not_called()

    def test_triage_reopens_at_most_four_legacy_skips_per_workflow(self):
        domains = [f"store-{index}.com.ar" for index in range(5)]
        progreso = {
            "scrapers_validados": [],
            "completados": [],
            "saltados": domains.copy(),
            "saltados_detalle": {},
            "descartados_triaje": [],
            "scrapers_cuarentena": {},
            "cola_internacional": [],
            "cola_revision_mercado": [],
            "cola_ejecucion": [],
        }
        patches = self._patch_triaje_ar(progreso)
        with patch.dict("os.environ", {"GITHUB_RUN_ID": "run-triage-cap", "GITHUB_RUN_ATTEMPT": "1"}):
            with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
                pendientes = triaje.obtener_pendientes_ordenadas(
                    [self._triage_store(domain) for domain in domains],
                    {},
                )
        self.assertEqual(len(pendientes), 4)
        self.assertEqual(progreso["saltados_revalidacion_workflow_count"], 4)
        self.assertEqual(len(progreso["saltados_historial"]), 4)
        self.assertEqual(progreso["saltados"], [domains[-1]])

    def test_triage_respects_skip_budget_already_consumed_by_queue_seeding(self):
        domain = "store.example.com.ar"
        progreso = {
            "scrapers_validados": [],
            "completados": [],
            "saltados": [domain],
            "saltados_detalle": {},
            "descartados_triaje": [],
            "scrapers_cuarentena": {},
            "cola_internacional": [],
            "cola_revision_mercado": [],
            "cola_ejecucion": [],
            "saltados_revalidacion_workflow_id": "github:run-shared-budget:1",
            "saltados_revalidacion_workflow_count": 4,
        }
        patches = self._patch_triaje_ar(progreso)
        with patch.dict("os.environ", {"GITHUB_RUN_ID": "run-shared-budget", "GITHUB_RUN_ATTEMPT": "1"}):
            with patches[0], patches[1] as save, patches[2], patches[3], patches[4], patches[5]:
                pendientes = triaje.obtener_pendientes_ordenadas([self._triage_store(domain)], {})
        self.assertEqual(pendientes, [])
        self.assertIn(domain, progreso["saltados"])
        self.assertEqual(progreso["saltados_revalidacion_workflow_count"], 4)
        save.assert_not_called()

    def test_triage_respects_quarantine_budget_already_consumed_by_queue_seeding(self):
        domain = "quarantined.example.com.ar"
        progreso = {
            "scrapers_validados": [],
            "completados": [],
            "saltados": [],
            "saltados_detalle": {},
            "descartados_triaje": [],
            "scrapers_cuarentena": {
                domain: {
                    "actualizado_en": "2026-12-24T00:00:00Z",
                    "motivo": "legacy quarantine",
                }
            },
            "cola_internacional": [],
            "cola_revision_mercado": [],
            "cola_ejecucion": [],
            "cuarentena_revalidacion_workflow_id": "github:run-shared-quarantine:1",
            "cuarentena_revalidacion_workflow_count": 8,
        }
        patches = self._patch_triaje_ar(progreso)
        with patch.dict("os.environ", {"GITHUB_RUN_ID": "run-shared-quarantine", "GITHUB_RUN_ATTEMPT": "1"}):
            with patches[0], patches[1] as save, patches[2], patches[3], patches[4], patches[5]:
                pendientes = triaje.obtener_pendientes_ordenadas([self._triage_store(domain)], {})
        self.assertEqual(pendientes, [])
        self.assertIn(domain, progreso["scrapers_cuarentena"])
        self.assertEqual(progreso["cuarentena_revalidacion_workflow_count"], 8)
        save.assert_not_called()

    def test_triage_does_not_revalidate_skips_outside_argentina(self):
        domain = "store.example.com"
        progreso = {
            "scrapers_validados": [],
            "completados": [],
            "saltados": [domain],
            "saltados_detalle": {},
            "descartados_triaje": [],
            "scrapers_cuarentena": {},
            "cola_internacional": [],
            "cola_revision_mercado": [],
            "cola_ejecucion": [],
        }
        patches = list(self._patch_triaje_ar(progreso))
        patches[3] = patch.object(
            triaje,
            "clasificar_dominio",
            return_value={
                "mercado": "EC",
                "estado": "INTERNACIONAL",
                "confianza": 1.0,
                "fuente": "tld",
                "evidencias": [".com sin evidencia argentina"],
            },
        )
        with patch.dict("os.environ", {"GITHUB_RUN_ID": "run-triage-non-ar", "GITHUB_RUN_ATTEMPT": "1"}):
            with patches[0], patches[1] as save, patches[2], patches[3], patches[4], patches[5]:
                pendientes = triaje.obtener_pendientes_ordenadas([self._triage_store(domain)], {})
        self.assertEqual(pendientes, [])
        self.assertIn(domain, progreso["saltados"])
        self.assertIn(domain, progreso["cola_internacional"])
        self.assertFalse(progreso.get("saltados_revalidacion_workflow_count"))
        save.assert_called_once()

    def test_triage_revalidates_only_old_quarantines_and_clears_duplicate_skip(self):
        from datetime import datetime, timedelta, timezone

        domain = "oldstore.example.com.ar"
        old_timestamp = (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat()
        progreso = {
            "scrapers_validados": [],
            "completados": [],
            "saltados": [domain],
            "saltados_detalle": {},
            "descartados_triaje": [],
            "scrapers_cuarentena": {
                domain: {
                    "motivo": "dos reparaciones fallidas",
                    "actualizado_en": old_timestamp,
                }
            },
            "scrapers_reparaciones": {domain: {"fallos_consecutivos": 2}},
            "cola_internacional": [],
            "cola_revision_mercado": [],
            "cola_ejecucion": [],
        }
        patches = self._patch_triaje_ar(progreso)
        with patch.dict("os.environ", {"GITHUB_RUN_ID": "run-triage-quarantine", "GITHUB_RUN_ATTEMPT": "1"}):
            with patches[0], patches[1] as save, patches[2], patches[3], patches[4], patches[5]:
                pendientes = triaje.obtener_pendientes_ordenadas([self._triage_store(domain)], {})
        self.assertEqual(len(pendientes), 1)
        self.assertNotIn(domain, progreso["scrapers_cuarentena"])
        self.assertNotIn(domain, progreso["saltados"])
        self.assertEqual(len(progreso["scrapers_cuarentena_historial"]), 1)
        self.assertEqual(len(progreso["saltados_historial"]), 1)
        self.assertEqual(progreso["cuarentena_revalidacion_workflow_count"], 1)
        save.assert_called_once()

    def _patch_config(self, fake, decisiones, qa_ok=True, mensaje="GEMINI_QA_LOTE"):
        return (
            patch.object(cloud_pipeline, "SUPABASE_URL", "https://example.supabase.co"),
            patch.object(cloud_pipeline, "SUPABASE_KEY", "server-test-key"),
            patch.object(cloud_pipeline, "create_client", return_value=fake),
            patch.object(
                cloud_pipeline,
                "auditar_lote_semantico_gemini",
                return_value=(qa_ok, decisiones, mensaje),
            ),
        )

    def test_only_semantically_approved_batch_reaches_products_test(self):
        fake = FakeSupabase()
        decisions = {0: {"estado": "APROBADO", "motivo": ""}}
        patches = self._patch_config(fake, decisions)
        with patches[0], patches[1], patches[2], patches[3] as auditor:
            saved = cloud_pipeline.guardar_en_supabase([producto()])

        self.assertEqual(saved, 1)
        self.assertEqual(len(fake.payloads), 1)
        auditor.assert_called_once_with(
            [{
                "ean": "4006381333931",
                "nombre": "Set de arte Kurecolor con lápices",
                "marca": "Kurecolor",
                "cat1": "ARTISTICA",
                "cat2": "LAPICES Y MARCADORES ARTISTICOS",
            }],
            dominio_origen="test_cloud_pipeline",
        )

    def test_rejected_or_reviewed_decision_blocks_the_whole_batch(self):
        for state in ("RECHAZADO", "REVISION"):
            with self.subTest(state=state):
                fake = FakeSupabase()
                decisions = {0: {"estado": state, "motivo": "No hay evidencia suficiente."}}
                patches = self._patch_config(fake, decisions)
                with patches[0], patches[1], patches[2], patches[3]:
                    with self.assertRaisesRegex(ValueError, "GEMINI_QA_BLOQUEA_UPSERT"):
                        cloud_pipeline.guardar_en_supabase([producto()])
                self.assertEqual(fake.payloads, [])

    def test_unavailable_or_incomplete_gemini_response_fails_closed(self):
        scenarios = [
            (False, {}, "GEMINI_QA_NO_DISPONIBLE"),
            (True, {}, "respuesta incompleta"),
        ]
        for qa_ok, decisions, message in scenarios:
            with self.subTest(qa_ok=qa_ok, message=message):
                fake = FakeSupabase()
                patches = self._patch_config(fake, decisions, qa_ok=qa_ok, mensaje=message)
                with patches[0], patches[1], patches[2], patches[3]:
                    with self.assertRaisesRegex(ValueError, "GEMINI_QA_BLOQUEA_UPSERT"):
                        cloud_pipeline.guardar_en_supabase([producto()])
                self.assertEqual(fake.payloads, [])


if __name__ == "__main__":
    unittest.main()
