"""Testes de regressão do Lote H1+H2 — OTA via queue.Queue na thread Tk e rollback verificável.

Todos os testes operam exclusivamente dentro de ``IsolatedProfile`` e validam
resultados persistidos/extraídos/restaurados "por fora" (novos handles, leitura
direta de arquivos, SHA-256, novo ``sqlite3.connect`` e novo ``json.loads``).
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import queue
import sqlite3
import threading
import time
import tkinter as tk
import unittest
import urllib.error
import zipfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.harness import FakeClock, IsolatedProfile


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _snapshot_tree_hashes(root: Path, rel_paths: list[str]) -> dict[str, str]:
    return {rel: _sha256(root / rel) for rel in rel_paths}


def _read_disk_config(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


class _FakeHttpResponse:
    def __init__(self, payload: bytes, status: int = 200) -> None:
        self._buf = io.BytesIO(payload)
        self.status = status

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._buf.close()


def _build_release_zip_bytes(
    files: dict[str, bytes],
    *,
    top_folder: str = "4mrco-labctrl-v9.9.9",
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel, content in files.items():
            zf.writestr(f"{top_folder}/{rel}", content)
    return buf.getvalue()


def _populate_disposable_install(prof: IsolatedProfile) -> tuple[list[str], list[str]]:
    """Cria instalação descartável completa com arquivos OTA e protegidos reais."""
    from core import database as db
    from core import services

    assert prof.root is not None
    ota_files = list(
        dict.fromkeys(
            list(services.OTA_REQUIRED_FILES)
            + list(services.OTA_ROOT_FILES)
        )
    )
    for rel in ota_files:
        p = prof.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"# ORIGINAL {rel}\n", encoding="utf-8")

    # Garante lab.db com registros reais
    db.inserir_registro("111111", "Aluno Original", "28/12/2026", "09:00", "01", "Ana")

    # Garante lab.log, backups, exports, docs e PROJECT_STATE.md
    assert prof.log_file is not None
    prof.log_file.write_text("log original\n", encoding="utf-8")

    bdir = prof.root / "backups" / "2026-12-28_1200"
    bdir.mkdir(parents=True, exist_ok=True)
    backup_db = bdir / "lab.db"
    backup_db.write_bytes(prof.db_file.read_bytes())

    edir = prof.root / "exports" / "2026-11"
    edir.mkdir(parents=True, exist_ok=True)
    export_csv = edir / "lab_11_2026.csv"
    export_csv.write_text("Data,Entrada,Saída\n", encoding="utf-8")

    ddir = prof.root / "docs"
    ddir.mkdir(parents=True, exist_ok=True)
    doc_file = ddir / "local.md"
    doc_file.write_text("doc local protegido\n", encoding="utf-8")

    ps_file = prof.root / "PROJECT_STATE.md"
    ps_file.write_text("estado local protegido\n", encoding="utf-8")

    protected_files = [
        "lab.db",
        "config.json",
        "lab.log",
        "backups/2026-12-28_1200/lab.db",
        "exports/2026-11/lab_11_2026.csv",
        "docs/local.md",
        "PROJECT_STATE.md",
    ]
    return ota_files, protected_files


def _build_update_zip_payload(ota_files: list[str]) -> bytes:
    payload: dict[str, bytes] = {}
    for rel in ota_files:
        payload[rel] = f"# UPDATED {rel}\n".encode("utf-8")
    # Criações novas dentro da whitelist (incluindo diretório hardware/ inexistente antes)
    payload["core/novo_modulo_h2.py"] = b"# NOVO MODULO H2\n"
    payload["hardware/novo_driver_h2.py"] = b"# NOVO DRIVER H2\n"
    # Arquivo protegido hostil que NUNCA pode sobrescrever o local
    payload["config.json"] = b'{"hostil": true}'
    return _build_release_zip_bytes(payload)


class _MainThreadStrictRoot:
    """Root Tk determinístico que falha imediatamente se chamado fora da main thread."""

    def __init__(self) -> None:
        self._next_id = 1
        self.jobs: dict[str, tuple[int, object]] = {}
        self.cancelled: list[str] = []
        self.exists = True
        self._binds: dict[str, list[tuple[str, object]]] = {}
        self.protocol_handlers: dict[str, object] = {}
        self.worker_tk_violations: list[str] = []

    def _assert_main(self, method: str) -> None:
        if threading.current_thread() is not threading.main_thread():
            msg = f"{method} chamado fora da main thread ({threading.current_thread().name})"
            self.worker_tk_violations.append(msg)
            raise AssertionError(msg)

    def after(self, delay_ms: int, fn):
        self._assert_main("after")
        jid = f"job-{self._next_id}"
        self._next_id += 1
        self.jobs[jid] = (delay_ms, fn)
        return jid

    def after_cancel(self, jid: str) -> None:
        self._assert_main("after_cancel")
        self.cancelled.append(jid)
        self.jobs.pop(jid, None)

    def winfo_children(self):
        return []

    def winfo_exists(self) -> bool:
        self._assert_main("winfo_exists")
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

    def destroy(self) -> None:
        self._assert_main("destroy")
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
        self._destroyed = False
        self.ota_notified = []

    def pack(self, **_kwargs):
        pass

    def destroy(self):
        self._destroyed = True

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
        self.ota_notified = []

    def destroy(self):
        self._destroyed = True

    def _boot_checks(self):
        pass

    def notificar_ota_disponivel(self, info, on_trigger_ota=None, abrir_popup=False):
        self.ota_notified.append((info, abrir_popup))

    def atualizar_bolsista_ui(self):
        pass


def _wait_queue_item(q: queue.Queue, timeout: float = 3.0) -> dict:
    return q.get(timeout=timeout)


class TestBatchH1H2Ota(unittest.TestCase):
    def _base_config(self, **overrides) -> dict:
        cfg = {
            "modo_ui": "kiosk",
            "ultimo_bolsista": "Ana",
            "backups_diarios": {},
            "exported_months": [],
            "orfaos_sem_saida": [],
            "sheets_webhook_url": "",
            "sheets_webhook_token": "",
            "sheets_synced_months": [],
            "ota_postergado_em": "",
        }
        cfg.update(overrides)
        return cfg

    def test_h1_verificar_ota_distinguishes_update_up_to_date_and_error(self) -> None:
        from core import services

        cfg = self._base_config()

        # 1) Atualização disponível
        body_new = json.dumps(
            {
                "tag_name": "v9.9.9",
                "zipball_url": "https://api.github.com/repos/4mrco/labctrl/zipball/v9.9.9",
                "body": "Notas 9.9.9",
            }
        ).encode("utf-8")
        res_new = services.verificar_atualizacao_ota(
            cfg, opener=lambda req, timeout=5: _FakeHttpResponse(body_new, status=200)
        )
        self.assertIs(res_new.get("ok"), True)
        self.assertEqual(res_new.get("status"), "update_available")
        self.assertIs(res_new.get("disponivel"), True)
        self.assertEqual(res_new.get("versao_nova"), "9.9.9")
        self.assertIsNone(res_new.get("erro"))

        # 2) Sem atualização (igual/menor)
        body_same = json.dumps(
            {
                "tag_name": f"v{services.VERSAO_ATUAL}",
                "zipball_url": "https://api.github.com/repos/4mrco/labctrl/zipball/same",
            }
        ).encode("utf-8")
        res_same = services.verificar_atualizacao_ota(
            cfg, opener=lambda req, timeout=5: _FakeHttpResponse(body_same, status=200)
        )
        self.assertIs(res_same.get("ok"), True)
        self.assertEqual(res_same.get("status"), "up_to_date")
        self.assertIs(res_same.get("disponivel"), False)
        self.assertIsNone(res_same.get("erro"))

        # 3) Consultas falhas distintas de up_to_date
        error_openers = [
            ("http_500", lambda req, timeout=5: _FakeHttpResponse(b"{}", status=500)),
            (
                "url_error",
                lambda req, timeout=5: (_ for _ in ()).throw(
                    urllib.error.URLError("sem rede")
                ),
            ),
            ("bad_json", lambda req, timeout=5: _FakeHttpResponse(b"not-json", status=200)),
            (
                "missing_tag",
                lambda req, timeout=5: _FakeHttpResponse(
                    json.dumps({"zipball_url": "https://api.github.com/x"}).encode("utf-8"),
                    status=200,
                ),
            ),
            (
                "missing_zipball",
                lambda req, timeout=5: _FakeHttpResponse(
                    json.dumps({"tag_name": "v9.9.9"}).encode("utf-8"),
                    status=200,
                ),
            ),
        ]
        for label, opener in error_openers:
            with self.subTest(case=label):
                res_err = services.verificar_atualizacao_ota(cfg, opener=opener)
                self.assertIs(res_err.get("ok"), False)
                self.assertEqual(res_err.get("status"), "error")
                self.assertIs(res_err.get("disponivel"), False)
                self.assertTrue(bool(res_err.get("erro")))

    def test_h1_iniciar_verificacao_ota_async_returns_queue_and_publishes_on_exception(
        self,
    ) -> None:
        from core import services

        cfg = self._base_config()
        gate = threading.Event()

        def delayed_opener(req, timeout=5):
            gate.wait(timeout=2.0)
            return _FakeHttpResponse(
                json.dumps(
                    {
                        "tag_name": "v9.9.9",
                        "zipball_url": "https://api.github.com/repos/4mrco/labctrl/zipball/v9.9.9",
                    }
                ).encode("utf-8"),
                status=200,
            )

        q = services.iniciar_verificacao_ota_async(cfg, opener=delayed_opener)
        self.assertIsInstance(q, queue.Queue)
        self.assertTrue(q.empty())
        gate.set()
        res = _wait_queue_item(q)
        self.assertIs(res.get("ok"), True)
        self.assertEqual(res.get("status"), "update_available")
        self.assertIs(res.get("disponivel"), True)

        # Exceção no worker ainda publica exatamente 1 resultado terminal
        with mock.patch.object(
            services, "verificar_atualizacao_ota", side_effect=RuntimeError("boom check")
        ):
            q_err = services.iniciar_verificacao_ota_async(cfg)
            self.assertIsInstance(q_err, queue.Queue)
            res_err = _wait_queue_item(q_err)
            self.assertIs(res_err.get("ok"), False)
            self.assertEqual(res_err.get("status"), "error")
            self.assertIs(res_err.get("disponivel"), False)
            self.assertIn("boom check", str(res_err.get("erro", "")))
            self.assertTrue(q_err.empty())

    def test_h1_iniciar_aplicacao_ota_async_returns_queue_and_publishes_terminal_results(
        self,
    ) -> None:
        from core import services

        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))
        with IsolatedProfile(
            initial_config=self._base_config(), init_db=True, fake_now=clock
        ) as prof:
            ota_files, _ = _populate_disposable_install(prof)
            zip_bytes = _build_update_zip_payload(ota_files)

            # 1) Sucesso com ZIP real
            q_ok = services.iniciar_aplicacao_ota_async(
                "https://api.github.com/repos/4mrco/labctrl/zipball/v9.9.9",
                base_dir=str(prof.root),
                opener=lambda req, timeout=30: _FakeHttpResponse(zip_bytes, status=200),
                versao_nova="9.9.9",
            )
            self.assertIsInstance(q_ok, queue.Queue)
            res_ok = _wait_queue_item(q_ok)
            self.assertIs(res_ok.get("ok"), True)
            self.assertEqual(res_ok.get("status"), "applied")

        # 2) Falha de download/ZIP inválido
        with IsolatedProfile(
            initial_config=self._base_config(), init_db=True, fake_now=clock
        ) as prof:
            q_bad = services.iniciar_aplicacao_ota_async(
                "https://api.github.com/repos/4mrco/labctrl/zipball/bad",
                base_dir=str(prof.root),
                opener=lambda req, timeout=30: _FakeHttpResponse(b"not-a-zip", status=200),
                versao_nova="9.9.9",
            )
            res_bad = _wait_queue_item(q_bad)
            self.assertIs(res_bad.get("ok"), False)
            self.assertEqual(res_bad.get("status"), "failed")
            self.assertIs(res_bad.get("rollback_executed"), False)

        # 3) Falha durante aplicação com rollback limpo
        with IsolatedProfile(
            initial_config=self._base_config(), init_db=True, fake_now=clock
        ) as prof:
            ota_files, _ = _populate_disposable_install(prof)
            zip_bytes = _build_update_zip_payload(ota_files)
            real_copy = services._copiar_arquivo_atomico_ota

            def fail_kiosk(src, dst):
                if "rollback" not in src and "rollback" not in dst and dst.endswith(os.path.join("ui", "kiosk.py")):
                    raise OSError("falha simulada kiosk")
                return real_copy(src, dst)

            with mock.patch.object(
                services, "_copiar_arquivo_atomico_ota", side_effect=fail_kiosk
            ):
                q_rb = services.iniciar_aplicacao_ota_async(
                    "https://api.github.com/repos/4mrco/labctrl/zipball/rb",
                    base_dir=str(prof.root),
                    opener=lambda req, timeout=30: _FakeHttpResponse(zip_bytes, status=200),
                    versao_nova="9.9.9",
                )
                res_rb = _wait_queue_item(q_rb)
            self.assertIs(res_rb.get("ok"), False)
            self.assertEqual(res_rb.get("status"), "rolled_back")
            self.assertIs(res_rb.get("rollback_executed"), True)
            self.assertIs(res_rb.get("rollback_ok"), True)

        # 4) Falha durante rollback -> rollback_incomplete
        with IsolatedProfile(
            initial_config=self._base_config(), init_db=True, fake_now=clock
        ) as prof:
            ota_files, _ = _populate_disposable_install(prof)
            zip_bytes = _build_update_zip_payload(ota_files)
            real_copy = services._copiar_arquivo_atomico_ota

            def fail_kiosk_and_restore(src, dst):
                if "rollback" not in dst and dst.endswith(os.path.join("ui", "kiosk.py")):
                    raise OSError("falha simulada kiosk")
                if "rollback" in src and dst.endswith(os.path.sep + "app.py"):
                    raise OSError("falha simulada restore app.py")
                return real_copy(src, dst)

            with mock.patch.object(
                services, "_copiar_arquivo_atomico_ota", side_effect=fail_kiosk_and_restore
            ):
                q_inc = services.iniciar_aplicacao_ota_async(
                    "https://api.github.com/repos/4mrco/labctrl/zipball/inc",
                    base_dir=str(prof.root),
                    opener=lambda req, timeout=30: _FakeHttpResponse(zip_bytes, status=200),
                    versao_nova="9.9.9",
                )
                res_inc = _wait_queue_item(q_inc)
            self.assertIs(res_inc.get("ok"), False)
            self.assertEqual(res_inc.get("status"), "rollback_incomplete")
            self.assertIs(res_inc.get("rollback_executed"), True)
            self.assertIs(res_inc.get("rollback_ok"), False)
            self.assertTrue(bool(res_inc.get("rollback_failures")))
            orient = str(res_inc.get("orientacao") or "").lower()
            self.assertIn("manual", orient)
            self.assertIn("zip", orient)

        # 5) Exceção inesperada em baixar_e_aplicar_ota
        with mock.patch.object(
            services, "baixar_e_aplicar_ota", side_effect=RuntimeError("boom apply")
        ):
            q_exc = services.iniciar_aplicacao_ota_async(
                "https://api.github.com/repos/4mrco/labctrl/zipball/exc",
                versao_nova="9.9.9",
            )
            res_exc = _wait_queue_item(q_exc)
            self.assertIs(res_exc.get("ok"), False)
            self.assertEqual(res_exc.get("status"), "failed")
            self.assertIn("boom apply", str(res_exc.get("erro", "")))

    def test_h1_controller_ota_check_never_calls_tk_from_worker_and_survives_mode_switch(
        self,
    ) -> None:
        import app as app_mod
        from core import services
        from ui import app_window

        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))
        with IsolatedProfile(
            initial_config=self._base_config(modo_ui="kiosk"),
            init_db=True,
            fake_now=clock,
        ):
            from ui import kiosk as kiosk_mod

            # Caso A: atualização disponível chega após troca kiosk -> dashboard
            root = _MainThreadStrictRoot()
            gate = threading.Event()
            worker_done = threading.Event()

            def delayed_check(_cfg, opener=None):
                gate.wait(timeout=2.0)
                worker_done.set()
                return {
                    "ok": True,
                    "status": "update_available",
                    "disponivel": True,
                    "versao_nova": "9.9.9",
                    "tag_name": "v9.9.9",
                    "zipball_url": "https://api.github.com/repos/4mrco/labctrl/zipball/v9.9.9",
                    "notas": "",
                    "erro": None,
                }

            with mock.patch.object(kiosk_mod, "KioskFrame", _FakeKioskView), \
                 mock.patch.object(app_window, "App", _FakeDashboardView), \
                 mock.patch.object(services, "verificar_atualizacao_ota", side_effect=delayed_check):
                ctrl = app_mod.AppController(root, "kiosk")
                ctrl._schedule_post_boot_tasks()
                self.assertEqual(len(root.jobs_with_delay(150)), 1)

                # Troca de modo enquanto a consulta está em andamento
                ctrl.switch_mode("dashboard")
                gate.set()
                self.assertTrue(worker_done.wait(timeout=2.0))

                # Drena o poller na thread principal até o worker publicar na fila
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and ctrl.ota_check_status is None:
                    if not root.run_jobs_with_delay(150):
                        time.sleep(0.01)

                self.assertEqual(root.worker_tk_violations, [])
                self.assertEqual(ctrl.ota_check_status, "update_available")
                self.assertIsNone(ctrl.ota_check_error)
                self.assertEqual(len(ctrl.current_app.ota_notified), 1)
                self.assertEqual(ctrl.current_app.ota_notified[0][0]["versao_nova"], "9.9.9")

            # Caso B: up_to_date vs error
            for payload, expected_status, expect_err in [
                ({"ok": True, "status": "up_to_date", "disponivel": False, "erro": None}, "up_to_date", False),
                ({"ok": False, "status": "error", "disponivel": False, "erro": "HTTP 503"}, "error", True),
            ]:
                with self.subTest(expected_status=expected_status):
                    r2 = _MainThreadStrictRoot()
                    with mock.patch.object(kiosk_mod, "KioskFrame", _FakeKioskView), \
                         mock.patch.object(app_window, "App", _FakeDashboardView), \
                         mock.patch.object(
                             services, "verificar_atualizacao_ota", return_value=payload
                         ):
                        c2 = app_mod.AppController(r2, "dashboard")
                        c2._schedule_post_boot_tasks()
                        deadline = time.monotonic() + 2.0
                        while time.monotonic() < deadline and c2.ota_check_status is None:
                            if not r2.run_jobs_with_delay(150):
                                time.sleep(0.01)
                        self.assertEqual(r2.worker_tk_violations, [])
                        self.assertEqual(c2.ota_check_status, expected_status)
                        if expect_err:
                            self.assertTrue(bool(c2.ota_check_error))
                        else:
                            self.assertIsNone(c2.ota_check_error)
                        self.assertEqual(c2.current_app.ota_notified, [])

    def test_h1_controller_close_during_ota_check_cancels_poll_without_orphan_callback(
        self,
    ) -> None:
        import app as app_mod
        from core import services
        from ui import app_window

        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))
        with IsolatedProfile(
            initial_config=self._base_config(modo_ui="kiosk"),
            init_db=True,
            fake_now=clock,
        ):
            from ui import kiosk as kiosk_mod

            root = _MainThreadStrictRoot()
            gate = threading.Event()
            worker_done = threading.Event()

            def delayed_check(_cfg, opener=None):
                gate.wait(timeout=2.0)
                worker_done.set()
                return {
                    "ok": True,
                    "status": "update_available",
                    "disponivel": True,
                    "versao_nova": "9.9.9",
                    "tag_name": "v9.9.9",
                    "zipball_url": "https://api.github.com/repos/4mrco/labctrl/zipball/v9.9.9",
                    "notas": "",
                    "erro": None,
                }

            with mock.patch.object(kiosk_mod, "KioskFrame", _FakeKioskView), \
                 mock.patch.object(app_window, "App", _FakeDashboardView), \
                 mock.patch.object(services, "verificar_atualizacao_ota", side_effect=delayed_check):
                ctrl = app_mod.AppController(root, "kiosk")
                ctrl._schedule_post_boot_tasks()
                ota_jobs = root.jobs_with_delay(150)
                self.assertEqual(len(ota_jobs), 1)
                job_id, job_fn = ota_jobs[0]

                with mock.patch.object(ctrl, "_on_ota_result") as spy_on_result:
                    root.destroy()
                    self.assertIn(job_id, root.cancelled)
                    gate.set()
                    self.assertTrue(worker_done.wait(timeout=2.0))
                    job_fn()
                    self.assertEqual(spy_on_result.call_count, 0)
                    self.assertEqual(root.worker_tk_violations, [])

    def test_h1_apply_ui_never_calls_tk_from_worker_and_handles_close_dialog_mode_switch_and_root_destroy(
        self,
    ) -> None:
        from ui import dialogs

        def _pump_until(root: tk.Tk, pred, timeout: float = 3.0) -> bool:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                try:
                    root.update()
                except tk.TclError:
                    return False
                if pred():
                    return True
                time.sleep(0.01)
            try:
                root.update()
            except tk.TclError:
                return False
            return bool(pred())

        info_ota = {
            "disponivel": True,
            "versao_nova": "9.9.9",
            "zipball_url": "https://api.github.com/repos/4mrco/labctrl/zipball/v9.9.9",
        }

        def _make_root() -> tk.Tk:
            r = tk.Tk()
            r.withdraw()
            return r

        # Caso A: sucesso normal -> fecha wait_win e abre dialog_reinicio_obrigatorio_ota
        root_a = _make_root()
        violations_a: list[str] = []
        orig_after_a = root_a.after

        def checked_after_a(ms, func=None, *args):
            if threading.current_thread() is not threading.main_thread():
                violations_a.append("after called from worker")
                raise AssertionError("after called from worker")
            return orig_after_a(ms, func, *args)

        try:
            gate_a = threading.Event()
            done_a: list[dict] = []

            def fake_apply_a(_url, base_dir=None, opener=None):
                gate_a.wait(timeout=2.0)

            with mock.patch.object(root_a, "after", side_effect=checked_after_a), \
                 mock.patch.object(dialogs, "setup_dialog", side_effect=lambda w, p, **kw: w.withdraw()), \
                 mock.patch("core.services.baixar_e_aplicar_ota", side_effect=fake_apply_a), \
                 mock.patch.object(dialogs, "dialog_reinicio_obrigatorio_ota") as mock_restart, \
                 mock.patch.object(dialogs.messagebox, "showerror") as mock_err:
                handle = dialogs.executar_fluxo_ota_ui(
                    root_a, info_ota, {}, poll_ms=20, on_done=done_a.append
                )
                self.assertIsNotNone(handle)
                gate_a.set()
                self.assertTrue(_pump_until(root_a, lambda: len(done_a) == 1))
                self.assertEqual(violations_a, [])
                self.assertFalse(handle["wait_win"].winfo_exists())
                mock_restart.assert_called_once_with(root_a, "9.9.9")
                mock_err.assert_not_called()
        finally:
            try:
                root_a.destroy()
            except tk.TclError:
                pass

        # Caso B: wait_win destruído durante aplicação (fechamento / troca de modo) com root vivo
        root_b = _make_root()
        try:
            gate_b = threading.Event()
            done_b: list[dict] = []

            def fake_apply_b(_url, base_dir=None, opener=None):
                gate_b.wait(timeout=2.0)

            with mock.patch.object(dialogs, "setup_dialog", side_effect=lambda w, p, **kw: w.withdraw()), \
                 mock.patch("core.services.baixar_e_aplicar_ota", side_effect=fake_apply_b), \
                 mock.patch.object(dialogs, "dialog_reinicio_obrigatorio_ota") as mock_restart:
                handle_b = dialogs.executar_fluxo_ota_ui(
                    root_b, info_ota, {}, poll_ms=20, on_done=done_b.append
                )
                handle_b["wait_win"].destroy()
                gate_b.set()
                self.assertTrue(_pump_until(root_b, lambda: len(done_b) == 1))
                mock_restart.assert_called_once_with(root_b, "9.9.9")
        finally:
            try:
                root_b.destroy()
            except tk.TclError:
                pass

        # Caso C: root destruído durante aplicação -> sem erro, sem callback após destruição
        root_c = _make_root()
        violations_c: list[str] = []
        orig_after_c = root_c.after

        def checked_after_c(ms, func=None, *args):
            if threading.current_thread() is not threading.main_thread():
                violations_c.append("after called from worker")
                raise AssertionError("after called from worker")
            return orig_after_c(ms, func, *args)

        gate_c = threading.Event()
        worker_finished_c = threading.Event()

        def fake_apply_c(_url, base_dir=None, opener=None):
            gate_c.wait(timeout=2.0)
            worker_finished_c.set()

        with mock.patch.object(root_c, "after", side_effect=checked_after_c), \
             mock.patch.object(dialogs, "setup_dialog", side_effect=lambda w, p, **kw: w.withdraw()), \
             mock.patch("core.services.baixar_e_aplicar_ota", side_effect=fake_apply_c), \
             mock.patch.object(dialogs, "dialog_reinicio_obrigatorio_ota") as mock_restart, \
             mock.patch.object(dialogs.messagebox, "showerror") as mock_err:
            dialogs.executar_fluxo_ota_ui(root_c, info_ota, {}, poll_ms=20)
            root_c.destroy()
            gate_c.set()
            self.assertTrue(worker_finished_c.wait(timeout=2.0))
            self.assertEqual(violations_c, [])
            mock_restart.assert_not_called()
            mock_err.assert_not_called()

        # Caso D: rollback incompleto -> mensagem distinta com orientação manual ZIP
        root_d = _make_root()
        try:
            from core import services

            done_d: list[dict] = []
            incomplete_exc = services.OtaUpdateError(
                "Recuperação incompleta após falha OTA.",
                rollback_executed=True,
                rollback_ok=False,
                rollback_failures=["app.py"],
                rollback_dir="/tmp/rb",
                recovery_guidance="Recupere manualmente a partir de um ZIP conhecido.",
            )
            with mock.patch.object(dialogs, "setup_dialog", side_effect=lambda w, p, **kw: w.withdraw()), \
                 mock.patch("core.services.baixar_e_aplicar_ota", side_effect=incomplete_exc), \
                 mock.patch.object(dialogs, "dialog_reinicio_obrigatorio_ota") as mock_restart, \
                 mock.patch.object(dialogs.messagebox, "showerror") as mock_err:
                dialogs.executar_fluxo_ota_ui(
                    root_d, info_ota, {}, poll_ms=20, on_done=done_d.append
                )
                self.assertTrue(_pump_until(root_d, lambda: len(done_d) == 1))
                mock_restart.assert_not_called()
                mock_err.assert_called_once()
                title, msg = mock_err.call_args[0][0], mock_err.call_args[0][1]
                self.assertIn("incompleta", title.lower())
                self.assertIn("manual", msg.lower())
                self.assertIn("zip", msg.lower())
        finally:
            try:
                root_d.destroy()
            except tk.TclError:
                pass

    def test_h2_rollback_restores_originals_removes_creations_and_preserves_protected_files(
        self,
    ) -> None:
        from core import services

        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))
        with IsolatedProfile(
            initial_config=self._base_config(), init_db=True, fake_now=clock
        ) as prof:
            assert prof.root is not None
            ota_files, protected_files = _populate_disposable_install(prof)
            orig_hashes = _snapshot_tree_hashes(prof.root, ota_files)
            prot_hashes = _snapshot_tree_hashes(prof.root, protected_files)
            zip_bytes = _build_update_zip_payload(ota_files)

            real_copy = services._copiar_arquivo_atomico_ota
            saw_replacement = False
            saw_creation = False

            def fail_after_replace_and_create(src, dst):
                nonlocal saw_replacement, saw_creation
                if (
                    "rollback" not in src
                    and "rollback" not in dst
                    and dst.endswith(os.path.join("scripts", "sheets_webhook.gs"))
                ):
                    # Confirma que substituição e criações (core/ e hardware/) já ocorreram antes da falha
                    saw_replacement = (
                        (prof.root / "app.py").read_text(encoding="utf-8").startswith("# UPDATED")
                    )
                    saw_creation = (prof.root / "core" / "novo_modulo_h2.py").is_file() and (
                        prof.root / "hardware" / "novo_driver_h2.py"
                    ).is_file()
                    raise OSError("falha injetada em scripts/sheets_webhook.gs")
                return real_copy(src, dst)

            with mock.patch.object(
                services,
                "_copiar_arquivo_atomico_ota",
                side_effect=fail_after_replace_and_create,
            ):
                with self.assertRaises(services.OtaUpdateError) as ctx:
                    services.baixar_e_aplicar_ota(
                        "https://api.github.com/repos/4mrco/labctrl/zipball/v9.9.9",
                        base_dir=str(prof.root),
                        opener=lambda req, timeout=30: _FakeHttpResponse(zip_bytes, status=200),
                    )

            self.assertTrue(saw_replacement, "app.py deveria ter sido substituído antes da falha")
            self.assertTrue(saw_creation, "arquivos novos deveriam existir antes da falha")
            err = ctx.exception
            self.assertIs(err.rollback_executed, True)
            self.assertIs(err.rollback_ok, True)
            self.assertEqual(err.rollback_failures, [])

            # Verificação externa em disco: originais restaurados com SHA-256 exato
            after_orig = _snapshot_tree_hashes(prof.root, ota_files)
            self.assertEqual(after_orig, orig_hashes)

            # Criações da tentativa removidas (incluindo pasta hardware/ vazia)
            self.assertFalse((prof.root / "core" / "novo_modulo_h2.py").exists())
            self.assertFalse((prof.root / "hardware" / "novo_driver_h2.py").exists())
            self.assertFalse((prof.root / "hardware").exists())

            # Nenhum .ota.tmp remanescente
            leftover_tmp = list(prof.root.rglob("*.ota.tmp"))
            self.assertEqual(leftover_tmp, [])

            # Protegidos com SHA-256 inalterado + releitura SQLite/JSON externa
            after_prot = _snapshot_tree_hashes(prof.root, protected_files)
            self.assertEqual(after_prot, prot_hashes)

            conn = sqlite3.connect(str(prof.db_file))
            try:
                count = conn.execute("SELECT COUNT(*) FROM registros").fetchone()[0]
            finally:
                conn.close()
            self.assertEqual(count, 1)
            self.assertNotIn("hostil", _read_disk_config(prof.config_file))

            # Material de recuperação preservado
            self.assertTrue((prof.root / "temp" / "ota" / "rollback" / "app.py").is_file())
            self.assertTrue((prof.root / "temp" / "ota" / "release.zip").is_file())

    def test_h2_rollback_failure_reports_incomplete_recovery_and_manual_zip_guidance(
        self,
    ) -> None:
        from core import services

        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))

        # Subcaso (a): falha na restauração de app.py durante rollback
        with IsolatedProfile(
            initial_config=self._base_config(), init_db=True, fake_now=clock
        ) as prof:
            assert prof.root is not None
            ota_files, protected_files = _populate_disposable_install(prof)
            prot_hashes = _snapshot_tree_hashes(prof.root, protected_files)
            zip_bytes = _build_update_zip_payload(ota_files)
            real_copy = services._copiar_arquivo_atomico_ota

            def fail_restore(src, dst):
                if "rollback" not in dst and dst.endswith(os.path.join("ui", "kiosk.py")):
                    raise OSError("falha apply kiosk")
                if "rollback" in src and dst.endswith(os.path.sep + "app.py"):
                    raise OSError("falha restore app")
                return real_copy(src, dst)

            with mock.patch.object(
                services, "_copiar_arquivo_atomico_ota", side_effect=fail_restore
            ):
                with self.assertRaises(services.OtaUpdateError) as ctx_a:
                    services.baixar_e_aplicar_ota(
                        "https://api.github.com/repos/4mrco/labctrl/zipball/v9.9.9",
                        base_dir=str(prof.root),
                        opener=lambda req, timeout=30: _FakeHttpResponse(zip_bytes, status=200),
                    )
            err_a = ctx_a.exception
            self.assertIs(err_a.rollback_executed, True)
            self.assertIs(err_a.rollback_ok, False)
            self.assertIn("app.py", err_a.rollback_failures)
            msg_a = str(err_a).lower()
            self.assertIn("incompleta", msg_a)
            self.assertIn("manual", msg_a)
            self.assertIn("zip", msg_a)
            self.assertNotIn("versão anterior foi restaurada", msg_a)
            self.assertEqual(_snapshot_tree_hashes(prof.root, protected_files), prot_hashes)
            self.assertTrue((prof.root / "temp" / "ota" / "rollback" / "app.py").is_file())

        # Subcaso (b): falha em os.remove ao remover criação da tentativa
        with IsolatedProfile(
            initial_config=self._base_config(), init_db=True, fake_now=clock
        ) as prof:
            assert prof.root is not None
            ota_files, protected_files = _populate_disposable_install(prof)
            prot_hashes = _snapshot_tree_hashes(prof.root, protected_files)
            zip_bytes = _build_update_zip_payload(ota_files)
            real_copy = services._copiar_arquivo_atomico_ota
            real_remove = os.remove

            def fail_kiosk(src, dst):
                if "rollback" not in dst and dst.endswith(os.path.join("ui", "kiosk.py")):
                    raise OSError("falha apply kiosk")
                return real_copy(src, dst)

            def fail_remove_new(path):
                if str(path).endswith(os.path.join("core", "novo_modulo_h2.py")):
                    raise PermissionError("sem permissão para remover")
                return real_remove(path)

            with mock.patch.object(
                services, "_copiar_arquivo_atomico_ota", side_effect=fail_kiosk
            ), mock.patch.object(os, "remove", side_effect=fail_remove_new):
                with self.assertRaises(services.OtaUpdateError) as ctx_b:
                    services.baixar_e_aplicar_ota(
                        "https://api.github.com/repos/4mrco/labctrl/zipball/v9.9.9",
                        base_dir=str(prof.root),
                        opener=lambda req, timeout=30: _FakeHttpResponse(zip_bytes, status=200),
                    )
            err_b = ctx_b.exception
            self.assertIs(err_b.rollback_executed, True)
            self.assertIs(err_b.rollback_ok, False)
            self.assertIn("core/novo_modulo_h2.py", err_b.rollback_failures)
            msg_b = str(err_b).lower()
            self.assertIn("incompleta", msg_b)
            self.assertIn("manual", msg_b)
            self.assertIn("zip", msg_b)
            self.assertEqual(_snapshot_tree_hashes(prof.root, protected_files), prot_hashes)
            self.assertTrue((prof.root / "temp" / "ota" / "rollback" / "app.py").is_file())

    def test_h2_successful_apply_updates_whitelist_preserves_protected_and_keeps_rollback_material(
        self,
    ) -> None:
        from core import services

        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))
        with IsolatedProfile(
            initial_config=self._base_config(), init_db=True, fake_now=clock
        ) as prof:
            assert prof.root is not None
            ota_files, protected_files = _populate_disposable_install(prof)
            orig_hashes = _snapshot_tree_hashes(prof.root, ota_files)
            prot_hashes = _snapshot_tree_hashes(prof.root, protected_files)
            zip_bytes = _build_update_zip_payload(ota_files)

            services.baixar_e_aplicar_ota(
                "https://api.github.com/repos/4mrco/labctrl/zipball/v9.9.9",
                base_dir=str(prof.root),
                opener=lambda req, timeout=30: _FakeHttpResponse(zip_bytes, status=200),
            )

            # Originais atualizados, criações presentes, protegidos intactos
            for rel in ota_files:
                content = (prof.root / rel).read_text(encoding="utf-8")
                self.assertTrue(content.startswith("# UPDATED "), f"{rel} não foi atualizado")
            self.assertTrue((prof.root / "core" / "novo_modulo_h2.py").is_file())
            self.assertTrue((prof.root / "hardware" / "novo_driver_h2.py").is_file())
            self.assertEqual(_snapshot_tree_hashes(prof.root, protected_files), prot_hashes)

            # Rollback preserva os originais anteriores; staging foi limpo
            rb_root = prof.root / "temp" / "ota" / "rollback"
            for rel, expected in orig_hashes.items():
                self.assertEqual(_sha256(rb_root / rel), expected)
            self.assertFalse((prof.root / "temp" / "ota" / "release.zip").exists())
            self.assertFalse((prof.root / "temp" / "ota" / "extracted").exists())

        # Falha ao criar snapshot de rollback (antes de tocar base_dir)
        with IsolatedProfile(
            initial_config=self._base_config(), init_db=True, fake_now=clock
        ) as prof:
            assert prof.root is not None
            ota_files, _ = _populate_disposable_install(prof)
            orig_hashes = _snapshot_tree_hashes(prof.root, ota_files)
            zip_bytes = _build_update_zip_payload(ota_files)
            real_copy = services._copiar_arquivo_atomico_ota

            def fail_snapshot(_src, dst):
                if "rollback" in dst:
                    raise OSError("disco cheio no snapshot")
                return real_copy(_src, dst)

            with mock.patch.object(
                services, "_copiar_arquivo_atomico_ota", side_effect=fail_snapshot
            ):
                with self.assertRaises(services.OtaUpdateError) as ctx:
                    services.baixar_e_aplicar_ota(
                        "https://api.github.com/repos/4mrco/labctrl/zipball/v9.9.9",
                        base_dir=str(prof.root),
                        opener=lambda req, timeout=30: _FakeHttpResponse(zip_bytes, status=200),
                    )
            self.assertIs(ctx.exception.rollback_executed, False)
            self.assertEqual(_snapshot_tree_hashes(prof.root, ota_files), orig_hashes)


if __name__ == "__main__":
    unittest.main()
