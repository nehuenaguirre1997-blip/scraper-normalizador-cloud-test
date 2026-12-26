import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.pipeline_continuation import actualizar_estado_generacion, escribir_estado_continuacion


class PipelineContinuationTests(unittest.TestCase):
    def test_pending_queue_enables_next_workflow(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "pipeline_continuation.json"
            with patch.dict(os.environ, {"GITHUB_RUN_ID": "12345", "GITHUB_RUN_NUMBER": "7"}):
                estado = escribir_estado_continuacion(
                    pendientes=204,
                    motivo="Fin de ventana cloud",
                    ruta=str(path),
                )

            guardado = json.loads(path.read_text(encoding="utf-8"))
            self.assertTrue(estado["continuar"])
            self.assertTrue(guardado["continuar"])
            self.assertEqual(guardado["pendientes"], 204)
            self.assertEqual(guardado["run_id"], "12345")
            self.assertEqual(guardado["run_number"], "7")
            self.assertEqual(guardado["motivo"], "Fin de ventana cloud")
            self.assertTrue(guardado["generado_en_utc"])

    def test_empty_queue_does_not_enable_next_workflow(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "pipeline_continuation.json"
            estado = escribir_estado_continuacion(
                pendientes=0,
                motivo="Cola finalizada",
                ruta=str(path),
            )

            guardado = json.loads(path.read_text(encoding="utf-8"))
            self.assertFalse(estado["continuar"])
            self.assertFalse(guardado["continuar"])
            self.assertEqual(guardado["pendientes"], 0)

    def test_negative_pending_count_is_clamped_to_zero(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "pipeline_continuation.json"
            estado = escribir_estado_continuacion(
                pendientes=-5,
                ruta=str(path),
            )
            self.assertFalse(estado["continuar"])
            self.assertEqual(estado["pendientes"], 0)

    def test_generation_backlog_alone_enables_next_workflow(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "pipeline_continuation.json"
            estado = escribir_estado_continuacion(
                pendientes=0,
                pendientes_generacion=796,
                motivo="Corte preventivo durante generación",
                ruta=str(path),
            )

            guardado = json.loads(path.read_text(encoding="utf-8"))
            self.assertTrue(estado["continuar"])
            self.assertEqual(guardado["pendientes"], 796)
            self.assertEqual(guardado["pendientes_cola_scrapers"], 0)
            self.assertEqual(guardado["pendientes_generacion"], 796)

    def test_queue_and_generation_backlogs_are_counted_separately(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "pipeline_continuation.json"
            estado = escribir_estado_continuacion(
                pendientes=8,
                pendientes_generacion=17,
                ruta=str(path),
            )

            self.assertTrue(estado["continuar"])
            self.assertEqual(estado["pendientes"], 25)
            self.assertEqual(estado["pendientes_cola_scrapers"], 8)
            self.assertEqual(estado["pendientes_generacion"], 17)

    def test_generation_state_records_current_domain_and_clears_it(self):
        progreso = {}
        actualizar_estado_generacion(progreso, 3, "www.Ejemplo.com.ar")
        self.assertEqual(progreso["pendientes_generacion"], 3)
        self.assertEqual(progreso["generacion_actual"], "ejemplo.com.ar")

        actualizar_estado_generacion(progreso, 0)
        self.assertEqual(progreso["pendientes_generacion"], 0)
        self.assertNotIn("generacion_actual", progreso)

    def test_invalid_generation_backlog_is_clamped_to_zero(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "pipeline_continuation.json"
            estado = escribir_estado_continuacion(
                pendientes=0,
                pendientes_generacion="not-a-number",
                ruta=str(path),
            )
            self.assertFalse(estado["continuar"])
            self.assertEqual(estado["pendientes_generacion"], 0)


if __name__ == "__main__":
    unittest.main()
