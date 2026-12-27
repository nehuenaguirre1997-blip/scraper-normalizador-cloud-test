import unittest
from unittest.mock import patch

import core.procesos as procesos
from core import supabase_sync


class ShutdownGuardTests(unittest.TestCase):
    def setUp(self):
        procesos._CIERRE_EN_CURSO.clear()

    def tearDown(self):
        procesos._CIERRE_EN_CURSO.clear()

    def test_lanzar_scraper_is_blocked_during_shutdown(self):
        procesos.activar_modo_cierre()
        # lanzar_scraper_dominio loads progress before checking the shutdown
        # flag. Keep this unit test hermetic and prevent it from creating the
        # production progress file when CI runs without Supabase credentials.
        with patch.object(procesos, "cargar_progreso", return_value={}), \
             patch.object(procesos, "obtener_scrapers_activos") as activos:
            self.assertFalse(procesos.lanzar_scraper_dominio("tienda.example"))
            activos.assert_not_called()

    def test_queue_manager_does_not_start_pending_scrapers_during_shutdown(self):
        procesos.activar_modo_cierre()
        with patch.object(procesos, "obtener_scrapers_activos", return_value={"activo.example": 123}) as activos:
            resultado = procesos.gestionar_cola_slots()
        self.assertEqual(resultado, {"activo.example": 123})
        activos.assert_called_once_with()

    def test_sigterm_grace_allows_runner_finalization_before_sigkill(self):
        from unittest.mock import call

        with patch.object(procesos.os, "getpgid", return_value=123), \
             patch.object(procesos.os, "killpg") as killpg, \
             patch.object(procesos, "_pid_vivo", side_effect=[True, False, False]), \
             patch.object(procesos.time, "monotonic", return_value=0.0), \
             patch.object(procesos.time, "sleep") as sleep:
            procesos._terminar_grupo_pid(456, timeout_gracia=3.0)

        self.assertEqual(killpg.call_args_list, [call(123, procesos.signal.SIGTERM)])
        sleep.assert_called_once()

    def test_kill_is_used_only_after_grace_period_expires(self):
        from unittest.mock import call

        with patch.object(procesos.os, "getpgid", return_value=123), \
             patch.object(procesos.os, "killpg") as killpg, \
             patch.object(procesos, "_pid_vivo", return_value=True), \
             patch.object(procesos.time, "monotonic", side_effect=[0.0, 4.0]):
            procesos._terminar_grupo_pid(456, timeout_gracia=3.0)

        self.assertEqual(
            killpg.call_args_list,
            [
                call(123, procesos.signal.SIGTERM),
                call(123, procesos.signal.SIGKILL),
            ],
        )

    def test_stop_all_scrapers_requests_shutdown_for_every_active_domain(self):
        with patch.object(
            procesos,
            "obtener_scrapers_activos",
            return_value={"one.example": 101, "two.example": 202},
        ), patch.object(procesos, "detener_scraper_dominio") as detener:
            count = procesos.detener_todos_los_scrapers()

        self.assertEqual(count, 2)
        self.assertEqual({call.args[0] for call in detener.call_args_list}, {"one.example", "two.example"})

    def test_repeated_store_rotation_is_skipped_during_shutdown(self):
        procesos.activar_modo_cierre()
        # No debe consultar/alterar progreso, detener procesos ni liberar slots.
        with patch.object(procesos, "construir_mapa_slug_a_dominio") as mapa, \
             patch.object(procesos, "detener_scraper_dominio") as detener, \
             patch.object(procesos, "gestionar_cola_slots") as gestionar:
            supabase_sync._rotar_tienda_repetida("tienda_example", 300)
        mapa.assert_not_called()
        detener.assert_not_called()
        gestionar.assert_not_called()


if __name__ == "__main__":
    unittest.main()
