"""Testes unitários e de regressão do Lote E3 — Backups locais seguros (core/services.py)."""

from __future__ import annotations

import errno
import os
import re
import shutil
import sqlite3
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from core import database as db
from core import services
from tests.harness import FakeClock, IsolatedProfile

MANAGED_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{4}(_\d{2})?$")


def _seed_managed_backup(backups_dir: Path, name: str, mtime: float) -> Path:
    d = backups_dir / name
    d.mkdir(parents=True, exist_ok=True)
    db_path = d / "lab.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT)")
        conn.execute("INSERT INTO meta (k) VALUES (?)", (name,))
        conn.commit()
    finally:
        conn.close()
    os.utime(db_path, (mtime, mtime))
    os.utime(d, (mtime, mtime))
    return d


class TestBatchE3Backups(unittest.TestCase):
    def setUp(self) -> None:
        services.resetar_estado_backup_runtime()

    def tearDown(self) -> None:
        services.resetar_estado_backup_runtime()

    def test_scheduled_12h_and_17h_progression(self) -> None:
        clock = FakeClock(datetime(2026, 12, 28, 11, 59, 0))
        with IsolatedProfile(initial_config={}, init_db=True, fake_now=clock) as profile:
            cfg = services.load_config()
            self.assertEqual(services.verificar_e_executar_backups(cfg), [])
            self.assertEqual(list(profile.backups_dir.iterdir()), [])

            clock.set(datetime(2026, 12, 28, 12, 0, 0))
            self.assertEqual(services.verificar_e_executar_backups(cfg), ["12"])
            self.assertTrue((profile.backups_dir / "2026-12-28_1200" / "lab.db").is_file())
            self.assertEqual(cfg["backups_diarios"], {"12": "2026-12-28"})

            clock.set(datetime(2026, 12, 28, 12, 1, 0))
            self.assertEqual(services.verificar_e_executar_backups(cfg), [])
            self.assertEqual(len(list(profile.backups_dir.iterdir())), 1)

            clock.set(datetime(2026, 12, 28, 17, 0, 0))
            self.assertEqual(services.verificar_e_executar_backups(cfg), ["17"])
            self.assertTrue((profile.backups_dir / "2026-12-28_1700" / "lab.db").is_file())
            self.assertEqual(
                cfg["backups_diarios"],
                {"12": "2026-12-28", "17": "2026-12-28"},
            )

            clock.set(datetime(2026, 12, 28, 17, 5, 0))
            self.assertEqual(services.verificar_e_executar_backups(cfg), [])
            self.assertEqual(len(list(profile.backups_dir.iterdir())), 2)

    def test_late_single_backup_after_17h_marks_both_slots(self) -> None:
        clock = FakeClock(datetime(2026, 12, 28, 17, 30, 0))
        with IsolatedProfile(initial_config={}, init_db=True, fake_now=clock) as profile:
            cfg = services.load_config()
            executados = services.verificar_e_executar_backups(cfg)
            self.assertEqual(executados, ["12", "17"])
            folders = sorted(p.name for p in profile.backups_dir.iterdir())
            self.assertEqual(folders, ["2026-12-28_1730"])
            self.assertEqual(
                services.load_config()["backups_diarios"],
                {"12": "2026-12-28", "17": "2026-12-28"},
            )

            clock.set(datetime(2026, 12, 28, 17, 31, 0))
            self.assertEqual(services.verificar_e_executar_backups(cfg), [])
            self.assertEqual(len(list(profile.backups_dir.iterdir())), 1)

    def test_legacy_ultimo_backup_vs_absent_vs_explicit_empty(self) -> None:
        clock = FakeClock(datetime(2026, 12, 28, 18, 0, 0))

        # 1. Config legada carregada via load_config() migra ambos os slots
        with IsolatedProfile(
            initial_config={"ultimo_backup": "2026-12-28"},
            init_db=True,
            fake_now=clock,
        ) as profile:
            cfg = services.load_config()
            self.assertEqual(
                cfg["backups_diarios"],
                {"12": "2026-12-28", "17": "2026-12-28"},
            )
            self.assertEqual(services.verificar_e_executar_backups(cfg), [])
            self.assertEqual(list(profile.backups_dir.iterdir()), [])

            clock.set(datetime(2026, 12, 29, 12, 0, 0))
            self.assertEqual(services.verificar_e_executar_backups(cfg), ["12"])
            self.assertTrue((profile.backups_dir / "2026-12-29_1200" / "lab.db").is_file())

        # 2. Dict com backups_diarios ausente + ultimo_backup de hoje -> pula hoje
        clock.set(datetime(2026, 12, 28, 18, 0, 0))
        with IsolatedProfile(initial_config={}, init_db=True, fake_now=clock) as profile:
            cfg_absent = {"ultimo_backup": "2026-12-28"}
            self.assertEqual(services.verificar_e_executar_backups(cfg_absent), [])
            self.assertEqual(list(profile.backups_dir.iterdir()), [])

        # 3. backups_diarios vazio explícito ({}) NÃO herda ultimo_backup -> executa hoje
        with IsolatedProfile(
            initial_config={"ultimo_backup": "2026-12-28", "backups_diarios": {}},
            init_db=True,
            fake_now=clock,
        ) as profile:
            cfg_empty = services.load_config()
            self.assertEqual(cfg_empty["backups_diarios"], {})
            self.assertEqual(services.verificar_e_executar_backups(cfg_empty), ["12", "17"])
            self.assertEqual(len(list(profile.backups_dir.iterdir())), 1)

    def test_manual_backups_same_minute_and_second_disambiguate(self) -> None:
        clock = FakeClock(datetime(2026, 12, 28, 14, 20, 5))
        with IsolatedProfile(initial_config={}, init_db=True, fake_now=clock) as profile:
            services.executar_backup_diario()
            services.executar_backup_diario()
            services.executar_backup_diario()

            folders = sorted(p.name for p in profile.backups_dir.iterdir())
            self.assertEqual(
                folders,
                ["2026-12-28_1420", "2026-12-28_1420_01", "2026-12-28_1420_05"],
            )
            for name in folders:
                self.assertRegex(name, MANAGED_RE)
                self.assertTrue((profile.backups_dir / name / "lab.db").is_file())

    def test_keep_5_only_rotates_managed_backups_preserving_operator_and_ambiguous(self) -> None:
        clock = FakeClock(datetime(2026, 12, 28, 12, 0, 0))
        with IsolatedProfile(initial_config={}, init_db=True, fake_now=clock) as profile:
            bdir = profile.backups_dir
            base_mtime = 1766200000.0
            for idx, day in enumerate((20, 21, 22, 23, 24)):
                _seed_managed_backup(bdir, f"2026-12-{day}_1200", base_mtime + idx * 100)

            # Pastas do operador e ambíguas (mais antigas que as geridas)
            op_dir = bdir / "manual_antes_update"
            op_dir.mkdir()
            (op_dir / "lab.db").write_bytes(b"op")
            os.utime(op_dir, (base_mtime - 5000, base_mtime - 5000))

            op_suffix_dir = bdir / "2026-12-19_1200_manual"
            op_suffix_dir.mkdir()
            (op_suffix_dir / "lab.db").write_bytes(b"op2")
            os.utime(op_suffix_dir, (base_mtime - 4000, base_mtime - 4000))

            ambig_extra = bdir / "2026-12-18_1200"
            ambig_extra.mkdir()
            (ambig_extra / "lab.db").write_bytes(b"amb")
            (ambig_extra / "notas.txt").write_text("preservar", encoding="utf-8")
            os.utime(ambig_extra, (base_mtime - 3000, base_mtime - 3000))

            ambig_empty = bdir / "2026-12-17_1200"
            ambig_empty.mkdir()
            os.utime(ambig_empty, (base_mtime - 2000, base_mtime - 2000))

            readme = bdir / "README.txt"
            readme.write_text("arquivo solto", encoding="utf-8")

            services.executar_backup_diario(max_backups=5)

            self.assertFalse((bdir / "2026-12-20_1200").exists())
            for day in (21, 22, 23, 24):
                self.assertTrue((bdir / f"2026-12-{day}_1200").exists())
            self.assertTrue((bdir / "2026-12-28_1200" / "lab.db").is_file())

            # Pastas do operador, ambíguas e arquivo solto preservados intactos
            self.assertTrue(op_dir.is_dir())
            self.assertTrue(op_suffix_dir.is_dir())
            self.assertTrue((ambig_extra / "notas.txt").is_file())
            self.assertTrue(ambig_empty.is_dir())
            self.assertTrue(readme.is_file())

    def test_rotation_failure_preserves_ready_copy_and_prevents_spam(self) -> None:
        clock = FakeClock(datetime(2026, 12, 28, 12, 0, 0))
        with IsolatedProfile(initial_config={}, init_db=True, fake_now=clock) as profile:
            base_mtime = 1766200000.0
            for idx, day in enumerate((20, 21, 22, 23, 24)):
                _seed_managed_backup(
                    profile.backups_dir,
                    f"2026-12-{day}_1200",
                    base_mtime + idx * 100,
                )

            with mock.patch(
                "core.services.shutil.rmtree",
                side_effect=PermissionError(errno.EACCES, "denied"),
            ):
                with self.assertLogs("core.services", level="ERROR"):
                    msg = services.executar_backup_diario(max_backups=5)

            self.assertIn("pendência", msg.lower())
            self.assertTrue((profile.backups_dir / "2026-12-28_1200" / "lab.db").is_file())
            st = services.obter_ultimo_status_backup()
            self.assertTrue(st["copia_concluida"])
            self.assertTrue(st["rotacao_pendente"])

            # Dentro de verificar_e_executar_backups também não gera cópia extra no tick seguinte
            clock.set(datetime(2026, 12, 28, 17, 0, 0))
            cfg = services.load_config()
            with mock.patch(
                "core.services.shutil.rmtree",
                side_effect=PermissionError(errno.EACCES, "denied"),
            ):
                with self.assertLogs("core.services", level="ERROR"):
                    exec_slots = services.verificar_e_executar_backups(cfg)

            self.assertEqual(exec_slots, ["12", "17"])
            self.assertTrue((profile.backups_dir / "2026-12-28_1700" / "lab.db").is_file())
            self.assertEqual(
                cfg["backups_diarios"],
                {"12": "2026-12-28", "17": "2026-12-28"},
            )
            clock.set(datetime(2026, 12, 28, 17, 1, 0))
            self.assertEqual(services.verificar_e_executar_backups(cfg), [])

    def test_save_config_failure_does_not_spam_copies_and_reconciles_after_restart(self) -> None:
        clock = FakeClock(datetime(2026, 12, 28, 12, 0, 0))
        with IsolatedProfile(initial_config={}, init_db=True, fake_now=clock) as profile:
            cfg = services.load_config()

            with mock.patch(
                "core.services.save_config",
                side_effect=services.ConfigWriteBlockedError("bloqueado"),
            ):
                with self.assertLogs("core.services", level="ERROR"):
                    self.assertEqual(services.verificar_e_executar_backups(cfg), [])

                folders_after_t1 = sorted(p.name for p in profile.backups_dir.iterdir())
                self.assertEqual(folders_after_t1, ["2026-12-28_1200"])
                st1 = services.obter_ultimo_status_backup()
                self.assertTrue(st1["copia_concluida"])
                self.assertTrue(st1["marcador_pendente"])
                self.assertEqual(st1["slots_pendentes"], ["12"])

                # Segundo tick ainda bloqueado: não gera nova cópia
                clock.set(datetime(2026, 12, 28, 12, 1, 0))
                with self.assertLogs("core.services", level="ERROR"):
                    self.assertEqual(services.verificar_e_executar_backups(cfg), [])
                self.assertEqual(len(list(profile.backups_dir.iterdir())), 1)

            # Simula reinício com marcador ainda ausente em disco e save_config desbloqueado
            services.resetar_estado_backup_runtime()
            cfg_restarted = services.load_config()
            self.assertNotIn("12", cfg_restarted["backups_diarios"])

            clock.set(datetime(2026, 12, 28, 12, 5, 0))
            self.assertEqual(services.verificar_e_executar_backups(cfg_restarted), [])
            self.assertEqual(len(list(profile.backups_dir.iterdir())), 1)
            self.assertEqual(
                services.load_config()["backups_diarios"],
                {"12": "2026-12-28"},
            )
            st3 = services.obter_ultimo_status_backup()
            self.assertFalse(st3["marcador_pendente"])
            self.assertEqual(st3["slots_marcados"], ["12"])

            # Ao chegar 17h, gera normalmente o backup do slot '17'
            clock.set(datetime(2026, 12, 28, 17, 0, 0))
            self.assertEqual(services.verificar_e_executar_backups(cfg_restarted), ["17"])
            self.assertEqual(
                sorted(p.name for p in profile.backups_dir.iterdir()),
                ["2026-12-28_1200", "2026-12-28_1700"],
            )

    def test_missing_source_db_reports_error_without_false_success(self) -> None:
        clock = FakeClock(datetime(2026, 12, 28, 12, 0, 0))
        with IsolatedProfile(initial_config={}, init_db=False, fake_now=clock) as profile:
            self.assertFalse(profile.db_file.exists())

            with self.assertLogs("core.services", level="ERROR"):
                with self.assertRaises(FileNotFoundError):
                    services.executar_backup_diario()

            st = services.obter_ultimo_status_backup()
            self.assertFalse(st["copia_concluida"])
            self.assertTrue(st["origem_ausente"])
            self.assertFalse(profile.backups_dir.exists() and list(profile.backups_dir.iterdir()))

            cfg = services.load_config()
            with self.assertLogs("core.services", level="ERROR"):
                self.assertEqual(services.verificar_e_executar_backups(cfg), [])
            self.assertEqual(cfg["backups_diarios"], {})
            self.assertEqual(services.load_config()["backups_diarios"], {})

    def test_restore_backup_passes_integrity_check_and_preserves_rows(self) -> None:
        clock = FakeClock(datetime(2026, 12, 28, 12, 0, 0))
        with IsolatedProfile(initial_config={}, init_db=True, fake_now=clock) as profile:
            db.inserir_aluno("123456", "Ana Silva", tipo="aluno")
            db.inserir_aluno("SRV-joao", "João Servidor", tipo="servidor")
            db.inserir_bolsista("Carlos")
            db.inserir_registro("123456", "Ana Silva", "28/12/2026", "08:00", "01", "Carlos")

            services.executar_backup_diario()
            backup_db = profile.backups_dir / "2026-12-28_1200" / "lab.db"
            self.assertTrue(backup_db.is_file())

            restore_dir = profile.root / "restored"
            restore_dir.mkdir()
            restored_db = restore_dir / "lab.db"
            shutil.copy2(backup_db, restored_db)

            conn = sqlite3.connect(str(restored_db))
            try:
                self.assertEqual(conn.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                self.assertEqual(
                    conn.execute("SELECT matricula, nome, tipo FROM alunos ORDER BY matricula").fetchall(),
                    [("123456", "Ana Silva", "aluno"), ("SRV-joao", "João Servidor", "servidor")],
                )
                self.assertEqual(
                    conn.execute("SELECT nome FROM bolsistas").fetchall(),
                    [("Carlos",)],
                )
                self.assertEqual(
                    conn.execute("SELECT matricula, maquina, bolsista, status FROM registros").fetchall(),
                    [("123456", "01", "Carlos", "ATIVO")],
                )
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
