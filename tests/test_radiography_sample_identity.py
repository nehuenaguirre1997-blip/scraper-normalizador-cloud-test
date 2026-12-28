import json
import unittest
from unittest.mock import patch

from bs4 import BeautifulSoup

from generador import radiografia
from generador.sintetizador import REGLAS_SCRAPER_PROMPT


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

    @staticmethod
    def _gtin13(indice: int) -> str:
        cuerpo = f"779{int(indice):09d}"
        suma = sum(
            int(digito) * (3 if posicion % 2 == 0 else 1)
            for posicion, digito in enumerate(reversed(cuerpo))
        )
        verificador = (10 - (suma % 10)) % 10
        return cuerpo + str(verificador)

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


    def test_related_microdata_product_is_not_main_product_ean(self):
        html = f"""
        <html><body>
          <main class="product-detail">
            <h1>{self.PRODUCT}</h1>
            <section class="related-products">
              <article itemscope itemtype="https://schema.org/Product">
                <span itemprop="name">Otro producto solar FPS30</span>
                <meta itemprop="gtin13" content="{self.EAN_RELATED}">
                <link itemprop="url" href="/otro-producto">
              </article>
            </section>
          </main>
        </body></html>
        """
        soup = BeautifulSoup(html, "html.parser")
        metodo = radiografia._ean_en_contexto_producto(
            soup, self.URL, self.EAN_RELATED, self.PRODUCT
        )
        self.assertEqual(metodo, "")

    def test_main_product_microdata_scope_is_accepted(self):
        html = f"""
        <html><body>
          <main class="product-detail" itemscope itemtype="https://schema.org/Product">
            <h1>{self.PRODUCT}</h1>
            <meta itemprop="gtin13" content="{self.EAN_PAGE}">
            <link itemprop="url" href="{self.URL}">
            <span itemprop="name">{self.PRODUCT}</span>
          </main>
        </body></html>
        """
        soup = BeautifulSoup(html, "html.parser")
        metodo = radiografia._ean_en_contexto_producto(
            soup, self.URL, self.EAN_PAGE, self.PRODUCT
        )
        self.assertEqual(metodo, "itemprop_producto")

    def test_related_block_inside_product_wrapper_is_removed_from_text_fallback(self):
        html = f"""
        <html><body>
          <main class="product-detail">
            <h1>{self.PRODUCT}</h1>
            <section class="related-products"><div>EAN {self.EAN_RELATED}</div></section>
          </main>
        </body></html>
        """
        soup = BeautifulSoup(html, "html.parser")
        metodo = radiografia._ean_en_contexto_producto(
            soup, self.URL, self.EAN_RELATED, self.PRODUCT
        )
        self.assertEqual(metodo, "")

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


    def test_jsonld_context_includes_late_product_nodes_beyond_legacy_excerpt(self):
        nodes = [
            {
                "@type": "Product",
                "name": f"Producto relacionado {i} protector solar",
                "url": f"https://www.farmacialeloir.com.ar/related-{i}",
                "gtin13": f"77937420037{i}",
                "brand": {"@type": "Brand", "name": f"Marca {i}"},
            }
            for i in range(8)
        ]
        nodes.append({
            "@type": "Product",
            "name": self.PRODUCT,
            "url": self.URL,
            "gtin13": self.EAN_PAGE,
            "brand": {"@type": "Brand", "name": "Dermaglós"},
            "sku": "DERMA-170",
        })
        html = (
            '<html><head><script type="application/ld+json">'
            + json.dumps({"@context": "https://schema.org", "@graph": nodes})
            + '</script></head><body><h1>'
            + self.PRODUCT
            + '</h1></body></html>'
        )
        soup = BeautifulSoup(html, "html.parser")

        contexto = radiografia._extraer_contexto_productos_jsonld(
            soup, self.URL, self.PRODUCT
        )

        self.assertEqual(contexto["total_productos_detectados"], 9)
        self.assertEqual(contexto["productos_incluidos"], 9)
        objetivo = next(
            producto for producto in contexto["productos"]
            if producto["nombre"] == self.PRODUCT
        )
        self.assertIn(self.EAN_PAGE, objetivo["gtins"])
        self.assertTrue(objetivo["url_coincide_pagina"])
        self.assertTrue(objetivo["candidato_producto_principal"])
        self.assertEqual(objetivo["marca"], "Dermaglós")

    def test_jsonld_url_match_requires_same_host_and_path(self):
        otra_tienda_misma_ruta = (
            "https://otro-dominio.example"
            + "/3509-dermaglos-protector-solar-fps50-ninos-spray-continuo"
        )
        self.assertFalse(
            radiografia._url_jsonld_coincide_con_pagina(
                otra_tienda_misma_ruta, self.URL
            )
        )
        self.assertTrue(
            radiografia._url_jsonld_coincide_con_pagina(
                self.URL.replace("www.", ""), self.URL
            )
        )

    def test_radiography_exposes_structured_jsonld_product_context(self):
        nodes = [
            {
                "@type": "Product",
                "name": f"Producto relacionado {i} protector solar",
                "url": f"https://www.farmacialeloir.com.ar/related-{i}",
                "gtin13": f"77937420037{i}",
            }
            for i in range(8)
        ]
        nodes.append({
            "@type": "Product",
            "name": self.PRODUCT,
            "url": self.URL,
            "gtin13": self.EAN_PAGE,
            "brand": {"@type": "Brand", "name": "Dermaglós"},
        })
        html = (
            '<html><head><script type="application/ld+json">'
            + json.dumps({"@context": "https://schema.org", "@graph": nodes})
            + '</script></head><body><h1>'
            + self.PRODUCT
            + '</h1><main class="product-detail"><span>EAN '
            + self.EAN_PAGE
            + '</span></main></body></html>'
        )
        muestra = {
            "url": self.URL,
            "ean": self.EAN_PAGE,
            "producto": self.PRODUCT,
        }
        with (
            patch.object(
                radiografia,
                "cargar_sensores_evolutivos",
                return_value=radiografia.DEFAULT_SENSORES,
            ),
            patch.object(
                radiografia.requests,
                "get",
                return_value=FakeResponse(self.URL, html),
            ),
            patch.object(
                radiografia, "obtener_pistas_sitemap", return_value={}
            ),
        ):
            _, _, datos = radiografia.extraer_radiografia_pagina({
                "dominio": "farmacialeloir.com.ar",
                "plataforma": "A medida / Otro",
                "urls_muestra": [muestra],
            })

        contexto = datos["json_ld_productos_contexto"]
        self.assertEqual(contexto["total_productos_detectados"], 9)
        self.assertEqual(contexto["productos_incluidos"], 9)
        objetivo = next(
            producto for producto in contexto["productos"]
            if producto["nombre"] == self.PRODUCT
        )
        self.assertIn(self.EAN_PAGE, objetivo["gtins"])
        self.assertTrue(objetivo["url_coincide_pagina"])


    def test_radiography_preserves_up_to_30_verified_product_urls_for_priority_seeding(self):
        html = self._html(include_jsonld=True)
        muestras = [
            {
                "url": f"https://www.farmacialeloir.com.ar/producto-verificado-{indice}",
                "ean": self.EAN_PAGE if indice == 0 else self._gtin13(indice),
                "producto": self.PRODUCT,
            }
            for indice in range(35)
        ]
        with (
            patch.object(radiografia, "cargar_sensores_evolutivos", return_value=radiografia.DEFAULT_SENSORES),
            patch.object(radiografia.requests, "get", return_value=FakeResponse(self.URL, html)),
            patch.object(radiografia, "obtener_pistas_sitemap", return_value={}),
        ):
            _, _, datos = radiografia.extraer_radiografia_pagina({
                "dominio": "farmacialeloir.com.ar",
                "plataforma": "A medida / Otro",
                "urls_muestra": muestras,
            })

        self.assertEqual(len(datos["todas_urls_muestra_conocidas"]), 30)
        self.assertEqual(
            datos["todas_urls_muestra_conocidas"],
            [muestra["url"] for muestra in muestras[:30]],
        )

    def test_priority_samples_keep_only_one_url_per_verified_ean(self):
        muestras = [
            {"url": "https://tienda.example/producto/1", "ean": "7793742003738"},
            {"url": "https://tienda.example/producto/1-alias", "ean": "779-374-200-3738"},
            {"url": "https://tienda.example/producto/2", "ean": "4006381333931"},
            {"url": "https://tienda.example/producto/3", "ean": "7793742003738"},
            {"url": "https://tienda.example/producto/4", "ean": "7460123477814"},
            {"url": "https://tienda.example/producto/sin-ean"},
        ]

        seleccionadas = radiografia.seleccionar_urls_muestra_prioritarias(muestras)

        self.assertEqual(
            seleccionadas,
            [
                "https://tienda.example/producto/1",
                "https://tienda.example/producto/2",
                "https://tienda.example/producto/4",
            ],
        )

    def test_priority_sample_limit_is_hard_capped_at_30(self):
        muestras = [
            {
                "url": f"https://tienda.example/producto/{indice}",
                "ean": self._gtin13(indice),
            }
            for indice in range(40)
        ]
        self.assertEqual(len(radiografia.seleccionar_urls_muestra_prioritarias(muestras, 100)), 30)

    def test_priority_sample_selector_skips_urls_without_verified_ean(self):
        muestras = [
            {"url": "https://tienda.example/producto/sin-ean"},
            {"url": "https://tienda.example/producto/1", "ean": "7798123970098"},
            {"url": "https://tienda.example/producto/2", "ean": "7798123970097"},
        ]
        self.assertEqual(
            radiografia.seleccionar_urls_muestra_prioritarias(muestras),
            ["https://tienda.example/producto/1"],
        )

    def test_priority_sample_selector_returns_empty_when_limit_is_zero(self):
        muestras = [{"url": "https://tienda.example/producto/1", "ean": "7798123970098"}]
        self.assertEqual(radiografia.seleccionar_urls_muestra_prioritarias(muestras, 0), [])

    def test_generator_prompt_requires_all_known_samples_before_navigation(self):
        self.assertIn("todas_urls_muestra_conocidas", REGLAS_SCRAPER_PROMPT)
        self.assertIn("No reduzcas la lista a seis URLs", REGLAS_SCRAPER_PROMPT)
        self.assertIn("Solo después de sembrar todas las muestras", REGLAS_SCRAPER_PROMPT)



    def test_dipa_product_jsonld_fragment_id_binds_gtin_without_explicit_url(self):
        url = (
            "https://cordoba.dipa.ar/tintos/"
            "49103-las-perdices-malbec-750-cc-7798123970098.html"
        )
        ean = "7798123970098"
        nombre = "LAS PERDICES MALBEC 750CC"
        html = """
        <html><head>
          <script type="application/ld+json">
            {"@context":"https://schema.org","@type":"Organization","name":"DIPA"}
          </script>
          <script type="application/ld+json">
            {"@context":"https://schema.org","@type":"BreadcrumbList",
             "itemListElement":[{"@type":"ListItem","name":"Bebidas"}]}
          </script>
          <script type="application/ld+json">
            {"@context":"https://schema.org","@type":"Product",
             "@id":"#product-snippet-id","name":"LAS PERDICES MALBEC 750CC",
             "gtin13":"7798123970098",
             "brand":{"@type":"Brand","name":"LAS PERDICES"},
             "offers":{"@type":"Offer","price":"6650","url":"https://cordoba.dipa.ar/tintos/49103-las-perdices-malbec-750-cc-7798123970098.html"}}
          </script>
        </head><body><h1>LAS PERDICES MALBEC 750CC</h1></body></html>
        """
        soup = BeautifulSoup(html, "html.parser")

        metodo = radiografia._ean_en_contexto_producto(
            soup, url, ean, nombre
        )
        self.assertEqual(metodo, "jsonld_url_producto")

        contexto = radiografia._extraer_contexto_productos_jsonld(
            soup, url, nombre
        )
        self.assertEqual(contexto["total_productos_detectados"], 1)
        producto = contexto["productos"][0]
        self.assertIn(ean, producto["gtins"])
        self.assertEqual(producto["marca"], "LAS PERDICES")
        self.assertTrue(producto["url_coincide_pagina"])
        self.assertTrue(producto["nombre_coincide_h1"])


    def test_farmaciasnatal_product_gtin_is_not_taken_from_related_jsonld_nodes(self):
        url = "https://farmaciasnatal.com.ar/productos/7509546686042/"
        ean_producto = "7509546686042"
        ean_relacionado_1393 = "7793100111891"
        ean_relacionado_1396 = "7891150049888"
        nombre = "Pasta Dental Colgate Carbon activado 90 gr"

        productos = [
            {
                "@type": "Product",
                "name": f"Producto relacionado {i}",
                "gtin13": f"77931001302{i:02d}",
                "url": f"https://farmaciasnatal.com.ar/productos/relacionado-{i}/",
            }
            for i in range(8)
        ]
        productos[0]["gtin13"] = ean_relacionado_1393
        productos[1]["gtin13"] = ean_relacionado_1396
        productos.append({
            "@type": "Product",
            "name": nombre,
            "gtin13": ean_producto,
            "brand": {"@type": "Brand", "name": "Colgate"},
        })
        html = (
            '<html><head><title>' + nombre + '</title>'
            '<script type="application/ld+json">'
            + json.dumps({"@context": "https://schema.org", "@graph": productos})
            + '</script></head><body><h1>' + nombre + '</h1></body></html>'
        )
        soup = BeautifulSoup(html, "html.parser")

        metodo_correcto = radiografia._ean_en_contexto_producto(
            soup, url, ean_producto, nombre
        )
        metodo_relacionado_1393 = radiografia._ean_en_contexto_producto(
            soup, url, ean_relacionado_1393, nombre
        )
        metodo_relacionado_1396 = radiografia._ean_en_contexto_producto(
            soup, url, ean_relacionado_1396, nombre
        )

        self.assertEqual(metodo_correcto, "jsonld_nombre_producto")
        self.assertEqual(metodo_relacionado_1393, "")
        self.assertEqual(metodo_relacionado_1396, "")
        contexto = radiografia._extraer_contexto_productos_jsonld(
            soup, url, nombre
        )
        self.assertEqual(contexto["total_productos_detectados"], 9)
        objetivo = next(
            producto for producto in contexto["productos"]
            if producto["nombre"] == nombre
        )
        self.assertIn(ean_producto, objetivo["gtins"])
        self.assertEqual(objetivo["marca"], "Colgate")
        self.assertTrue(objetivo["nombre_coincide_h1"])

if __name__ == "__main__":
    unittest.main()
