"""Testes de regressão do Lote I-essencial — dados, layout e boot (v1.5.3 Onda 4).

Todos os testes operam exclusivamente dentro de ``IsolatedProfile`` (com ``FakeClock``)
e verificam estado persistido por fora (novo ``sqlite3.connect`` em ``lab.db`` e
leitura fresca de ``config.json`` via ``json.loads``).
"""

from __future__ import annotations

import json
import os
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


def _read_registro_full(db_path: Path, rid: int) -> tuple | None:
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(
            "SELECT id, matricula, nome, data, entrada, saida, maquina, bolsista, status "
            "FROM registros WHERE id=?",
            (rid,),
        ).fetchone()
    finally:
        conn.close()


def _read_aluno(db_path: Path, matricula: str) -> tuple | None:
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(
            "SELECT matricula, nome, tipo FROM alunos WHERE matricula=?",
            (matricula,),
        ).fetchone()
    finally:
        conn.close()


def _read_datas_registros(db_path: Path) -> list[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute("SELECT data FROM registros ORDER BY id").fetchall()
    finally:
        conn.close()
    return [r[0] for r in rows]


def _make_root() -> tk.Tk:
    root = tk.Tk()
    root.withdraw()
    return root


def _find_form_widgets(win: tk.Toplevel) -> tuple[dict[str, tk.Entry], tk.Button]:
    labels_by_row: dict[int, str] = {}
    entries_by_row: dict[int, tk.Entry] = {}
    btn_salvar: tk.Button | None = None
    for child in win.winfo_children():
        if isinstance(child, tk.Label):
            info = child.grid_info()
            if info:
                labels_by_row[int(info["row"])] = str(child.cget("text"))
        elif isinstance(child, tk.Entry):
            info = child.grid_info()
            if info:
                entries_by_row[int(info["row"])] = child
        elif isinstance(child, tk.Button) and str(child.cget("text")) == "Salvar":
            btn_salvar = child
    if btn_salvar is None:
        raise AssertionError("Botão 'Salvar' não encontrado.")
    entries = {
        labels_by_row[row]: entry
        for row, entry in entries_by_row.items()
        if row in labels_by_row
    }
    return entries, btn_salvar


def _collect_label_texts(widget: tk.Misc) -> list[str]:
    texts: list[str] = []
    for child in widget.winfo_children():
        if isinstance(child, tk.Label):
            txt = str(child.cget("text") or "").strip()
            if txt:
                texts.append(txt)
        texts.extend(_collect_label_texts(child))
    return texts


class TestBatchIEssentialLayoutAndBoot(unittest.TestCase):
    def test_import_kiosk_does_not_fail_when_layout_missing(self) -> None:
        """Importar ui.kiosk em subprocesso com layout ausente não deve quebrar."""
        code = (
            "import json, os, tempfile\n"
            "from unittest import mock\n"
            "from core import config as cfg_mod, services\n"
            "with tempfile.TemporaryDirectory() as td:\n"
            "    cfg_p = os.path.join(td, 'config.json')\n"
            "    with open(cfg_p, 'w', encoding='utf-8') as f:\n"
            "        json.dump({'layout': 'layout_inexistente_xyz'}, f)\n"
            "    with mock.patch.object(cfg_mod, 'BASE_DIR', td), \\\n"
            "         mock.patch.object(cfg_mod, 'CONFIG_FILE', cfg_p), \\\n"
            "         mock.patch.object(services, 'BASE_DIR', td), \\\n"
            "         mock.patch.object(services, 'CONFIG_FILE', cfg_p):\n"
            "        import ui.kiosk\n"
            "        print('IMPORT_OK')\n"
        )
        env = os.environ.copy()
        env["PYTHONPATH"] = str(REPO_ROOT)
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
        self.assertIn("IMPORT_OK", proc.stdout)

    def test_load_layout_confinement_rejects_traversal_and_absolute_paths(self) -> None:
        from core import services

        with IsolatedProfile(copy_layouts=True):
            for bad in ("../config", "/etc/passwd", "sub/lab", "..\\x", "", "   ", "a\x00b"):
                with self.subTest(bad=bad):
                    with self.assertRaises(ValueError):
                        services.load_layout(bad)

    def test_kiosk_frame_missing_or_corrupt_layout_fails_cleanly_without_leaking_widgets(self) -> None:
        from ui.kiosk import KioskFrame

        with IsolatedProfile(
            initial_config={"modo_ui": "kiosk", "layout": "layout_que_nao_existe"},
            init_db=True,
            copy_layouts=True,
        ) as prof:
            root = _make_root()
            try:
                before_children = len(root.winfo_children())
                with self.assertRaises(FileNotFoundError):
                    KioskFrame(root, config=_read_disk_config(prof.config_file))
                self.assertEqual(len(root.winfo_children()), before_children)

                bad_path = prof.layouts_dir / "corrupt.json"
                bad_path.write_text("{json invalido", encoding="utf-8")
                cfg_bad = {"modo_ui": "kiosk", "layout": "corrupt"}
                with self.assertRaises(ValueError):
                    KioskFrame(root, config=cfg_bad)
                self.assertEqual(len(root.winfo_children()), before_children)

                incomplete_path = prof.layouts_dir / "incomplete.json"
                incomplete_path.write_text(json.dumps({"width": 100}), encoding="utf-8")
                cfg_inc = {"modo_ui": "kiosk", "layout": "incomplete"}
                with self.assertRaises(ValueError):
                    KioskFrame(root, config=cfg_inc)
                self.assertEqual(len(root.winfo_children()), before_children)
            finally:
                root.destroy()

    def test_app_controller_falls_back_to_dashboard_without_overwriting_modo_ui(self) -> None:
        import app as app_mod
        from ui import app_window

        with IsolatedProfile(
            initial_config={"modo_ui": "kiosk", "layout": "layout_ausente_999"},
            init_db=True,
            copy_layouts=True,
        ) as prof:
            root = _make_root()
            ctrl = None
            try:
                with mock.patch("ui.dialogs.mostrar_toast") as mock_toast:
                    ctrl = app_mod.AppController(root, "kiosk")
                    self.assertEqual(ctrl.mode, "dashboard")
                    self.assertIsInstance(ctrl.current_app, app_window.App)
                    self.assertTrue(ctrl.layout_fallback_error)
                    self.assertTrue(mock_toast.called)
                    status_txt = str(ctrl.current_app.lbl_status.cget("text"))
                    self.assertIn("layout", status_txt.lower())
                # Verificação externa em disco: modo_ui continua "kiosk"
                disk_cfg = _read_disk_config(prof.config_file)
                self.assertEqual(disk_cfg.get("modo_ui"), "kiosk")
            finally:
                if ctrl is not None:
                    ctrl.cleanup()
                    if ctrl.current_app and hasattr(ctrl.current_app, "destroy"):
                        ctrl.current_app.destroy()
                root.destroy()

    def test_dashboard_combo_maquina_aligns_with_active_layout(self) -> None:
        from core import services
        from ui.app_window import App

        # Planta padrão lab_informatica.json: 12 PCs + ML
        with IsolatedProfile(
            initial_config={"modo_ui": "dashboard", "layout": "lab_informatica"},
            init_db=True,
            copy_layouts=True,
        ) as prof:
            esperado = ["-", "ML"] + [f"{i:02}" for i in range(1, 13)]
            self.assertEqual(services.obter_maquinas_layout(_read_disk_config(prof.config_file)), esperado)
            root = _make_root()
            dash = None
            try:
                dash = App(root, config=_read_disk_config(prof.config_file))
                self.assertEqual(list(dash.combo_maquina["values"]), esperado)
            finally:
                if dash is not None:
                    dash.destroy()
                root.destroy()

        # Planta customizada sem ml_slots: apenas 01..04
        with IsolatedProfile(
            initial_config={"modo_ui": "dashboard", "layout": "mini"},
            init_db=True,
            copy_layouts=True,
        ) as prof:
            mini = {
                "width": 500,
                "height": 400,
                "table_size": [100, 50],
                "tables": [[10, 10]],
                "desk_poly": [0, 0, 10, 0, 10, 10],
                "bolsista_pos": [50, 50],
                "pcs": {"01": [100, 100], "02": [200, 100], "03": [300, 100], "04": [400, 100]},
                "ml_slots": {},
            }
            (prof.layouts_dir / "mini.json").write_text(json.dumps(mini), encoding="utf-8")
            esperado_mini = ["-", "01", "02", "03", "04"]
            self.assertEqual(services.obter_maquinas_layout(_read_disk_config(prof.config_file)), esperado_mini)
            root = _make_root()
            dash = None
            try:
                dash = App(root, config=_read_disk_config(prof.config_file))
                self.assertEqual(list(dash.combo_maquina["values"]), esperado_mini)
            finally:
                if dash is not None:
                    dash.destroy()
                root.destroy()


class TestBatchIEssentialEditorAndNames(unittest.TestCase):
    def test_formatar_maquina_edicao_preserves_ml_slots(self) -> None:
        from core import services

        cases = [
            ("", ""),
            ("-", "-"),
            ("ML", "ML"),
            ("ml", "ML"),
            ("ML-1", "ML-1"),
            ("ml-3", "ML-3"),
            ("ML1", "ML-1"),
            ("ML 4", "ML-4"),
            ("1", "01"),
            ("9", "09"),
            ("12", "12"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(services.formatar_maquina_edicao(raw), expected)

    def test_validar_entrada_nome_and_validar_nome_completo(self) -> None:
        from core import services

        for ok in ("", "A", "Jo", "João Pedro", "Ana-Clara", "D'Ávila", "Érica", "Ção"):
            with self.subTest(ok=ok):
                self.assertTrue(services.validar_entrada_nome(ok))

        for bad in ("Ana1", "Ana@", "Ana.", "Ana_B", "Ana!", "Ana/B", "A" * 61):
            with self.subTest(bad=bad):
                self.assertFalse(services.validar_entrada_nome(bad))

        for ok_full in ("Ana", "João Pedro", "Ana-Clara", "D'Ávila", "Érica"):
            with self.subTest(ok_full=ok_full):
                valido, erro = services.validar_nome_completo(ok_full)
                self.assertTrue(valido)
                self.assertEqual(erro, "")

        for bad_full in ("", "   ", "A", "Jo", "A-B", "---", "Ana1", "Ana@"):
            with self.subTest(bad_full=bad_full):
                valido, erro = services.validar_nome_completo(bad_full)
                self.assertFalse(valido)
                self.assertTrue(erro)

    def test_editor_preserves_ml_slot_and_blocks_short_empty_nome_and_negative_saida(self) -> None:
        from core import database as db
        from ui import dialogs

        clock = FakeClock(datetime(2026, 12, 5, 15, 0, 0))
        with IsolatedProfile(init_db=True, fake_now=clock) as prof:
            db.inserir_aluno("123456", "Maria Silva", "aluno")
            rid = db.inserir_registro("123456", "Maria Silva", "05/12/2026", "14:00", "02", "Ana")
            db.finalizar_registro(rid, "15:00")

            root = _make_root()
            try:
                # 1) Digitar ML-1 deve gravar ML-1 (nunca 01)
                callbacks = []
                dialogs.abrir_form_edicao(root, rid, lambda *a: callbacks.append(a))
                win = [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)][-1]
                entries, btn_salvar = _find_form_widgets(win)
                entries["Máquina"].delete(0, tk.END)
                entries["Máquina"].insert(0, "ML-1")
                btn_salvar.invoke()
                self.assertEqual(_read_registro_full(prof.db_file, rid)[6], "ML-1")
                self.assertEqual(len(callbacks), 1)
                self.assertFalse(callbacks[0][2])

                # 2) Nome vazio e nome com 2 letras devem bloquear com erro inline sem mutar DB
                before = _read_registro_full(prof.db_file, rid)
                for bad_nome in ("", "   ", "Jo"):
                    with self.subTest(bad_nome=bad_nome):
                        cb_bad = []
                        dialogs.abrir_form_edicao(root, rid, lambda *a: cb_bad.append(a))
                        win = [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)][-1]
                        entries, btn_salvar = _find_form_widgets(win)
                        entries["Nome"].delete(0, tk.END)
                        entries["Nome"].insert(0, bad_nome)
                        # Permitir digitar 2 letras no campo
                        if bad_nome == "Jo":
                            self.assertEqual(entries["Nome"].get(), "Jo")
                        btn_salvar.invoke()
                        self.assertTrue(win.winfo_exists())
                        texts = _collect_label_texts(win)
                        self.assertTrue(
                            any("nome" in t.lower() or "letras" in t.lower() for t in texts),
                            msg=f"Esperado erro inline no editor; labels={texts}",
                        )
                        win.destroy()
                        self.assertEqual(cb_bad, [])
                        self.assertEqual(_read_registro_full(prof.db_file, rid), before)
                        self.assertEqual(_read_aluno(prof.db_file, "123456")[1], "Maria Silva")

                # 3) Saída < Entrada deve bloquear com erro e preservar DB
                with mock.patch.object(dialogs.messagebox, "showerror") as mock_err:
                    cb_neg = []
                    dialogs.abrir_form_edicao(root, rid, lambda *a: cb_neg.append(a))
                    win = [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)][-1]
                    entries, btn_salvar = _find_form_widgets(win)
                    entries["Entrada (HH:MM)"].delete(0, tk.END)
                    entries["Entrada (HH:MM)"].insert(0, "14:00")
                    entries["Saída (HH:MM)"].delete(0, tk.END)
                    entries["Saída (HH:MM)"].insert(0, "13:30")
                    btn_salvar.invoke()
                    mock_err.assert_called_once()
                    self.assertTrue(win.winfo_exists())
                    win.destroy()
                    self.assertEqual(cb_neg, [])
                    self.assertEqual(_read_registro_full(prof.db_file, rid), before)
            finally:
                root.destroy()

    def test_kiosk_name_saved_allows_typing_2_letters_but_rejects_submit_inline(self) -> None:
        from ui.kiosk import KioskFrame, NAME

        with IsolatedProfile(
            initial_config={"modo_ui": "kiosk", "layout": "lab_informatica"},
            init_db=True,
            copy_layouts=True,
        ):
            root = _make_root()
            kiosk = None
            try:
                kiosk = KioskFrame(root)
                kiosk._pending = {"matricula": "123456", "nome": None, "novo": True, "tipo": "aluno"}
                kiosk._entry.delete(0, tk.END)
                kiosk._entry.insert(0, "123456")
                kiosk._enter_name()
                kiosk._name_entry.insert(0, "Jo")
                self.assertEqual(kiosk._name_entry.get(), "Jo")
                kiosk._on_name_saved()
                self.assertEqual(kiosk._state, NAME)
                self.assertTrue(kiosk._lbl_name_err.cget("text"))
                self.assertIn("3", kiosk._lbl_name_err.cget("text"))
            finally:
                if kiosk is not None:
                    kiosk.destroy()
                root.destroy()

    def test_popup_dialogs_reject_short_name_with_inline_error(self) -> None:
        from ui import dialogs

        root = _make_root()
        try:
            # popup_sem_matricula
            def _drive_sem_mat():
                win = [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)][-1]
                entries = [w for w in win.winfo_children() if isinstance(w, tk.Frame)][0]
                entry = [w for w in entries.winfo_children() if isinstance(w, tk.Entry)][0]
                btns = [
                    w for w in win.winfo_children() if isinstance(w, tk.Frame)
                ][-1].winfo_children()
                btn_confirm = [b for b in btns if isinstance(b, tk.Button) and b.cget("text") == "Confirmar"][0]
                entry.insert(0, "Jo")
                self.assertEqual(entry.get(), "Jo")
                btn_confirm.invoke()
                self.assertTrue(win.winfo_exists())
                texts = _collect_label_texts(win)
                self.assertTrue(any("3" in t and "letra" in t.lower() for t in texts), msg=texts)
                win.destroy()

            root.after(20, _drive_sem_mat)
            res = dialogs.popup_sem_matricula(root)
            self.assertIsNone(res)

            # pedir_nome_com_matricula
            def _drive_nome_mat():
                win = [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)][-1]
                entries = [w for w in win.winfo_children() if isinstance(w, tk.Entry)]
                entry_nome = entries[1]
                btn_salvar = [w for w in win.winfo_children() if isinstance(w, tk.Button)][0]
                entry_nome.insert(0, "Jo")
                self.assertEqual(entry_nome.get(), "Jo")
                btn_salvar.invoke()
                self.assertTrue(win.winfo_exists())
                texts = _collect_label_texts(win)
                self.assertTrue(any("3" in t and "letra" in t.lower() for t in texts), msg=texts)
                win.destroy()

            root.after(20, _drive_nome_mat)
            res2 = dialogs.pedir_nome_com_matricula(root, "123456")
            self.assertIsNone(res2)

            # pedir_input (validar_nome=True)
            def _drive_pedir_input():
                win = [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)][-1]
                entry = [w for w in win.winfo_children() if isinstance(w, tk.Entry)][0]
                btn_ok = [w for w in win.winfo_children() if isinstance(w, tk.Button)][0]
                entry.insert(0, "Jo")
                self.assertEqual(entry.get(), "Jo")
                btn_ok.invoke()
                self.assertTrue(win.winfo_exists())
                texts = _collect_label_texts(win)
                self.assertTrue(any("3" in t and "letra" in t.lower() for t in texts), msg=texts)
                win.destroy()

            root.after(20, _drive_pedir_input)
            res3 = dialogs.pedir_input(root, "Adicionar", "Nome:", validar_nome=True)
            self.assertIsNone(res3)
        finally:
            root.destroy()


class TestBatchIEssentialDatesAndDuration(unittest.TestCase):
    def test_hoje_filter_and_counter_are_canonical_without_rewriting_db(self) -> None:
        from core import database as db
        from ui.app_window import App

        clock = FakeClock(datetime(2026, 12, 5, 10, 0, 0))
        with IsolatedProfile(
            initial_config={"modo_ui": "dashboard", "layout": "lab_informatica"},
            init_db=True,
            fake_now=clock,
        ) as prof:
            db.inserir_registro("100001", "Sem Zero", "5/12/2026", "09:00", "01", "Ana")
            db.inserir_registro("100002", "Com Zero", "05/12/2026", "09:30", "02", "Ana")
            db.inserir_registro("100003", "Ano Passado", "05/12/2025", "09:00", "03", "Ana")
            db.inserir_registro("100004", "Ontem", "04/12/2026", "09:00", "04", "Ana")

            self.assertEqual(db.contar_registros_hoje("05/12/2026"), 2)

            root = _make_root()
            dash = None
            try:
                with mock.patch("ui.app_window.agora", clock):
                    dash = App(root, config=_read_disk_config(prof.config_file))
                    dash._set_filtro("Hoje")
                    itens = [dash.tree.item(i)["values"][0] for i in dash.tree.get_children()]
                    self.assertEqual(set(itens), {"Sem Zero", "Com Zero"})
                    self.assertEqual(dash._btns_filtro["Hoje"].cget("text"), "Hoje (2)")
            finally:
                if dash is not None:
                    dash.destroy()
                root.destroy()

            # Datas originais preservadas sem regravação
            self.assertEqual(
                _read_datas_registros(prof.db_file),
                ["5/12/2026", "05/12/2026", "05/12/2025", "04/12/2026"],
            )

    def test_calcular_tempo_never_negative(self) -> None:
        from core import services

        self.assertEqual(services.calcular_tempo("14:00", "13:30", "05/12/2026"), "—")
        self.assertEqual(services.calcular_tempo("14:00", "14:00", "05/12/2026"), "00:00")
        self.assertEqual(services.calcular_tempo("09:15", "10:45", "5/12/2026"), "01:30")
        self.assertEqual(services.calcular_tempo("09:15", "", "05/12/2026"), "")


if __name__ == "__main__":
    unittest.main()
