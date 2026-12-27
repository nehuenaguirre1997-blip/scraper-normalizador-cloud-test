import tempfile
from contextlib import ExitStack
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core import scraper_runner


class ProductCandidateTelemetryTests(unittest.TestCase):
    def test_candidate_count_is_not_limited_by_html_snapshot_cap(self):
        html = "<html><head><title>Producto</title></head><body><h1>Producto real</h1></body></html>"
        response = SimpleNamespace(
            status_code=200,
            headers={"Content-Type": "text/html; charset=utf-8"},
            content=html.encode("utf-8"),
            text=html,
        )
        contadores_iniciales = {
            "requests": 10,
            "http_2xx": 0,
            "http_3xx": 0,
            "http_4xx": 0,
            "http_5xx": 0,
            "exceptions": 0,
            "html_responses": 0,
            "snapshots": 0,
            "product_candidates": 0,
            "product_candidate_snapshots": 0,
            "blocked_share_requests": 0,
            "filtered_share_links": 0,
            "rate_limit_wait_seconds": 0.0,
        }

        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            stack.enter_context(
                patch.dict(scraper_runner.CONTADORES, contadores_iniciales, clear=True)
            )
            stack.enter_context(
                patch.dict(scraper_runner.ESTADO, {"snapshots": []}, clear=True)
            )
            stack.enter_context(patch.object(scraper_runner, "_DIR", Path(tmp)))
            stack.enter_context(patch.object(scraper_runner, "_LOCK", threading.Lock()))
            stack.enter_context(patch.object(scraper_runner, "_RUTA_EVENTOS", None))
            stack.enter_context(
                patch.object(scraper_runner, "es_candidata_producto", return_value=True)
            )
            for index in range(10):
                scraper_runner._capturar_respuesta(
                    "GET",
                    f"https://store.example.com.ar/producto/{index}",
                    response,
                    1,
                )

            self.assertEqual(scraper_runner.CONTADORES["product_candidates"], 10)
            self.assertEqual(scraper_runner.CONTADORES["product_candidate_snapshots"], 6)
            self.assertEqual(scraper_runner.CONTADORES["snapshots"], 6)
            self.assertEqual(len(scraper_runner.ESTADO["snapshots"]), 6)


if __name__ == "__main__":
    unittest.main()
