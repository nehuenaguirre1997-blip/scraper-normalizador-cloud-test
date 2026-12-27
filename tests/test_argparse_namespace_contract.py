import unittest

from generador.validador import verificar_codigo_soporte_paginacion


def scraper_source(sample_access: str, argument_declaration: str = 'parser.add_argument("--muestra-url", default="")'):
    return f"""
import argparse
from core.crawler_queue import ColaURLsDeduplicada, cargar_urls_visitadas

parser = argparse.ArgumentParser()
parser.add_argument("--db", default="scraper.db")
parser.add_argument("--max-productos", type=int, default=100)
{argument_declaration}
args = parser.parse_args()

visitadas_set = cargar_urls_visitadas(cursor.fetchall())
cola = ColaURLsDeduplicada(visitadas=visitadas_set, max_pendientes=10000)
cola.appendleft("https://tienda.example/producto/muestra")
cola.append("https://tienda.example/page/2")

def extraer_producto(url, html):
    return None

def recorrer():
    page = 2
    url_actual = cola.popleft()
    {sample_access}
"""


class ArgparseNamespaceContractTests(unittest.TestCase):
    def test_generated_scraper_uses_underscore_destination_for_hyphenated_option(self):
        ok, reason = verificar_codigo_soporte_paginacion(
            scraper_source("if args.muestra_url:\\n        pass")
        )
        self.assertTrue(ok, reason)

    def test_rejects_invalid_attribute_expression_created_by_hyphen(self):
        ok, reason = verificar_codigo_soporte_paginacion(
            scraper_source("if args.muestra-url:\\n        pass")
        )
        self.assertFalse(ok)
        self.assertIn("ARGPARSE_ATTRIBUTE_UNDECLARED", reason)
        self.assertIn("args.muestra", reason)
        self.assertIn("args.muestra_url", reason)

    def test_explicit_argparse_dest_is_respected(self):
        ok, reason = verificar_codigo_soporte_paginacion(
            scraper_source(
                "if args.sample_url:\\n        pass",
                'parser.add_argument("--muestra-url", dest="sample_url", default="")',
            )
        )
        self.assertTrue(ok, reason)

    def test_imported_argument_parser_alias_is_supported(self):
        source = scraper_source(
            "if args.muestra_url:\\n        pass",
            'parser.add_argument("--muestra-url", default="")',
        ).replace("import argparse", "from argparse import ArgumentParser as Parser")
        source = source.replace("argparse.ArgumentParser()", "Parser()")
        ok, reason = verificar_codigo_soporte_paginacion(source)
        self.assertTrue(ok, reason)


if __name__ == "__main__":
    unittest.main()
