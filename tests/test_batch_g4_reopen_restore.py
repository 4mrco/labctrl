"""Testes de regressão do Lote G4 — reabertura e restituição fiel do histórico.

Todos os testes operam exclusivamente dentro de ``IsolatedProfile`` (com ``FakeClock``)
e validam persistência externa reabrindo ``lab.db`` com ``sqlite3.connect`` novo e
relendo ``config.json`` direto do disco. ``ui.kiosk`` nunca é importado no topo do
módulo porque executa ``load_config()`` em tempo de importação.
"""

from __future__ import annotations

import json
import sqlite3
import tkinter as tk
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from tests.harness import FakeClock, IsolatedProfile


def _read_disk_config(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _read_full_row(db_path: Path, rid: int) -> tuple | None:
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(
            "SELECT id, matricula, nome, data, entrada, saida, maquina, "
            "bolsista, status, ignorar, exportado "
            "FROM registros WHERE id=?",
            (rid,),
        ).fetchone()
    finally:
        conn.close()


def _read_all_rows(db_path: Path) -> dict[int, tuple]:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT id, matricula, nome, data, entrada, saida, maquina, "
            "bolsista, status, ignorar, exportado "
            "FROM registros ORDER BY id"
        ).fetchall()
    finally:
        conn.close()
    return {r[0]: r for r in rows}


def _read_aluno(db_path: Path, matricula: str) -> tuple | None:
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(
            "SELECT matricula, nome, tipo FROM alunos WHERE matricula=?",
            (matricula,),
        ).fetchone()
    finally:
        conn.close()


def _insert_full_row(
    db_path: Path,
    *,
    rid: int | None = None,
    matricula: str | None,
    nome: str,
    data: str,
    entrada: str,
    saida: str | None,
    maquina: str,
    bolsista: str = "Ana",
    status: str = "FINALIZADO",
    ignorar: int = 0,
    exportado: int = 0,
) -> int:
    conn = sqlite3.connect(str(db_path))
    try:
        if rid is not None:
            cur = conn.execute(
                """INSERT INTO registros
                   (id, matricula, nome, data, entrada, saida, maquina,
                    bolsista, status, ignorar, exportado)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    rid,
                    matricula,
                    nome,
                    data,
                    entrada,
                    saida,
                    maquina,
                    bolsista,
                    status,
                    ignorar,
                    exportado,
                ),
            )
        else:
            cur = conn.execute(
                """INSERT INTO registros
                   (matricula, nome, data, entrada, saida, maquina,
                    bolsista, status, ignorar, exportado)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    matricula,
                    nome,
                    data,
                    entrada,
                    saida,
                    maquina,
                    bolsista,
                    status,
                    ignorar,
                    exportado,
                ),
            )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


class _FailingSqlConn:
    """Wrapper de conexão SQLite que falha quando o SQL contém um trecho alvo."""

    def __init__(self, real_conn: sqlite3.Connection, needle: str, message: str) -> None:
        self._conn = real_conn
        self._needle = needle.lower()
        self._message = message

    def execute(self, sql: str, params=()):
        if self._needle in sql.lower():
            raise sqlite3.OperationalError(self._message)
        return self._conn.execute(sql, params)

    def __getattr__(self, name: str):
        return getattr(self._conn, name)


def _find_form_widgets(win: tk.Toplevel) -> tuple[dict[str, tk.Entry], tk.Button]:
    """Localiza os Entry por rótulo e o botão 'Salvar' dentro de abrir_form_edicao()."""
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
        raise AssertionError("Botão 'Salvar' não encontrado no diálogo de edição.")

    entries = {
        labels_by_row[row]: entry
        for row, entry in entries_by_row.items()
        if row in labels_by_row
    }
    return entries, btn_salvar


class TestBatchG4ReopenRestore(unittest.TestCase):
    def _base_config(self) -> dict:
        return {
            "ultimo_bolsista": "Ana",
            "orfaos_sem_saida": [],
            "backups_diarios": {"12": "2026-12-28", "17": "2026-12-28"},
            "exported_months": [],
            "sheets_enabled": False,
        }

    def _get_domain_exceptions(self):
        from core import services

        reab_err = getattr(services, "ReaberturaBloqueadaError", None)
        rest_err = getattr(services, "RestauracaoConflitoError", None)
        return reab_err, rest_err

    def test_atomic_capture_and_delete_rolls_back_on_intermediate_failure(self) -> None:
        from core import database as db
        from core import services

        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))
        with IsolatedProfile(
            initial_config=self._base_config(),
            init_db=True,
            fake_now=clock,
        ) as prof:
            rid = _insert_full_row(
                prof.db_file,
                matricula=None,
                nome="Visitante Legado",
                data="5/2/2026",
                entrada="08:15",
                saida="10:45",
                maquina="ML-3",
                bolsista="Ana",
                status="FINALIZADO",
                ignorar=1,
                exportado=1,
            )
            before = _read_full_row(prof.db_file, rid)
            self.assertIsNotNone(before)

            real_connect = sqlite3.connect

            def failing_connect(*args, **kwargs):
                return _FailingSqlConn(
                    real_connect(*args, **kwargs),
                    "delete from registros",
                    "simulated delete failure",
                )

            with mock.patch.object(db.sqlite3, "connect", side_effect=failing_connect):
                with self.assertRaises(sqlite3.OperationalError):
                    services.remover_registro(rid)

            after = _read_full_row(prof.db_file, rid)
            self.assertEqual(after, before)

            # Verifica também que a captura/exclusão não usa conexões separadas.
            self.assertTrue(
                hasattr(db, "capturar_e_deletar_registro"),
                "core.database.capturar_e_deletar_registro deve existir para captura+exclusão atômica.",
            )

    def test_snapshot_capture_and_restore_preserves_all_11_fields_and_legacy_values(self) -> None:
        from core import services

        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))
        with IsolatedProfile(
            initial_config=self._base_config(),
            init_db=True,
            fake_now=clock,
        ) as prof:
            rid_visitante = _insert_full_row(
                prof.db_file,
                matricula=None,
                nome="Visitante ML",
                data="5/2/2026",
                entrada="09:00",
                saida="11:30",
                maquina="ML-4",
                bolsista="Ana",
                status="FINALIZADO",
                ignorar=1,
                exportado=1,
            )
            rid_orfao = _insert_full_row(
                prof.db_file,
                matricula="123456",
                nome="Aluno Orfao",
                data="27/12/2026",
                entrada="14:00",
                saida=None,
                maquina="02",
                bolsista="Bia",
                status="FINALIZADO",
                ignorar=2,
                exportado=3,
            )
            rid_ativo = _insert_full_row(
                prof.db_file,
                matricula="654321",
                nome="Aluna Ativa",
                data="28/12/2026",
                entrada="08:00",
                saida=None,
                maquina="ML-2",
                bolsista="Ana",
                status="ATIVO",
                ignorar=1,
                exportado=0,
            )
            # Registro com ID maior para garantir restauração pelo ID original.
            _insert_full_row(
                prof.db_file,
                matricula="999999",
                nome="Ancora ID",
                data="28/12/2026",
                entrada="09:30",
                saida="10:00",
                maquina="05",
                bolsista="Ana",
                status="FINALIZADO",
                ignorar=0,
                exportado=0,
            )

            for rid in (rid_visitante, rid_orfao, rid_ativo):
                before = _read_full_row(prof.db_file, rid)
                self.assertIsNotNone(before)

                snap = services.remover_registro(rid)
                self.assertIsNone(_read_full_row(prof.db_file, rid))

                services.reverter_acao(snap)
                after = _read_full_row(prof.db_file, rid)
                self.assertEqual(
                    after,
                    before,
                    f"Snapshot/restauração não preservou todas as 11 colunas do registro #{rid}",
                )

    def test_restore_handles_intermediate_failure_occupied_id_and_repeated_request(self) -> None:
        from core import database as db
        from core import services

        clock = FakeClock(datetime(2026, 12, 28, 10, 0, 0))
        with IsolatedProfile(
            initial_config=self._base_config(),
            init_db=True,
            fake_now=clock,
        ) as prof:
            reab_err, rest_err = self._get_domain_exceptions()
            self.assertIsNotNone(reab_err, "ReaberturaBloqueadaError ausente em core.services.")
            self.assertIsNotNone(rest_err, "RestauracaoConflitoError ausente em core.services.")

            # 1) Falha intermediária no INSERT seguida de retentativa limpa.
            rid = _insert_full_row(
                prof.db_file,
                matricula="123456",
                nome="Aluno Retry",
                data="28/12/2026",
                entrada="08:00",
                saida=None,
                maquina="ML-1",
                bolsista="Ana",
                status="ATIVO",
                ignorar=1,
                exportado=0,
            )
            before = _read_full_row(prof.db_file, rid)
            snap = services.remover_registro(rid)
            self.assertIsNone(_read_full_row(prof.db_file, rid))

            real_connect = sqlite3.connect

            def fail_insert(*args, **kwargs):
                return _FailingSqlConn(
                    real_connect(*args, **kwargs),
                    "insert into registros",
                    "simulated insert failure",
                )

            with mock.patch.object(db.sqlite3, "connect", side_effect=fail_insert):
                with self.assertRaises(sqlite3.OperationalError):
                    services.reverter_acao(snap)
            self.assertIsNone(_read_full_row(prof.db_file, rid))

            services.reverter_acao(snap)
            self.assertEqual(_read_full_row(prof.db_file, rid), before)

            # 2) Solicitação repetida do mesmo snapshot -> conflito de ID ocupado sem sobrescrita.
            with self.assertRaises(rest_err) as ctx_rep:
                services.reverter_acao(snap)
            self.assertEqual(ctx_rep.exception.reason, "id_ocupado")
            self.assertEqual(_read_full_row(prof.db_file, rid), before)
            self.assertEqual(len(_read_all_rows(prof.db_file)), 1)

            # 3) ID ocupado por outro registro -> não sobrescreve o ocupante.
            services.remover_registro(rid)
            _insert_full_row(
                prof.db_file,
                rid=rid,
                matricula="777777",
                nome="Ocupante Original",
                data="28/12/2026",
                entrada="09:00",
                saida=None,
                maquina="03",
                bolsista="Ana",
                status="ATIVO",
                ignorar=0,
                exportado=0,
            )
            occupant_before = _read_full_row(prof.db_file, rid)
            with self.assertRaises(rest_err) as ctx_occ:
                services.reverter_acao(snap)
            self.assertEqual(ctx_occ.exception.reason, "id_ocupado")
            self.assertEqual(_read_full_row(prof.db_file, rid), occupant_before)
            self.assertEqual(len(_read_all_rows(prof.db_file)), 1)

            # 4) Restituir snapshot ATIVO após virada de dia -> bloqueado.
            rid_ativo_ontem = _insert_full_row(
                prof.db_file,
                matricula="222222",
                nome="Ativo Antes Virada",
                data="28/12/2026",
                entrada="08:00",
                saida=None,
                maquina="04",
                bolsista="Ana",
                status="ATIVO",
                ignorar=0,
                exportado=0,
            )
            snap_ativo_ontem = services.remover_registro(rid_ativo_ontem)
            clock.set(datetime(2026, 12, 29, 8, 0, 0))
            with self.assertRaises(reab_err) as ctx_dia:
                services.reverter_acao(snap_ativo_ontem)
            self.assertEqual(ctx_dia.exception.reason, "data_anterior")
            self.assertIsNone(_read_full_row(prof.db_file, rid_ativo_ontem))

            # 5) Restituir snapshot ATIVO com outra visita ATIVA da mesma matrícula -> bloqueado.
            clock.set(datetime(2026, 12, 28, 11, 0, 0))
            rid_dup = _insert_full_row(
                prof.db_file,
                matricula="333333",
                nome="Aluno Duplo",
                data="28/12/2026",
                entrada="08:00",
                saida=None,
                maquina="05",
                bolsista="Ana",
                status="ATIVO",
                ignorar=0,
                exportado=0,
            )
            snap_dup = services.remover_registro(rid_dup)
            rid_outra_ativa = _insert_full_row(
                prof.db_file,
                matricula="333333",
                nome="Aluno Duplo",
                data="28/12/2026",
                entrada="10:30",
                saida=None,
                maquina="06",
                bolsista="Ana",
                status="ATIVO",
                ignorar=0,
                exportado=0,
            )
            with self.assertRaises(reab_err) as ctx_ativo:
                services.reverter_acao(snap_dup)
            self.assertEqual(ctx_ativo.exception.reason, "ja_ativo")
            self.assertEqual(ctx_ativo.exception.rid_ativo, rid_outra_ativa)
            self.assertIsNone(_read_full_row(prof.db_file, rid_dup))

            # 6) Restituir snapshot FINALIZADO de dia anterior mesmo com visita ATIVA hoje -> permitido.
            rid_fin_ant = _insert_full_row(
                prof.db_file,
                matricula="333333",
                nome="Aluno Duplo",
                data="20/12/2026",
                entrada="10:00",
                saida="11:00",
                maquina="01",
                bolsista="Ana",
                status="FINALIZADO",
                ignorar=1,
                exportado=1,
            )
            before_fin_ant = _read_full_row(prof.db_file, rid_fin_ant)
            snap_fin_ant = services.remover_registro(rid_fin_ant)
            services.reverter_acao(snap_fin_ant)
            self.assertEqual(_read_full_row(prof.db_file, rid_fin_ant), before_fin_ant)

    def test_reopen_rule_in_reabrir_registro_and_undo_saida_and_batch_exit(self) -> None:
        from core import database as db
        from core import services

        clock = FakeClock(datetime(2026, 12, 28, 12, 0, 0))
        with IsolatedProfile(
            initial_config=self._base_config(),
            init_db=True,
            fake_now=clock,
        ) as prof:
            reab_err, _ = self._get_domain_exceptions()
            self.assertIsNotNone(reab_err, "ReaberturaBloqueadaError ausente em core.services.")

            # Dias anteriores (data canônica e legada) para aluno, servidor e visitante -> bloqueados.
            rid_aluno_ant = _insert_full_row(
                prof.db_file,
                matricula="123456",
                nome="Aluno Ontem",
                data="27/12/2026",
                entrada="08:00",
                saida="09:00",
                maquina="01",
                status="FINALIZADO",
            )
            rid_srv_ant = _insert_full_row(
                prof.db_file,
                matricula="SRV-ana",
                nome="Servidora Legada",
                data="5/12/2026",
                entrada="08:00",
                saida="10:00",
                maquina="02",
                status="FINALIZADO",
            )
            rid_vis_ant = _insert_full_row(
                prof.db_file,
                matricula=None,
                nome="Visitante Ontem",
                data="27/12/2026",
                entrada="09:00",
                saida="11:00",
                maquina="ML-1",
                status="FINALIZADO",
            )
            rid_inv = _insert_full_row(
                prof.db_file,
                matricula="654321",
                nome="Data Invalida",
                data="31/02/2026",
                entrada="08:00",
                saida="09:00",
                maquina="03",
                status="FINALIZADO",
            )

            for rid in (rid_aluno_ant, rid_srv_ant, rid_vis_ant):
                before = _read_full_row(prof.db_file, rid)
                with self.assertRaises(reab_err) as ctx:
                    db.reabrir_registro(rid, data_ref=clock().date())
                self.assertEqual(ctx.exception.reason, "data_anterior")
                self.assertEqual(_read_full_row(prof.db_file, rid), before)

                with self.assertRaises(reab_err):
                    services.reverter_acao({"tipo": "saida", "rid": rid, "nome": before[2]})
                self.assertEqual(_read_full_row(prof.db_file, rid), before)

            before_inv = _read_full_row(prof.db_file, rid_inv)
            with self.assertRaises(reab_err) as ctx_inv:
                db.reabrir_registro(rid_inv, data_ref=clock().date())
            self.assertEqual(ctx_inv.exception.reason, "data_invalida")
            self.assertEqual(_read_full_row(prof.db_file, rid_inv), before_inv)

            # Saída coletiva hoje: A, B e visitante; A abre nova visita ATIVA.
            rid_a = _insert_full_row(
                prof.db_file,
                matricula="111111",
                nome="Aluno A",
                data="28/12/2026",
                entrada="08:00",
                saida="09:00",
                maquina="01",
                status="FINALIZADO",
            )
            rid_b = _insert_full_row(
                prof.db_file,
                matricula="222222",
                nome="Aluno B",
                data="28/12/2026",
                entrada="08:10",
                saida="09:00",
                maquina="01",
                status="FINALIZADO",
            )
            rid_vis_hoje = _insert_full_row(
                prof.db_file,
                matricula=None,
                nome="Visitante Hoje",
                data="28/12/2026",
                entrada="08:20",
                saida="09:00",
                maquina="01",
                status="FINALIZADO",
            )
            rid_vis_outro = _insert_full_row(
                prof.db_file,
                matricula=None,
                nome="Outro Visitante",
                data="28/12/2026",
                entrada="10:00",
                saida=None,
                maquina="01",
                status="ATIVO",
            )
            rid_a_nova = _insert_full_row(
                prof.db_file,
                matricula="111111",
                nome="Aluno A",
                data="28/12/2026",
                entrada="10:15",
                saida=None,
                maquina="02",
                status="ATIVO",
            )
            rid_srv_hoje = _insert_full_row(
                prof.db_file,
                matricula="SRV-carlos",
                nome="Servidor Carlos",
                data="28/12/2026",
                entrada="08:00",
                saida="09:30",
                maquina="ML-2",
                status="FINALIZADO",
            )
            _insert_full_row(
                prof.db_file,
                matricula="SRV-carlos",
                nome="Servidor Carlos",
                data="28/12/2026",
                entrada="10:30",
                saida=None,
                maquina="ML-2",
                status="ATIVO",
            )

            # A e SRV-carlos bloqueados (já possuem outra visita ATIVA).
            before_a = _read_full_row(prof.db_file, rid_a)
            with self.assertRaises(reab_err) as ctx_a:
                services.reverter_acao({"tipo": "saida", "rid": rid_a, "nome": "Aluno A"})
            self.assertEqual(ctx_a.exception.reason, "ja_ativo")
            self.assertEqual(ctx_a.exception.rid_ativo, rid_a_nova)
            self.assertEqual(_read_full_row(prof.db_file, rid_a), before_a)

            before_srv = _read_full_row(prof.db_file, rid_srv_hoje)
            with self.assertRaises(reab_err) as ctx_srv:
                db.reabrir_registro(rid_srv_hoje, data_ref=clock().date())
            self.assertEqual(ctx_srv.exception.reason, "ja_ativo")
            self.assertEqual(_read_full_row(prof.db_file, rid_srv_hoje), before_srv)

            # B e visitante reabrem no mesmo dia mesmo compartilhando máquina "01" com outro visitante ativo.
            services.reverter_acao({"tipo": "saida", "rid": rid_b, "nome": "Aluno B"})
            services.reverter_acao(
                {"tipo": "saida", "rid": rid_vis_hoje, "nome": "Visitante Hoje"}
            )
            row_b = _read_full_row(prof.db_file, rid_b)
            row_vis = _read_full_row(prof.db_file, rid_vis_hoje)
            row_vis_outro = _read_full_row(prof.db_file, rid_vis_outro)
            self.assertEqual((row_b[5], row_b[8]), (None, "ATIVO"))
            self.assertEqual((row_vis[5], row_vis[8]), (None, "ATIVO"))
            self.assertEqual((row_vis_outro[5], row_vis_outro[8]), (None, "ATIVO"))

    def test_reopen_rule_in_despejo_undo_is_atomic(self) -> None:
        from core import services

        clock = FakeClock(datetime(2026, 12, 28, 12, 0, 0))
        cfg = self._base_config()
        cfg["orfaos_sem_saida"] = ["111111", "222222"]
        with IsolatedProfile(
            initial_config=cfg,
            init_db=True,
            fake_now=clock,
        ) as prof:
            reab_err, _ = self._get_domain_exceptions()
            self.assertIsNotNone(reab_err, "ReaberturaBloqueadaError ausente em core.services.")

            rid_ok = _insert_full_row(
                prof.db_file,
                matricula="111111",
                nome="Ocupante 1",
                data="28/12/2026",
                entrada="08:00",
                saida="11:00",
                maquina="01",
                status="FINALIZADO",
            )
            rid_blocked = _insert_full_row(
                prof.db_file,
                matricula="222222",
                nome="Ocupante 2",
                data="28/12/2026",
                entrada="08:30",
                saida="11:00",
                maquina="01",
                status="FINALIZADO",
            )
            rid_novo = _insert_full_row(
                prof.db_file,
                matricula="333333",
                nome="Novo Aluno",
                data="28/12/2026",
                entrada="11:00",
                saida=None,
                maquina="01",
                status="ATIVO",
            )
            # Ocupante 2 já abriu nova visita ATIVA -> undo do despejo deve falhar atomicamente.
            rid_b_nova = _insert_full_row(
                prof.db_file,
                matricula="222222",
                nome="Ocupante 2",
                data="28/12/2026",
                entrada="11:30",
                saida=None,
                maquina="03",
                status="ATIVO",
            )

            acao = {
                "tipo": "despejo_entrada",
                "rid": rid_novo,
                "nome": "Novo Aluno",
                "encerrados": [rid_ok, rid_blocked],
                "orfaos_adicionados": ["111111", "222222"],
            }
            with self.assertRaises(reab_err) as ctx:
                services.reverter_acao(acao)
            self.assertEqual(ctx.exception.reason, "ja_ativo")
            self.assertEqual(ctx.exception.rid_ativo, rid_b_nova)

            # Rollback completo: novo continua existindo, ambos os ocupantes seguem FINALIZADO e config intacto.
            self.assertIsNotNone(_read_full_row(prof.db_file, rid_novo))
            self.assertEqual(_read_full_row(prof.db_file, rid_ok)[8], "FINALIZADO")
            self.assertEqual(_read_full_row(prof.db_file, rid_blocked)[8], "FINALIZADO")
            self.assertEqual(
                _read_disk_config(prof.config_file)["orfaos_sem_saida"],
                ["111111", "222222"],
            )

            # Caminho feliz: encerra a visita nova do ocupante 2 e inclui visitante na mesma máquina.
            rid_vis = _insert_full_row(
                prof.db_file,
                matricula=None,
                nome="Visitante Despejado",
                data="28/12/2026",
                entrada="09:00",
                saida="11:00",
                maquina="01",
                status="FINALIZADO",
            )
            conn = sqlite3.connect(str(prof.db_file))
            try:
                conn.execute(
                    "UPDATE registros SET saida='11:45', status='FINALIZADO' WHERE id=?",
                    (rid_b_nova,),
                )
                conn.commit()
            finally:
                conn.close()

            acao["encerrados"] = [rid_ok, rid_blocked, rid_vis]
            services.reverter_acao(acao)

            self.assertIsNone(_read_full_row(prof.db_file, rid_novo))
            self.assertEqual(_read_full_row(prof.db_file, rid_ok)[8], "ATIVO")
            self.assertEqual(_read_full_row(prof.db_file, rid_blocked)[8], "ATIVO")
            self.assertEqual(_read_full_row(prof.db_file, rid_vis)[8], "ATIVO")
            self.assertEqual(_read_disk_config(prof.config_file)["orfaos_sem_saida"], [])

    def test_manual_edit_clearing_saida_and_undo_edicao(self) -> None:
        from core import database as db
        from core import services
        from ui import dialogs

        clock = FakeClock(datetime(2026, 12, 28, 12, 0, 0))
        with IsolatedProfile(
            initial_config=self._base_config(),
            init_db=True,
            fake_now=clock,
        ) as prof:
            reab_err, _ = self._get_domain_exceptions()
            self.assertIsNotNone(reab_err, "ReaberturaBloqueadaError ausente em core.services.")

            db.inserir_aluno("123456", "Aluno Edit")
            rid_ant = _insert_full_row(
                prof.db_file,
                matricula="123456",
                nome="Aluno Edit",
                data="27/12/2026",
                entrada="08:00",
                saida="09:00",
                maquina="01",
                status="FINALIZADO",
            )
            rid_hoje_fin = _insert_full_row(
                prof.db_file,
                matricula="123456",
                nome="Aluno Edit",
                data="28/12/2026",
                entrada="08:00",
                saida="09:00",
                maquina="01",
                status="FINALIZADO",
            )
            rid_hoje_ativo = _insert_full_row(
                prof.db_file,
                matricula="123456",
                nome="Aluno Edit",
                data="28/12/2026",
                entrada="10:00",
                saida=None,
                maquina="02",
                status="ATIVO",
            )
            rid_vis_hoje = _insert_full_row(
                prof.db_file,
                matricula=None,
                nome="Visitante Edit",
                data="28/12/2026",
                entrada="09:00",
                saida="10:00",
                maquina="01",
                status="FINALIZADO",
            )

            root = tk.Tk()
            root.withdraw()
            try:
                def open_and_save(
                    rid: int,
                    *,
                    data_val: str | None = None,
                    saida_val: str | None = None,
                    nome_val: str | None = None,
                ):
                    callbacks = []
                    with mock.patch.object(dialogs.messagebox, "showerror") as mock_err:
                        dialogs.abrir_form_edicao(
                            root,
                            rid,
                            lambda undo, msg, err=False: callbacks.append((undo, msg, err)),
                        )
                        toplevels = [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)]
                        win = toplevels[-1]
                        entries, btn_salvar = _find_form_widgets(win)
                        if data_val is not None:
                            entries["Data (DD/MM/AAAA)"].delete(0, tk.END)
                            entries["Data (DD/MM/AAAA)"].insert(0, data_val)
                        if saida_val is not None:
                            entries["Saída (HH:MM)"].delete(0, tk.END)
                            entries["Saída (HH:MM)"].insert(0, saida_val)
                        if nome_val is not None:
                            entries["Nome"].delete(0, tk.END)
                            entries["Nome"].insert(0, nome_val)
                        btn_salvar.invoke()
                        still_open = bool(win.winfo_exists())
                        if still_open:
                            win.destroy()
                    return mock_err, callbacks, still_open

                # 1) Limpar saída de registro de dia anterior (mesmo mudando data para hoje e nome) -> bloqueado.
                before_ant = _read_full_row(prof.db_file, rid_ant)
                mock_err, callbacks, still_open = open_and_save(
                    rid_ant,
                    data_val="28/12/2026",
                    saida_val="",
                    nome_val="Outro Nome",
                )
                mock_err.assert_called_once()
                self.assertEqual(mock_err.call_args[0][0], "Reabertura bloqueada")
                self.assertTrue(still_open)
                self.assertEqual(callbacks, [])
                self.assertEqual(_read_full_row(prof.db_file, rid_ant), before_ant)
                self.assertEqual(_read_aluno(prof.db_file, "123456"), ("123456", "Aluno Edit", "aluno"))

                # 2) Limpar saída de registro de hoje quando já existe outra visita ATIVA -> bloqueado.
                before_hf = _read_full_row(prof.db_file, rid_hoje_fin)
                mock_err, callbacks, still_open = open_and_save(rid_hoje_fin, saida_val="")
                mock_err.assert_called_once()
                self.assertEqual(mock_err.call_args[0][0], "Reabertura bloqueada")
                self.assertTrue(still_open)
                self.assertEqual(callbacks, [])
                self.assertEqual(_read_full_row(prof.db_file, rid_hoje_fin), before_hf)

                # 3) Limpar saída de visitante de hoje -> permitido.
                mock_err, callbacks, still_open = open_and_save(rid_vis_hoje, saida_val="")
                mock_err.assert_not_called()
                self.assertFalse(still_open)
                self.assertEqual(len(callbacks), 1)
                self.assertFalse(callbacks[0][2])
                row_vis = _read_full_row(prof.db_file, rid_vis_hoje)
                self.assertEqual((row_vis[5], row_vis[8]), (None, "ATIVO"))

                # 4) Editar registro de dia anterior mantendo Saída preenchida -> permitido.
                mock_err, callbacks, still_open = open_and_save(rid_ant, saida_val="09:30")
                mock_err.assert_not_called()
                self.assertFalse(still_open)
                self.assertEqual(len(callbacks), 1)
                self.assertEqual(_read_full_row(prof.db_file, rid_ant)[5], "09:30")

                # 5) Limpar saída de aluno de hoje sem outra visita ATIVA -> permitido.
                conn = sqlite3.connect(str(prof.db_file))
                try:
                    conn.execute(
                        "UPDATE registros SET saida='10:30', status='FINALIZADO' WHERE id=?",
                        (rid_hoje_ativo,),
                    )
                    conn.commit()
                finally:
                    conn.close()
                mock_err, callbacks, still_open = open_and_save(rid_hoje_fin, saida_val="")
                mock_err.assert_not_called()
                self.assertFalse(still_open)
                row_hf = _read_full_row(prof.db_file, rid_hoje_fin)
                self.assertEqual((row_hf[5], row_hf[8]), (None, "ATIVO"))
            finally:
                root.destroy()

            # 6) Undo de edição que tenta reverter FINALIZADO -> ATIVO com outra visita ATIVA -> bloqueado.
            conn = sqlite3.connect(str(prof.db_file))
            try:
                conn.execute(
                    "UPDATE registros SET saida='09:15', status='FINALIZADO' WHERE id=?",
                    (rid_hoje_fin,),
                )
                conn.execute(
                    "UPDATE registros SET saida=NULL, status='ATIVO' WHERE id=?",
                    (rid_hoje_ativo,),
                )
                conn.commit()
            finally:
                conn.close()

            before_hf = _read_full_row(prof.db_file, rid_hoje_fin)
            undo_reabrir = {
                "tipo": "edicao",
                "nome": "Aluno Edit",
                "antes": {
                    "id": rid_hoje_fin,
                    "matricula": "123456",
                    "nome": "Nome Antigo",
                    "data": "28/12/2026",
                    "entrada": "08:00",
                    "saida": None,
                    "maquina": "01",
                    "status": "ATIVO",
                },
            }
            with self.assertRaises(reab_err) as ctx_ue:
                services.reverter_acao(undo_reabrir)
            self.assertEqual(ctx_ue.exception.reason, "ja_ativo")
            self.assertEqual(_read_full_row(prof.db_file, rid_hoje_fin), before_hf)
            self.assertEqual(_read_aluno(prof.db_file, "123456"), ("123456", "Aluno Edit", "aluno"))

            # 7) Undo de edição de um órfão (status='FINALIZADO', saida=None) -> permitido e mantém FINALIZADO.
            rid_orfao = _insert_full_row(
                prof.db_file,
                matricula="123456",
                nome="Aluno Edit",
                data="20/12/2026",
                entrada="08:00",
                saida="10:00",
                maquina="01",
                status="FINALIZADO",
            )
            undo_orfao = {
                "tipo": "edicao",
                "nome": "Aluno Edit",
                "antes": {
                    "id": rid_orfao,
                    "matricula": "123456",
                    "nome": "Aluno Edit",
                    "data": "20/12/2026",
                    "entrada": "08:00",
                    "saida": None,
                    "maquina": "01",
                    "status": "FINALIZADO",
                },
            }
            services.reverter_acao(undo_orfao)
            row_orfao = _read_full_row(prof.db_file, rid_orfao)
            self.assertEqual((row_orfao[5], row_orfao[8]), (None, "FINALIZADO"))

    def test_ui_desfazer_explains_refusal_in_dashboard_and_kiosk(self) -> None:
        from core import services

        clock = FakeClock(datetime(2026, 12, 28, 12, 0, 0))
        with IsolatedProfile(
            initial_config=self._base_config(),
            init_db=True,
            fake_now=clock,
        ):
            reab_err, rest_err = self._get_domain_exceptions()
            self.assertIsNotNone(reab_err, "ReaberturaBloqueadaError ausente em core.services.")
            self.assertIsNotNone(rest_err, "RestauracaoConflitoError ausente em core.services.")

            from ui import app_window
            from ui import kiosk as kiosk_mod

            # Dashboard
            dash = object.__new__(app_window.App)
            dash._undo_stack = [{"tipo": "saida", "rid": 1, "nome": "Ana"}]
            dash.status = mock.MagicMock()
            dash._rebuild_abas = mock.MagicMock()
            dash._atualizar_lista = mock.MagicMock()
            dash._focus_matricula = mock.MagicMock()

            msg_reab = "Não é possível reabrir um registro de dia anterior."
            with mock.patch.object(
                app_window,
                "reverter_acao",
                side_effect=reab_err(msg_reab, reason="data_anterior", rid=1),
            ):
                dash._desfazer()
            dash.status.assert_called_once_with(msg_reab, erro=True)

            dash._undo_stack = [{"tipo": "remocao", "nome": "Ana", "campos": {"id": 1}}]
            dash.status.reset_mock()
            msg_rest = "Não é possível restaurar o registro #1: ID já está ocupado."
            with mock.patch.object(
                app_window,
                "reverter_acao",
                side_effect=rest_err(msg_rest, reason="id_ocupado", rid=1),
            ):
                dash._desfazer()
            dash.status.assert_called_once_with(msg_rest, erro=True)

            # Kiosk
            k = object.__new__(kiosk_mod.KioskFrame)
            k._state = kiosk_mod.IDLE
            k._undo_action = {"tipo": "saida", "rid": 1, "nome": "Ana"}
            k._undo_job = None
            k._flash_feedback = mock.MagicMock()
            k._apply_buttons = mock.MagicMock()
            k._toast = mock.MagicMock()
            k._refresh_map = mock.MagicMock()

            with mock.patch.object(
                kiosk_mod,
                "reverter_acao",
                side_effect=reab_err(msg_reab, reason="data_anterior", rid=1),
            ):
                k._desfazer()
            k._flash_feedback.assert_called_once_with(msg_reab)

            k._flash_feedback.reset_mock()
            k._undo_action = {"tipo": "remocao", "nome": "Ana", "campos": {"id": 1}}
            with mock.patch.object(
                kiosk_mod,
                "reverter_acao",
                side_effect=rest_err(msg_rest, reason="id_ocupado", rid=1),
            ):
                k._desfazer()
            k._flash_feedback.assert_called_once_with(msg_rest)


if __name__ == "__main__":
    unittest.main()
