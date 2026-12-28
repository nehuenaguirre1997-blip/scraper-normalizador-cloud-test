import unittest
from unittest.mock import patch

import requests

from core import procesos, scraper_runner
import supervisor_guardian


class _FakeInlineThread:
    instances = []

    def __init__(self, target, daemon=False, **kwargs):
        self.target = target
        self.timeout = None
        self.started = False
        self.instances.append(self)

    def start(self):
        self.started = True
        self.target()

    def join(self, timeout=None):
        self.timeout = timeout

    def is_alive(self):
        return False


class ScraperRunnerShutdownBudgetTests(unittest.TestCase):
    def _send_through_interceptor(self, timeout_argument="omitted"):
        captured = {}
        response = requests.Response()
        response.status_code = 200
        response.headers["Content-Type"] = "text/plain"
        response._content = b"ok"
        response._content_consumed = True

        def fake_send(session, request, **kwargs):
            captured.update(kwargs)
            response.url = request.url
            response.request = request
            return response

        original_send = requests.sessions.Session.send
        original_request = requests.sessions.Session.request
        original_original_send = scraper_runner._ORIGINAL_SEND
        original_original_request = scraper_runner._ORIGINAL_REQUEST
        try:
            requests.sessions.Session.send = fake_send
            self.assertTrue(scraper_runner._instalar_interceptor_requests())
            with (
                patch.object(
                    scraper_runner,
                    "dominio_compartir_bloqueado",
                    return_value="",
                ),
                patch.object(
                    scraper_runner,
                    "_esperar_intervalo_minimo_http",
                ),
            ):
                session = requests.Session()
                prepared = requests.Request(
                    "GET", "https://store.example.test/product/1"
                ).prepare()
                if timeout_argument == "omitted":
                    session.send(prepared)
                else:
                    session.send(prepared, timeout=timeout_argument)
            return captured.get("timeout")
        finally:
            requests.sessions.Session.send = original_send
            requests.sessions.Session.request = original_request
            scraper_runner._ORIGINAL_SEND = original_original_send
            scraper_runner._ORIGINAL_REQUEST = original_original_request

    def test_missing_http_timeout_is_bounded_by_runner_interceptor(self):
        self.assertEqual(
            self._send_through_interceptor(),
            scraper_runner.HTTP_DEFAULT_TIMEOUT,
        )

    def test_explicit_none_http_timeout_is_bounded(self):
        self.assertEqual(
            self._send_through_interceptor(None),
            scraper_runner.HTTP_DEFAULT_TIMEOUT,
        )

    def test_explicit_http_timeout_is_preserved(self):
        explicit = (2.0, 4.0)
        self.assertEqual(self._send_through_interceptor(explicit), explicit)

    def test_sigterm_grace_exceeds_http_read_timeout_and_finalizer_reserve(self):
        self.assertGreaterEqual(
            procesos.GRACIA_CIERRE_SCRAPER_SEG,
            scraper_runner.HTTP_READ_TIMEOUT_SEG + 30.0,
        )

    def test_supervisor_wait_covers_full_runner_shutdown_grace(self):
        _FakeInlineThread.instances.clear()
        with (
            patch.object(
                supervisor_guardian.threading,
                "Thread",
                _FakeInlineThread,
            ),
            patch.object(
                supervisor_guardian,
                "detener_todos_los_scrapers",
                return_value=2,
            ),
        ):
            stopped = supervisor_guardian._detener_scrapers_con_timeout()

        self.assertEqual(stopped, 2)
        self.assertEqual(len(_FakeInlineThread.instances), 1)
        self.assertGreaterEqual(
            _FakeInlineThread.instances[0].timeout,
            procesos.GRACIA_CIERRE_SCRAPER_SEG + 10.0,
        )


if __name__ == "__main__":
    unittest.main()
