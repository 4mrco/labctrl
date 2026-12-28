"""Testes de regressão do Lote E2 — virada de dia/mês, painel e continuidade dos ticks.

Todos os testes operam exclusivamente dentro de ``IsolatedProfile`` (com ``FakeClock``)
e validam persistência externa reabrindo ``lab.db`` com ``sqlite3.connect`` novo e
relendo ``config.json`` direto do disco. ``ui.kiosk`` nunca é importado no topo do
módulo porque executa ``load_config()`` em tempo de importação.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import unittest
from datetime import datetime
from pathlib import Path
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


def _read_avisos_pendentes(db_path: Path) -> list[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "orfaos_avisos_pendentes" not in tables:
            return []
        rows = conn.execute(
            "SELECT matricula FROM orfaos_avisos_pendentes ORDER BY matricula"
        ).fetchall()
    finally:
        conn.close()
    return [r[0] for r in rows]


def _import_kiosk_isolated():
    """Importa ui.kiosk somente dentro de um IsolatedProfile já ativo."""
    from ui import kiosk as kiosk_mod

    return kiosk_mod


def _make_fake_widget():
    w = mock.MagicMock()
    w.winfo_exists.return_value = True
    return w


class _FailingSecondUpdateConn:
    """Wrapper de conexão SQLite que lança OperationalError no 2º UPDATE em registros."""

    def __init__(self, real_conn: sqlite3.Connection, state: dict, fail_at: int = 2) -> None:
        self._conn = real_conn
        self._state = state
        self._fail_at = fail_at

    def execute(self, sql: str, params=()):
        if "update registros" in sql.lower():
            self._state["updates"] += 1
            if self._state["updates"] == self._fail_at:
                raise sqlite3.OperationalError("simulated failure on 2nd UPDATE")
        return self._conn.execute(sql, params)

    def __getattr__(self, name: str):
        return getattr(self._conn, name)


class TestBatchE2DayRollover(unittest.TestCase):
    def setUp(self) -> None:
        from core import services as core_services

        if hasattr(core_services, "resetar_estado_virada_runtime"):
            core_services.resetar_estado_virada_runtime()

    def tearDown(self) -> None:
        from core import services as core_services

        if hasattr(core_services, "resetar_estado_virada_runtime"):
            core_services.resetar_estado_virada_runtime()

    def _base_config(self) -> dict:
        return {
            "ultimo_bolsista": "Ana",
            "orfaos_sem_saida": [],
            "backups_diarios": {"data": "28/12/2026", "slots": ["12", "17"]},
            "exported_months": [],
            "sheets_enabled": False,
        }

    def test_day_rollover_closes_only_past_valid_active_and_clock_back(self) -> None:
        from core import database as db
        from core import services

        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))
        with IsolatedProfile(
            initial_config=self._base_config(),
            init_db=True,
            fake_now=clock,
        ) as prof:
            r_aluno_ontem = db.inserir_registro(
                "111111", "Aluno Ontem", "27/12/2026", "09:00", "01", "Ana"
            )
            r_conv_ontem = db.inserir_registro(
                None, "Convidado Ontem", "27/12/2026", "10:00", "02", "Ana"
            )
            r_hoje = db.inserir_registro(
                "222222", "Aluno Hoje", "28/12/2026", "08:00", "03", "Ana"
            )
            r_futuro = db.inserir_registro(
                "333333", "Aluno Futuro", "29/12/2026", "08:00", "04", "Ana"
            )
            r_invalido = db.inserir_registro(
                "444444", "Data Invalida", "99/99/2026", "08:00", "05", "Ana"
            )
            r_fin_ontem = db.inserir_registro(
                "555555", "Finalizado Ontem", "27/12/2026", "08:00", "06", "Ana"
            )
            db.finalizar_registro(r_fin_ontem, "11:30")

            cfg = services.load_config()
            services.inicializar_data_observada(datetime(2026, 12, 27, 23, 59, 0))

            encerrados = services.verificar_virada_dia_orfaos(cfg, clock())
            self.assertEqual(
                {e["rid"] for e in encerrados},
                {r_aluno_ontem, r_conv_ontem},
            )

            regs = _read_registros(prof.db_file)
            self.assertEqual(regs[r_aluno_ontem][7], "FINALIZADO")
            self.assertIsNone(regs[r_aluno_ontem][5])
            self.assertEqual(regs[r_conv_ontem][7], "FINALIZADO")
            self.assertIsNone(regs[r_conv_ontem][5])
            self.assertEqual(regs[r_hoje][7], "ATIVO")
            self.assertEqual(regs[r_futuro][7], "ATIVO")
            self.assertEqual(regs[r_invalido][7], "ATIVO")
            self.assertEqual(regs[r_fin_ontem][7], "FINALIZADO")
            self.assertEqual(regs[r_fin_ontem][5], "11:30")

            disk_cfg = _read_disk_config(prof.config_file)
            self.assertEqual(disk_cfg["orfaos_sem_saida"], ["111111"])

            # Ajuste de relógio para trás: atualiza referência sem encerrar nada.
            clock.set(datetime(2026, 12, 26, 9, 0, 0))
            self.assertEqual(services.verificar_virada_dia_orfaos(cfg, clock()), [])
            self.assertEqual(services.obter_ultima_data_observada(), clock().date())
            regs = _read_registros(prof.db_file)
            self.assertEqual(regs[r_hoje][7], "ATIVO")

            # Salto para frente além de 28/12: encerra r_hoje (agora passado).
            clock.set(datetime(2026, 12, 29, 9, 0, 0))
            encerrados_2 = services.verificar_virada_dia_orfaos(cfg, clock())
            self.assertEqual({e["rid"] for e in encerrados_2}, {r_hoje})
            regs = _read_registros(prof.db_file)
            self.assertEqual(regs[r_hoje][7], "FINALIZADO")
            self.assertEqual(regs[r_futuro][7], "ATIVO")
            self.assertEqual(regs[r_invalido][7], "ATIVO")
            disk_cfg = _read_disk_config(prof.config_file)
            self.assertEqual(disk_cfg["orfaos_sem_saida"], ["111111", "222222"])

    def test_sql_failure_rolls_back_atomically_and_retries_next_tick(self) -> None:
        from core import database as db
        from core import services

        clock = FakeClock(datetime(2026, 12, 28, 0, 1, 0))
        with IsolatedProfile(
            initial_config=self._base_config(),
            init_db=True,
            fake_now=clock,
        ) as prof:
            r1 = db.inserir_registro("111111", "Um", "27/12/2026", "09:00", "01", "Ana")
            r2 = db.inserir_registro("222222", "Dois", "27/12/2026", "10:00", "02", "Ana")

            cfg = services.load_config()
            services.inicializar_data_observada(datetime(2026, 12, 27, 23, 59, 0))

            from contextlib import contextmanager

            real_get_conn = db.get_conn
            counter = {"updates": 0}

            @contextmanager
            def failing_get_conn():
                with real_get_conn() as conn:
                    yield _FailingSecondUpdateConn(conn, counter, fail_at=2)

            with mock.patch.object(db, "get_conn", failing_get_conn):
                with self.assertRaises(sqlite3.OperationalError):
                    services.verificar_virada_dia_orfaos(cfg, clock())

            # Ambos devem permanecer ATIVOS (rollback atômico) e referência deve continuar 27/12.
            regs = _read_registros(prof.db_file)
            self.assertEqual(regs[r1][7], "ATIVO")
            self.assertEqual(regs[r2][7], "ATIVO")
            self.assertEqual(
                services.obter_ultima_data_observada(),
                datetime(2026, 12, 27).date(),
            )
            disk_cfg = _read_disk_config(prof.config_file)
            self.assertEqual(disk_cfg["orfaos_sem_saida"], [])

            # No próximo tick sem falha, tenta novamente e encerra ambos.
            encerrados = services.verificar_virada_dia_orfaos(cfg, clock())
            self.assertEqual({e["rid"] for e in encerrados}, {r1, r2})
            regs = _read_registros(prof.db_file)
            self.assertEqual(regs[r1][7], "FINALIZADO")
            self.assertEqual(regs[r2][7], "FINALIZADO")
            self.assertEqual(
                services.obter_ultima_data_observada(),
                datetime(2026, 12, 28).date(),
            )
            disk_cfg = _read_disk_config(prof.config_file)
            self.assertEqual(sorted(disk_cfg["orfaos_sem_saida"]), ["111111", "222222"])

    def test_json_save_failure_after_sql_commit_recovers_notices_after_restart_once(self) -> None:
        from core import database as db
        from core import services

        clock = FakeClock(datetime(2026, 12, 28, 0, 5, 0))
        with IsolatedProfile(
            initial_config=self._base_config(),
            init_db=True,
            fake_now=clock,
        ) as prof:
            r1 = db.inserir_registro("111111", "Aluno A", "27/12/2026", "09:00", "01", "Ana")
            cfg = services.load_config()
            services.inicializar_data_observada(datetime(2026, 12, 27, 23, 59, 0))

            with mock.patch.object(
                services,
                "save_config",
                side_effect=services.ConfigWriteBlockedError("disk read-only"),
            ):
                encerrados = services.verificar_virada_dia_orfaos(cfg, clock())

            self.assertEqual({e["rid"] for e in encerrados}, {r1})
            # SQLite já está com o registro finalizado e aviso gravado na outbox.
            regs = _read_registros(prof.db_file)
            self.assertEqual(regs[r1][7], "FINALIZADO")
            self.assertEqual(_read_avisos_pendentes(prof.db_file), ["111111"])
            # Disco ainda não recebeu o aviso porque save_config falhou.
            disk_cfg = _read_disk_config(prof.config_file)
            self.assertEqual(disk_cfg["orfaos_sem_saida"], [])

            # Simula reinício do app.
            services.resetar_estado_virada_runtime()
            cfg_restarted = services.load_config()
            with mock.patch.object(services, "verificar_e_executar_backups", return_value=[]):
                services.run_boot_operations(cfg_restarted)

            disk_cfg = _read_disk_config(prof.config_file)
            self.assertEqual(disk_cfg["orfaos_sem_saida"], ["111111"])
            self.assertEqual(_read_avisos_pendentes(prof.db_file), [])

            # Depois de consumido (removido da lista), novo boot NÃO deve readicionar.
            disk_cfg["orfaos_sem_saida"] = []
            services.save_config(disk_cfg)
            cfg_again = services.load_config()
            with mock.patch.object(services, "verificar_e_executar_backups", return_value=[]):
                services.run_boot_operations(cfg_again)

            disk_cfg = _read_disk_config(prof.config_file)
            self.assertEqual(disk_cfg["orfaos_sem_saida"], [])

    def test_kiosk_panel_day_rollover_occupant_partial_and_defect(self) -> None:
        clock = FakeClock(datetime(2026, 12, 28, 0, 1, 0))
        with IsolatedProfile(
            initial_config={**self._base_config(), "maquinas_defeito": {"02": "Sem Rede"}},
            init_db=True,
            fake_now=clock,
        ):
            kiosk_mod = _import_kiosk_isolated()
            from core import database as db
            from core import services

            # Helper para criar instância headless de KioskFrame.
            def make_kiosk():
                k = object.__new__(kiosk_mod.KioskFrame)
                k.config = services.load_config()
                k._destroyed = False
                k._clock_initial_tick = False
                k._clock_job = None
                k._sheets_poll_job = None
                k._lbl_clock = _make_fake_widget()
                k._lbl_turno_ind = _make_fake_widget()
                k._pill_frame = _make_fake_widget()
                k._turno_blink_on = False
                k._state = kiosk_mod.PANEL
                k._panel_kind = None
                k._panel_machine = None
                k._panel_occupant_rids = set()
                k._panel_defect_had_occupants = False
                k._occupants = {}
                k.winfo_exists = mock.MagicMock(return_value=True)
                k.winfo_toplevel = mock.MagicMock(return_value=_make_fake_widget())
                k.after = mock.MagicMock(return_value="job-1")
                k._reset = mock.MagicMock()
                k._open_occupant_panel = mock.MagicMock()
                k._open_defect_resolution_panel = mock.MagicMock()
                k._refresh_map = mock.MagicMock()
                k._verificar_contingencia_sheets = mock.MagicMock()
                return k

            # Caso 1: Todos os ocupantes do PC 01 foram encerrados → _reset().
            r1 = db.inserir_registro("111111", "Ontem 1", "27/12/2026", "09:00", "01", "Ana")
            services.inicializar_data_observada(datetime(2026, 12, 27, 23, 59, 0))
            k = make_kiosk()
            k._panel_kind = "occupant"
            k._panel_machine = "01"
            k._panel_occupant_rids = {r1}
            k._occupants = {"01": [("Ontem 1", "111111", r1)]}

            def refresh_after_c1():
                k._occupants = {}

            k._refresh_map.side_effect = refresh_after_c1
            with mock.patch.object(kiosk_mod, "agora", clock), \
                 mock.patch.object(kiosk_mod, "verificar_alerta_turno", return_value=False), \
                 mock.patch.object(kiosk_mod, "verificar_e_executar_backups", return_value=[]), \
                 mock.patch.object(kiosk_mod, "tem_sync_sheets_ativo", return_value=False):
                k._tick_clock()

            k._reset.assert_called_once()

            # Caso 2: PC 01 compartilhado (1 encerrado ontem, 1 ativo hoje) → reabre painel ignorando debounce.
            r2_hoje = db.inserir_registro("222222", "Hoje 2", "28/12/2026", "00:00", "01", "Ana")
            r3_ontem = db.inserir_registro("333333", "Ontem 3", "27/12/2026", "20:00", "01", "Ana")
            services.inicializar_data_observada(datetime(2026, 12, 27, 23, 59, 0))
            k2 = make_kiosk()
            k2._panel_kind = "occupant"
            k2._panel_machine = "01"
            k2._panel_occupant_rids = {r2_hoje, r3_ontem}
            k2._occupants = {
                "01": [
                    ("Hoje 2", "222222", r2_hoje),
                    ("Ontem 3", "333333", r3_ontem),
                ]
            }

            def refresh_after_c2():
                k2._occupants = {"01": [("Hoje 2", "222222", r2_hoje)]}

            k2._refresh_map.side_effect = refresh_after_c2
            with mock.patch.object(kiosk_mod, "agora", clock), \
                 mock.patch.object(kiosk_mod, "verificar_alerta_turno", return_value=False), \
                 mock.patch.object(kiosk_mod, "verificar_e_executar_backups", return_value=[]), \
                 mock.patch.object(kiosk_mod, "tem_sync_sheets_ativo", return_value=False):
                k2._tick_clock()

            k2._reset.assert_not_called()
            k2._open_occupant_panel.assert_called_once_with("01", ignore_debounce=True)

            # Caso 3: Painel de defeito no PC 02 preservado após virada de dia.
            r4_ontem = db.inserir_registro("444444", "Ontem 4", "27/12/2026", "19:00", "03", "Ana")
            services.inicializar_data_observada(datetime(2026, 12, 27, 23, 59, 0))
            k3 = make_kiosk()
            k3._panel_kind = "defect"
            k3._panel_machine = "02"
            k3._panel_defect_had_occupants = False
            k3._occupants = {"03": [("Ontem 4", "444444", r4_ontem)]}
            k3._refresh_map.side_effect = lambda: setattr(k3, "_occupants", {})
            with mock.patch.object(kiosk_mod, "agora", clock), \
                 mock.patch.object(kiosk_mod, "verificar_alerta_turno", return_value=False), \
                 mock.patch.object(kiosk_mod, "verificar_e_executar_backups", return_value=[]), \
                 mock.patch.object(kiosk_mod, "tem_sync_sheets_ativo", return_value=False):
                k3._tick_clock()

            k3._reset.assert_not_called()
            k3._open_occupant_panel.assert_not_called()
            self.assertEqual(k3._state, kiosk_mod.PANEL)

    def test_kiosk_tick_clock_reschedules_on_exception_and_stops_on_destroy(self) -> None:
        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))
        with IsolatedProfile(
            initial_config=self._base_config(),
            init_db=True,
            fake_now=clock,
        ):
            kiosk_mod = _import_kiosk_isolated()
            from core import services

            k = object.__new__(kiosk_mod.KioskFrame)
            k.config = services.load_config()
            k._destroyed = False
            k._clock_initial_tick = False
            k._clock_job = None
            k._sheets_poll_job = None
            k._lbl_clock = _make_fake_widget()
            k._lbl_turno_ind = _make_fake_widget()
            k._pill_frame = _make_fake_widget()
            k._turno_blink_on = False
            k._state = kiosk_mod.IDLE
            k.winfo_exists = mock.MagicMock(return_value=True)
            k.after = mock.MagicMock(return_value="job-next")

            with mock.patch.object(kiosk_mod, "agora", clock), \
                 mock.patch.object(kiosk_mod, "verificar_alerta_turno", return_value=False), \
                 mock.patch.object(
                     kiosk_mod,
                     "verificar_virada_dia_orfaos",
                     side_effect=RuntimeError("boom"),
                 ), \
                 mock.patch.object(kiosk_mod, "verificar_e_executar_backups", return_value=[]), \
                 mock.patch.object(kiosk_mod, "tem_sync_sheets_ativo", return_value=False):
                k._tick_clock()

            k.after.assert_called_once_with(1000, k._tick_clock)

            # Quando destruído, não deve reagendar.
            k.after.reset_mock()
            k._destroyed = True
            k._tick_clock()
            k.after.assert_not_called()

    def test_dashboard_tick_relogio_month_rollover_no_undo_and_continuity(self) -> None:
        from core import database as db
        from core import services
        from ui import app_window

        clock = FakeClock(datetime(2027, 1, 1, 0, 1, 0))
        with IsolatedProfile(
            initial_config={
                **self._base_config(),
                "backups_diarios": {"data": "01/01/2027", "slots": ["12", "17"]},
            },
            init_db=True,
            fake_now=clock,
        ) as prof:
            r_dez = db.inserir_registro(
                "111111", "Aluno Dezembro", "31/12/2026", "20:00", "01", "Ana"
            )
            services.inicializar_data_observada(datetime(2026, 12, 31, 23, 59, 0))

            app = object.__new__(app_window.App)
            app.config = services.load_config()
            app.root = _make_fake_widget()
            app.root.after = mock.MagicMock(return_value="job-dash")
            app.lbl_clock = _make_fake_widget()
            app._relogio_initial_tick = False
            app._relogio_job = None
            app._sheets_poll_job = None
            app._destroyed = False
            app._undo_stack = []
            app._ultimo_mes_observado = "12/2026"
            app._ultima_data_ui = datetime(2026, 12, 31).date()
            app._current_month_key = "Dezembro 2026"
            app._sort_state = {}
            app._month_btn = _make_fake_widget()
            app._month_menu = _make_fake_widget()
            app._populate_month_menu = mock.MagicMock()
            app._atualizar_lista = mock.MagicMock()
            app._atualizar_dashboard = mock.MagicMock()
            app.status = mock.MagicMock()
            app._verificar_contingencia_sheets = mock.MagicMock()
            app._agendar_poll_sheets = mock.MagicMock()
            app._push_undo = lambda item: app._undo_stack.append(item)

            with mock.patch.object(app_window, "agora", clock), \
                 mock.patch.object(app_window, "mostrar_toast") as mock_toast, \
                 mock.patch.object(app_window, "verificar_e_executar_backups", return_value=[]), \
                 mock.patch.object(app_window, "tem_sync_sheets_ativo", return_value=False):
                app._tick_relogio()

            # Órfão encerrado no banco sem ir para _undo_stack nem citar Ctrl+Z.
            regs = _read_registros(prof.db_file)
            self.assertEqual(regs[r_dez][7], "FINALIZADO")
            self.assertEqual(app._undo_stack, [])
            for call in mock_toast.call_args_list:
                self.assertNotIn("Ctrl+Z", str(call))
            self.assertEqual(app._current_month_key, "Janeiro 2027")
            app.root.after.assert_called_once_with(1000, app._tick_relogio)

            # _boot_checks também não empilha órfãos no undo nem menciona Ctrl+Z.
            app._undo_stack.clear()
            with mock.patch.object(
                services,
                "run_boot_operations",
                return_value={
                    "backups": [],
                    "orfaos": [{"tipo": "saida", "rid": 99, "nome": "X", "matricula": "999"}],
                    "export": None,
                    "sheets_pending": None,
                    "sheets_pending_months": [],
                    "relogio": None,
                },
            ), mock.patch.object(app_window, "mostrar_toast") as mock_toast_boot:
                app._boot_checks()

            self.assertEqual(app._undo_stack, [])
            for call in mock_toast_boot.call_args_list:
                self.assertNotIn("Ctrl+Z", str(call))

            # Exceção no corpo de _tick_relogio ainda reagenda o tick.
            app.root.after.reset_mock()
            with mock.patch.object(app_window, "agora", clock), \
                 mock.patch.object(
                     app_window,
                     "verificar_virada_dia_orfaos",
                     side_effect=RuntimeError("boom"),
                 ), \
                 mock.patch.object(app_window, "verificar_e_executar_backups", return_value=[]), \
                 mock.patch.object(app_window, "tem_sync_sheets_ativo", return_value=False):
                app._tick_relogio()
            app.root.after.assert_called_once_with(1000, app._tick_relogio)

            # Quando destruído, não deve reagendar.
            app.root.after.reset_mock()
            app._destroyed = True
            app._tick_relogio()
            app.root.after.assert_not_called()


if __name__ == "__main__":
    unittest.main()
