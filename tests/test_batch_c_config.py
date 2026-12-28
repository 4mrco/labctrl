"""Testes unitários e de regressão do Lote C — Configuração recuperável (core/services.py)."""

from __future__ import annotations

import copy
import errno
import json
import os
import stat
import unittest
from datetime import datetime
from unittest import mock

import app
from core import services
from tests.harness import FakeClock, IsolatedProfile


class TestBatchCConfig(unittest.TestCase):
    def test_missing_config_creates_independent_defaults_0600(self) -> None:
        default_snapshot = copy.deepcopy(services.DEFAULT_CONFIG)
        with IsolatedProfile(initial_config=None) as profile:
            cfg = services.load_config()
            self.assertEqual(cfg, default_snapshot)
            self.assertTrue(profile.config_file.exists())
            self.assertEqual(profile.list_corrupt_backups(), [])
            self.assertEqual(profile.list_temp_files(), [])
            self.assertFalse(services.config_escrita_bloqueada())

            diag = services.obter_diagnostico_config()
            self.assertIsNotNone(diag)
            self.assertEqual(diag["status"], "created")
            self.assertEqual(diag["reason"], "missing")

            if os.name == "posix":
                self.assertEqual(profile.config_mode(), 0o600)

            cfg["exported_months"].append("11/2026")
            cfg["maquinas_defeito"]["01"] = "sem rede"
            self.assertEqual(services.DEFAULT_CONFIG, default_snapshot)

            cfg2 = services.load_config()
            self.assertEqual(cfg2["exported_months"], [])
            self.assertEqual(cfg2["maquinas_defeito"], {})

    def test_corrupt_json_preserves_original_and_never_leaks_token(self) -> None:
        token = "SECRET_TOKEN_XYZ_999"
        raw = (
            '{"sheets_webhook_token": "' + token + '", "ultimo_bolsista": "Ana",'
        ).encode("utf-8")
        clock = FakeClock(datetime(2026, 12, 28, 14, 30, 5))

        with IsolatedProfile(initial_config=raw, fake_now=clock) as profile:
            with self.assertLogs("core.services", level="ERROR") as cm:
                cfg = services.load_config()

            self.assertEqual(cfg, services.DEFAULT_CONFIG)
            self.assertFalse(services.config_escrita_bloqueada())
            self.assertEqual(profile.list_temp_files(), [])

            backups = profile.list_corrupt_backups()
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].name, "config.json.corrupt.20261228_143005")
            self.assertEqual(backups[0].read_bytes(), raw)

            if os.name == "posix":
                self.assertEqual(profile.config_mode(), 0o600)
                self.assertEqual(stat.S_IMODE(backups[0].stat().st_mode), 0o600)

            diag = services.obter_diagnostico_config()
            self.assertIsNotNone(diag)
            self.assertEqual(diag["status"], "recovered")
            self.assertEqual(diag["reason"], "invalid_json")
            self.assertFalse(diag["write_blocked"])
            self.assertEqual(diag["backup_path"], str(backups[0]))

            joined_logs = "\n".join(cm.output)
            self.assertNotIn(token, joined_logs)
            self.assertNotIn(token, json.dumps(diag))

    def test_empty_invalid_encoding_and_non_dict_roots_distinguished(self) -> None:
        cases = [
            ("empty", b""),
            ("empty", b"   \n\t "),
            ("invalid_encoding", b"\xff\xfe{bad"),
            ("invalid_root", b"[]"),
            ("invalid_root", b'"texto"'),
            ("invalid_root", b"123"),
            ("invalid_root", b"null"),
        ]
        clock = FakeClock(datetime(2026, 12, 28, 15, 0, 0))

        with IsolatedProfile(initial_config=None, fake_now=clock) as profile:
            for idx, (expected_reason, payload) in enumerate(cases, start=1):
                profile.config_file.write_bytes(payload)
                with self.assertLogs("core.services", level="ERROR"):
                    cfg = services.load_config()

                self.assertEqual(cfg, services.DEFAULT_CONFIG)
                self.assertEqual(profile.list_temp_files(), [])

                diag = services.obter_diagnostico_config()
                self.assertEqual(diag["status"], "recovered")
                self.assertEqual(diag["reason"], expected_reason)

                backups = profile.list_corrupt_backups()
                self.assertEqual(len(backups), idx)
                backup_path = backups[-1]
                self.assertEqual(backup_path.read_bytes(), payload)

                if os.name == "posix":
                    self.assertEqual(profile.config_mode(), 0o600)
                    self.assertEqual(stat.S_IMODE(backup_path.stat().st_mode), 0o600)

            names = [p.name for p in profile.list_corrupt_backups()]
            self.assertEqual(names[0], "config.json.corrupt.20261228_150000")
            self.assertEqual(names[1], "config.json.corrupt.20261228_150000_1")

    def test_read_error_injected_blocks_overwrite_until_recovered(self) -> None:
        token = "SECRET_READ_ERR_TOKEN"
        original_cfg = {
            "ultimo_bolsista": "Maria",
            "sheets_webhook_token": token,
            "exported_months": ["10/2026"],
        }
        with IsolatedProfile(initial_config=original_cfg) as profile:
            original_bytes = profile.config_file.read_bytes()

            real_open = open

            def failing_open(file, mode="r", *args, **kwargs):
                if os.path.abspath(str(file)) == os.path.abspath(str(profile.config_file)) and "r" in mode:
                    raise PermissionError(errno.EACCES, "Permission denied", str(file))
                return real_open(file, mode, *args, **kwargs)

            with mock.patch("builtins.open", side_effect=failing_open):
                with self.assertLogs("core.services", level="ERROR") as cm:
                    cfg = services.load_config()

            self.assertEqual(cfg, services.DEFAULT_CONFIG)
            self.assertTrue(services.config_escrita_bloqueada())
            diag = services.obter_diagnostico_config()
            self.assertEqual(diag["status"], "read_error")
            self.assertTrue(diag["write_blocked"])
            self.assertNotIn(token, "\n".join(cm.output))
            self.assertNotIn(token, json.dumps(diag))

            with self.assertRaises(services.ConfigWriteBlockedError):
                services.save_config(cfg)

            self.assertEqual(profile.config_file.read_bytes(), original_bytes)
            self.assertEqual(profile.list_temp_files(), [])

            # Recarregamento direto após restaurar leitura
            restored = services.load_config()
            self.assertFalse(services.config_escrita_bloqueada())
            self.assertEqual(restored["ultimo_bolsista"], "Maria")
            self.assertEqual(restored["sheets_webhook_token"], token)

            restored["ultimo_bolsista"] = "Carlos"
            services.save_config(restored)
            if os.name == "posix":
                self.assertEqual(profile.config_mode(), 0o600)

            # Reinício simulado após recuperação
            services.resetar_estado_config_runtime()
            reloaded = services.load_config()
            self.assertEqual(reloaded["ultimo_bolsista"], "Carlos")

    @unittest.skipIf(os.name != "posix" or os.geteuid() == 0, "Requer POSIX sem root para chmod 000")
    def test_read_error_chmod_000_blocks_overwrite_until_restored(self) -> None:
        original_cfg = {"ultimo_bolsista": "Joao", "exported_months": ["09/2026"]}
        with IsolatedProfile(initial_config=original_cfg) as profile:
            original_bytes = profile.config_file.read_bytes()
            os.chmod(profile.config_file, 0o000)

            with self.assertLogs("core.services", level="ERROR"):
                cfg = services.load_config()

            self.assertTrue(services.config_escrita_bloqueada())
            self.assertEqual(services.obter_diagnostico_config()["status"], "read_error")

            with self.assertRaises(services.ConfigWriteBlockedError):
                services.save_config(cfg)

            os.chmod(profile.config_file, 0o600)
            self.assertEqual(profile.config_file.read_bytes(), original_bytes)

            services.resetar_estado_config_runtime()
            restored = services.load_config()
            self.assertFalse(services.config_escrita_bloqueada())
            self.assertEqual(restored["ultimo_bolsista"], "Joao")

            restored["ultimo_bolsista"] = "Pedro"
            services.save_config(restored)
            self.assertEqual(profile.config_mode(), 0o600)

    def test_preserve_error_blocks_overwrite_and_cleans_temp(self) -> None:
        token = "SECRET_PRESERVE_TOKEN"
        raw = ('{"sheets_webhook_token": "' + token + '", INVALID').encode("utf-8")
        clock = FakeClock(datetime(2026, 12, 28, 16, 0, 0))

        with IsolatedProfile(initial_config=raw, fake_now=clock) as profile:
            with mock.patch(
                "core.services.os.replace",
                side_effect=OSError(errno.ENOSPC, "No space left on device"),
            ):
                with self.assertLogs("core.services", level="ERROR") as cm:
                    cfg = services.load_config()

            self.assertEqual(cfg, services.DEFAULT_CONFIG)
            self.assertTrue(services.config_escrita_bloqueada())
            self.assertEqual(profile.config_file.read_bytes(), raw)
            self.assertEqual(profile.list_corrupt_backups(), [])
            self.assertEqual(profile.list_temp_files(), [])

            diag = services.obter_diagnostico_config()
            self.assertEqual(diag["status"], "preserve_error")
            self.assertEqual(diag["reason"], "invalid_json")
            self.assertTrue(diag["write_blocked"])
            self.assertNotIn(token, "\n".join(cm.output))
            self.assertNotIn(token, json.dumps(diag))

            with self.assertRaises(services.ConfigWriteBlockedError):
                services.save_config(cfg)
            self.assertEqual(profile.config_file.read_bytes(), raw)

            # Após liberar o disco, nova leitura preserva e recupera
            with self.assertLogs("core.services", level="ERROR"):
                services.load_config()

            self.assertFalse(services.config_escrita_bloqueada())
            backups = profile.list_corrupt_backups()
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_bytes(), raw)
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(backups[0].stat().st_mode), 0o600)
                self.assertEqual(profile.config_mode(), 0o600)

            legit = services.load_config()
            legit["ultimo_bolsista"] = "Beatriz"
            services.save_config(legit)
            self.assertEqual(services.load_config()["ultimo_bolsista"], "Beatriz")

    def test_atomic_write_unique_temp_files_cleanup_and_chmod_0600(self) -> None:
        with IsolatedProfile(initial_config={"ultimo_bolsista": "Inicial"}) as profile:
            if os.name == "posix":
                os.chmod(profile.config_file, 0o644)
                loaded = services.load_config()
                self.assertEqual(loaded["ultimo_bolsista"], "Inicial")
                self.assertEqual(profile.config_mode(), 0o600)

            replace_calls: list[tuple[str, str]] = []
            real_replace = os.replace

            def spy_replace(src, dst):
                replace_calls.append((src, dst))
                return real_replace(src, dst)

            with mock.patch("core.services.os.replace", side_effect=spy_replace):
                services.save_config({"ultimo_bolsista": "Primeiro"})
                services.save_config({"ultimo_bolsista": "Segundo"})

            self.assertEqual(len(replace_calls), 2)
            tmp1, dst1 = replace_calls[0]
            tmp2, dst2 = replace_calls[1]
            self.assertNotEqual(tmp1, tmp2)
            fixed_tmp = f"{services.CONFIG_FILE}.tmp"
            self.assertNotEqual(tmp1, fixed_tmp)
            self.assertNotEqual(tmp2, fixed_tmp)
            self.assertEqual(os.path.dirname(tmp1), str(profile.root))
            self.assertEqual(os.path.dirname(tmp2), str(profile.root))
            self.assertEqual(dst1, os.path.abspath(str(profile.config_file)))
            self.assertEqual(dst2, os.path.abspath(str(profile.config_file)))
            self.assertEqual(profile.list_temp_files(), [])

            before_fail = profile.config_file.read_bytes()
            with mock.patch(
                "core.services.os.replace",
                side_effect=OSError(errno.EIO, "Input/output error"),
            ):
                with self.assertRaises(OSError):
                    services.save_config({"ultimo_bolsista": "Falhou"})

            self.assertEqual(profile.config_file.read_bytes(), before_fail)
            self.assertEqual(profile.list_temp_files(), [])

    def test_legacy_backup_migration_before_defaults_and_unknown_keys(self) -> None:
        # 1. Ausente + ultimo_backup preenchido + chave desconhecida
        with IsolatedProfile(
            initial_config={
                "ultimo_backup": "2026-10-15",
                "chave_desconhecida": {"valor": 42},
                "exported_months": ["09/2026"],
            }
        ):
            cfg = services.load_config()
            self.assertEqual(
                cfg["backups_diarios"],
                {"12": "2026-10-15", "17": "2026-10-15"},
            )
            self.assertEqual(cfg["chave_desconhecida"], {"valor": 42})
            self.assertEqual(cfg["exported_months"], ["09/2026"])

        # 2. Tipo inválido em backups_diarios + ultimo_backup preenchido
        for bad_value in (None, "invalido"):
            with IsolatedProfile(
                initial_config={
                    "ultimo_backup": "2026-10-15",
                    "backups_diarios": bad_value,
                }
            ):
                cfg = services.load_config()
                self.assertEqual(
                    cfg["backups_diarios"],
                    {"12": "2026-10-15", "17": "2026-10-15"},
                )

        # 3. backups_diarios vazio explícito NÃO sobrescreve com ultimo_backup
        with IsolatedProfile(
            initial_config={
                "ultimo_backup": "2026-10-15",
                "backups_diarios": {},
            }
        ):
            cfg = services.load_config()
            self.assertEqual(cfg["backups_diarios"], {})

        # 4. backups_diarios já preenchido é preservado
        with IsolatedProfile(
            initial_config={
                "ultimo_backup": "2026-10-15",
                "backups_diarios": {"12": "2026-10-16"},
            }
        ):
            cfg = services.load_config()
            self.assertEqual(cfg["backups_diarios"], {"12": "2026-10-16"})

        # 5. ultimo_backup vazio + backups_diarios ausente -> {}
        with IsolatedProfile(initial_config={"ultimo_backup": ""}):
            cfg = services.load_config()
            self.assertEqual(cfg["backups_diarios"], {})

    def test_app_controller_switch_mode_handles_blocked_config_write(self) -> None:
        raw = b"{invalid json"
        with IsolatedProfile(initial_config=raw) as profile:
            with mock.patch(
                "core.services.os.replace",
                side_effect=OSError(errno.EACCES, "Permission denied"),
            ):
                with self.assertLogs("core.services", level="ERROR"):
                    services.load_config()

            self.assertTrue(services.config_escrita_bloqueada())

            controller = object.__new__(app.AppController)
            controller.root = mock.Mock()
            controller.root.winfo_children.return_value = []
            controller.current_app = None
            controller.mode = "kiosk"
            controller.config = {}
            controller.setup_kiosk = mock.Mock()
            controller.setup_dashboard = mock.Mock()

            with mock.patch.object(app, "load_config", return_value={"modo_ui": "kiosk"}), \
                 mock.patch.object(app, "save_config", services.save_config), \
                 self.assertLogs("app", level="ERROR") as cm:
                controller.switch_mode("dashboard")

            controller.setup_dashboard.assert_called_once()
            self.assertIn("bloqueada", "\n".join(cm.output).lower())
            self.assertEqual(profile.config_file.read_bytes(), raw)


if __name__ == "__main__":
    unittest.main()
