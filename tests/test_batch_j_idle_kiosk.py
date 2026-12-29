"""Testes de regressão do Lote J — retorno automático Dashboard -> Kiosk (v1.5.3 Onda 4)."""

from __future__ import annotations

import json
import tkinter as tk
import unittest
from pathlib import Path
from unittest import mock

from tests.harness import IsolatedProfile


def _read_disk_config(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _make_root() -> tk.Tk:
    root = tk.Tk()
    root.withdraw()
    return root


class _ManualClock:
    def __init__(self, start: float = 100.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class TestBatchJIdleKiosk(unittest.TestCase):
    def test_defaults_and_helper_validation(self) -> None:
        from core import services

        self.assertIs(services.DEFAULT_CONFIG.get("dashboard_idle_kiosk_ativo"), True)
        self.assertEqual(services.DEFAULT_CONFIG.get("dashboard_idle_kiosk_s"), 180)
        self.assertEqual(services.obter_config_idle_dashboard({}), (True, 180))
        self.assertEqual(
            services.obter_config_idle_dashboard({"dashboard_idle_kiosk_ativo": False, "dashboard_idle_kiosk_s": 240}),
            (False, 240),
        )
        # Clamp e fallback para inválidos
        self.assertEqual(services.obter_config_idle_dashboard({"dashboard_idle_kiosk_s": 10}), (True, 30))
        self.assertEqual(services.obter_config_idle_dashboard({"dashboard_idle_kiosk_s": 9999}), (True, 3600))
        self.assertEqual(services.obter_config_idle_dashboard({"dashboard_idle_kiosk_s": "abc"}), (True, 180))
        self.assertEqual(services.obter_config_idle_dashboard({"dashboard_idle_kiosk_s": True}), (True, 180))

    def test_config_dialog_persists_toggle_and_timeout_and_rejects_invalid(self) -> None:
        from ui.app_window import App

        with IsolatedProfile(
            initial_config={"modo_ui": "dashboard", "layout": "lab_informatica"},
            init_db=True,
        ) as prof:
            root = _make_root()
            dash = None
            try:
                dash = App(root, on_switch_mode=lambda: None, config=_read_disk_config(prof.config_file))
                dash._abrir_configuracoes()
                win = [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)][-1]

                # Localizar Entry de segundos, Checkbutton de retorno e botão Salvar
                def _walk(w):
                    for c in w.winfo_children():
                        yield c
                        yield from _walk(c)

                widgets = list(_walk(win))
                btn_salvar = [w for w in widgets if isinstance(w, tk.Button) and w.cget("text") == "Salvar"][0]
                entries = [w for w in widgets if isinstance(w, tk.Entry)]
                self.assertEqual(len(entries), 1, msg="Esperado 1 campo Entry para tempo de inatividade")
                entry_s = entries[0]

                # Valor inválido bloqueia salvamento
                entry_s.delete(0, tk.END)
                entry_s.insert(0, "abc")
                with mock.patch("ui.app_window.messagebox.showerror") as mock_err:
                    btn_salvar.invoke()
                    mock_err.assert_called_once()
                self.assertTrue(win.winfo_exists())

                # Valor válido + toggle desligado salva em disco
                entry_s.delete(0, tk.END)
                entry_s.insert(0, "240")
                checks = [w for w in widgets if isinstance(w, tk.Checkbutton)]
                # Último checkbutton é o de retorno automático ao Totem
                checks[-1].invoke()
                btn_salvar.invoke()

                disk_cfg = _read_disk_config(prof.config_file)
                self.assertIs(disk_cfg.get("dashboard_idle_kiosk_ativo"), False)
                self.assertEqual(disk_cfg.get("dashboard_idle_kiosk_s"), 240)
            finally:
                if dash is not None:
                    dash.destroy()
                root.destroy()

    def test_progressive_warnings_and_auto_switch_to_kiosk(self) -> None:
        import app as app_mod
        from ui.kiosk import KioskFrame

        mclock = _ManualClock(100.0)
        with IsolatedProfile(
            initial_config={"modo_ui": "dashboard", "layout": "lab_informatica"},
            init_db=True,
        ):
            root = _make_root()
            ctrl = None
            try:
                with mock.patch("ui.app_window.mostrar_toast") as mock_toast:
                    ctrl = app_mod.AppController(root, "dashboard")
                    dash = ctrl.current_app
                    dash._idle_now = mclock
                    dash._reconfigurar_retorno_kiosk()

                    # t=119s -> nenhum aviso
                    mclock.advance(119.0)
                    dash._tick_idle_kiosk()
                    self.assertEqual(mock_toast.call_count, 0)
                    self.assertEqual(ctrl.mode, "dashboard")

                    # t=120s (faltam 60s) -> aviso de 1 minuto
                    mclock.advance(1.0)
                    dash._tick_idle_kiosk()
                    self.assertEqual(mock_toast.call_count, 1)
                    self.assertIn("1 minuto", str(mock_toast.call_args.args[1]).lower())
                    self.assertEqual(ctrl.mode, "dashboard")

                    # t=165s (faltam 15s) -> aviso de 15 segundos
                    mclock.advance(45.0)
                    dash._tick_idle_kiosk()
                    self.assertEqual(mock_toast.call_count, 2)
                    self.assertIn("15 segundos", str(mock_toast.call_args.args[1]).lower())
                    self.assertEqual(ctrl.mode, "dashboard")

                    # t=180s -> retorna automaticamente ao Kiosk
                    mclock.advance(15.0)
                    dash._tick_idle_kiosk()
                    self.assertEqual(ctrl.mode, "kiosk")
                    self.assertIsInstance(ctrl.current_app, KioskFrame)
            finally:
                if ctrl is not None:
                    ctrl.cleanup()
                    if ctrl.current_app and hasattr(ctrl.current_app, "destroy"):
                        ctrl.current_app.destroy()
                root.destroy()

    def test_activity_resets_and_modal_or_typed_matricula_pauses(self) -> None:
        from ui.app_window import App

        mclock = _ManualClock(50.0)
        switched = []
        with IsolatedProfile(
            initial_config={"modo_ui": "dashboard", "layout": "lab_informatica"},
            init_db=True,
        ) as prof:
            root = _make_root()
            dash = None
            try:
                with mock.patch("ui.app_window.mostrar_toast") as mock_toast:
                    dash = App(
                        root,
                        on_switch_mode=lambda: switched.append(True),
                        config=_read_disk_config(prof.config_file),
                    )
                    dash._idle_now = mclock
                    dash._reconfigurar_retorno_kiosk()

                    # Aviso de 1 min e reset por atividade
                    mclock.advance(120.0)
                    dash._tick_idle_kiosk()
                    self.assertEqual(mock_toast.call_count, 1)
                    dash._on_dashboard_activity()
                    mclock.advance(100.0)
                    dash._tick_idle_kiosk()
                    self.assertEqual(mock_toast.call_count, 1)
                    self.assertEqual(switched, [])

                    # Modal aberto pausa o retorno
                    modal = tk.Toplevel(root)
                    mclock.advance(300.0)
                    dash._tick_idle_kiosk()
                    self.assertEqual(switched, [])
                    modal.destroy()

                    # Texto digitado em matrícula pausa o retorno
                    dash._ph_matricula.set("123")
                    mclock.advance(300.0)
                    dash._tick_idle_kiosk()
                    self.assertEqual(switched, [])

                    # Placeholder não pausa o retorno
                    dash._ph_matricula.set("Matrícula")
                    mclock.advance(180.0)
                    dash._tick_idle_kiosk()
                    self.assertEqual(switched, [True])
            finally:
                if dash is not None:
                    dash.destroy()
                root.destroy()

    def test_disabled_toggle_and_destroy_cleanup(self) -> None:
        from ui.app_window import App

        mclock = _ManualClock(10.0)
        switched = []
        with IsolatedProfile(
            initial_config={
                "modo_ui": "dashboard",
                "layout": "lab_informatica",
                "dashboard_idle_kiosk_ativo": False,
                "dashboard_idle_kiosk_s": 180,
            },
            init_db=True,
        ) as prof:
            root = _make_root()
            dash = None
            try:
                with mock.patch("ui.app_window.mostrar_toast") as mock_toast:
                    dash = App(
                        root,
                        on_switch_mode=lambda: switched.append(True),
                        config=_read_disk_config(prof.config_file),
                    )
                    dash._idle_now = mclock
                    dash._reconfigurar_retorno_kiosk()
                    self.assertIsNone(dash._idle_kiosk_job)
                    mclock.advance(600.0)
                    dash._tick_idle_kiosk()
                    self.assertEqual(mock_toast.call_count, 0)
                    self.assertEqual(switched, [])
            finally:
                if dash is not None:
                    dash.destroy()
                root.destroy()

        # Destroy cancela timer e limpa bindings sem apagar <Destroy> do root
        with IsolatedProfile(
            initial_config={"modo_ui": "dashboard", "layout": "lab_informatica"},
            init_db=True,
        ) as prof:
            root = _make_root()
            destroy_hits = []
            root.bind("<Destroy>", lambda e: destroy_hits.append(e.widget is root), add="+")
            dash = App(root, on_switch_mode=lambda: None, config=_read_disk_config(prof.config_file))
            self.assertIsNotNone(dash._idle_kiosk_job)
            self.assertTrue(len(dash._idle_binds) > 0)
            dash.destroy()
            self.assertIsNone(dash._idle_kiosk_job)
            self.assertEqual(dash._idle_binds, [])
            root.destroy()
            self.assertTrue(any(destroy_hits))


if __name__ == "__main__":
    unittest.main()
