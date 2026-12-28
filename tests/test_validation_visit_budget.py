import unittest

from generador.validador import calcular_limite_visitas_validacion


class ValidationVisitBudgetTests(unittest.TestCase):
    def test_minimum_window_allows_more_than_10_products_when_sample_list_is_small(self):
        self.assertEqual(calcular_limite_visitas_validacion(0), 50)
        self.assertEqual(calcular_limite_visitas_validacion(1), 50)
        self.assertEqual(calcular_limite_visitas_validacion(6), 50)
        self.assertEqual(calcular_limite_visitas_validacion(30), 50)

    def test_visit_window_scales_with_large_sample_lists_but_never_exceeds_100(self):
        self.assertEqual(calcular_limite_visitas_validacion(31), 51)
        self.assertEqual(calcular_limite_visitas_validacion(80), 100)
        self.assertEqual(calcular_limite_visitas_validacion(200), 100)

    def test_invalid_sample_count_uses_safe_minimum_window(self):
        self.assertEqual(calcular_limite_visitas_validacion(None), 50)
        self.assertEqual(calcular_limite_visitas_validacion("no-numero"), 50)
        self.assertEqual(calcular_limite_visitas_validacion(-10), 50)


if __name__ == "__main__":
    unittest.main()
