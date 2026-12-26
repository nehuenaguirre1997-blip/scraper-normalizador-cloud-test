import unittest

import requests
from bs4 import BeautifulSoup
from unittest.mock import Mock, patch

import core.scraper_runner as scraper_runner
from core.scraper_url_policy import (
    dominio_compartir_bloqueado,
    filtrar_enlaces_compartir_html,
)


class ScraperUrlPolicyTests(unittest.TestCase):
    def test_blocks_share_hosts_and_their_subdomains(self):
        cases = {
            "https://api.whatsapp.com/send?text=x": "whatsapp.com",
            "https://web.whatsapp.com/": "whatsapp.com",
            "https://www.whatsappbusiness.com/": "whatsappbusiness.com",
            "https://wa.me/5491112345678": "wa.me",
            "https://www.facebook.com/sharer.php": "facebook.com",
            "https://www.instagram.com/": "instagram.com",
            "https://www.threads.com/": "threads.com",
            "https://www.tiktok.com/": "tiktok.com",
            "https://www.youtube.com/watch?v=123": "youtube.com",
            "https://youtu.be/123": "youtu.be",
            "https://twitter.com/share": "twitter.com",
            "https://x.com/intent/post": "x.com",
            "https://pinterest.com/pin/create/button/": "pinterest.com",
            "https://www.linkedin.com/shareArticle": "linkedin.com",
            "https://t.me/share/url": "t.me",
            "https://telegram.me/share/url": "telegram.me",
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                self.assertEqual(dominio_compartir_bloqueado(url), expected)

    def test_domain_match_is_boundary_aware(self):
        self.assertIsNone(dominio_compartir_bloqueado("https://notwhatsapp.com/send"))
        self.assertIsNone(dominio_compartir_bloqueado("https://whatsapp.com.example.org/"))
        self.assertIsNone(dominio_compartir_bloqueado("https://facebook.com.evil.example/"))
        self.assertEqual(dominio_compartir_bloqueado("https://cdn.api.whatsapp.com/"), "whatsapp.com")

    def test_invalid_and_non_http_urls_do_not_match(self):
        for url in ("", "not a URL", "mailto:ventas@example.com", "tel:+5491112345678"):
            with self.subTest(url=url):
                self.assertIsNone(dominio_compartir_bloqueado(url))

    def test_html_filter_removes_social_share_hrefs_but_keeps_catalog_links(self):
        html = """
        <html><body>
          <a href="https://api.whatsapp.com/send?text=producto">WhatsApp</a>
          <a href="https://www.facebook.com/sharer.php">Facebook</a>
          <a href="https://tiendaroy.com.ar/producto/juguete">Producto</a>
          <a href="/categoria/alimentos">Categoría</a>
          <a href="mailto:ventas@tiendaroy.com.ar">Email</a>
        </body></html>
        """
        cleaned, removed = filtrar_enlaces_compartir_html(
            html,
            "https://tiendaroy.com.ar/producto/ejemplo",
        )
        soup = BeautifulSoup(cleaned, "html.parser")
        hrefs = [a["href"] for a in soup.find_all("a", href=True)]

        self.assertEqual(removed, 2)
        self.assertIn("https://tiendaroy.com.ar/producto/juguete", hrefs)
        self.assertIn("/categoria/alimentos", hrefs)
        self.assertIn("mailto:ventas@tiendaroy.com.ar", hrefs)
        self.assertFalse(any("whatsapp.com" in href or "facebook.com" in href for href in hrefs))

    def test_html_filter_is_noop_when_there_are_no_share_hosts(self):
        html = '<a href="/producto/1">Producto</a><a href="/categoria">Categoría</a>'
        cleaned, removed = filtrar_enlaces_compartir_html(html, "https://tienda.com.ar/")
        self.assertEqual(cleaned, html)
        self.assertEqual(removed, 0)


    def test_filter_preserves_scripts_jsonld_and_unaffected_markup(self):
        html = (
            '<!doctype html><html lang="es"><head>'
            '<script type="application/ld+json">{"@type":"Product","name":"A &amp; B"}</script>'
            '</head><body><a class="share" href="https://api.whatsapp.com/send">Compartir</a>'
            '<a class="product" href="/producto/1" data-id="1">Producto</a>'
            '<script>window.productUrl = "/producto/2";</script>'
            '</body></html>'
        )
        cleaned, removed = filtrar_enlaces_compartir_html(
            html,
            "https://tiendaroy.com.ar/producto/ejemplo",
        )
        self.assertEqual(removed, 1)
        self.assertIn('<!doctype html>', cleaned)
        self.assertIn('{"@type":"Product","name":"A &amp; B"}', cleaned)
        self.assertIn('window.productUrl = "/producto/2";', cleaned)
        self.assertIn('<a class="share">Compartir</a>', cleaned)
        self.assertIn('<a class="product" href="/producto/1" data-id="1">Producto</a>', cleaned)

    def test_runtime_enforces_minimum_interval_even_if_generated_scraper_sets_fast_delay(self):
        ultima_original = scraper_runner._ULTIMA_SOLICITUD_MONOTONIC
        espera_original = scraper_runner.CONTADORES["rate_limit_wait_seconds"]
        scraper_runner._ULTIMA_SOLICITUD_MONOTONIC = None
        scraper_runner.CONTADORES["rate_limit_wait_seconds"] = 0.0
        try:
            with patch.object(scraper_runner, "_intervalo_minimo_http", return_value=0.75):
                with patch.object(scraper_runner.time, "monotonic", side_effect=[100.0, 100.0, 100.2, 100.75]):
                    with patch.object(scraper_runner.time, "sleep") as dormir:
                        primera = scraper_runner._esperar_intervalo_minimo_http("https://tienda.com.ar/a")
                        segunda = scraper_runner._esperar_intervalo_minimo_http("https://tienda.com.ar/b")
            self.assertEqual(primera, 0.0)
            self.assertAlmostEqual(segunda, 0.55)
            dormir.assert_called_once()
            self.assertAlmostEqual(dormir.call_args.args[0], 0.55)
            self.assertAlmostEqual(scraper_runner.CONTADORES["rate_limit_wait_seconds"], 0.55)
        finally:
            scraper_runner._ULTIMA_SOLICITUD_MONOTONIC = ultima_original
            scraper_runner.CONTADORES["rate_limit_wait_seconds"] = espera_original

    def test_runtime_scrubs_html_before_generated_scraper_receives_it(self):
        original_request = requests.sessions.Session.request
        original_send = requests.sessions.Session.send
        original_counters = dict(scraper_runner.CONTADORES)
        html = (
            '<html><body><a href="https://api.whatsapp.com/send">Share</a>'
            '<a href="/producto/1">Product</a></body></html>'
        )

        def fake_send(session, request, **kwargs):
            response = requests.Response()
            response.status_code = 200
            response.url = request.url
            response.request = request
            response.headers["Content-Type"] = "text/html; charset=utf-8"
            response.encoding = "utf-8"
            response._content = html.encode("utf-8")
            response._content_consumed = True
            return response

        try:
            requests.sessions.Session.send = fake_send
            self.assertTrue(scraper_runner._instalar_interceptor_requests())
            response = requests.get("https://tiendaroy.com.ar/producto/ejemplo", timeout=1)
            self.assertNotIn("api.whatsapp.com", response.text)
            self.assertIn('href="/producto/1"', response.text)
            self.assertEqual(scraper_runner.CONTADORES["filtered_share_links"], 1)
        finally:
            requests.sessions.Session.request = original_request
            requests.sessions.Session.send = original_send
            scraper_runner.CONTADORES.clear()
            scraper_runner.CONTADORES.update(original_counters)
            scraper_runner._ORIGINAL_REQUEST = None
            scraper_runner._ORIGINAL_SEND = None

    def test_runtime_returns_empty_response_without_network_for_share_hosts(self):
        original_request = requests.sessions.Session.request
        original_send = requests.sessions.Session.send
        original_counters = dict(scraper_runner.CONTADORES)
        blocked_network_send = Mock(side_effect=AssertionError("La red no debe ser invocada"))
        try:
            requests.sessions.Session.send = blocked_network_send
            self.assertTrue(scraper_runner._instalar_interceptor_requests())
            response = requests.get("https://api.whatsapp.com/send?text=producto", timeout=1)
            self.assertEqual(response.status_code, 204)
            self.assertEqual(response.content, b"")
            self.assertGreater(scraper_runner.CONTADORES["blocked_share_requests"], 0)
            blocked_network_send.assert_not_called()
        finally:
            requests.sessions.Session.request = original_request
            requests.sessions.Session.send = original_send
            scraper_runner.CONTADORES.clear()
            scraper_runner.CONTADORES.update(original_counters)
            scraper_runner._ORIGINAL_REQUEST = None
            scraper_runner._ORIGINAL_SEND = None


if __name__ == "__main__":
    unittest.main()
