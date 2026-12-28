import ast
import unittest

from generador.sintetizador import REGLAS_SCRAPER_PROMPT
from generador.validador import (
    verificar_codigo_soporte_paginacion,
    verificar_literales_json_python,
)


class PythonJsonLiteralGuardTests(unittest.TestCase):
    def test_rejects_unquoted_json_literals(self):
        for literal, expected_python in (
            ("true", "True"),
            ("false", "False"),
            ("null", "None"),
        ):
            with self.subTest(literal=literal):
                tree = ast.parse(f"def extraer_producto(url, html):\n    return {literal}\n")
                valid, reason = verificar_literales_json_python(tree)
                self.assertFalse(valid)
                self.assertIn("PYTHON_JSON_LITERAL_UNDEFINED", reason)
                self.assertIn(f"'{expected_python}'", reason)

    def test_contract_blocks_false_before_runtime_smoke_test(self):
        source = "def extraer_producto(url, html):\n    return false\n"
        valid, reason = verificar_codigo_soporte_paginacion(source)
        self.assertFalse(valid)
        self.assertIn("PYTHON_JSON_LITERAL_UNDEFINED", reason)
        self.assertIn("línea 2", reason)

    def test_accepts_native_python_literals(self):
        tree = ast.parse(
            "def extraer_producto(url, html):\n"
            "    return {'enabled': True, 'disabled': False, 'value': None}\n"
        )
        valid, reason = verificar_literales_json_python(tree)
        self.assertTrue(valid, reason)

    def test_ignores_json_words_inside_strings_and_comments(self):
        tree = ast.parse(
            "# false true null are documentation words, not Python names\n"
            "def extraer_producto(url, html):\n"
            "    return {'flag': 'false', 'state': 'true', 'empty': 'null'}\n"
        )
        valid, reason = verificar_literales_json_python(tree)
        self.assertTrue(valid, reason)

    def test_prompt_requires_product_scoped_jsonld_gtin_matching(self):
        self.assertIn("VINCULACIÓN OBLIGATORIA EAN", REGLAS_SCRAPER_PROMPT)
        self.assertIn("NO recolectar GTINs de toda la página", REGLAS_SCRAPER_PROMPT)
        self.assertIn("Si no se demuestra la relación EAN↔producto, devolver", REGLAS_SCRAPER_PROMPT)
        self.assertIn("no sustituirlo por otro GTIN", REGLAS_SCRAPER_PROMPT)


if __name__ == "__main__":
    unittest.main()
