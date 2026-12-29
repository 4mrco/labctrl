"""Testes de regressão do Lote F1+F2 — matrícula, atalhos, foco e trava AWAITING (v1.5.3 Onda 4).

Todos os testes operam em ``IsolatedProfile`` com verificação externa via novo
``sqlite3.connect`` em ``lab.db``.
"""

from __future__ import annotations

import json
import sqlite3
import time
import tkinter as tk
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.harness import FakeClock, IsolatedProfile


def _read_disk_config(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _read_registros(db_path: Path) -> list[tuple]:
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(
            "SELECT id, matricula, nome, data, entrada, saida, maquina, status "
            "FROM registros ORDER BY id"
        ).fetchall()
    finally:
        conn.close()


def _read_alunos(db_path: Path) -> list[tuple]:
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(
            "SELECT matricula, nome, tipo FROM alunos ORDER BY matricula"
        ).fetchall()
    finally:
        conn.close()


def _make_root() -> tk.Tk:
    root = tk.Tk()
    root.withdraw()
    return root


class TestBatchF1MatriculaAndCtrlZ(unittest.TestCase):
    def test_validar_matricula_comum(self) -> None:
        from core import services

        for ok in ("001234", "123456", "000000"):
            with self.subTest(ok=ok):
                self.assertTrue(services.validar_matricula_comum(ok))
        for bad in ("", "12345", "1234567", "12345a", "00123²", " 12345", "12345 "):
            with self.subTest(bad=bad):
                self.assertFalse(services.validar_matricula_comum(bad))

    def test_dashboard_accepts_6_digits_with_leading_zero_and_rejects_7_plus(self) -> None:
        from core import database as db
        from ui import app_window
        from ui.app_window import App

        clock = FakeClock(datetime(2026, 12, 29, 10, 0, 0))
        with IsolatedProfile(
            initial_config={"modo_ui": "dashboard", "layout": "lab_informatica"},
            init_db=True,
            fake_now=clock,
        ) as prof:
            db.inserir_aluno("001234", "Aluno Zero", "aluno")
            root = _make_root()
            dash = None
            try:
                with mock.patch.object(app_window, "agora", clock), \
                     mock.patch.object(App, "_show_toast") as mock_toast:
                    dash = App(root, config=_read_disk_config(prof.config_file))

                    # 1) 6 dígitos com zero à esquerda deve registrar preservando "001234"
                    dash._ultima_entrada_ts = 0.0
                    dash._ph_matricula.set("001234")
                    dash.registrar_entrada()
                    regs = _read_registros(prof.db_file)
                    self.assertEqual(len(regs), 1)
                    self.assertEqual(regs[0][1], "001234")

                    # 2) 7+ dígitos via pedir_nome_com_matricula deve ser rejeitado sem gravar
                    dash._ultima_entrada_ts = 0.0
                    dash._ph_matricula.set("123456")
                    with mock.patch.object(
                        app_window,
                        "pedir_nome_com_matricula",
                        return_value=("Sete Digitos", "1234567"),
                    ):
                        dash.registrar_entrada()
                    self.assertEqual(len(_read_registros(prof.db_file)), 1)
                    self.assertEqual(len(_read_alunos(prof.db_file)), 1)
                    self.assertTrue(
                        any("6" in str(c.args[0]) for c in mock_toast.call_args_list)
                    )

                    # 3) Forçar texto de 7 dígitos direto no entry (ex.: colar/mock) -> rejeitar
                    dash._ultima_entrada_ts = 0.0
                    with mock.patch.object(dash.entry_matricula, "get", return_value="1234567"):
                        dash.registrar_entrada()
                    self.assertEqual(len(_read_registros(prof.db_file)), 1)

                    # 4) Visitante sem matrícula (NULL) continua funcionando
                    dash._ultima_entrada_ts = 0.0
                    dash._ph_matricula.set("")
                    with mock.patch.object(
                        app_window,
                        "popup_sem_matricula",
                        return_value=("Visitante Livre", "Aluno"),
                    ):
                        dash.registrar_entrada()
                    regs = _read_registros(prof.db_file)
                    self.assertEqual(len(regs), 2)
                    self.assertIsNone(regs[1][1])

                    # 5) Servidor (SRV-*) continua funcionando
                    dash._ultima_entrada_ts = 0.0
                    dash._ph_matricula.set("")
                    with mock.patch.object(
                        app_window,
                        "popup_sem_matricula",
                        return_value=("Carlos Servidor", "Servidor"),
                    ):
                        dash.registrar_entrada()
                    regs = _read_registros(prof.db_file)
                    self.assertEqual(len(regs), 3)
                    self.assertTrue(str(regs[2][1]).startswith("SRV-"))
            finally:
                if dash is not None:
                    dash.destroy()
                root.destroy()

    def test_ctrl_z_ignored_in_entry_text_or_modal_in_dashboard_and_kiosk(self) -> None:
        from core import database as db
        from ui.app_window import App
        from ui.kiosk import KioskFrame, IDLE

        clock = FakeClock(datetime(2026, 12, 29, 10, 0, 0))
        with IsolatedProfile(
            initial_config={"modo_ui": "dashboard", "layout": "lab_informatica"},
            init_db=True,
            fake_now=clock,
        ) as prof:
            rid = db.inserir_registro("123456", "Alice", "29/12/2026", "10:00", "01", "Ana")
            root = _make_root()
            dash = None
            try:
                dash = App(root, config=_read_disk_config(prof.config_file))
                dash._push_undo({"tipo": "entrada", "rid": rid, "nome": "Alice"})

                # Foco em Entry
                ev_entry = SimpleNamespace(widget=dash.entry_matricula)
                with mock.patch.object(dash.root, "focus_get", return_value=dash.entry_matricula):
                    dash._desfazer(ev_entry)
                self.assertEqual(len(dash._undo_stack), 1)
                self.assertEqual(len(_read_registros(prof.db_file)), 1)

                # Foco em Text
                txt = tk.Text(root)
                ev_txt = SimpleNamespace(widget=txt)
                with mock.patch.object(dash.root, "focus_get", return_value=txt):
                    dash._desfazer(ev_txt)
                self.assertEqual(len(dash._undo_stack), 1)
                self.assertEqual(len(_read_registros(prof.db_file)), 1)
                txt.destroy()

                # Modal Toplevel aberto
                modal = tk.Toplevel(root)
                ev_tree = SimpleNamespace(widget=dash.tree)
                with mock.patch.object(dash.root, "focus_get", return_value=dash.tree):
                    dash._desfazer(ev_tree)
                self.assertEqual(len(dash._undo_stack), 1)
                self.assertEqual(len(_read_registros(prof.db_file)), 1)
                modal.destroy()

                # Sem modal e foco na Treeview -> Ctrl+Z reverte normalmente
                with mock.patch.object(dash.root, "focus_get", return_value=dash.tree):
                    dash._desfazer(ev_tree)
                self.assertEqual(len(dash._undo_stack), 0)
                self.assertEqual(len(_read_registros(prof.db_file)), 0)
            finally:
                if dash is not None:
                    dash.destroy()
                root.destroy()

            # Kiosk
            from ui import kiosk as kiosk_mod
            rid_k = db.inserir_registro("654321", "Bob", "29/12/2026", "10:05", "02", "Ana")
            root_k = _make_root()
            kiosk = None
            try:
                with mock.patch.object(kiosk_mod, "agora", clock):
                    kiosk = KioskFrame(root_k, config=_read_disk_config(prof.config_file))
                    kiosk._state = IDLE
                    kiosk._undo_action = {"tipo": "entrada", "rid": rid_k, "nome": "Bob"}

                    ev_k_entry = SimpleNamespace(widget=kiosk._entry)
                    with mock.patch.object(root_k, "focus_get", return_value=kiosk._entry):
                        kiosk._desfazer(ev_k_entry)
                    self.assertIsNotNone(kiosk._undo_action)
                    self.assertEqual(len(_read_registros(prof.db_file)), 1)

                    # Botão Undo (event=None) continua revertendo normalmente
                    kiosk._desfazer()
                    self.assertIsNone(kiosk._undo_action)
                    self.assertEqual(len(_read_registros(prof.db_file)), 0)
            finally:
                if kiosk is not None:
                    kiosk.destroy()
                root_k.destroy()


class TestBatchF1DeadlinePauseAndF2ReadonlyAwaiting(unittest.TestCase):
    def test_awaiting_deadline_paused_and_reset_while_modal_open(self) -> None:
        from ui import kiosk as kiosk_mod
        from ui.kiosk import KioskFrame, AWAITING

        clock = FakeClock(datetime(2026, 12, 29, 10, 0, 0))
        with IsolatedProfile(
            initial_config={"modo_ui": "kiosk", "layout": "lab_informatica", "ultimo_bolsista": "Ana"},
            init_db=True,
            fake_now=clock,
        ) as prof:
            root = _make_root()
            kiosk = None
            try:
                with mock.patch.object(kiosk_mod, "agora", clock):
                    kiosk = KioskFrame(root, config=_read_disk_config(prof.config_file))
                    kiosk._pending = {"matricula": "123456", "nome": "Alice", "novo": False, "tipo": "aluno"}
                    kiosk._enter_awaiting()
                    self.assertEqual(kiosk._state, AWAITING)

                    # Simula modal aberto (ex.: bolsista/OTA)
                    kiosk.pause_deadline()
                    kiosk._deadline = time.monotonic() - 10.0
                    kiosk._tick_deadline()
                    self.assertEqual(kiosk._state, AWAITING)
                    self.assertEqual(len(_read_registros(prof.db_file)), 0)

                    # Simula modal Toplevel detectado mesmo sem pause explícito
                    kiosk.resume_deadline(reset=True)
                    modal = tk.Toplevel(root)
                    try:
                        kiosk._deadline = time.monotonic() - 10.0
                        kiosk._tick_deadline()
                        self.assertEqual(kiosk._state, AWAITING)
                        self.assertEqual(len(_read_registros(prof.db_file)), 0)
                        self.assertGreater(kiosk._deadline, time.monotonic())
                    finally:
                        modal.destroy()
            finally:
                if kiosk is not None:
                    kiosk.destroy()
                root.destroy()

    def test_f2_entry_readonly_in_awaiting_preserves_shortcuts_backspace_and_click(self) -> None:
        from ui import kiosk as kiosk_mod
        from ui.kiosk import KioskFrame, AWAITING, IDLE

        clock = FakeClock(datetime(2026, 12, 29, 10, 0, 0))
        with IsolatedProfile(
            initial_config={"modo_ui": "kiosk", "layout": "lab_informatica", "ultimo_bolsista": "Ana"},
            init_db=True,
            fake_now=clock,
        ) as prof:
            root = _make_root()
            kiosk = None
            try:
                with mock.patch.object(kiosk_mod, "agora", clock):
                    kiosk = KioskFrame(root, config=_read_disk_config(prof.config_file))
                    kiosk._pending = {"matricula": "001234", "nome": "Aluno Zero", "novo": True, "tipo": "aluno"}
                    kiosk._entry.delete(0, tk.END)
                    kiosk._entry.insert(0, "001234")
                    kiosk._enter_awaiting()

                    # Entry deve estar readonly em AWAITING
                    self.assertEqual(str(kiosk._entry.cget("state")), "readonly")

                    # Clicar no entry durante AWAITING mantém readonly
                    kiosk._on_entry_click()
                    self.assertEqual(str(kiosk._entry.cget("state")), "readonly")

                    # Backspace em AWAITING volta a IDLE, restaura normal e apaga o 6º dígito
                    res_bs = kiosk._on_entry_backspace()
                    self.assertEqual(res_bs, "break")
                    self.assertEqual(kiosk._state, IDLE)
                    self.assertEqual(str(kiosk._entry.cget("state")), "normal")
                    self.assertEqual(kiosk._entry.get(), "00123")

                    # Entrar em AWAITING novamente e usar atalho "1" -> registra PC 01
                    kiosk._entry.delete(0, tk.END)
                    kiosk._entry.insert(0, "001234")
                    kiosk._pending = {"matricula": "001234", "nome": "Aluno Zero", "novo": True, "tipo": "aluno"}
                    kiosk._enter_awaiting()
                    kiosk._awaiting_ready_ts = 0.0
                    ev_one = SimpleNamespace(keysym="1", char="1")
                    self.assertEqual(kiosk._on_key(ev_one), "break")
                    regs = _read_registros(prof.db_file)
                    self.assertEqual(len(regs), 1)
                    self.assertEqual(regs[0][1], "001234")
                    self.assertEqual(regs[0][6], "01")

                    # Novo AWAITING e atalho "M" -> registra ML-1
                    kiosk._entry.delete(0, tk.END)
                    kiosk._entry.insert(0, "009999")
                    kiosk._pending = {"matricula": "009999", "nome": "Aluno ML", "novo": True, "tipo": "aluno"}
                    kiosk._enter_awaiting()
                    kiosk._awaiting_ready_ts = 0.0
                    ev_m = SimpleNamespace(keysym="m", char="m")
                    self.assertEqual(kiosk._on_key(ev_m), "break")
                    regs = _read_registros(prof.db_file)
                    self.assertEqual(len(regs), 2)
                    self.assertEqual(regs[1][6], "ML-1")

                    # Clique no mapa em AWAITING (coordenada real do PC 02)
                    kiosk._pending = {"matricula": "008888", "nome": "Aluno Click", "novo": True, "tipo": "aluno"}
                    kiosk._enter_awaiting()
                    kiosk._awaiting_ready_ts = 0.0
                    cx, cy = kiosk._get_layout_attr("_pcs")["02"]
                    kiosk._on_click(SimpleNamespace(x=cx, y=cy))
                    regs = _read_registros(prof.db_file)
                    self.assertEqual(len(regs), 3)
                    self.assertEqual(regs[2][6], "02")
            finally:
                if kiosk is not None:
                    kiosk.destroy()
                root.destroy()


if __name__ == "__main__":
    unittest.main()
