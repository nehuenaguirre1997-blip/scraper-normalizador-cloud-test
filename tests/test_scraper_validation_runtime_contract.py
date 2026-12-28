from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from core.scraper_cli import (
    construir_argumentos_contexto,
    construir_entorno_python,
    detectar_opciones_contexto,
)
from generador.validador import (
    ACTIVIDAD_RECIENTE_PRUEBA_SEG,
    MAX_PRODUCTOS_BRUTOS_VALIDACION,
    MIN_PRODUCTOS_VALIDACION,
    TIMEOUT_PRUEBA_EXTENSION_SEG,
    debe_extender_timeout_prueba,
    validar_scraper_en_vivo,
    verificar_imports_core_disponibles,
    verificar_contrato_completo_scraper,
)


ROOT = Path(__file__).resolve().parents[1]


class ScraperValidationRuntimeContractTests(unittest.TestCase):
    def test_missing_internal_core_module_is_rejected_before_smoke_test(self):
        sources = (
            "import core.validation\n",
            "from core.validation import validar_producto\n",
        )
        for source in sources:
            with self.subTest(source=source):
                valid, reason = verificar_imports_core_disponibles(source)
                self.assertFalse(valid)
                self.assertIn("INTERNAL_MODULE_NOT_FOUND: core.validation", reason)

    def test_existing_internal_core_helper_is_accepted(self):
        valid, reason = verificar_imports_core_disponibles(
            "from core.validacion_producto import validar_ean_gs1\n"
        )
        self.assertTrue(valid, reason)
        self.assertEqual(reason, "OK")

    def test_complete_contract_rejects_missing_core_import_before_other_gates(self):
        valid, reason = verificar_contrato_completo_scraper("import core.validation\\n")
        self.assertFalse(valid)
        self.assertIn("INTERNAL_MODULE_NOT_FOUND: core.validation", reason)

    def test_validation_environment_prepends_repo_root_and_preserves_existing_pythonpath(self):
        env = construir_entorno_python(
            {"PYTHONPATH": os.pathsep.join(["/tmp/legacy-python", "/opt/shared"]), "EXTRA": "ok"},
            root_dir=str(ROOT),
        )
        entries = env["PYTHONPATH"].split(os.pathsep)
        self.assertEqual(entries[0], str(ROOT))
        self.assertIn("/tmp/legacy-python", entries)
        self.assertIn("/opt/shared", entries)
        self.assertEqual(env["EXTRA"], "ok")
        self.assertEqual(env["PYTHONIOENCODING"], "utf-8")

    def test_generated_script_can_import_core_from_generated_output_directory(self):
        env = construir_entorno_python(os.environ.copy(), root_dir=str(ROOT))
        with tempfile.TemporaryDirectory() as cwd:
            result = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "from core.scraper_cli import construir_argumentos_contexto; print('CORE_IMPORT_OK')",
                ],
                cwd=cwd,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("CORE_IMPORT_OK", result.stdout)

    def test_context_cli_flags_are_supplied_only_when_script_declares_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "generated.py"
            script.write_text(
                "import argparse\n"
                "parser = argparse.ArgumentParser()\n"
                "parser.add_argument('--base-url', required=True)\n"
                "parser.add_argument('--muestra-url', required=True)\n"
                "parser.add_argument('--max-productos', type=int, default=0)\n",
                encoding="utf-8",
            )
            self.assertEqual(
                detectar_opciones_contexto(script),
                {"--base-url", "--muestra-url"},
            )
            self.assertEqual(
                construir_argumentos_contexto(
                    script,
                    "https://tienda.example/productos/1234567890123/",
                ),
                [
                    "--base-url", "https://tienda.example/",
                    "--muestra-url", "https://tienda.example/productos/1234567890123/",
                ],
            )

    def test_context_flags_do_not_break_scrapers_that_use_only_standard_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "generated.py"
            script.write_text(
                "import argparse\n"
                "parser = argparse.ArgumentParser()\n"
                "parser.add_argument('--max-productos', type=int, default=0)\n"
                "parser.add_argument('--db', default='products.db')\n",
                encoding="utf-8",
            )
            self.assertEqual(
                construir_argumentos_contexto(
                    script,
                    "https://tienda.example/productos/1234567890123/",
                ),
                [],
            )

    def test_existing_context_cli_arguments_are_not_duplicated(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "generated.py"
            script.write_text(
                "import argparse\n"
                "parser = argparse.ArgumentParser()\n"
                "parser.add_argument('--base-url', required=True)\n"
                "parser.add_argument('--muestra-url', required=True)\n",
                encoding="utf-8",
            )
            self.assertEqual(
                construir_argumentos_contexto(
                    script,
                    "https://tienda.example/productos/1234567890123/",
                    argumentos_existentes=["--base-url", "https://custom.example/"],
                ),
                ["--muestra-url", "https://tienda.example/productos/1234567890123/"],
            )



class ScraperValidationTimeoutPolicyTests(unittest.TestCase):
    def test_validation_uses_bounded_raw_oversampling(self):
        import inspect

        self.assertEqual(MIN_PRODUCTOS_VALIDACION, 10)
        self.assertEqual(MAX_PRODUCTOS_BRUTOS_VALIDACION, 30)
        source = inspect.getsource(validar_scraper_en_vivo)
        self.assertIn('str(MAX_PRODUCTOS_BRUTOS_VALIDACION)', source)


    def test_extends_once_when_half_sample_is_valid_and_activity_is_recent(self):
        self.assertTrue(
            debe_extender_timeout_prueba(
                cant_validos=6,
                extension_aplicada=False,
                segundos_desde_actividad=10,
                minimo_productos=10,
            )
        )

    def test_does_not_extend_when_valid_sample_is_below_half(self):
        self.assertFalse(
            debe_extender_timeout_prueba(
                cant_validos=4,
                extension_aplicada=False,
                segundos_desde_actividad=5,
                minimo_productos=10,
            )
        )

    def test_does_not_extend_when_crawler_has_become_inactive(self):
        self.assertFalse(
            debe_extender_timeout_prueba(
                cant_validos=8,
                extension_aplicada=False,
                segundos_desde_actividad=ACTIVIDAD_RECIENTE_PRUEBA_SEG + 1,
                minimo_productos=10,
            )
        )

    def test_does_not_extend_more_than_once(self):
        self.assertFalse(
            debe_extender_timeout_prueba(
                cant_validos=9,
                extension_aplicada=True,
                segundos_desde_actividad=1,
                minimo_productos=10,
            )
        )

    def test_extension_remains_bounded(self):
        self.assertEqual(TIMEOUT_PRUEBA_EXTENSION_SEG, 45)
        self.assertLessEqual(TIMEOUT_PRUEBA_EXTENSION_SEG, 60)


if __name__ == "__main__":
    unittest.main()
