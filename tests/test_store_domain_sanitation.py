from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest.mock import patch

from core import mercados
from core import memoria_evolutiva
from core import procesos
from generador import triaje


class StrictStoreHostTests(unittest.TestCase):
    def test_accepts_valid_hostnames_and_root_urls(self):
        self.assertEqual(
            mercados.normalizar_host_tienda("tienda.com.ar"),
            "tienda.com.ar",
        )
        self.assertEqual(
            mercados.normalizar_host_tienda("www.tienda.com.ar"),
            "tienda.com.ar",
        )
        self.assertEqual(
            mercados.normalizar_host_tienda("https://www.tienda.com.ar/"),
            "tienda.com.ar",
        )
        self.assertEqual(
            mercados.normalizar_host_tienda("https://tienda.example.com:8443"),
            "tienda.example.com",
        )

    def test_rejects_paths_files_credentials_and_non_http_schemes(self):
        invalid = [
            "generador/sintetizador.py",
            "generar_scrapers_no_vtex.py",
            "archivo_de_reporte.py",
            "informe.json",
            "tienda.com.ar/productos",
            "https://tienda.com.ar/productos",
            "javascript://tienda.com.ar",
            "ftp://tienda.com.ar",
            "https://usuario:clave@tienda.com.ar/",
            "tienda..com.ar",
            "localhost",
            "tienda.com.ar?pais=AR",
            "tienda.com.ar#catalogo",
            "tienda.com.ar:puerto",
        ]
        for value in invalid:
            with self.subTest(value=value):
                self.assertEqual(mercados.normalizar_host_tienda(value), "")

    def test_converts_idn_hostname_to_ascii_punycode(self):
        self.assertEqual(
            mercados.normalizar_host_tienda("tiendaniñez.com.ar"),
            "xn--tiendaniez-09a.com.ar",
        )

    def test_market_map_merge_drops_non_host_keys_and_normalizes_www(self):
        mapa = mercados._fusionar_mapas(
            {
                "schema_version": 1,
                "dominios": {
                    "www.tienda.com.ar": {"mercado": "AR", "fuente": "manual"},
                    "generador/sintetizador.py": {"mercado": "AR", "fuente": "manual"},
                    "generar_scrapers_no_vtex.py": {"mercado": "AR", "fuente": "manual"},
                },
            },
            {"schema_version": 1, "dominios": {}},
        )
        self.assertEqual(set(mapa["dominios"]), {"tienda.com.ar"})


class RestoredScraperDomainInferenceTests(unittest.TestCase):
    def test_domain_map_infers_restored_scraper_from_static_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            scraper_path = os.path.join(tmp, "scraper_mi_tienda_com_ar.py")
            with open(scraper_path, "w", encoding="utf-8") as file:
                file.write('BASE_URL = "https://mi-tienda.com.ar/"\\n')

            with (
                patch.object(procesos, "OUT_DIR", tmp),
                patch.object(procesos, "PROGRESO_FILE", os.path.join(tmp, "progreso.json")),
                patch.object(procesos, "REPORTE_FILE", os.path.join(tmp, "reporte.json")),
            ):
                mapa = procesos.construir_mapa_slug_a_dominio()

        self.assertEqual(mapa["mi_tienda_com_ar"], "mi-tienda.com.ar")


class StoreInputSanitationTests(unittest.TestCase):
    def test_normalizer_rejects_non_hosts_but_keeps_valid_and_vtex_archive(self):
        data = {
            "tiendas_agrupadas": [
                {
                    "dominio": "tienda.com.ar",
                    "plataforma": "WooCommerce",
                    "urls_muestra": [],
                },
                {
                    "dominio": "https://www.shop.com.ar/",
                    "plataforma": "Shopify",
                    "urls_muestra": [],
                },
                {
                    "dominio": "tiendaniñez.com.ar",
                    "plataforma": "A medida / Otro",
                    "urls_muestra": [],
                },
                {
                    "dominio": "generador/sintetizador.py",
                    "plataforma": "A medida / Otro",
                    "urls_muestra": [],
                },
                {
                    "dominio": "generar_scrapers_no_vtex.py",
                    "plataforma": "A medida / Otro",
                    "urls_muestra": [],
                },
                {
                    "dominio": "tienda.com.ar/catalogo",
                    "plataforma": "A medida / Otro",
                    "urls_muestra": [],
                },
                {
                    "dominio": "generador/sintetizador.py",
                    "plataforma": "VTEX",
                    "urls_muestra": [{"url": "https://vtex.example.com/p/1", "ean": "4006381333931"}],
                },
            ],
            "urls": [
                {
                    "url": "https://farmacia.com.ar/producto/1",
                    "ean": "4006381333931",
                    "plataforma": "WooCommerce",
                },
                {
                    "url": "javascript://tienda.com.ar/producto/2",
                    "ean": "5901234123457",
                    "plataforma": "A medida / Otro",
                },
                {
                    "url": "https://usuario:clave@tienda.com.ar/producto/3",
                    "ean": "5901234123457",
                    "plataforma": "A medida / Otro",
                },
            ],
        }
        mapa = {"schema_version": 1, "dominios": {}}

        with tempfile.TemporaryDirectory() as tmp:
            archive_path = os.path.join(tmp, "urls_vtex_analisis.json")
            with (
                patch("generador.triaje.VTEX_ARCHIVE_FILE", archive_path),
                patch("generador.triaje.guardar_estado_cloud"),
                patch("generador.triaje.cargar_progreso", return_value={}),
                patch("generador.triaje.guardar_progreso") as save_progress,
                patch("generador.triaje.guardar_mapa_mercados"),
            ):
                tiendas = triaje.normalizar_tiendas_entrada(data, mapa_mercados=mapa)

            dominios = {item["dominio"] for item in tiendas}
            self.assertEqual(
                dominios,
                {
                    "tienda.com.ar",
                    "shop.com.ar",
                    "xn--tiendaniez-09a.com.ar",
                    "farmacia.com.ar",
                },
            )
            self.assertTrue(save_progress.called)

            with open(archive_path, "r", encoding="utf-8") as f:
                archive = json.load(f)
            self.assertEqual(archive["total_tiendas"], 1)
            self.assertEqual(
                archive["tiendas_agrupadas"][0]["dominio"],
                "generador/sintetizador.py",
            )

    def test_cargar_progreso_removes_legacy_non_host_entries_before_returning(self):
        legacy = {
            "scrapers_validados": ["www.tienda.com.ar", "generar_scrapers_no_vtex.py"],
            "completados": [],
            "saltados": ["saltada.com.ar"],
            "descartados_triaje": [],
            "cola_ejecucion": ["generador/sintetizador.py", "tienda.com.ar"],
            "cola_internacional": ["tienda.cl"],
            "cola_revision_mercado": ["archivo_de_reporte.py", "tienda-ambigua.com"],
            "mercados_tiendas": {
                "tienda.com.ar": {"mercado": "AR"},
                "generador/sintetizador.py": {"mercado": "UNKNOWN"},
            },
            "scrapers_cuarentena": {
                "cuarentena.com.ar": {"motivo": "prueba"},
                "generar_scrapers_no_vtex.py": {"motivo": "ruta"},
            },
            "scrapers_reparaciones": {},
        }

        with (
            patch("core.memoria_evolutiva.sincronizar_aprendizaje_desde_cloud"),
            patch("core.memoria_evolutiva._leer_o_hidratar_json", return_value=legacy),
            patch("core.memoria_evolutiva._escribir_json_atomico") as write_local,
            patch("core.memoria_evolutiva.guardar_estado_cloud") as write_cloud,
        ):
            progreso = memoria_evolutiva.cargar_progreso()

        self.assertEqual(progreso["scrapers_validados"], ["tienda.com.ar"])
        self.assertEqual(progreso["cola_ejecucion"], ["tienda.com.ar"])
        self.assertEqual(progreso["cola_internacional"], ["tienda.cl"])
        self.assertEqual(progreso["cola_revision_mercado"], ["tienda-ambigua.com"])
        self.assertEqual(set(progreso["mercados_tiendas"]), {"tienda.com.ar"})
        self.assertEqual(set(progreso["scrapers_cuarentena"]), {"cuarentena.com.ar"})
        self.assertGreaterEqual(len(progreso["entradas_tienda_invalidas"]), 3)
        self.assertEqual(progreso["sanitizacion_hosts_version"], 1)
        write_local.assert_called_once()
        write_cloud.assert_called_once()


if __name__ == "__main__":
    unittest.main()
