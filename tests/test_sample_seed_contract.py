import unittest

from generador.validador import verificar_semillas_muestra_en_codigo


class SampleSeedContractTests(unittest.TestCase):
    URLS = [
        f"https://tienda.example.com.ar/producto/{indice}"
        for indice in range(1, 4)
    ]

    def _source(self, urls=None, appendleft=True):
        urls = self.URLS if urls is None else urls
        seeds = ",\n    ".join(repr(url) for url in urls)
        method = "appendleft" if appendleft else "append"
        return (
            "todas_muestras = [\n    " + seeds + "\n]\n"
            "for url_muestra in todas_muestras:\n"
            f"    cola.{method}(url_muestra)\n"
            "while cola:\n"
            "    url_actual = cola.popleft()\n"
        )

    def test_accepts_all_verified_urls_when_seeded_by_priority(self):
        ok, message = verificar_semillas_muestra_en_codigo(
            self._source(),
            self.URLS,
        )
        self.assertTrue(ok, message)
        self.assertIn("3 URLs", message)

    def test_rejects_omitted_verified_sample(self):
        ok, message = verificar_semillas_muestra_en_codigo(
            self._source(self.URLS[:2]),
            self.URLS,
        )
        self.assertFalse(ok)
        self.assertIn("SAMPLE_SEEDS_REQUIRED", message)
        self.assertIn("faltan 1 de 3", message)

    def test_rejects_samples_not_seeded_with_appendleft(self):
        ok, message = verificar_semillas_muestra_en_codigo(
            self._source(appendleft=False),
            self.URLS,
        )
        self.assertFalse(ok)
        self.assertIn("SAMPLE_SEEDS_PRIORITY_REQUIRED", message)

    def test_rejects_sample_list_that_is_not_iterated(self):
        source = (
            "todas_muestras = " + repr(self.URLS) + "\n"
            "cola.appendleft('https://tienda.example.com.ar/otra')\n"
        )
        ok, message = verificar_semillas_muestra_en_codigo(source, self.URLS)
        self.assertFalse(ok)
        self.assertIn("SAMPLE_SEEDS_PRIORITY_REQUIRED", message)

    def test_allows_empty_verified_sample_list_for_legacy_contexts(self):
        ok, message = verificar_semillas_muestra_en_codigo("pass\n", [])
        self.assertTrue(ok, message)


if __name__ == "__main__":
    unittest.main()
