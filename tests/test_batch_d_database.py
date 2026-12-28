"""Testes unitários e de regressão do Lote D — Migração SQLite e @safe_query (core/database.py)."""

from __future__ import annotations

import sqlite3
import unittest
from unittest import mock

from core import database as db
from tests.harness import IsolatedProfile


def _table_columns(db_path, table: str) -> set[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    finally:
        conn.close()


def _schema_versions(db_path) -> list[int]:
    conn = sqlite3.connect(str(db_path))
    try:
        return [row[0] for row in conn.execute("SELECT version FROM schema_version").fetchall()]
    finally:
        conn.close()


def _indexes(db_path) -> set[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        return {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
    finally:
        conn.close()


def _create_v1_db(db_path, *, include_version_row: bool = True) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        if include_version_row:
            conn.execute("CREATE TABLE schema_version (version INTEGER PRIMARY KEY)")
            conn.execute("INSERT INTO schema_version (version) VALUES (1)")
        conn.execute("CREATE TABLE alunos (matricula TEXT PRIMARY KEY, nome TEXT)")
        conn.execute(
            """CREATE TABLE registros (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                matricula TEXT,
                nome      TEXT,
                data      TEXT,
                entrada   TEXT,
                saida     TEXT,
                maquina   TEXT,
                bolsista  TEXT,
                status    TEXT,
                ignorar   INTEGER DEFAULT 0
            )"""
        )
        conn.execute("CREATE TABLE bolsistas (nome TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO alunos (matricula, nome) VALUES ('123456', 'Ana Silva')")
        conn.execute(
            """INSERT INTO registros
               (matricula, nome, data, entrada, saida, maquina, bolsista, status, ignorar)
               VALUES ('123456', 'Ana Silva', '10/10/2026', '08:00', '09:00', '01', 'Bols', 'FINALIZADO', 1)"""
        )
        conn.execute("INSERT INTO bolsistas (nome) VALUES ('Bols')")
        conn.commit()
    finally:
        conn.close()


class _FaultyCursor(sqlite3.Cursor):
    fail_substring: str | None = None
    fail_message: str = "Falha injetada na migração"

    def execute(self, sql, parameters=()):
        if self.fail_substring and self.fail_substring.lower() in sql.lower():
            raise sqlite3.OperationalError(self.fail_message)
        return super().execute(sql, parameters)


class TestBatchDDatabase(unittest.TestCase):
    def test_fresh_db_creates_schema_indexes_and_crud(self) -> None:
        with IsolatedProfile(init_db=True) as profile:
            self.assertEqual(_schema_versions(profile.db_file), [db.SCHEMA_VERSION])
            for tabela, cols in db._REQUIRED_SCHEMA_COLUMNS.items():
                self.assertTrue(cols.issubset(_table_columns(profile.db_file, tabela)))

            idxs = _indexes(profile.db_file)
            self.assertIn("idx_registros_data", idxs)
            self.assertIn("idx_registros_matricula", idxs)

            db.inserir_aluno("111222", "Aluno Teste")
            db.inserir_aluno("SRV-joao", "João Servidor", tipo="servidor")
            self.assertEqual(db.buscar_aluno("111222"), ("Aluno Teste", "aluno"))
            self.assertEqual(db.buscar_aluno("SRV-joao"), ("João Servidor", "servidor"))

            db.inserir_bolsista("Carlos")
            db.inserir_bolsista("Carlos")
            self.assertEqual(db.buscar_bolsistas(), ["Carlos"])
            db.deletar_bolsista("Carlos")
            self.assertEqual(db.buscar_bolsistas(), [])

    def test_legacy_v1_migrates_preserving_data_and_legacy_flags(self) -> None:
        for with_ver in (True, False):
            with self.subTest(include_version_row=with_ver):
                with IsolatedProfile(init_db=False) as profile:
                    _create_v1_db(profile.db_file, include_version_row=with_ver)

                    db.init_db()

                    self.assertEqual(_schema_versions(profile.db_file), [db.SCHEMA_VERSION])
                    self.assertIn("tipo", _table_columns(profile.db_file, "alunos"))
                    self.assertIn("exportado", _table_columns(profile.db_file, "registros"))
                    self.assertEqual(db.buscar_aluno("123456"), ("Ana Silva", "aluno"))

                    conn = sqlite3.connect(str(profile.db_file))
                    try:
                        row = conn.execute(
                            "SELECT matricula, ignorar, exportado FROM registros"
                        ).fetchone()
                    finally:
                        conn.close()
                    self.assertEqual(row, ("123456", 1, 0))

                    db.inserir_aluno("SRV-maria", "Maria", tipo="servidor")
                    self.assertEqual(db.buscar_aluno("SRV-maria"), ("Maria", "servidor"))

    def test_legacy_v2_migrates_preserving_servidor_and_ignorar(self) -> None:
        with IsolatedProfile(init_db=False) as profile:
            conn = sqlite3.connect(str(profile.db_file))
            try:
                conn.execute("CREATE TABLE schema_version (version INTEGER PRIMARY KEY)")
                conn.execute("INSERT INTO schema_version (version) VALUES (2)")
                conn.execute(
                    "CREATE TABLE alunos (matricula TEXT PRIMARY KEY, nome TEXT, tipo TEXT DEFAULT 'aluno')"
                )
                conn.execute(
                    """CREATE TABLE registros (
                        id        INTEGER PRIMARY KEY AUTOINCREMENT,
                        matricula TEXT,
                        nome      TEXT,
                        data      TEXT,
                        entrada   TEXT,
                        saida     TEXT,
                        maquina   TEXT,
                        bolsista  TEXT,
                        status    TEXT,
                        ignorar   INTEGER DEFAULT 0
                    )"""
                )
                conn.execute("CREATE TABLE bolsistas (nome TEXT PRIMARY KEY)")
                conn.execute(
                    "INSERT INTO alunos (matricula, nome, tipo) VALUES ('SRV-ana', 'Ana', 'servidor')"
                )
                conn.execute(
                    """INSERT INTO registros
                       (matricula, nome, data, entrada, saida, maquina, bolsista, status, ignorar)
                       VALUES ('SRV-ana', 'Ana', '11/10/2026', '10:00', '11:00', '02', 'Bols', 'FINALIZADO', 1)"""
                )
                conn.commit()
            finally:
                conn.close()

            db.init_db()

            self.assertEqual(_schema_versions(profile.db_file), [db.SCHEMA_VERSION])
            self.assertEqual(db.buscar_aluno("SRV-ana"), ("Ana", "servidor"))
            conn = sqlite3.connect(str(profile.db_file))
            try:
                row = conn.execute("SELECT ignorar, exportado FROM registros").fetchone()
            finally:
                conn.close()
            self.assertEqual(row, (1, 0))

    def test_incomplete_v3_repairs_missing_columns(self) -> None:
        cases = (
            ("missing_tipo", False, True),
            ("missing_exportado", True, False),
            ("missing_both", False, False),
        )
        for name, has_tipo, has_exportado in cases:
            with self.subTest(case=name):
                with IsolatedProfile(init_db=False) as profile:
                    conn = sqlite3.connect(str(profile.db_file))
                    try:
                        conn.execute("CREATE TABLE schema_version (version INTEGER PRIMARY KEY)")
                        conn.execute("INSERT INTO schema_version (version) VALUES (3)")
                        alunos_cols = "matricula TEXT PRIMARY KEY, nome TEXT" + (
                            ", tipo TEXT DEFAULT 'aluno'" if has_tipo else ""
                        )
                        reg_cols = (
                            "id INTEGER PRIMARY KEY AUTOINCREMENT, matricula TEXT, nome TEXT, "
                            "data TEXT, entrada TEXT, saida TEXT, maquina TEXT, bolsista TEXT, "
                            "status TEXT, ignorar INTEGER DEFAULT 0"
                            + (", exportado INTEGER DEFAULT 0" if has_exportado else "")
                        )
                        conn.execute(f"CREATE TABLE alunos ({alunos_cols})")
                        conn.execute(f"CREATE TABLE registros ({reg_cols})")
                        conn.execute("CREATE TABLE bolsistas (nome TEXT PRIMARY KEY)")
                        conn.execute("INSERT INTO alunos (matricula, nome) VALUES ('654321', 'Beto')")
                        if has_exportado:
                            conn.execute(
                                """INSERT INTO registros
                                   (matricula, nome, data, entrada, saida, maquina, bolsista, status, ignorar, exportado)
                                   VALUES ('654321', 'Beto', '12/10/2026', '08:00', '09:00', '03', 'B', 'FINALIZADO', 1, 1)"""
                            )
                        else:
                            conn.execute(
                                """INSERT INTO registros
                                   (matricula, nome, data, entrada, saida, maquina, bolsista, status, ignorar)
                                   VALUES ('654321', 'Beto', '12/10/2026', '08:00', '09:00', '03', 'B', 'FINALIZADO', 1)"""
                            )
                        conn.commit()
                    finally:
                        conn.close()

                    db.init_db()

                    self.assertEqual(_schema_versions(profile.db_file), [db.SCHEMA_VERSION])
                    self.assertIn("tipo", _table_columns(profile.db_file, "alunos"))
                    self.assertIn("exportado", _table_columns(profile.db_file, "registros"))
                    self.assertEqual(db.buscar_aluno("654321"), ("Beto", "aluno"))

                    conn = sqlite3.connect(str(profile.db_file))
                    try:
                        ignorar, exportado = conn.execute(
                            "SELECT ignorar, exportado FROM registros"
                        ).fetchone()
                    finally:
                        conn.close()
                    self.assertEqual(ignorar, 1)
                    self.assertEqual(exportado, 1 if has_exportado else 0)

    def test_partial_legacy_db_adds_missing_tables_and_columns(self) -> None:
        with IsolatedProfile(init_db=False) as profile:
            conn = sqlite3.connect(str(profile.db_file))
            try:
                conn.execute("CREATE TABLE alunos (matricula TEXT PRIMARY KEY, nome TEXT)")
                conn.execute(
                    """CREATE TABLE registros (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        matricula TEXT, nome TEXT, data TEXT, entrada TEXT,
                        saida TEXT, maquina TEXT, bolsista TEXT, status TEXT
                    )"""
                )
                conn.commit()
            finally:
                conn.close()

            db.init_db()

            self.assertEqual(_schema_versions(profile.db_file), [db.SCHEMA_VERSION])
            for tabela, cols in db._REQUIRED_SCHEMA_COLUMNS.items():
                self.assertTrue(cols.issubset(_table_columns(profile.db_file, tabela)))

    def test_transactional_rollback_on_mid_migration_failure_and_retry(self) -> None:
        real_connect = sqlite3.connect

        for label, fail_sql in (
            ("fail_second_alter", "ALTER TABLE registros ADD COLUMN exportado"),
            ("fail_schema_version_insert", "INSERT INTO schema_version"),
        ):
            with self.subTest(case=label):
                with IsolatedProfile(init_db=False) as profile:
                    _create_v1_db(profile.db_file, include_version_row=True)

                    class FaultyConn(sqlite3.Connection):
                        def cursor(self, factory=None):
                            cls = type(
                                "_InjectedCursor",
                                (_FaultyCursor,),
                                {"fail_substring": fail_sql},
                            )
                            return super().cursor(cls)

                    def failing_connect(path, *args, **kwargs):
                        kwargs["factory"] = FaultyConn
                        return real_connect(path, *args, **kwargs)

                    with mock.patch("core.database.sqlite3.connect", side_effect=failing_connect):
                        with self.assertLogs("core.database", level="ERROR"):
                            with self.assertRaises(sqlite3.OperationalError):
                                db.init_db()

                    # Rollback real confirmado após reabrir o arquivo SQLite
                    self.assertNotIn("tipo", _table_columns(profile.db_file, "alunos"))
                    self.assertNotIn("exportado", _table_columns(profile.db_file, "registros"))
                    self.assertEqual(_schema_versions(profile.db_file), [1])

                    conn = sqlite3.connect(str(profile.db_file))
                    try:
                        count_regs = conn.execute("SELECT COUNT(*) FROM registros").fetchone()[0]
                    finally:
                        conn.close()
                    self.assertEqual(count_regs, 1)

                    # Retentativa idempotente conclui sem duplicação
                    db.init_db()
                    self.assertEqual(_schema_versions(profile.db_file), [db.SCHEMA_VERSION])
                    self.assertIn("tipo", _table_columns(profile.db_file, "alunos"))
                    self.assertIn("exportado", _table_columns(profile.db_file, "registros"))
                    conn = sqlite3.connect(str(profile.db_file))
                    try:
                        count_regs = conn.execute("SELECT COUNT(*) FROM registros").fetchone()[0]
                    finally:
                        conn.close()
                    self.assertEqual(count_regs, 1)

    def test_simulated_cursor_never_advances_version_on_alter_error_or_noop(self) -> None:
        class _SimCursor:
            def __init__(self, *, raise_on_alter: bool) -> None:
                self.raise_on_alter = raise_on_alter
                self.writes: list[str] = []
                self._last_rows: list[tuple] = []

            def execute(self, sql, params=()):
                s = sql.strip()
                if s.startswith("SELECT version FROM schema_version"):
                    self._last_rows = [(1,)]
                elif s.startswith("PRAGMA table_info(alunos)"):
                    self._last_rows = [(0, "matricula"), (1, "nome")]
                elif s.startswith("PRAGMA table_info(registros)"):
                    self._last_rows = [(0, "id"), (1, "ignorar")]
                elif s.startswith("ALTER TABLE"):
                    if self.raise_on_alter:
                        raise sqlite3.OperationalError("simulated ALTER failure")
                    # silent no-op: coluna continua ausente no próximo PRAGMA
                    self._last_rows = []
                else:
                    self.writes.append(s)
                    self._last_rows = []
                return self

            def fetchall(self):
                return list(self._last_rows)

        for raise_on_alter in (True, False):
            with self.subTest(raise_on_alter=raise_on_alter):
                cur = _SimCursor(raise_on_alter=raise_on_alter)
                with self.assertRaises(sqlite3.OperationalError):
                    db._migrar_schema(cur)
                self.assertFalse(
                    any("schema_version" in w for w in cur.writes),
                    f"schema_version foi alterado indevidamente: {cur.writes}",
                )

    def test_corrupt_db_file_fails_visibly(self) -> None:
        with IsolatedProfile(init_db=False) as profile:
            profile.db_file.write_bytes(b"not a valid sqlite database file")
            with self.assertLogs("core.database", level="ERROR"):
                with self.assertRaises(sqlite3.DatabaseError):
                    db.init_db()

    def test_explicit_column_inserts_survive_reordered_schema(self) -> None:
        with IsolatedProfile(init_db=False) as profile:
            conn = sqlite3.connect(str(profile.db_file))
            try:
                conn.execute("CREATE TABLE schema_version (version INTEGER PRIMARY KEY)")
                conn.execute("INSERT INTO schema_version (version) VALUES (3)")
                conn.execute(
                    """CREATE TABLE alunos (
                        nome      TEXT,
                        tipo      TEXT DEFAULT 'aluno',
                        matricula TEXT PRIMARY KEY
                    )"""
                )
                conn.execute(
                    """CREATE TABLE registros (
                        id        INTEGER PRIMARY KEY AUTOINCREMENT,
                        matricula TEXT, nome TEXT, data TEXT, entrada TEXT,
                        saida TEXT, maquina TEXT, bolsista TEXT, status TEXT,
                        ignorar INTEGER DEFAULT 0, exportado INTEGER DEFAULT 0
                    )"""
                )
                conn.execute(
                    "CREATE TABLE bolsistas (ativo INTEGER DEFAULT 1, nome TEXT PRIMARY KEY)"
                )
                conn.commit()
            finally:
                conn.close()

            db.init_db()
            db.inserir_aluno("222333", "Aluno Reordenado")
            db.inserir_aluno("SRV-pedro", "Pedro Servidor", tipo="servidor")
            self.assertEqual(db.buscar_aluno("222333"), ("Aluno Reordenado", "aluno"))
            self.assertEqual(db.buscar_aluno("SRV-pedro"), ("Pedro Servidor", "servidor"))

            db.inserir_bolsista("Sofia")
            self.assertEqual(db.buscar_bolsistas(), ["Sofia"])

    def test_safe_query_deepcopies_default_and_propagates_init_failure(self) -> None:
        with IsolatedProfile(init_db=False) as profile:
            with self.assertLogs("core.database", level="ERROR"):
                r1 = db.buscar_todos_alunos()
            self.assertEqual(r1, [])
            r1.append(("mutado", "mutado", "aluno"))

            # Derruba novamente a tabela para forçar segundo auto-healing
            conn = sqlite3.connect(str(profile.db_file))
            try:
                conn.execute("DROP TABLE alunos")
                conn.commit()
            finally:
                conn.close()

            with self.assertLogs("core.database", level="ERROR"):
                r2 = db.buscar_todos_alunos()
            self.assertEqual(r2, [])
            self.assertIsNot(r1, r2)

            # Testa default composto mutável (([], "")) em buscar_export_ontem
            conn = sqlite3.connect(str(profile.db_file))
            try:
                conn.execute("DROP TABLE registros")
                conn.commit()
            finally:
                conn.close()

            with self.assertLogs("core.database", level="ERROR"):
                dados1, _ = db.buscar_export_ontem()
            self.assertEqual(dados1, [])
            dados1.append(("mutado",))

            conn = sqlite3.connect(str(profile.db_file))
            try:
                conn.execute("DROP TABLE registros")
                conn.commit()
            finally:
                conn.close()

            with self.assertLogs("core.database", level="ERROR"):
                dados2, _ = db.buscar_export_ontem()
            self.assertEqual(dados2, [])
            self.assertIsNot(dados1, dados2)

            # Se init_db falhar durante o auto-healing, exceção deve propagar visivelmente
            conn = sqlite3.connect(str(profile.db_file))
            try:
                conn.execute("DROP TABLE alunos")
                conn.commit()
            finally:
                conn.close()

            with mock.patch("core.database.init_db", side_effect=RuntimeError("init failed")):
                with self.assertLogs("core.database", level="ERROR"):
                    with self.assertRaisesRegex(RuntimeError, "init failed"):
                        db.buscar_todos_alunos()


if __name__ == "__main__":
    unittest.main()
