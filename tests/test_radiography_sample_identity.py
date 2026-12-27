import unittest
from unittest.mock import patch

from bs4 import BeautifulSoup

from generador import radiografia


class FakeResponse:
    def __init__(self, url: str, html: str):
        self.url = url
        self.text = html
        self.status_code = 200
        self.headers = {"Content-Type": "text/html; charset=utf-8"}

    def raise_for_status(self):
        return None


class RadiographySampleIdentityTests(unittest.TestCase):
    URL = "https://www.farmacialeloir.com.ar/3509-dermaglos-protector-solar-fps50-ninos-spray-continuo"
    PRODUCT = "Dermaglós Protector Solar Fps50 Niños Spray Continuo X 170ml"
    EAN_PAGE = "7793742003738"
    EAN_RELATED = "7793742003790"

    def _html(self, include_jsonld: bool = False) -> str:
        jsonld = ""
        if include_jsonld:
            jsonld = (
                '<script type="application/ld+json">'
                + '{"@type":"Product","url":"' + self.URL
                + '","name":"' + self.PRODUCT
                + '","gtin13":"' + self.EAN_PAGE + '"}'
                + '</script>'
            )
        return f"""
        <html><head>{jsonld}</head><body>
          <main class="product-detail">
            <h1>{self.PRODUCT}</h1>
            <section class="product-codes"><h2>CODIGOS</h2><span>EAN {self.EAN_PAGE}</span></section>
          </main>
          <aside class="related-products"><div>EAN {self.EAN_RELATED}</div></aside>
        </body></html>
        """

    def test_ean_in_related_products_is_not_product_context(self):
        soup = BeautifulSoup(self._html(), "html.parser")
        metodo = radiografia._ean_en_contexto_producto(
            soup, self.URL, self.EAN_RELATED, self.PRODUCT
        )
        self.assertEqual(metodo, "")

    def test_ean_inside_main_product_container_is_contextual(self):
        soup = BeautifulSoup(self._html(), "html.parser")
        metodo = radiografia._ean_en_contexto_producto(
            soup, self.URL, self.EAN_PAGE, self.PRODUCT
        )
        self.assertEqual(metodo, "contenedor_h1_producto")

    def test_exact_product_jsonld_gtin_is_contextual(self):
        soup = BeautifulSoup(self._html(include_jsonld=True), "html.parser")
        metodo = radiografia._ean_en_contexto_producto(
            soup, self.URL, self.EAN_PAGE, self.PRODUCT
        )
        self.assertEqual(metodo, "jsonld_url_producto")

    def test_product_reference_matches_h1_after_normalization(self):
        self.assertTrue(
            radiografia._coincide_producto_con_titulo(
                "DERMAGLOS Protector Solar FPS50 Ninos Spray Continuo x 170 ml",
                self.PRODUCT,
            )
        )
        self.assertFalse(
            radiografia._coincide_producto_con_titulo(
                "Dermaglós Protector Solar FPS30 Emulsión",
                self.PRODUCT,
            )
        )

    def test_unverified_global_ean_is_not_passed_as_expected_ean(self):
        html = self._html()
        muestra = {"url": self.URL, "ean": self.EAN_RELATED, "producto": self.PRODUCT}
        with (
            patch.object(radiografia, "cargar_sensores_evolutivos", return_value=radiografia.DEFAULT_SENSORES),
            patch.object(radiografia.requests, "get", return_value=FakeResponse(self.URL, html)),
            patch.object(radiografia, "obtener_pistas_sitemap", return_value={}),
        ):
            url, _, datos = radiografia.extraer_radiografia_pagina({
                "dominio": "farmacialeloir.com.ar",
                "plataforma": "A medida / Otro",
                "urls_muestra": [muestra],
            })

        self.assertEqual(url, self.URL)
        self.assertEqual(datos["ean_esperado_muestra_1"], "")
        self.assertEqual(datos["ean_entrada_original_muestra_1"], self.EAN_RELATED)
        self.assertTrue(datos["ean_ref_presente_html"])
        self.assertFalse(datos["ean_ref_contextual_producto"])
        self.assertEqual(datos["ean_ref_metodo_contexto"], "producto_h1_sin_ean_referencial")

    def test_contextual_ean_remains_mandatory_when_other_eans_exist(self):
        html = self._html(include_jsonld=True)
        muestra = {"url": self.URL, "ean": self.EAN_PAGE, "producto": self.PRODUCT}
        with (
            patch.object(radiografia, "cargar_sensores_evolutivos", return_value=radiografia.DEFAULT_SENSORES),
            patch.object(radiografia.requests, "get", return_value=FakeResponse(self.URL, html)),
            patch.object(radiografia, "obtener_pistas_sitemap", return_value={}),
        ):
            _, _, datos = radiografia.extraer_radiografia_pagina({
                "dominio": "farmacialeloir.com.ar",
                "plataforma": "A medida / Otro",
                "urls_muestra": [muestra],
            })

        self.assertEqual(datos["ean_esperado_muestra_1"], self.EAN_PAGE)
        self.assertTrue(datos["ean_ref_contextual_producto"])
        self.assertEqual(datos["ean_ref_metodo_contexto"], "jsonld_url_producto")


if __name__ == "__main__":
    unittest.main()
