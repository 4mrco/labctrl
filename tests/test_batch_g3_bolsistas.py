"""Testes de regressão do Lote G3 — renomeação atômica e importação CSV de bolsistas.

Todos os testes operam dentro de ``IsolatedProfile`` (com ``FakeClock``) e validam
o estado persistido reabrindo ``lab.db`` com ``sqlite3.connect`` novo e relendo
``config.json`` direto do disco.
"""

from __future__ import annotations

import csv
import json
import os
import sqlite3
import tkinter as tk
from tkinter import ttk
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from tests.harness import FakeClock, IsolatedProfile


def _read_disk_config(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _read_bolsistas(db_path: Path) -> list[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute("SELECT nome FROM bolsistas ORDER BY nome").fetchall()
    finally:
        conn.close()
    return [r[0] for r in rows]


def _read_registros(db_path: Path) -> dict[int, tuple]:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT id, matricula, nome, data, entrada, saida, maquina, bolsista, status "
            "FROM registros ORDER BY id"
        ).fetchall()
    finally:
        conn.close()
    return {r[0]: r for r in rows}


def _seed_bolsistas(db_path: Path, nomes: list[str]) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executemany(
            "INSERT OR IGNORE INTO bolsistas (nome) VALUES (?)",
            [(n,) for n in nomes],
        )
        conn.commit()
    finally:
        conn.close()


def _insert_registro(
    db_path: Path,
    *,
    matricula: str | None,
    nome: str,
    data: str,
    entrada: str,
    saida: str | None = "12:00",
    maquina: str = "01",
    bolsista: str = "Ana",
    status: str = "FINALIZADO",
) -> int:
    conn = sqlite3.connect(str(db_path))
    try:
        cur = conn.execute(
            """INSERT INTO registros
               (matricula, nome, data, entrada, saida, maquina, bolsista, status)
               VALUES (?,?,?,?,?,?,?,?)""",
            (matricula, nome, data, entrada, saida, maquina, bolsista, status),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


class _FailingNthSqlConn:
    """Wrapper de conexão SQLite que falha na N-ésima execução contendo ``needle``."""

    def __init__(
        self,
        real_conn: sqlite3.Connection,
        state: dict,
        needle: str,
        fail_at: int,
        message: str,
    ) -> None:
        self._conn = real_conn
        self._state = state
        self._needle = needle.lower()
        self._fail_at = fail_at
        self._message = message

    def execute(self, sql: str, params=()):
        if self._needle in sql.lower():
            self._state["count"] += 1
            if self._state["count"] == self._fail_at:
                raise sqlite3.OperationalError(self._message)
        return self._conn.execute(sql, params)

    def __getattr__(self, name: str):
        return getattr(self._conn, name)


def _find_bolsistas_widgets(win: tk.Toplevel) -> tuple[ttk.Treeview, dict[str, tk.Button]]:
    """Localiza o Treeview e os botões de ação dentro de ``abrir_bolsistas()``."""
    tree: ttk.Treeview | None = None
    buttons: dict[str, tk.Button] = {}

    def walk(widget):
        nonlocal tree
        for child in widget.winfo_children():
            if isinstance(child, ttk.Treeview) and tree is None:
                tree = child
            elif isinstance(child, tk.Button):
                buttons[str(child.cget("text"))] = child
            walk(child)

    walk(win)
    if tree is None:
        raise AssertionError("Treeview não encontrado em abrir_bolsistas()")
    return tree, buttons


def _select_tree_value(tree: ttk.Treeview, target: str) -> str:
    for item_id in tree.get_children():
        vals = tree.item(item_id).get("values", ())
        if vals and str(vals[0]) == target:
            tree.selection_set(item_id)
            return item_id
    raise AssertionError(f"Bolsista {target!r} não encontrado no Treeview")


class TestBatchG3BolsistasUI(unittest.TestCase):
    """Regressões de L70 e L71 exercitadas diretamente pela UI ``abrir_bolsistas()``."""

    def _open_dialog(self, root: tk.Tk, on_cb, cfg: dict | None = None):
        from ui import dialogs

        if cfg is not None:
            dialogs.abrir_bolsistas(root, on_cb, config=cfg)
        else:
            dialogs.abrir_bolsistas(root, on_cb)
        toplevels = [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)]
        win = toplevels[-1]
        tree, buttons = _find_bolsistas_widgets(win)
        return dialogs, win, tree, buttons

    def test_ui_rename_collision_preserves_both_names_and_warns(self) -> None:
        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))
        cfg = {"ultimo_bolsista": "Ana", "turno_inicio_iso": "2026-12-28T08:00:00"}
        with IsolatedProfile(initial_config=cfg, init_db=True, fake_now=clock) as prof:
            _seed_bolsistas(prof.db_file, ["Ana", "Bruno"])
            root = tk.Tk()
            root.withdraw()
            try:
                callbacks = []
                dialogs, win, tree, buttons = self._open_dialog(
                    root, lambda: callbacks.append(True), cfg
                )
                _select_tree_value(tree, "Ana")
                with mock.patch.object(dialogs, "pedir_input", return_value="Bruno"), \
                     mock.patch.object(dialogs.messagebox, "showwarning") as mock_warn, \
                     mock.patch.object(dialogs.messagebox, "showerror") as mock_err:
                    buttons["Editar"].invoke()
                    mock_err.assert_not_called()
                    mock_warn.assert_called_once()
                    self.assertIn("Bruno", mock_warn.call_args[0][1])
                self.assertEqual(callbacks, [])
                self.assertEqual(_read_bolsistas(prof.db_file), ["Ana", "Bruno"])
                disk_cfg = _read_disk_config(prof.config_file)
                self.assertEqual(disk_cfg["ultimo_bolsista"], "Ana")
                win.destroy()
            finally:
                root.destroy()

    def test_ui_rename_active_bolsista_updates_config_and_preserves_history(self) -> None:
        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))
        cfg = {"ultimo_bolsista": "Ana", "turno_inicio_iso": "2026-12-28T08:00:00"}
        with IsolatedProfile(initial_config=cfg, init_db=True, fake_now=clock) as prof:
            _seed_bolsistas(prof.db_file, ["Ana", "Bruno"])
            rid = _insert_registro(
                prof.db_file,
                matricula="123456",
                nome="Aluno Um",
                data="28/12/2026",
                entrada="09:00",
                saida="10:00",
                bolsista="Ana",
            )
            root = tk.Tk()
            root.withdraw()
            try:
                callbacks = []
                dialogs, win, tree, buttons = self._open_dialog(
                    root, lambda: callbacks.append(True), cfg
                )
                _select_tree_value(tree, "Ana")
                with mock.patch.object(dialogs, "pedir_input", return_value="Ana Paula"), \
                     mock.patch.object(dialogs.messagebox, "showwarning") as mock_warn, \
                     mock.patch.object(dialogs.messagebox, "showerror") as mock_err:
                    buttons["Editar"].invoke()
                    mock_warn.assert_not_called()
                    mock_err.assert_not_called()
                self.assertEqual(callbacks, [True])
                self.assertEqual(_read_bolsistas(prof.db_file), ["Ana Paula", "Bruno"])
                disk_cfg = _read_disk_config(prof.config_file)
                self.assertEqual(disk_cfg["ultimo_bolsista"], "Ana Paula")
                self.assertEqual(disk_cfg["turno_inicio_iso"], "2026-12-28T08:00:00")
                self.assertEqual(cfg["ultimo_bolsista"], "Ana Paula")
                self.assertEqual(_read_registros(prof.db_file)[rid][7], "Ana")
                win.destroy()
            finally:
                root.destroy()

    def test_ui_import_csv_counts_only_inserted_rows_with_duplicates(self) -> None:
        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))
        with IsolatedProfile(initial_config={}, init_db=True, fake_now=clock) as prof:
            csv_path = prof.root / "bolsistas.csv"
            csv_path.write_text(
                "Ana\nBruno\n\n   \nAna\nCarla\nBruno\n",
                encoding="utf-8",
            )
            root = tk.Tk()
            root.withdraw()
            try:
                callbacks = []
                dialogs, win, _tree, buttons = self._open_dialog(
                    root, lambda: callbacks.append(True)
                )
                with mock.patch.object(dialogs.filedialog, "askopenfilename", return_value=str(csv_path)), \
                     mock.patch.object(dialogs.messagebox, "showinfo") as mock_info, \
                     mock.patch.object(dialogs.messagebox, "showerror") as mock_err:
                    buttons["Importar CSV"].invoke()
                    mock_err.assert_not_called()
                    mock_info.assert_called_once()
                    msg = mock_info.call_args[0][1]
                    self.assertIn("3 bolsista(s) importado(s).", msg)
                    self.assertIn("2 duplicado(s) ignorado(s)", msg)
                self.assertEqual(callbacks, [True])
                self.assertEqual(_read_bolsistas(prof.db_file), ["Ana", "Bruno", "Carla"])
                win.destroy()
            finally:
                root.destroy()

    def test_ui_import_csv_read_error_mid_file_writes_nothing(self) -> None:
        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))
        with IsolatedProfile(initial_config={}, init_db=True, fake_now=clock) as prof:
            csv_path = prof.root / "corrupt.csv"
            # Prefixo > 8 KB garante que a leitura em streaming do código antigo
            # já teria comitado as primeiras linhas antes de encontrar o UTF-8 inválido.
            prefix = "".join(f"Bolsista {i:04d}\n" for i in range(700)).encode("utf-8")
            csv_path.write_bytes(prefix + b"\xff\xfeInvalid\n")
            root = tk.Tk()
            root.withdraw()
            try:
                callbacks = []
                dialogs, win, _tree, buttons = self._open_dialog(
                    root, lambda: callbacks.append(True)
                )
                with mock.patch.object(dialogs.filedialog, "askopenfilename", return_value=str(csv_path)), \
                     mock.patch.object(dialogs.messagebox, "showerror") as mock_err, \
                     mock.patch.object(dialogs.messagebox, "showinfo") as mock_info:
                    buttons["Importar CSV"].invoke()
                    mock_info.assert_not_called()
                    mock_err.assert_called_once()
                self.assertEqual(callbacks, [])
                self.assertEqual(_read_bolsistas(prof.db_file), [])
                win.destroy()
            finally:
                root.destroy()

    def test_ui_import_csv_sqlite_failure_mid_write_rolls_back_all(self) -> None:
        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))
        with IsolatedProfile(initial_config={}, init_db=True, fake_now=clock) as prof:
            csv_path = prof.root / "bolsistas.csv"
            csv_path.write_text("Ana\nBruno\nCarla\n", encoding="utf-8")
            root = tk.Tk()
            root.withdraw()
            try:
                callbacks = []
                dialogs, win, _tree, buttons = self._open_dialog(
                    root, lambda: callbacks.append(True)
                )
                real_connect = sqlite3.connect
                state = {"count": 0}

                def fake_connect(*args, **kwargs):
                    conn = real_connect(*args, **kwargs)
                    return _FailingNthSqlConn(
                        conn,
                        state,
                        "insert or ignore into bolsistas",
                        2,
                        "simulated 2nd bolsista insert failure",
                    )

                with mock.patch.object(dialogs.filedialog, "askopenfilename", return_value=str(csv_path)), \
                     mock.patch("core.database.sqlite3.connect", side_effect=fake_connect), \
                     mock.patch.object(dialogs.messagebox, "showerror") as mock_err, \
                     mock.patch.object(dialogs.messagebox, "showinfo") as mock_info:
                    buttons["Importar CSV"].invoke()
                    mock_info.assert_not_called()
                    mock_err.assert_called_once()
                self.assertEqual(callbacks, [])
                self.assertEqual(_read_bolsistas(prof.db_file), [])
                win.destroy()
            finally:
                root.destroy()


class TestBatchG3BolsistasServiceAndDB(unittest.TestCase):
    """Contratos de serviço/DB e sincronização do combobox do Dashboard."""

    def test_rename_non_active_case_change_errors_and_no_op(self) -> None:
        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))
        cfg = {"ultimo_bolsista": "Ana", "turno_inicio_iso": "2026-12-28T08:00:00"}
        with IsolatedProfile(initial_config=cfg, init_db=True, fake_now=clock) as prof:
            from core import database as db
            from core import services

            _seed_bolsistas(prof.db_file, ["Ana", "Bruno", "carla"])
            rid_bruno = _insert_registro(
                prof.db_file,
                matricula="111111",
                nome="Aluno B",
                data="28/12/2026",
                entrada="09:00",
                saida="10:00",
                bolsista="Bruno",
            )
            cfg_bytes_before = prof.config_file.read_bytes()

            # Renomear não ativo: config.json e registros permanecem intactos.
            res = services.renomear_bolsista("Bruno", "Bruno Silva", config=cfg)
            self.assertTrue(res["renomeado"])
            self.assertFalse(res["turno_atualizado"])
            self.assertIsNone(res["config_persist_error"])
            self.assertEqual(_read_bolsistas(prof.db_file), ["Ana", "Bruno Silva", "carla"])
            self.assertEqual(prof.config_file.read_bytes(), cfg_bytes_before)
            self.assertEqual(_read_registros(prof.db_file)[rid_bruno][7], "Bruno")

            # Alteração apenas de caixa permitida quando destino não existe.
            res_case = services.renomear_bolsista("carla", "Carla", config=cfg)
            self.assertTrue(res_case["renomeado"])
            self.assertEqual(_read_bolsistas(prof.db_file), ["Ana", "Bruno Silva", "Carla"])

            # Colisão apenas de caixa (se existir variante distinta) / colisão direta.
            with self.assertRaises(db.BolsistaConflitoError) as ctx_dup:
                services.renomear_bolsista("Carla", "Ana", config=cfg)
            self.assertEqual(ctx_dup.exception.reason, "ja_existe")
            self.assertEqual(_read_bolsistas(prof.db_file), ["Ana", "Bruno Silva", "Carla"])

            # Origem ausente.
            with self.assertRaises(db.BolsistaConflitoError) as ctx_missing:
                services.renomear_bolsista("Inexistente", "Novo Nome", config=cfg)
            self.assertEqual(ctx_missing.exception.reason, "nao_encontrado")

            # Destino vazio / espaços.
            with self.assertRaises(db.BolsistaConflitoError) as ctx_invalid:
                services.renomear_bolsista("Carla", "   ", config=cfg)
            self.assertEqual(ctx_invalid.exception.reason, "nome_invalido")

            # Sem alteração (no-op seguro).
            res_noop = services.renomear_bolsista("Ana", "Ana", config=cfg)
            self.assertFalse(res_noop["renomeado"])
            self.assertFalse(res_noop["turno_atualizado"])
            self.assertEqual(prof.config_file.read_bytes(), cfg_bytes_before)

    def test_rename_sqlite_failure_rolls_back_and_preserves_config(self) -> None:
        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))
        cfg = {"ultimo_bolsista": "Ana", "turno_inicio_iso": "2026-12-28T08:00:00"}
        with IsolatedProfile(initial_config=cfg, init_db=True, fake_now=clock) as prof:
            from core import services

            _seed_bolsistas(prof.db_file, ["Ana", "Bruno"])
            cfg_bytes_before = prof.config_file.read_bytes()
            real_connect = sqlite3.connect
            state = {"count": 0}

            def fake_connect(*args, **kwargs):
                conn = real_connect(*args, **kwargs)
                return _FailingNthSqlConn(
                    conn, state, "update bolsistas set nome=?", 1, "simulated rename update failure"
                )

            with mock.patch("core.database.sqlite3.connect", side_effect=fake_connect):
                with self.assertRaises(sqlite3.OperationalError):
                    services.renomear_bolsista("Ana", "Ana Paula", config=cfg)

            self.assertEqual(_read_bolsistas(prof.db_file), ["Ana", "Bruno"])
            self.assertEqual(prof.config_file.read_bytes(), cfg_bytes_before)
            self.assertEqual(cfg["ultimo_bolsista"], "Ana")

    def test_rename_active_save_config_failure_reports_warning(self) -> None:
        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))
        cfg = {"ultimo_bolsista": "Ana", "turno_inicio_iso": "2026-12-28T08:00:00"}
        with IsolatedProfile(initial_config=cfg, init_db=True, fake_now=clock) as prof:
            from ui import dialogs

            _seed_bolsistas(prof.db_file, ["Ana"])
            root = tk.Tk()
            root.withdraw()
            try:
                callbacks = []
                dialogs.abrir_bolsistas(root, lambda: callbacks.append(True), config=cfg)
                win = [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)][-1]
                tree, buttons = _find_bolsistas_widgets(win)
                _select_tree_value(tree, "Ana")
                with mock.patch.object(dialogs, "pedir_input", return_value="Ana Nova"), \
                     mock.patch("core.services.save_config", side_effect=OSError("disk full")), \
                     mock.patch.object(dialogs.messagebox, "showwarning") as mock_warn, \
                     mock.patch.object(dialogs.messagebox, "showerror") as mock_err:
                    buttons["Editar"].invoke()
                    mock_err.assert_not_called()
                    mock_warn.assert_called_once()
                    self.assertIn("disk full", mock_warn.call_args[0][1])

                self.assertEqual(_read_bolsistas(prof.db_file), ["Ana Nova"])
                self.assertEqual(_read_disk_config(prof.config_file)["ultimo_bolsista"], "Ana")
                self.assertEqual(cfg["ultimo_bolsista"], "Ana")
                self.assertEqual(callbacks, [True])
                win.destroy()
            finally:
                root.destroy()

    def test_import_csv_bom_existing_duplicates_and_empty_file(self) -> None:
        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))
        with IsolatedProfile(initial_config={}, init_db=True, fake_now=clock) as prof:
            from core import services

            _seed_bolsistas(prof.db_file, ["Existente"])

            csv_path = prof.root / "lista.csv"
            csv_path.write_text(
                "\ufeff  Existente ,turno manhã\n\n  Nova Um  ,extra\nNova Dois\nNova Um\nExistente\n   \n",
                encoding="utf-8",
            )
            res = services.importar_bolsistas_csv(str(csv_path))
            self.assertEqual(
                res,
                {"inseridos": 2, "ignorados": 3, "total_lidos": 5},
            )
            self.assertEqual(
                _read_bolsistas(prof.db_file),
                ["Existente", "Nova Dois", "Nova Um"],
            )

            empty_csv = prof.root / "empty.csv"
            empty_csv.write_text("\n   \n,\n", encoding="utf-8")
            res_empty = services.importar_bolsistas_csv(str(empty_csv))
            self.assertEqual(
                res_empty,
                {"inseridos": 0, "ignorados": 0, "total_lidos": 0},
            )

    def test_import_csv_read_errors_and_mid_write_rollback_preserve_existing(self) -> None:
        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))
        with IsolatedProfile(initial_config={}, init_db=True, fake_now=clock) as prof:
            from core import services

            _seed_bolsistas(prof.db_file, ["Existente"])

            # Arquivo inexistente.
            with self.assertRaises(FileNotFoundError):
                services.importar_bolsistas_csv(str(prof.root / "nao_existe.csv"))

            # UTF-8 inválido.
            bad_utf8 = prof.root / "bad_utf8.csv"
            bad_utf8.write_bytes(b"Nova 1\n\xff\xfe\n")
            with self.assertRaises(UnicodeDecodeError):
                services.importar_bolsistas_csv(str(bad_utf8))

            # Erro do parser CSV (field larger than field limit — portável em Python 3.10+).
            big_field_csv = prof.root / "big_field.csv"
            big_field_csv.write_text("Nova 1\n" + ("X" * 32) + "\n", encoding="utf-8")
            old_limit = csv.field_size_limit(10)
            try:
                with self.assertRaises(csv.Error):
                    services.importar_bolsistas_csv(str(big_field_csv))
            finally:
                csv.field_size_limit(old_limit)

            # Sem permissão (quando não root).
            if os.geteuid() != 0:
                unreadable = prof.root / "unreadable.csv"
                unreadable.write_text("Nova 1\n", encoding="utf-8")
                os.chmod(unreadable, 0o000)
                try:
                    with self.assertRaises(PermissionError):
                        services.importar_bolsistas_csv(str(unreadable))
                finally:
                    os.chmod(unreadable, 0o600)

            self.assertEqual(_read_bolsistas(prof.db_file), ["Existente"])

            # Falha SQLite no 2º INSERT preserva apenas "Existente".
            valid_csv = prof.root / "valid.csv"
            valid_csv.write_text("Nova 1\nNova 2\nNova 3\n", encoding="utf-8")
            real_connect = sqlite3.connect
            state = {"count": 0}

            def fake_connect(*args, **kwargs):
                conn = real_connect(*args, **kwargs)
                return _FailingNthSqlConn(
                    conn,
                    state,
                    "insert or ignore into bolsistas",
                    2,
                    "simulated mid-csv sqlite failure",
                )

            with mock.patch("core.database.sqlite3.connect", side_effect=fake_connect):
                with self.assertRaises(sqlite3.OperationalError):
                    services.importar_bolsistas_csv(str(valid_csv))

            self.assertEqual(_read_bolsistas(prof.db_file), ["Existente"])

    def test_dashboard_passes_config_and_syncs_combobox_after_rename(self) -> None:
        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))
        cfg = {"ultimo_bolsista": "Ana", "turno_inicio_iso": "2026-12-28T08:00:00"}
        with IsolatedProfile(initial_config=cfg, init_db=True, fake_now=clock) as prof:
            from ui import app_window

            _seed_bolsistas(prof.db_file, ["Ana", "Bruno"])
            root = tk.Tk()
            root.withdraw()
            app = None
            try:
                app = app_window.App(root, config=cfg)
                self.assertEqual(app.combo_bolsista.get(), "Ana")

                # Localizar comando "Bolsistas" no menu.
                bolsistas_idx = None
                end_idx = app.menu.index("end") or 0
                for i in range(end_idx + 1):
                    try:
                        if app.menu.entrycget(i, "label") == "Bolsistas":
                            bolsistas_idx = i
                            break
                    except tk.TclError:
                        continue
                self.assertIsNotNone(bolsistas_idx)

                captured = {}

                def fake_abrir(parent, on_cb, config=None):
                    captured["on_cb"] = on_cb
                    captured["config"] = config

                with mock.patch.object(app_window, "abrir_bolsistas", side_effect=fake_abrir):
                    app.menu.invoke(bolsistas_idx)

                self.assertIs(captured.get("config"), app.config)

                # Renomear não ativo: mantém seleção "Ana".
                from core import services

                services.renomear_bolsista("Bruno", "Bruno Silva", config=app.config)
                captured["on_cb"]()
                self.assertEqual(list(app.combo_bolsista["values"]), ["Ana", "Bruno Silva"])
                self.assertEqual(app.combo_bolsista.get(), "Ana")

                # Renomear ativo: atualiza seleção para "Ana Paula".
                services.renomear_bolsista("Ana", "Ana Paula", config=app.config)
                captured["on_cb"]()
                self.assertEqual(list(app.combo_bolsista["values"]), ["Ana Paula", "Bruno Silva"])
                self.assertEqual(app.combo_bolsista.get(), "Ana Paula")
            finally:
                if app is not None:
                    app.destroy()
                root.destroy()


if __name__ == "__main__":
    unittest.main()
