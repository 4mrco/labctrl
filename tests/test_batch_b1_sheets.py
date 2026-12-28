"""Testes de regressão do Lote B1 — resultado terminal, URL/largura e recibo do Sheets.

Todos os testes operam exclusivamente dentro de ``IsolatedProfile`` (com ``FakeClock``)
e validam estado persistido "por fora" (novo ``json.loads`` em ``config.json``, novo
``sqlite3.connect`` em ``lab.db`` e inspeção do payload JSON real em ``req.data``).
``ui.kiosk`` nunca é importado no topo do módulo.
"""

from __future__ import annotations

import json
import queue
import sqlite3
import time
import tkinter as tk
import unittest
import urllib.error
from datetime import datetime
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.harness import FakeClock, IsolatedProfile

SECRET_TOKEN = "SECRET_TOK_123"
PERSONAL_URL = "https://script.google.com/macros/s/AKfycbx_123/exec"
PERSONAL_URL_B = "https://script.google.com/macros/s/AKfycbx_456/exec"
WORKSPACE_URL = "https://script.google.com/a/macros/ufc.br/s/AKfycbx-1/exec"
WORKSPACE_SUB_URL = "https://script.google.com/a/macros/alu.ufc.br/s/id_1/exec"


def _read_disk_config(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _read_db_rows(db_path: Path) -> list[tuple]:
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(
            "SELECT id, matricula, nome, data, entrada, saida, maquina, status "
            "FROM registros ORDER BY id"
        ).fetchall()
    finally:
        conn.close()


class _FakeHttpResponse(BytesIO):
    def __init__(self, payload: dict | list | str | bytes, status: int = 200) -> None:
        if isinstance(payload, (dict, list)):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        elif isinstance(payload, str):
            body = payload.encode("utf-8")
        else:
            body = payload
        super().__init__(body)
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _wait_until(predicate, timeout: float = 2.0, interval: float = 0.01) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def _base_config(**overrides) -> dict:
    cfg = {
        "modo_ui": "dashboard",
        "sheets_webhook_url": PERSONAL_URL,
        "sheets_webhook_token": SECRET_TOKEN,
        "sheets_synced_months": [],
        "backups_diarios": {"data": "2026-12-28", "slots": ["12", "17"]},
        "exported_months": [],
        "orfaos_sem_saida": [],
        "ultimo_bolsista": "Ana",
    }
    cfg.update(overrides)
    return cfg


def _sample_rows() -> list[list[str]]:
    from core.sheets import SHEETS_HEADER

    return [
        list(SHEETS_HEADER),
        ["15/11/2026", "09:00", "10:00", "Alice", "111111", "01", "Ana"],
        ["16/11/2026", "14:00", "", "Visitante", "", "ML", "Ana"],
    ]


class _FakeRoot:
    def __init__(self) -> None:
        self._next_id = 1
        self.jobs: dict[str, tuple[int, object]] = {}
        self.cancelled: list[str] = []
        self.exists = True
        self._binds: dict[str, list[tuple[str, object]]] = {}

    def after(self, delay_ms: int, fn):
        jid = f"job-{self._next_id}"
        self._next_id += 1
        self.jobs[jid] = (delay_ms, fn)
        return jid

    def after_cancel(self, jid: str) -> None:
        self.cancelled.append(jid)
        self.jobs.pop(jid, None)

    def winfo_exists(self) -> bool:
        return self.exists

    def winfo_children(self):
        return []

    def bind(self, seq: str, handler, add=None):
        self._binds.setdefault(seq, []).append((seq, handler))

    def unbind(self, seq: str, fid=None) -> None:
        self._binds.pop(seq, None)


class _FakeDashboardView:
    def __init__(self, config: dict) -> None:
        self.config = config
        self._destroyed = False
        self.statuses: list[tuple[str, bool]] = []
        self.toasts: list[str] = []

    def status(self, msg: str, erro: bool = False) -> None:
        self.statuses.append((msg, erro))

    def _apresentar_resultado_sheets(self, res: dict) -> None:
        from ui import app_window

        fake = object.__new__(app_window.App)
        fake.config = self.config
        fake.root = mock.MagicMock()
        fake.status = self.status
        with mock.patch.object(
            app_window,
            "mostrar_toast",
            side_effect=lambda _p, msg, *a, **kw: self.toasts.append(msg),
        ):
            app_window.App._apresentar_resultado_sheets(fake, res)


class _SheetsBatchB1Base(unittest.TestCase):
    def setUp(self) -> None:
        from core import services

        services.resetar_estado_sheets_runtime()

    def tearDown(self) -> None:
        from core import services

        services.resetar_estado_sheets_runtime()


class TestBatchB1UrlValidation(_SheetsBatchB1Base):
    def test_accepts_personal_and_workspace_webapp_urls(self) -> None:
        from core import services, sheets

        valid_urls = [
            PERSONAL_URL,
            "https://script.google.com/macros/s/test/exec",
            WORKSPACE_URL,
            WORKSPACE_SUB_URL,
        ]
        for url in valid_urls:
            with self.subTest(url=url):
                ok, norm = sheets.validar_url_webhook_sheets(url)
                self.assertTrue(ok, norm)
                self.assertEqual(norm, url)
                self.assertTrue(
                    services.sheets_configurado(
                        {"sheets_webhook_url": url, "sheets_webhook_token": SECRET_TOKEN}
                    )
                )

    def test_rejects_invalid_urls_locally_without_http_calls(self) -> None:
        from core import services, sheets

        invalid_urls = [
            "",
            "http://script.google.com/macros/s/AKfycbx_123/exec",
            "https://evil.com/macros/s/abc/exec",
            "https://script.google.com.evil.com/macros/s/abc/exec",
            "https://script.google.com@evil.com/macros/s/abc/exec",
            "https://script.google.com:8443/macros/s/abc/exec",
            "https://script.google.com/macros/s/abc/dev",
            "https://script.google.com/macros/s/.../exec",
            "https://script.google.com/macros/s/../exec",
            "https://script.google.com/macros/s/abc/exec?a=1",
            "https://script.google.com/macros/s/abc/exec#x",
            "https://script.google.com/a/macros/localhost/s/abc/exec",
        ]
        calls = 0

        def boom_opener(_req, timeout=10):
            nonlocal calls
            calls += 1
            raise AssertionError("opener não deve ser chamado para URL inválida")

        for url in invalid_urls:
            with self.subTest(url=url):
                ok, _ = sheets.validar_url_webhook_sheets(url)
                self.assertFalse(ok)
                self.assertFalse(
                    services.sheets_configurado(
                        {"sheets_webhook_url": url, "sheets_webhook_token": SECRET_TOKEN}
                    )
                )
                r_send = sheets.enviar_mes_sheets(
                    url, SECRET_TOKEN, "Novembro 2026", _sample_rows(), opener=boom_opener
                )
                self.assertIs(r_send.get("ok"), False)
                self.assertIs(r_send.get("remote_confirmed"), False)
                r_ping = sheets.testar_conexao_sheets(url, SECRET_TOKEN, opener=boom_opener)
                self.assertIs(r_ping.get("ok"), False)
        self.assertEqual(calls, 0)

    def test_salvar_credenciais_rejects_invalid_url_and_allows_disable(self) -> None:
        from core import services

        cfg = _base_config(sheets_synced_months=["10/2026"])
        with IsolatedProfile(initial_config=cfg) as prof:
            with self.assertRaises(ValueError):
                services.salvar_credenciais_sheets(
                    cfg, "https://evil.com/macros/s/abc/exec", SECRET_TOKEN
                )
            disk_after_reject = _read_disk_config(prof.config_file)
            self.assertEqual(disk_after_reject["sheets_webhook_url"], PERSONAL_URL)
            self.assertEqual(disk_after_reject["sheets_synced_months"], ["10/2026"])

            # Desativar com campos vazios preserva sheets_synced_months
            services.salvar_credenciais_sheets(cfg, "", "")
            disk_disabled = _read_disk_config(prof.config_file)
            self.assertEqual(disk_disabled["sheets_webhook_url"], "")
            self.assertEqual(disk_disabled["sheets_webhook_token"], "")
            self.assertEqual(disk_disabled["sheets_synced_months"], ["10/2026"])

            # URL institucional válida salva e limpa marcadores por ser novo destino
            services.salvar_credenciais_sheets(cfg, WORKSPACE_URL, "novo-tok")
            disk_ws = _read_disk_config(prof.config_file)
            self.assertEqual(disk_ws["sheets_webhook_url"], WORKSPACE_URL)
            self.assertEqual(disk_ws["sheets_webhook_token"], "novo-tok")
            self.assertEqual(disk_ws["sheets_synced_months"], [])


class TestBatchB1MatrixWidth(_SheetsBatchB1Base):
    def test_montar_matriz_and_enviar_reject_6_and_8_columns_without_http(self) -> None:
        from core import sheets

        row_6 = ["15/11/2026", "09:00", "10:00", "Alice", "111111", "01"]
        row_8 = ["15/11/2026", "09:00", "10:00", "Alice", "111111", "01", "Ana", "extra"]

        for bad_row in (row_6, row_8):
            with self.subTest(cols=len(bad_row)):
                with self.assertRaises(ValueError):
                    sheets.montar_matriz_sheets([tuple(bad_row)])

                called = []
                res = sheets.enviar_mes_sheets(
                    PERSONAL_URL,
                    SECRET_TOKEN,
                    "Novembro 2026",
                    [list(sheets.SHEETS_HEADER), bad_row],
                    opener=lambda req, timeout=10: called.append(req),
                )
                self.assertIs(res.get("ok"), False)
                self.assertIs(res.get("remote_confirmed"), False)
                self.assertEqual(called, [])

    def test_seven_columns_with_none_and_empty_sends_exact_payload(self) -> None:
        from core import sheets

        matriz = sheets.montar_matriz_sheets(
            [("15/11/2026", "09:00", None, "Visitante", None, "", "Ana")]
        )
        captured_payloads = []

        def fake_opener(req, timeout=10):
            captured_payloads.append(json.loads(req.data.decode("utf-8")))
            return _FakeHttpResponse(
                {"ok": True, "mes": "Novembro 2026", "rows_written": 1}
            )

        res = sheets.enviar_mes_sheets(
            PERSONAL_URL, SECRET_TOKEN, "Novembro 2026", matriz, opener=fake_opener
        )
        self.assertIs(res.get("ok"), True)
        self.assertIs(res.get("remote_confirmed"), True)
        self.assertEqual(len(captured_payloads), 1)
        payload = captured_payloads[0]
        self.assertEqual(payload["mes"], "Novembro 2026")
        self.assertEqual(len(payload["rows"]), 2)
        self.assertEqual(len(payload["rows"][1]), 7)
        self.assertEqual(payload["rows"][1], ["15/11/2026", "09:00", "", "Visitante", "", "", "Ana"])

    def test_enfileirar_bad_width_emits_terminal_error_and_does_not_block_queue(self) -> None:
        from core import database as db
        from core import services

        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))
        with IsolatedProfile(initial_config=_base_config(), init_db=True, fake_now=clock) as prof:
            cfg = services.load_config()
            bad_dados = [("15/11/2026", "09:00", "10:00", "Alice", "111111", "01", "Ana", "EXTRA")]
            with mock.patch.object(services, "normalizar_linhas_export", return_value=bad_dados):
                started = services.enfileirar_envio_sheets(
                    "11/2026", bad_dados, cfg, marcar_mes=True
                )
            self.assertTrue(started)
            results = services.processar_fila_sheets(cfg)
            self.assertEqual(len(results), 1)
            self.assertIs(results[0].get("ok"), False)
            self.assertIs(results[0].get("remote_confirmed"), False)
            self.assertFalse(services.tem_sync_sheets_ativo())
            self.assertEqual(_read_disk_config(prof.config_file)["sheets_synced_months"], [])

            # Mês permanece elegível para novo envio válido
            db.inserir_registro("111111", "Alice", "15/11/2026", "09:00", "01", "Ana")
            ok_started = services.iniciar_ciclo_recuperacao_sheets(
                cfg,
                opener=lambda req, timeout=10: _FakeHttpResponse(
                    {"ok": True, "mes": "Novembro 2026", "rows_written": 1}
                ),
            )
            self.assertTrue(ok_started)
            self.assertTrue(
                _wait_until(
                    lambda: any(
                        not j["queue"].empty() for j in services._SHEETS_ACTIVE_JOBS
                    )
                )
            )
            results2 = services.processar_fila_sheets(cfg)
            self.assertEqual(len(results2), 1)
            self.assertIs(results2[0].get("ok"), True)
            self.assertEqual(
                _read_disk_config(prof.config_file)["sheets_synced_months"], ["11/2026"]
            )


class TestBatchB1ExceptionsAndWorkers(_SheetsBatchB1Base):
    def test_request_constructor_exception_is_caught_and_sanitized(self) -> None:
        from core import sheets

        with IsolatedProfile(initial_config=_base_config()) as prof:
            with prof.fail_on(
                "urllib.request.Request",
                ValueError(f"falha Request {SECRET_TOKEN}"),
            ):
                r_send = sheets.enviar_mes_sheets(
                    PERSONAL_URL, SECRET_TOKEN, "Novembro 2026", _sample_rows()
                )
                r_ping = sheets.testar_conexao_sheets(PERSONAL_URL, SECRET_TOKEN)

        self.assertIs(r_send.get("ok"), False)
        self.assertIs(r_send.get("remote_confirmed"), False)
        self.assertNotIn(SECRET_TOKEN, r_send.get("error", ""))
        self.assertIs(r_ping.get("ok"), False)
        self.assertNotIn(SECRET_TOKEN, r_ping.get("error", ""))

    def test_worker_crash_publishes_single_sanitized_result_and_advances_auto_cycle(self) -> None:
        from core import database as db
        from core import services, sheets

        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))
        with IsolatedProfile(initial_config=_base_config(), init_db=True, fake_now=clock) as prof:
            db.inserir_registro("111111", "Outubro User", "10/10/2026", "09:00", "01", "Ana")
            db.inserir_registro("222222", "Novembro User", "15/11/2026", "10:00", "02", "Ana")
            cfg = services.load_config()

            real_enviar = sheets.enviar_mes_sheets
            calls = []

            def flaky_enviar(**kwargs):
                calls.append(kwargs["mes_aba"])
                if kwargs["mes_aba"] == "Outubro 2026":
                    raise RuntimeError(f"crash worker {SECRET_TOKEN}")
                return real_enviar(**kwargs)

            def fake_opener(req, timeout=10):
                payload = json.loads(req.data.decode("utf-8"))
                return _FakeHttpResponse(
                    {
                        "ok": True,
                        "mes": payload["mes"],
                        "rows_written": len(payload["rows"]) - 1,
                    }
                )

            with prof.fail_on("core.sheets.enviar_mes_sheets", side_effect=flaky_enviar):
                self.assertTrue(services.iniciar_ciclo_recuperacao_sheets(cfg, opener=fake_opener))
                self.assertTrue(
                    _wait_until(
                        lambda: any(not j["queue"].empty() for j in services._SHEETS_ACTIVE_JOBS)
                    )
                )
                r1 = services.processar_fila_sheets(cfg)
                self.assertEqual(len(r1), 1)
                self.assertEqual(r1[0]["mes"], "10/2026")
                self.assertIs(r1[0]["ok"], False)
                self.assertIs(r1[0]["remote_confirmed"], False)
                self.assertNotIn(SECRET_TOKEN, r1[0].get("error", ""))

                # Ciclo avançou automaticamente para 11/2026
                self.assertTrue(
                    _wait_until(
                        lambda: any(not j["queue"].empty() for j in services._SHEETS_ACTIVE_JOBS)
                    )
                )
                r2 = services.processar_fila_sheets(cfg)

            self.assertEqual(len(r2), 1)
            self.assertEqual(r2[0]["mes"], "11/2026")
            self.assertIs(r2[0]["ok"], True)
            self.assertIs(r2[0]["marcado"], True)
            self.assertFalse(services.tem_sync_sheets_ativo())
            self.assertEqual(calls, ["Outubro 2026", "Novembro 2026"])

            disk_cfg = _read_disk_config(prof.config_file)
            self.assertEqual(disk_cfg["sheets_synced_months"], ["11/2026"])
            # 10/2026 continua elegível no próximo ciclo
            self.assertEqual(services.listar_meses_pendentes_sheets(disk_cfg), ["10/2026"])

    def test_iniciar_ping_sheets_async_worker_crash_returns_single_sanitized_result(self) -> None:
        from core import sheets

        with IsolatedProfile(initial_config=_base_config()) as prof:
            with prof.fail_on(
                "core.sheets.testar_conexao_sheets",
                RuntimeError(f"ping crash {SECRET_TOKEN}"),
            ):
                q = sheets.iniciar_ping_sheets_async(PERSONAL_URL, SECRET_TOKEN)
                res = q.get(timeout=2.0)

        self.assertIs(res.get("ok"), False)
        self.assertNotIn(SECRET_TOKEN, res.get("error", ""))
        self.assertTrue(q.empty())

    def test_prestart_error_in_enfileirar_emits_terminal_event_without_stuck_job(self) -> None:
        from core import services

        with IsolatedProfile(initial_config=_base_config()) as prof:
            cfg = services.load_config()
            with prof.fail_on(
                "core.services.disparar_sync_sheets_async",
                RuntimeError(f"pre-start {SECRET_TOKEN}"),
            ):
                started = services.enfileirar_envio_sheets(
                    "11/2026",
                    [("15/11/2026", "09:00", "10:00", "Alice", "111111", "01", "Ana")],
                    cfg,
                    marcar_mes=True,
                )
            self.assertTrue(started)
            self.assertEqual(len(services._SHEETS_ACTIVE_JOBS), 0)
            results = services.processar_fila_sheets(cfg)
            self.assertEqual(len(results), 1)
            self.assertIs(results[0].get("ok"), False)
            self.assertIs(results[0].get("remote_confirmed"), False)
            self.assertNotIn(SECRET_TOKEN, results[0].get("error", ""))
            self.assertFalse(services.tem_sync_sheets_ativo())
            self.assertEqual(_read_disk_config(prof.config_file)["sheets_synced_months"], [])


class TestBatchB1StrictReceipts(_SheetsBatchB1Base):
    def test_send_rejects_incoherent_receipts_and_never_marks_disk(self) -> None:
        from core import database as db
        from core import services

        bad_receipts = [
            {"ok": 1, "mes": "Novembro 2026", "rows_written": 2},
            {"ok": "true", "mes": "Novembro 2026", "rows_written": 2},
            {"ok": True, "rows_written": 2},  # falta mes
            {"ok": True, "mes": "Outubro 2026", "rows_written": 2},  # mes divergente
            {"ok": True, "mes": "Novembro 2026"},  # falta rows_written
            {"ok": True, "mes": "Novembro 2026", "rows_written": True},  # bool!
            {"ok": True, "mes": "Novembro 2026", "rows_written": "2"},  # str!
            {"ok": True, "mes": "Novembro 2026", "rows_written": 1},  # menor
            {"ok": True, "mes": "Novembro 2026", "rows_written": 3},  # contou cabeçalho
        ]

        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))
        with IsolatedProfile(initial_config=_base_config(), init_db=True, fake_now=clock) as prof:
            db.inserir_registro("111111", "Alice", "15/11/2026", "09:00", "01", "Ana")
            db.inserir_registro("222222", "Bob", "16/11/2026", "10:00", "02", "Ana")
            cfg = services.load_config()

            for receipt in bad_receipts:
                with self.subTest(receipt=receipt):
                    services.resetar_estado_sheets_runtime()
                    services.iniciar_ciclo_recuperacao_sheets(
                        cfg,
                        opener=lambda req, timeout=10, r=receipt: _FakeHttpResponse(r),
                    )
                    self.assertTrue(
                        _wait_until(
                            lambda: any(
                                not j["queue"].empty() for j in services._SHEETS_ACTIVE_JOBS
                            )
                        )
                    )
                    results = services.processar_fila_sheets(cfg)
                    self.assertEqual(len(results), 1)
                    self.assertIs(results[0]["ok"], False)
                    self.assertIs(results[0]["remote_confirmed"], False)
                    self.assertIs(results[0]["marcado"], False)
                    self.assertEqual(
                        _read_disk_config(prof.config_file)["sheets_synced_months"], []
                    )

            # Recibo válido marca 11/2026 preservando marcador prévio 10/2026
            cfg["sheets_synced_months"] = ["10/2026"]
            services.save_config(cfg)
            services.resetar_estado_sheets_runtime()
            services.iniciar_ciclo_recuperacao_sheets(
                cfg,
                opener=lambda req, timeout=10: _FakeHttpResponse(
                    {"ok": True, "mes": "Novembro 2026", "rows_written": 2}
                ),
            )
            self.assertTrue(
                _wait_until(
                    lambda: any(not j["queue"].empty() for j in services._SHEETS_ACTIVE_JOBS)
                )
            )
            ok_results = services.processar_fila_sheets(cfg)
            self.assertEqual(len(ok_results), 1)
            self.assertIs(ok_results[0]["ok"], True)
            self.assertIs(ok_results[0]["marcado"], True)
            self.assertEqual(
                _read_disk_config(prof.config_file)["sheets_synced_months"],
                ["10/2026", "11/2026"],
            )

    def test_ping_requires_strict_ok_true_and_ping_true(self) -> None:
        from core import sheets

        bad_pings = [
            {"ok": True},
            {"ok": True, "ping": False},
            {"ok": True, "ping": 1},
            {"ok": 1, "ping": True},
            {"ok": False, "error": f"unauthorized {SECRET_TOKEN}"},
        ]
        for payload in bad_pings:
            with self.subTest(payload=payload):
                res = sheets.testar_conexao_sheets(
                    PERSONAL_URL,
                    SECRET_TOKEN,
                    opener=lambda req, timeout=6, p=payload: _FakeHttpResponse(p),
                )
                self.assertIs(res.get("ok"), False)
                self.assertNotIn(SECRET_TOKEN, res.get("error", ""))

        good = sheets.testar_conexao_sheets(
            PERSONAL_URL,
            SECRET_TOKEN,
            opener=lambda req, timeout=6: _FakeHttpResponse({"ok": True, "ping": True}),
        )
        self.assertIs(good.get("ok"), True)
        self.assertIs(good.get("ping"), True)


class TestBatchB1EpochSaveErrorAndModeSwitch(_SheetsBatchB1Base):
    def test_stale_response_after_a_b_a_does_not_mark_disk(self) -> None:
        from core import services

        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))
        with IsolatedProfile(initial_config=_base_config(), init_db=True, fake_now=clock) as prof:
            cfg = services.load_config()
            q = queue.Queue()
            dest_a0 = services.obter_identidade_destino_sheets(cfg)
            services._SHEETS_ACTIVE_JOBS.append(
                {
                    "queue": q,
                    "mes": "11/2026",
                    "mes_aba": "Novembro 2026",
                    "marcar_mes": True,
                    "manual": False,
                    "auto_cycle": False,
                    "destino_id": dest_a0,
                    "webhook_url": PERSONAL_URL,
                }
            )
            services.salvar_credenciais_sheets(cfg, PERSONAL_URL_B, "tok-b")
            services.salvar_credenciais_sheets(cfg, PERSONAL_URL, SECRET_TOKEN)
            dest_a2 = services.obter_identidade_destino_sheets(cfg)
            self.assertNotEqual(dest_a0, dest_a2)

            q.put(
                {
                    "ok": True,
                    "remote_confirmed": True,
                    "mes": "11/2026",
                    "mes_aba": "Novembro 2026",
                    "marcar_mes": True,
                    "webhook_url": PERSONAL_URL,
                    "destino_id": dest_a0,
                    "error": None,
                }
            )
            results = services.processar_fila_sheets(cfg)
            self.assertEqual(len(results), 1)
            self.assertIs(results[0]["vigente"], False)
            self.assertEqual(results[0]["outcome"], "stale_destination")
            self.assertEqual(_read_disk_config(prof.config_file)["sheets_synced_months"], [])

    def test_remote_rejection_timeout_and_current_month_manual(self) -> None:
        from core import database as db
        from core import services

        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))
        with IsolatedProfile(initial_config=_base_config(), init_db=True, fake_now=clock) as prof:
            db.inserir_registro("111111", "Alice", "15/11/2026", "09:00", "01", "Ana")
            cfg = services.load_config()

            # Recusa remota
            services.iniciar_ciclo_recuperacao_sheets(
                cfg,
                opener=lambda req, timeout=10: _FakeHttpResponse(
                    {"ok": False, "error": "unauthorized"}
                ),
            )
            self.assertTrue(
                _wait_until(
                    lambda: any(not j["queue"].empty() for j in services._SHEETS_ACTIVE_JOBS)
                )
            )
            r_rej = services.processar_fila_sheets(cfg)[0]
            self.assertIs(r_rej["ok"], False)
            self.assertIs(r_rej["remote_confirmed"], False)
            self.assertIs(r_rej["persist_error"], False)
            self.assertEqual(r_rej["outcome"], "remote_rejected")
            self.assertEqual(_read_disk_config(prof.config_file)["sheets_synced_months"], [])

            # Timeout
            services.resetar_estado_sheets_runtime()

            def timeout_opener(_req, timeout=10):
                raise TimeoutError("timed out")

            services.iniciar_ciclo_recuperacao_sheets(cfg, opener=timeout_opener)
            self.assertTrue(
                _wait_until(
                    lambda: any(not j["queue"].empty() for j in services._SHEETS_ACTIVE_JOBS)
                )
            )
            r_to = services.processar_fila_sheets(cfg)[0]
            self.assertIs(r_to["ok"], False)
            self.assertIs(r_to["remote_confirmed"], False)
            self.assertEqual(_read_disk_config(prof.config_file)["sheets_synced_months"], [])

            # Envio manual do mês corrente (12/2026) não grava marcador em disco
            services.resetar_estado_sheets_runtime()
            services.enfileirar_envio_sheets(
                "12/2026",
                [("28/12/2026", "09:00", "10:00", "Bob", "222222", "02", "Ana")],
                cfg,
                marcar_mes=False,
                manual=True,
                opener=lambda req, timeout=10: _FakeHttpResponse(
                    {"ok": True, "mes": "Dezembro 2026", "rows_written": 1}
                ),
            )
            self.assertTrue(
                _wait_until(
                    lambda: any(not j["queue"].empty() for j in services._SHEETS_ACTIVE_JOBS)
                )
            )
            r_cur = services.processar_fila_sheets(cfg)[0]
            self.assertIs(r_cur["ok"], True)
            self.assertIs(r_cur["remote_confirmed"], True)
            self.assertIs(r_cur["marcado"], False)
            self.assertEqual(r_cur["outcome"], "updated")
            self.assertEqual(_read_disk_config(prof.config_file)["sheets_synced_months"], [])

    def test_distinguishes_local_save_failure_after_remote_confirmation_from_remote_rejection(self) -> None:
        from core import database as db
        from core import services

        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))
        with IsolatedProfile(initial_config=_base_config(), init_db=True, fake_now=clock) as prof:
            db.inserir_registro("111111", "Alice", "15/11/2026", "09:00", "01", "Ana")
            cfg = services.load_config()

            for exc in (OSError("disk full"), services.ConfigWriteBlockedError("blocked")):
                with self.subTest(exc=type(exc).__name__):
                    services.resetar_estado_sheets_runtime()
                    services.iniciar_ciclo_recuperacao_sheets(
                        cfg,
                        opener=lambda req, timeout=10: _FakeHttpResponse(
                            {"ok": True, "mes": "Novembro 2026", "rows_written": 1}
                        ),
                    )
                    self.assertTrue(
                        _wait_until(
                            lambda: any(
                                not j["queue"].empty() for j in services._SHEETS_ACTIVE_JOBS
                            )
                        )
                    )
                    with prof.fail_on("core.services.save_config", side_effect=exc):
                        res = services.processar_fila_sheets(cfg)[0]

                    self.assertIs(res["ok"], False)
                    self.assertIs(res["remote_confirmed"], True)
                    self.assertIs(res["persist_error"], True)
                    self.assertIs(res["marcado"], False)
                    self.assertEqual(res["outcome"], "local_save_failed")
                    self.assertEqual(
                        _read_disk_config(prof.config_file)["sheets_synced_months"], []
                    )

                    dash = _FakeDashboardView(cfg)
                    dash._apresentar_resultado_sheets(res)
                    self.assertTrue(dash.statuses)
                    msg, is_err = dash.statuses[0]
                    self.assertTrue(is_err)
                    self.assertIn("confirmado", msg.lower())
                    self.assertIn("local", msg.lower())

    def test_kiosk_to_dashboard_mode_switch_delivers_sanitized_failure_and_releases_job(self) -> None:
        import app as app_mod
        from core import database as db
        from core import services

        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))
        with IsolatedProfile(
            initial_config=_base_config(modo_ui="kiosk"), init_db=True, fake_now=clock
        ) as prof:
            db.inserir_registro("111111", "Alice", "15/11/2026", "09:00", "01", "Ana")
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

            with prof.fail_on(
                "core.sheets.enviar_mes_sheets",
                RuntimeError(f"boom {SECRET_TOKEN}"),
            ):
                services.iniciar_ciclo_recuperacao_sheets(ctrl.config)
                self.assertTrue(
                    _wait_until(
                        lambda: any(
                            not j["queue"].empty() for j in services._SHEETS_ACTIVE_JOBS
                        )
                    )
                )

            ctrl._poll_boot_sheets_sync()
            self.assertFalse(services.tem_sync_sheets_ativo())
            self.assertEqual(len(ctrl.boot_results.get("sheets_sync_list", [])), 1)

            dash = _FakeDashboardView(ctrl.config)
            ctrl.mode = "dashboard"
            ctrl.current_app = dash
            ctrl.show_held_boot_results()

            self.assertEqual(len(dash.statuses), 1)
            msg, is_err = dash.statuses[0]
            self.assertTrue(is_err)
            self.assertNotIn(SECRET_TOKEN, msg)
            self.assertEqual(
                services.listar_meses_pendentes_sheets(_read_disk_config(prof.config_file)),
                ["11/2026"],
            )


class TestBatchB1DialogConfigSheets(_SheetsBatchB1Base):
    def _run_dialog_drive(self, cfg: dict, opener, driver):
        from ui import dialogs

        root = tk.Tk()
        root.withdraw()
        captured: dict = {}
        orig_wait = tk.Toplevel.wait_window

        def fake_setup(win, parent, **_kwargs):
            win.withdraw()
            captured["win"] = win

        def fake_wait(win):
            captured["win"] = win
            driver(win, root)
            if win.winfo_exists():
                win.destroy()

        try:
            with mock.patch.object(dialogs, "setup_dialog", side_effect=fake_setup), \
                 mock.patch.object(dialogs, "mostrar_toast"), \
                 mock.patch.object(tk.Toplevel, "wait_window", fake_wait):
                salvo = dialogs.abrir_configuracao_sheets(root, cfg, opener=opener)
            return salvo
        finally:
            tk.Toplevel.wait_window = orig_wait
            try:
                root.destroy()
            except tk.TclError:
                pass

    @staticmethod
    def _find_widgets(win):
        entries = []
        buttons = {}
        labels = []

        def walk(w):
            for child in w.winfo_children():
                if isinstance(child, tk.Entry):
                    entries.append(child)
                elif isinstance(child, tk.Button):
                    buttons[child.cget("text")] = child
                elif isinstance(child, tk.Label):
                    labels.append(child)
                walk(child)

        walk(win)
        return entries, buttons, labels

    @staticmethod
    def _pump_until(root, predicate, timeout: float = 2.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            root.update()
            if predicate():
                return True
            time.sleep(0.02)
        root.update()
        return bool(predicate())

    def test_dialog_blocks_invalid_url_and_saves_workspace_url(self) -> None:
        from core import services

        cfg = _base_config(
            sheets_webhook_url=PERSONAL_URL,
            sheets_webhook_token=SECRET_TOKEN,
            sheets_synced_months=["10/2026"],
        )
        http_calls = []

        with IsolatedProfile(initial_config=cfg) as prof:
            def driver(win, root):
                entries, buttons, _labels = self._find_widgets(win)
                entry_url, entry_tok = entries[0], entries[1]
                buttons["Alterar"].invoke()
                entry_url.delete(0, tk.END)
                entry_url.insert(0, "https://evil.com/macros/s/abc/exec")
                entry_tok.delete(0, tk.END)
                entry_tok.insert(0, "novo-tok-b1")

                buttons["Testar Conexão"].invoke()
                self.assertEqual(http_calls, [])
                self.assertEqual(str(buttons["Testar Conexão"].cget("state")), "normal")

                buttons["Salvar"].invoke()
                self.assertTrue(win.winfo_exists())
                disk_blocked = _read_disk_config(prof.config_file)
                self.assertEqual(disk_blocked["sheets_webhook_url"], PERSONAL_URL)
                self.assertEqual(disk_blocked["sheets_synced_months"], ["10/2026"])

                # URL institucional válida salva corretamente e limpa marcadores por ser novo destino
                entry_url.delete(0, tk.END)
                entry_url.insert(0, WORKSPACE_URL)
                buttons["Salvar"].invoke()

            salvo = self._run_dialog_drive(
                services.load_config(),
                opener=lambda req, timeout=6: http_calls.append(req),
                driver=driver,
            )
            self.assertTrue(salvo)
            disk_cfg = _read_disk_config(prof.config_file)
            self.assertEqual(disk_cfg["sheets_webhook_url"], WORKSPACE_URL)
            self.assertEqual(disk_cfg["sheets_webhook_token"], "novo-tok-b1")
            self.assertEqual(disk_cfg["sheets_synced_months"], [])

    def test_dialog_reenables_button_on_ping_exception_and_strict_ping_receipt(self) -> None:
        from core import services

        cfg = _base_config()
        with IsolatedProfile(initial_config=cfg) as prof:
            # 1) Exceção no ping: reabilita botão e sanitiza token
            def driver_exc(win, root):
                _, buttons, labels = self._find_widgets(win)
                buttons["Testar Conexão"].invoke()
                ok = self._pump_until(
                    root,
                    lambda: str(buttons["Testar Conexão"].cget("state")) == "normal"
                    and any("Falha" in l.cget("text") for l in labels),
                )
                self.assertTrue(ok)
                feedback = " ".join(l.cget("text") for l in labels)
                self.assertNotIn(SECRET_TOKEN, feedback)

            with prof.fail_on(
                "core.sheets.testar_conexao_sheets",
                RuntimeError(f"boom {SECRET_TOKEN}"),
            ):
                self._run_dialog_drive(
                    services.load_config(),
                    opener=lambda req, timeout=6: _FakeHttpResponse({"ok": True, "ping": True}),
                    driver=driver_exc,
                )

            # 2) Recibo inválido sem ping: true -> falha e botão reabilitado
            def driver_bad_receipt(win, root):
                _, buttons, labels = self._find_widgets(win)
                buttons["Testar Conexão"].invoke()
                ok = self._pump_until(
                    root,
                    lambda: str(buttons["Testar Conexão"].cget("state")) == "normal"
                    and any("Falha" in l.cget("text") for l in labels),
                )
                self.assertTrue(ok)

            self._run_dialog_drive(
                services.load_config(),
                opener=lambda req, timeout=6: _FakeHttpResponse({"ok": True}),
                driver=driver_bad_receipt,
            )

            # 3) Recibo válido -> sucesso e botão reabilitado
            def driver_ok(win, root):
                _, buttons, labels = self._find_widgets(win)
                buttons["Testar Conexão"].invoke()
                ok = self._pump_until(
                    root,
                    lambda: str(buttons["Testar Conexão"].cget("state")) == "normal"
                    and any("sucesso" in l.cget("text").lower() for l in labels),
                )
                self.assertTrue(ok)

            self._run_dialog_drive(
                services.load_config(),
                opener=lambda req, timeout=6: _FakeHttpResponse({"ok": True, "ping": True}),
                driver=driver_ok,
            )


if __name__ == "__main__":
    unittest.main()
