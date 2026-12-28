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
            "from core.crawler_queue import ColaURLsDeduplicada, cargar_urls_visitadas\n"
            "visitadas_set = cargar_urls_visitadas(cursor.fetchall())\n"
            "cola = ColaURLsDeduplicada(visitadas=visitadas_set, max_pendientes=10000)\n"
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
        source = self._source().replace(
            "for url_muestra in todas_muestras:\\n"
            "    cola.appendleft(url_muestra)\\n",
            "cola.appendleft(todas_muestras[0])\\n",
        )
        ok, message = verificar_semillas_muestra_en_codigo(source, self.URLS)
        self.assertFalse(ok)
        self.assertIn("SAMPLE_SEEDS_PRIORITY_REQUIRED", message)

    def test_allows_empty_verified_sample_list_for_legacy_contexts(self):
        ok, message = verificar_semillas_muestra_en_codigo("pass\n", [])
        self.assertTrue(ok, message)


    def test_rejects_seeds_added_to_a_different_queue(self):
        source = self._source().replace(
            "cola.appendleft(url_muestra)",
            "cola_auxiliar.appendleft(url_muestra)",
        )
        ok, message = verificar_semillas_muestra_en_codigo(source, self.URLS)
        self.assertFalse(ok)
        self.assertIn("SAMPLE_SEEDS_PRIORITY_REQUIRED", message)

    def test_rejects_non_deduplicated_queue_for_seed_urls(self):
        source = self._source().replace(
            "from core.crawler_queue import ColaURLsDeduplicada, cargar_urls_visitadas",
            "from collections import deque",
        ).replace(
            "visitadas_set = cargar_urls_visitadas(cursor.fetchall())\n"
            "cola = ColaURLsDeduplicada(visitadas=visitadas_set, max_pendientes=10000)",
            "cola = deque()",
        )
        ok, message = verificar_semillas_muestra_en_codigo(source, self.URLS)
        self.assertFalse(ok)
        self.assertIn("SAMPLE_SEEDS_QUEUE_REQUIRED", message)


if __name__ == "__main__":
    unittest.main()
