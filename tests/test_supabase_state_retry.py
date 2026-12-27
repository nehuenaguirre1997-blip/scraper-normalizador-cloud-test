import unittest
from types import SimpleNamespace
from unittest.mock import patch

from core import supabase_sync


class FakeQuery:
    def __init__(self, failures=0, response_data=None):
        self.failures = failures
        self.response_data = response_data or []
        self.calls = 0
        self.upsert_payloads = []

    def select(self, *_args, **_kwargs):
        return self

    def eq(self, *_args, **_kwargs):
        return self

    def limit(self, *_args, **_kwargs):
        return self

    def upsert(self, payload, **_kwargs):
        self.upsert_payloads.append(payload)
        return self

    def execute(self):
        self.calls += 1
        if self.calls <= self.failures:
            raise ConnectionError("Server disconnected")
        return SimpleNamespace(data=self.response_data)


class FakeClient:
    def __init__(self, query):
        self.query = query

    def table(self, *_args, **_kwargs):
        return self.query


class SupabaseStateRetryTests(unittest.TestCase):
    def setUp(self):
        for key in (
            "error_configuracion",
            "error_observaciones",
            "error_productos",
            "error_estado",
            "error_respaldo",
            "error_sqlite",
        ):
            supabase_sync._ESTADO_INTEGRACION_SUPABASE[key] = False
        supabase_sync._ESTADO_INTEGRACION_SUPABASE["errores"] = []

    def test_save_state_recovers_after_transient_disconnect(self):
        query = FakeQuery(failures=1)
        client = FakeClient(query)
        with (
            patch.object(supabase_sync, "obtener_cliente_supabase", return_value=client),
            patch.object(supabase_sync, "_esperar_reintento_estado_supabase"),
        ):
            ok = supabase_sync.guardar_estado_cloud("progreso_scrapers", {"cursor": 42})

        self.assertTrue(ok)
        self.assertEqual(query.calls, 2)
        self.assertEqual(query.upsert_payloads[0]["clave"], "progreso_scrapers")
        self.assertEqual(query.upsert_payloads[0]["payload"], {"cursor": 42})
        self.assertFalse(supabase_sync._ESTADO_INTEGRACION_SUPABASE["error_estado"])

    def test_save_state_marks_degraded_only_after_retries_exhausted(self):
        query = FakeQuery(failures=supabase_sync._MAX_REINTENTOS_ESTADO_SB)
        client = FakeClient(query)
        with (
            patch.object(supabase_sync, "obtener_cliente_supabase", return_value=client),
            patch.object(supabase_sync, "_esperar_reintento_estado_supabase"),
        ):
            ok = supabase_sync.guardar_estado_cloud("progreso_scrapers", {"cursor": 42})

        self.assertFalse(ok)
        self.assertEqual(query.calls, supabase_sync._MAX_REINTENTOS_ESTADO_SB)
        self.assertTrue(supabase_sync._ESTADO_INTEGRACION_SUPABASE["error_estado"])

    def test_load_state_recovers_after_transient_disconnect(self):
        query = FakeQuery(
            failures=1,
            response_data=[{"payload": {"scrapers": ["store.example"]}}],
        )
        client = FakeClient(query)
        with (
            patch.object(supabase_sync, "obtener_cliente_supabase", return_value=client),
            patch.object(supabase_sync, "_esperar_reintento_estado_supabase"),
        ):
            payload = supabase_sync.cargar_estado_cloud("progreso_scrapers")

        self.assertEqual(payload, {"scrapers": ["store.example"]})
        self.assertEqual(query.calls, 2)
        self.assertFalse(supabase_sync._ESTADO_INTEGRACION_SUPABASE["error_estado"])


if __name__ == "__main__":
    unittest.main()
