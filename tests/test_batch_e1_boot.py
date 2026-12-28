"""Testes de regressão do Lote E1 — reserva única de boot e fila única de resultados.

Todos os testes operam exclusivamente dentro de ``IsolatedProfile`` (com ``FakeClock``)
e validam estado persistido "por fora" (novo ``sqlite3.connect`` em ``lab.db`` e leitura
direta de ``config.json`` via ``json.loads``). ``ui.kiosk`` nunca é importado no topo do
módulo porque executa ``load_config()`` em tempo de importação.
"""

from __future__ import annotations

import json
import sqlite3
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.harness import FakeClock, IsolatedProfile


def _read_disk_config(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _read_registros(db_path: Path) -> dict[int, tuple]:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT id, matricula, nome, data, entrada, saida, maquina, status "
            "FROM registros ORDER BY id"
        ).fetchall()
    finally:
        conn.close()
    return {r[0]: r for r in rows}


def _import_kiosk_isolated():
    """Importa ui.kiosk somente dentro de um IsolatedProfile já ativo."""
    from ui import kiosk as kiosk_mod

    return kiosk_mod


class _FakeRoot:
    """Root Tk determinístico para testes de agendamento after/cancel/destroy."""

    def __init__(self) -> None:
        self._next_id = 1
        self.jobs: dict[str, tuple[int, object]] = {}
        self.cancelled: list[str] = []
        self.exists = True
        self._binds: dict[str, list[tuple[str, object]]] = {}
        self.protocol_handlers: dict[str, object] = {}

    def after(self, delay_ms: int, fn):
        jid = f"job-{self._next_id}"
        self._next_id += 1
        self.jobs[jid] = (delay_ms, fn)
        return jid

    def after_cancel(self, jid: str) -> None:
        self.cancelled.append(jid)
        self.jobs.pop(jid, None)

    def winfo_children(self):
        return []

    def winfo_exists(self) -> bool:
        return self.exists

    def title(self, _value: str = "") -> None:
        pass

    def configure(self, **_kwargs) -> None:
        pass

    def geometry(self, _value: str) -> None:
        pass

    def attributes(self, *_args, **_kwargs) -> None:
        pass

    def state(self, *_args, **_kwargs) -> None:
        pass

    def protocol(self, name: str, handler=None) -> None:
        self.protocol_handlers[name] = handler

    def bind(self, seq: str, handler, add=None):
        fid = f"bind-{self._next_id}"
        self._next_id += 1
        if add == "+":
            self._binds.setdefault(seq, []).append((fid, handler))
        else:
            self._binds[seq] = [(fid, handler)]
        return fid

    def unbind(self, seq: str, fid=None) -> None:
        if fid is None:
            self._binds.pop(seq, None)
            return
        if seq in self._binds:
            self._binds[seq] = [(f, h) for f, h in self._binds[seq] if f != fid]

    def trigger_child_destroy(self) -> None:
        child = object()
        ev = SimpleNamespace(widget=child)
        for _, handler in list(self._binds.get("<Destroy>", [])):
            handler(ev)

    def destroy(self) -> None:
        self.exists = False
        ev = SimpleNamespace(widget=self)
        for _, handler in list(self._binds.get("<Destroy>", [])):
            handler(ev)

    def jobs_with_delay(self, delay_ms: int) -> list[tuple[str, object]]:
        return [(jid, fn) for jid, (d, fn) in list(self.jobs.items()) if d == delay_ms]

    def run_jobs_with_delay(self, delay_ms: int) -> int:
        to_run = self.jobs_with_delay(delay_ms)
        for jid, fn in to_run:
            if jid in self.jobs:
                self.jobs.pop(jid, None)
                fn()
        return len(to_run)


class _FakeKioskView:
    def __init__(self, root, on_switch_mode=None, config=None, on_sheets_activity=None):
        self.root = root
        self.on_switch_mode = on_switch_mode
        self.config = config
        self.on_sheets_activity = on_sheets_activity
        self.destroyed = False
        self.ota_notified = []

    def pack(self, **_kwargs):
        pass

    def destroy(self):
        self.destroyed = True

    def registrar_ota_disponivel(self, info, on_trigger_ota=None):
        self.ota_notified.append(info)

    def atualizar_pill_bolsista(self):
        pass


class _FakeDashboardView:
    def __init__(self, root, on_switch_mode=None, config=None, on_sheets_activity=None):
        self.root = root
        self.on_switch_mode = on_switch_mode
        self.config = config
        self.on_sheets_activity = on_sheets_activity
        self._destroyed = False
        self._undo_stack = []
        self._novidades_job = None
        self.status_messages = []
        self.sheets_results = []
        self.list_refreshes = 0
        self.ota_notified = []

    def destroy(self):
        self._destroyed = True

    def _atualizar_lista(self):
        self.list_refreshes += 1

    def status(self, msg: str, erro: bool = False):
        self.status_messages.append((msg, erro))

    def _verificar_novidades(self):
        self._novidades_job = None

    def _iniciar_recuperacao_sheets_auto(self):
        pass

    def _apresentar_resultado_sheets(self, res: dict):
        self.sheets_results.append(res)

    def notificar_ota_disponivel(self, info, on_trigger_ota=None, abrir_popup=False):
        self.ota_notified.append((info, abrir_popup))

    def atualizar_bolsista_ui(self):
        pass

    def _boot_checks(self):
        return _REAL_APP_BOOT_CHECKS(self)


def _capture_real_boot_checks():
    from ui import app_window

    return app_window.App._boot_checks


_REAL_APP_BOOT_CHECKS = _capture_real_boot_checks()


class _FakeHttpResponse:
    def __init__(self, body: dict) -> None:
        self._data = json.dumps(body).encode("utf-8")

    def read(self) -> bytes:
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class TestBatchE1Boot(unittest.TestCase):
    def setUp(self) -> None:
        from core import services

        services.resetar_estado_virada_runtime()
        services.resetar_estado_sheets_runtime()

    def tearDown(self) -> None:
        from core import services

        services.resetar_estado_virada_runtime()
        services.resetar_estado_sheets_runtime()

    def _base_config(self, **extra) -> dict:
        cfg = {
            "modo_ui": "kiosk",
            "ultimo_bolsista": "Ana",
            "orfaos_sem_saida": [],
            "backups_diarios": {"12": "2026-12-28", "17": "2026-12-28"},
            "exported_months": ["11/2026"],
            "sheets_webhook_url": "",
            "sheets_webhook_token": "",
            "sheets_synced_months": [],
        }
        cfg.update(extra)
        return cfg

    def test_kiosk_to_dashboard_before_500ms_runs_boot_once_and_persists(self) -> None:
        import app as app_mod
        from core import database as db
        from core import services
        from ui import app_window

        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))
        with IsolatedProfile(
            initial_config=self._base_config(modo_ui="kiosk"),
            init_db=True,
            fake_now=clock,
        ) as prof:
            rid = db.inserir_registro(
                "111111", "Aluno Ontem", "27/12/2026", "09:00", "01", "Ana"
            )
            kiosk_mod = _import_kiosk_isolated()
            root = _FakeRoot()
            real_run_boot = services.run_boot_operations
            boot_spy = mock.MagicMock(wraps=real_run_boot)

            with mock.patch.object(kiosk_mod, "KioskFrame", _FakeKioskView), \
                 mock.patch.object(app_window, "App", _FakeDashboardView), \
                 mock.patch.object(app_mod, "run_boot_operations", boot_spy), \
                 mock.patch.object(services, "run_boot_operations", boot_spy), \
                 mock.patch.object(app_mod, "iniciar_verificacao_ota_async"), \
                 mock.patch("ui.dialogs.mostrar_toast") as mock_toast, \
                 mock.patch.object(app_window, "mostrar_toast") as mock_toast_win:
                ctrl = app_mod.AppController(root, "kiosk")
                self.assertTrue(ctrl.boot_completed)
                self.assertEqual(len(root.jobs_with_delay(500)), 1)

                # Troca para Dashboard antes de 500ms não agenda um segundo boot.
                ctrl.switch_mode("dashboard")
                self.assertEqual(len(root.jobs_with_delay(500)), 1)

                root.run_jobs_with_delay(500)

                self.assertEqual(boot_spy.call_count, 1)
                self.assertEqual(ctrl.current_app._undo_stack, [])
                for c in list(mock_toast.call_args_list) + list(mock_toast_win.call_args_list):
                    self.assertNotIn("Ctrl+Z", str(c))

            # Validação externa do estado persistido.
            regs = _read_registros(prof.db_file)
            self.assertEqual(regs[rid][7], "FINALIZADO")
            self.assertIsNone(regs[rid][5])
            disk_cfg = _read_disk_config(prof.config_file)
            self.assertEqual(disk_cfg["modo_ui"], "dashboard")
            self.assertEqual(disk_cfg["orfaos_sem_saida"], ["111111"])

    def test_dashboard_to_kiosk_before_500ms_does_not_skip_boot_and_holds_results_once(self) -> None:
        import app as app_mod
        from core import database as db
        from core import services
        from ui import app_window

        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))
        with IsolatedProfile(
            initial_config=self._base_config(modo_ui="dashboard"),
            init_db=True,
            fake_now=clock,
        ) as prof:
            rid = db.inserir_registro(
                "111111", "Aluno Ontem", "27/12/2026", "09:00", "01", "Ana"
            )
            kiosk_mod = _import_kiosk_isolated()
            root = _FakeRoot()
            real_run_boot = services.run_boot_operations
            boot_spy = mock.MagicMock(wraps=real_run_boot)

            with mock.patch.object(kiosk_mod, "KioskFrame", _FakeKioskView), \
                 mock.patch.object(app_window, "App", _FakeDashboardView), \
                 mock.patch.object(app_mod, "run_boot_operations", boot_spy), \
                 mock.patch.object(services, "run_boot_operations", boot_spy), \
                 mock.patch.object(app_mod, "iniciar_verificacao_ota_async"), \
                 mock.patch("ui.dialogs.mostrar_toast") as mock_toast:
                ctrl = app_mod.AppController(root, "dashboard")
                ctrl.switch_mode("kiosk")
                ctrl.switch_mode("dashboard")
                ctrl.switch_mode("kiosk")
                self.assertEqual(len(root.jobs_with_delay(500)), 1)

                # Timer dispara estando em Kiosk: boot NÃO pode ser pulado.
                root.run_jobs_with_delay(500)
                self.assertEqual(boot_spy.call_count, 1)
                self.assertIsInstance(ctrl.boot_results, dict)
                self.assertEqual(len(ctrl.boot_results.get("orfaos", [])), 1)

                regs = _read_registros(prof.db_file)
                self.assertEqual(regs[rid][7], "FINALIZADO")
                disk_cfg = _read_disk_config(prof.config_file)
                self.assertEqual(disk_cfg["orfaos_sem_saida"], ["111111"])

                # Ao ir para Dashboard, mostra aviso retido sem Ctrl+Z e limpa boot_results.
                mock_toast.reset_mock()
                ctrl.switch_mode("dashboard")
                self.assertIsNone(ctrl.boot_results)
                self.assertEqual(ctrl.current_app._undo_stack, [])
                self.assertGreaterEqual(mock_toast.call_count, 1)
                for c in mock_toast.call_args_list:
                    self.assertNotIn("Ctrl+Z", str(c))

                # Nova ida e volta não repete boot nem toast.
                mock_toast.reset_mock()
                ctrl.switch_mode("kiosk")
                ctrl.switch_mode("dashboard")
                self.assertEqual(boot_spy.call_count, 1)
                self.assertEqual(mock_toast.call_count, 0)

    def test_early_close_before_500ms_cancels_boot_without_orphan_callbacks(self) -> None:
        import app as app_mod
        from core import database as db
        from core import services
        from ui import app_window

        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))
        with IsolatedProfile(
            initial_config=self._base_config(modo_ui="kiosk"),
            init_db=True,
            fake_now=clock,
        ) as prof:
            rid = db.inserir_registro(
                "111111", "Aluno Ontem", "27/12/2026", "09:00", "01", "Ana"
            )
            kiosk_mod = _import_kiosk_isolated()
            root = _FakeRoot()
            boot_spy = mock.MagicMock(wraps=services.run_boot_operations)

            with mock.patch.object(kiosk_mod, "KioskFrame", _FakeKioskView), \
                 mock.patch.object(app_window, "App", _FakeDashboardView), \
                 mock.patch.object(app_mod, "run_boot_operations", boot_spy), \
                 mock.patch.object(services, "run_boot_operations", boot_spy), \
                 mock.patch.object(app_mod, "iniciar_verificacao_ota_async"):
                ctrl = app_mod.AppController(root, "kiosk")
                self.assertEqual(len(root.jobs_with_delay(500)), 1)
                boot_job_id, boot_fn = root.jobs_with_delay(500)[0]

                # Destruição de widget filho não deve desligar o controlador.
                root.trigger_child_destroy()
                self.assertFalse(getattr(ctrl, "_destroyed", False))
                self.assertIn(boot_job_id, root.jobs)

                # Fechamento do root antes de 500ms cancela o job e impede execução residual.
                root.destroy()
                self.assertIn(boot_job_id, root.cancelled)
                boot_fn()
                self.assertEqual(boot_spy.call_count, 0)

            regs = _read_registros(prof.db_file)
            self.assertEqual(regs[rid][7], "ATIVO")

    def test_kiosk_managed_by_controller_has_no_redundant_sheets_poller_and_root_poller_delivers(self) -> None:
        import app as app_mod
        from core import database as db
        from core import services

        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))
        with IsolatedProfile(
            initial_config=self._base_config(
                modo_ui="kiosk",
                sheets_webhook_url="https://script.google.com/macros/s/test/exec",
                sheets_webhook_token="tok-secret",
                sheets_synced_months=[],
            ),
            init_db=True,
            fake_now=clock,
        ) as prof:
            db.inserir_registro(
                "111111", "Aluno Novembro", "15/11/2026", "09:00", "01", "Ana"
            )
            kiosk_mod = _import_kiosk_isolated()
            root = _FakeRoot()

            ctrl = object.__new__(app_mod.AppController)
            ctrl.root = root
            ctrl.mode = "kiosk"
            ctrl.current_app = None
            ctrl.boot_results = {}
            ctrl.boot_completed = True
            ctrl._boot_executed = True
            ctrl._boot_job = None
            ctrl._bolsista_job = None
            ctrl._destroyed = False
            ctrl._sheets_boot_job = None
            ctrl._sheets_boot_queue = None
            ctrl.config = services.load_config()

            def fake_opener(req, timeout=10):
                return _FakeHttpResponse({"ok": True, "mes": "Novembro 2026", "rows_written": 1})

            services.iniciar_ciclo_recuperacao_sheets(ctrl.config, opener=fake_opener)
            # Aguarda o worker daemon enfileirar o evento concluído.
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if services._SHEETS_COMPLETED_EVENTS:
                    break
                time.sleep(0.01)
            self.assertTrue(services.tem_sync_sheets_ativo())

            kiosk = object.__new__(kiosk_mod.KioskFrame)
            kiosk.config = ctrl.config
            kiosk._destroyed = False
            kiosk._clock_initial_tick = False
            kiosk._clock_job = None
            kiosk._sheets_poll_job = None
            kiosk._sheets_queue = None
            kiosk._on_sheets_activity = ctrl.ensure_sheets_poller
            kiosk._lbl_clock = mock.MagicMock()
            kiosk._lbl_turno_ind = mock.MagicMock()
            kiosk._pill_frame = mock.MagicMock()
            kiosk._turno_blink_on = False
            kiosk.winfo_exists = mock.MagicMock(return_value=True)
            kiosk.winfo_toplevel = mock.MagicMock(return_value=root)
            kiosk.after = mock.MagicMock(return_value="kiosk-job")

            with mock.patch.object(kiosk_mod, "agora", clock), \
                 mock.patch.object(kiosk_mod, "verificar_alerta_turno", return_value=False), \
                 mock.patch.object(kiosk_mod, "verificar_virada_dia_orfaos", return_value=[]), \
                 mock.patch.object(kiosk_mod, "verificar_e_executar_backups", return_value=[]):
                kiosk._tick_clock()
                kiosk._verificar_contingencia_sheets()

            # Sob controlador, Kiosk NÃO agenda poller local redundante.
            self.assertIsNone(kiosk._sheets_poll_job)
            self.assertTrue(services.tem_sync_sheets_ativo())

            # Poller da raiz drena, grava em disco e retém para o Dashboard.
            ctrl._poll_boot_sheets_sync()
            disk_cfg = _read_disk_config(prof.config_file)
            self.assertEqual(disk_cfg["sheets_synced_months"], ["11/2026"])
            self.assertEqual(len(ctrl.boot_results.get("sheets_sync_list", [])), 1)

            # Ao entrar no Dashboard, entrega única do resultado retido.
            dash = _FakeDashboardView(root, config=ctrl.config)
            ctrl.mode = "dashboard"
            ctrl.current_app = dash
            ctrl.show_held_boot_results()
            self.assertEqual(len(dash.sheets_results), 1)
            self.assertIsNone(ctrl.boot_results)

            # Com Dashboard ativo, novo evento do poller da raiz é entregue diretamente.
            dest_id = services.obter_identidade_destino_sheets(ctrl.config)
            services._SHEETS_COMPLETED_EVENTS.append(
                {
                    "ok": True,
                    "mes": "11/2026",
                    "mes_aba": "Novembro 2026",
                    "vigente": True,
                    "marcado": False,
                    "destino_id": dest_id,
                    "webhook_url": ctrl.config["sheets_webhook_url"],
                }
            )
            ctrl._poll_boot_sheets_sync()
            self.assertEqual(len(dash.sheets_results), 2)

    def test_show_held_boot_results_has_no_ctrl_z_and_clears_state(self) -> None:
        import app as app_mod

        cfg = self._base_config(
            modo_ui="dashboard",
            sheets_webhook_url="https://script.google.com/macros/s/test/exec",
            sheets_webhook_token="tok",
        )
        with IsolatedProfile(initial_config=cfg):
            root = _FakeRoot()
            ctrl = object.__new__(app_mod.AppController)
            ctrl.root = root
            ctrl.mode = "dashboard"
            ctrl.config = dict(cfg)
            dash = _FakeDashboardView(root, config=ctrl.config)
            ctrl.current_app = dash
            ctrl.boot_results = {
                "orfaos": [{"tipo": "saida", "rid": 1, "nome": "Ana", "matricula": "111111"}],
                "backups": ["12"],
                "relogio": True,
                "export_result": "lab_11_2026.csv",
                "sheets_sync_list": [
                    {
                        "ok": True,
                        "mes": "11/2026",
                        "mes_aba": "Novembro 2026",
                        "vigente": True,
                        "marcado": True,
                        "webhook_url": ctrl.config["sheets_webhook_url"],
                    }
                ],
            }

            with mock.patch("ui.dialogs.mostrar_toast") as mock_toast:
                ctrl.show_held_boot_results()

            self.assertIsNone(ctrl.boot_results)
            self.assertEqual(len(dash.sheets_results), 1)
            toasts = [str(c) for c in mock_toast.call_args_list]
            self.assertTrue(any("lab_11_2026.csv" in t for t in toasts))
            for t in toasts:
                self.assertNotIn("Ctrl+Z", t)


if __name__ == "__main__":
    unittest.main()
