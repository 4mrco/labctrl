"""Testes de regressão do Lote I-polish — polimentos de baixo risco e higiene (v1.5.3 Onda 4)."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tkinter as tk
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from tests.harness import REPO_ROOT, FakeClock, IsolatedProfile


def _read_disk_config(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _read_status(db_path: Path, rid: int) -> str | None:
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute("SELECT status FROM registros WHERE id=?", (rid,)).fetchone()
    finally:
        conn.close()
    return row[0] if row else None


def _make_root() -> tk.Tk:
    root = tk.Tk()
    root.withdraw()
    return root


class TestBatchIPolish(unittest.TestCase):
    def test_sort_state_reapplied_after_refresh_and_cleared_on_rebuild(self) -> None:
        from core import database as db
        from ui import app_window
        from ui.app_window import App

        clock = FakeClock(datetime(2026, 12, 29, 10, 0, 0))
        with IsolatedProfile(
            initial_config={"modo_ui": "dashboard", "layout": "lab_informatica"},
            init_db=True,
            fake_now=clock,
        ) as prof:
            db.inserir_registro("100001", "Zoe", "29/12/2026", "09:00", "01", "Ana")
            db.inserir_registro("100002", "Alice", "29/12/2026", "09:10", "02", "Ana")
            db.inserir_registro("100003", "Marcos", "29/12/2026", "09:20", "03", "Ana")
            root = _make_root()
            dash = None
            try:
                with mock.patch.object(app_window, "agora", clock):
                    dash = App(root, config=_read_disk_config(prof.config_file))
                    dash._ordenar("Nome")
                    antes = [dash.tree.item(i)["values"][0] for i in dash.tree.get_children()]
                    self.assertEqual(antes, ["Alice", "Marcos", "Zoe"])
                    self.assertIn("↑", dash.tree.heading("Nome")["text"])

                    dash._atualizar_lista()
                    depois = [dash.tree.item(i)["values"][0] for i in dash.tree.get_children()]
                    self.assertEqual(depois, ["Alice", "Marcos", "Zoe"])
                    self.assertIn("↑", dash.tree.heading("Nome")["text"])

                    # _rebuild_abas limpa sort state e setas
                    dash._rebuild_abas()
                    self.assertEqual(dash.tree.heading("Nome")["text"], "Nome")
            finally:
                if dash is not None:
                    dash.destroy()
                root.destroy()

    def test_bolsista_reminder_preserves_amber_color_after_theme_and_filter(self) -> None:
        from ui.app_window import App

        with IsolatedProfile(
            initial_config={"modo_ui": "dashboard", "layout": "lab_informatica"},
            init_db=True,
        ) as prof:
            root = _make_root()
            dash = None
            try:
                dash = App(root, config=_read_disk_config(prof.config_file))
                self.assertEqual(str(dash.lbl_bolsista_reminder.cget("fg")).upper(), "#F0A500")
                dash._set_filtro("Ativos")
                self.assertEqual(str(dash.lbl_bolsista_reminder.cget("fg")).upper(), "#F0A500")
            finally:
                if dash is not None:
                    dash.destroy()
                root.destroy()

    def test_populate_month_menu_destroys_old_submenus(self) -> None:
        from ui.app_window import App

        with IsolatedProfile(
            initial_config={"modo_ui": "dashboard", "layout": "lab_informatica"},
            init_db=True,
        ) as prof:
            root = _make_root()
            dash = None
            try:
                dash = App(root, config=_read_disk_config(prof.config_file))
                meses = ["Dezembro 2026", "Novembro 2026", "Dezembro 2025"]
                for _ in range(5):
                    dash._populate_month_menu(meses)
                menu_children = [w for w in dash._month_menu.winfo_children() if isinstance(w, tk.Menu)]
                self.assertEqual(len(menu_children), 2)
            finally:
                if dash is not None:
                    dash.destroy()
                root.destroy()

    def test_setup_dashboard_sets_dark_bg_without_light_flash(self) -> None:
        import app as app_mod
        from core.config import TEMAS

        with IsolatedProfile(
            initial_config={"modo_ui": "dashboard", "layout": "lab_informatica"},
            init_db=True,
        ):
            root = _make_root()
            ctrl = None
            try:
                ctrl = app_mod.AppController(root, "dashboard")
                self.assertEqual(str(root.cget("bg")).upper(), TEMAS["default"]["bg"].upper())
            finally:
                if ctrl is not None:
                    ctrl.cleanup()
                    if ctrl.current_app and hasattr(ctrl.current_app, "destroy"):
                        ctrl.current_app.destroy()
                root.destroy()

    def test_editor_after_10_focus_out_does_not_error_after_destroy(self) -> None:
        from core import database as db
        from ui import dialogs

        with IsolatedProfile(init_db=True):
            rid = db.inserir_registro("123456", "Alice", "29/12/2026", "09:00", "01", "Ana")
            root = _make_root()
            try:
                dialogs.abrir_form_edicao(root, rid)
                win = [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)][-1]
                entries = [w for w in win.winfo_children() if isinstance(w, tk.Entry)]
                for e in entries:
                    e.event_generate("<FocusOut>")
                win.destroy()
                # Processar callbacks pendentes sem erro
                root.update()
            finally:
                root.destroy()

    def test_mixed_selection_enables_saida_and_finalizes_only_active(self) -> None:
        from core import database as db
        from ui import app_window
        from ui.app_window import App

        clock = FakeClock(datetime(2026, 12, 29, 10, 0, 0))
        with IsolatedProfile(
            initial_config={"modo_ui": "dashboard", "layout": "lab_informatica", "confirmar_saida": False},
            init_db=True,
            fake_now=clock,
        ) as prof:
            rid_fin = db.inserir_registro("100001", "Finalizado", "29/12/2026", "08:00", "01", "Ana")
            db.finalizar_registro(rid_fin, "09:00")
            rid_act = db.inserir_registro("100002", "Ativo", "29/12/2026", "09:30", "02", "Ana")

            root = _make_root()
            dash = None
            try:
                with mock.patch.object(app_window, "agora", clock):
                    dash = App(root, config=_read_disk_config(prof.config_file))
                    children = dash.tree.get_children()
                    self.assertEqual(len(children), 2)
                    # Apenas o finalizado selecionado -> disabled
                    dash.tree.selection_set(children[0])
                    dash._on_select()
                    self.assertEqual(str(dash.btn_saida.cget("state")), "disabled")

                    # Seleção mista [FINALIZADO, ATIVO] -> normal
                    dash.tree.selection_set(children)
                    dash._on_select()
                    self.assertEqual(str(dash.btn_saida.cget("state")), "normal")

                    dash._saida_selecionado()
                    self.assertEqual(_read_status(prof.db_file, rid_fin), "FINALIZADO")
                    self.assertEqual(_read_status(prof.db_file, rid_act), "FINALIZADO")
            finally:
                if dash is not None:
                    dash.destroy()
                root.destroy()

    def test_verify_arch_has_zero_warnings_and_no_sqlite3_in_app_window(self) -> None:
        src = (REPO_ROOT / "ui" / "app_window.py").read_text(encoding="utf-8")
        self.assertNotIn("import sqlite3", src)
        proc = subprocess.run(
            [sys.executable, "docs/verify_arch.py"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(proc.stderr.strip(), "", msg=f"Warnings inesperados: {proc.stderr}")


if __name__ == "__main__":
    unittest.main()
