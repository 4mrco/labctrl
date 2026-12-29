"""Testes de regressão do Lote G2 — saída coletiva, pilha de undo e _open_occupant_panel.

Todos os testes operam dentro de ``IsolatedProfile`` (com ``FakeClock``) e validam
o estado persistido reabrindo ``lab.db`` com ``sqlite3.connect`` novo e relendo
``config.json`` direto do disco. ``ui.kiosk`` nunca é importado no topo do módulo
porque executa ``load_config()`` em tempo de importação.
"""

from __future__ import annotations

import json
import sqlite3
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from tests.harness import FakeClock, IsolatedProfile


def _read_disk_config(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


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


def _read_alunos(db_path: Path) -> dict[str, tuple]:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT matricula, nome, tipo FROM alunos ORDER BY matricula"
        ).fetchall()
    finally:
        conn.close()
    return {r[0]: r for r in rows}


def _read_outbox(db_path: Path) -> list[tuple]:
    conn = sqlite3.connect(str(db_path))
    try:
        cols = {
            r[1]
            for r in conn.execute(
                "PRAGMA table_info(orfaos_avisos_pendentes)"
            ).fetchall()
        }
        if not cols:
            return []
        if "acao" in cols:
            return conn.execute(
                "SELECT matricula, acao FROM orfaos_avisos_pendentes ORDER BY matricula"
            ).fetchall()
        return conn.execute(
            "SELECT matricula FROM orfaos_avisos_pendentes ORDER BY matricula"
        ).fetchall()
    finally:
        conn.close()


def _insert_registro(
    db_path: Path,
    *,
    matricula: str | None,
    nome: str,
    data: str,
    entrada: str,
    saida: str | None = None,
    maquina: str = "01",
    bolsista: str = "Ana",
    status: str = "ATIVO",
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


def _insert_aluno(db_path: Path, matricula: str, nome: str, tipo: str = "aluno") -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "INSERT INTO alunos (matricula, nome, tipo) VALUES (?,?,?)",
            (matricula, nome, tipo),
        )
        conn.commit()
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


class _DummyWidget:
    """Widget mínimo para testar métodos de UI sem exigir display X11/Wayland."""

    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.packed = []
        self.config_calls = []

    def pack(self, *args, **kwargs):
        self.packed.append((args, kwargs))
        return self

    def config(self, *args, **kwargs):
        self.config_calls.append((args, kwargs))

    def configure(self, *args, **kwargs):
        self.config_calls.append((args, kwargs))

    def destroy(self):
        pass

    def winfo_children(self):
        return []


def _make_fake_dashboard(app_window_mod):
    d = object.__new__(app_window_mod.App)
    d._undo_stack = []
    d.status = mock.MagicMock()
    d._show_toast = mock.MagicMock()
    d._atualizar_lista = mock.MagicMock()
    d._rebuild_abas = mock.MagicMock()
    d._focus_matricula = mock.MagicMock()
    return d


def _make_fake_kiosk(kiosk_mod, cfg: dict):
    k = object.__new__(kiosk_mod.KioskFrame)
    k.config = cfg
    k._state = kiosk_mod.IDLE
    k._undo_action = None
    k._undo_job = None
    k._last_exit_ts = 0.0
    k._occupants = {}
    k._panel_inner = _DummyWidget()
    k._entry = _DummyWidget()
    k._confirm_target = None
    k._panel_kind = None
    k._panel_machine = None
    k._panel_occupant_rids = set()
    k._panel_defect_had_occupants = False
    k._set_state = mock.MagicMock(side_effect=lambda s: setattr(k, "_state", s))
    k._show_slot = mock.MagicMock()
    k._set_feedback = mock.MagicMock()
    k._flash_feedback = mock.MagicMock()
    k._start_deadline = mock.MagicMock()
    k._stop_deadline = mock.MagicMock()
    k._apply_buttons = mock.MagicMock()
    k._toast = mock.MagicMock()
    k._refresh_map = mock.MagicMock()
    k._f = mock.MagicMock(return_value=("Arial", 10))
    k._make_button = mock.MagicMock(side_effect=lambda *a, **kw: _DummyWidget(*a, **kw))
    k.after_cancel = mock.MagicMock()
    return k


class TestBatchG2BatchExitUndo(unittest.TestCase):
    def setUp(self) -> None:
        from core import services

        services.resetar_estado_virada_runtime()

    def tearDown(self) -> None:
        from core import services

        services.resetar_estado_virada_runtime()

    def _base_config(self, orfaos: list[str] | None = None) -> dict:
        return {
            "ultimo_bolsista": "Ana",
            "orfaos_sem_saida": list(orfaos or []),
            "backups_diarios": {"12": "2026-12-28", "17": "2026-12-28"},
            "exported_months": [],
            "sheets_enabled": False,
        }

    def test_batch_exit_rolls_back_all_on_nth_update_failure_and_pushes_no_undo(self) -> None:
        from core import database as db
        from core import services
        from ui import app_window

        clock = FakeClock(datetime(2026, 12, 28, 11, 30, 0))
        with IsolatedProfile(
            initial_config=self._base_config(),
            init_db=True,
            fake_now=clock,
        ) as prof:
            r1 = _insert_registro(
                prof.db_file,
                matricula="111111",
                nome="Aluno 1",
                data="28/12/2026",
                entrada="08:00",
                maquina="01",
            )
            r2 = _insert_registro(
                prof.db_file,
                matricula="222222",
                nome="Aluno 2",
                data="28/12/2026",
                entrada="08:15",
                maquina="02",
            )
            r3 = _insert_registro(
                prof.db_file,
                matricula=None,
                nome="Visitante 3",
                data="28/12/2026",
                entrada="08:30",
                maquina="ML-1",
            )
            regs_before = _read_registros(prof.db_file)

            self.assertTrue(
                hasattr(services, "registrar_saida_lote"),
                "core.services.registrar_saida_lote deve existir para saída coletiva transacional.",
            )

            real_connect = sqlite3.connect

            # 1) Falha no 2º UPDATE no serviço direto -> rollback integral.
            state_svc = {"count": 0}

            def fail_second_svc(*args, **kwargs):
                return _FailingNthSqlConn(
                    real_connect(*args, **kwargs),
                    state_svc,
                    "update registros",
                    2,
                    "simulated 2nd batch exit failure (service)",
                )

            with mock.patch.object(db.sqlite3, "connect", side_effect=fail_second_svc):
                with self.assertRaises(sqlite3.OperationalError):
                    services.registrar_saida_lote([r1, r2, r3])

            self.assertEqual(_read_registros(prof.db_file), regs_before)

            # 2) Falha no 2º UPDATE via Dashboard _registrar_saida_batch -> rollback + zero undo.
            dash = _make_fake_dashboard(app_window)
            state_ui = {"count": 0}

            def fail_second_ui(*args, **kwargs):
                return _FailingNthSqlConn(
                    real_connect(*args, **kwargs),
                    state_ui,
                    "update registros",
                    2,
                    "simulated 2nd batch exit failure (ui)",
                )

            with mock.patch.object(app_window, "agora", clock), \
                 mock.patch.object(db.sqlite3, "connect", side_effect=fail_second_ui):
                dash._registrar_saida_batch(
                    [(r1, "Aluno 1", None), (r2, "Aluno 2", None), (r3, "Visitante 3", None)]
                )

            self.assertEqual(_read_registros(prof.db_file), regs_before)
            self.assertEqual(dash._undo_stack, [])
            dash.status.assert_called_with("Erro ao registrar saída.", erro=True)

    def test_batch_exit_validates_full_set_before_mutating_and_deduplicates(self) -> None:
        from core import services
        from ui import app_window

        clock = FakeClock(datetime(2026, 12, 28, 12, 10, 0))
        with IsolatedProfile(
            initial_config=self._base_config(),
            init_db=True,
            fake_now=clock,
        ) as prof:
            r_ativo = _insert_registro(
                prof.db_file,
                matricula="111111",
                nome="Ativo",
                data="28/12/2026",
                entrada="08:00",
                maquina="01",
            )
            r_fin = _insert_registro(
                prof.db_file,
                matricula="222222",
                nome="Finalizado",
                data="28/12/2026",
                entrada="08:00",
                saida="09:00",
                maquina="02",
                status="FINALIZADO",
            )
            regs_before = _read_registros(prof.db_file)

            self.assertTrue(
                hasattr(services, "SaidaLoteInvalidaError"),
                "core.services.SaidaLoteInvalidaError deve existir.",
            )
            err_cls = services.SaidaLoteInvalidaError

            # ID já FINALIZADO junto com ID ATIVO -> nenhum atualizado.
            with self.assertRaises(err_cls) as ctx_fin:
                services.registrar_saida_lote([r_ativo, r_fin])
            self.assertEqual(ctx_fin.exception.reason, "nao_ativo")
            self.assertEqual(ctx_fin.exception.rids_invalidos, [r_fin])
            self.assertEqual(_read_registros(prof.db_file), regs_before)

            # ID ausente junto com ID ATIVO -> nenhum atualizado.
            with self.assertRaises(err_cls) as ctx_miss:
                services.registrar_saida_lote([r_ativo, 99999])
            self.assertEqual(ctx_miss.exception.reason, "nao_encontrado")
            self.assertEqual(ctx_miss.exception.rids_invalidos, [99999])
            self.assertEqual(_read_registros(prof.db_file), regs_before)

            # Via UI: recusa explicita e zero undo.
            dash = _make_fake_dashboard(app_window)
            dash._registrar_saida_batch([(r_ativo, "Ativo", None), (r_fin, "Finalizado", None)])
            self.assertEqual(_read_registros(prof.db_file), regs_before)
            self.assertEqual(dash._undo_stack, [])
            self.assertTrue(dash.status.called)
            self.assertTrue(dash.status.call_args.kwargs.get("erro"))

            # IDs duplicados -> deduplicado, 1 entrada de undo.
            dash.status.reset_mock()
            res = services.registrar_saida_lote([r_ativo, r_ativo])
            self.assertEqual(len(res["encerrados"]), 1)
            self.assertEqual(len(res["undo_entries"]), 1)
            row_after = _read_registros(prof.db_file)[r_ativo]
            self.assertEqual((row_after[5], row_after[8]), ("12:10", "FINALIZADO"))

    def test_batch_exit_success_creates_per_visit_undo_lifo(self) -> None:
        from core import services
        from ui import app_window

        clock = FakeClock(datetime(2026, 12, 28, 14, 25, 0))
        with IsolatedProfile(
            initial_config=self._base_config(),
            init_db=True,
            fake_now=clock,
        ) as prof:
            r_aluno = _insert_registro(
                prof.db_file,
                matricula="111111",
                nome="Aluno",
                data="28/12/2026",
                entrada="08:00",
                maquina="01",
            )
            r_srv = _insert_registro(
                prof.db_file,
                matricula="SRV-joao",
                nome="Servidor Joao",
                data="28/12/2026",
                entrada="09:00",
                maquina="02",
            )
            r_vis = _insert_registro(
                prof.db_file,
                matricula=None,
                nome="Visitante",
                data="28/12/2026",
                entrada="10:00",
                maquina="ML-2",
            )

            dash = _make_fake_dashboard(app_window)
            with mock.patch.object(app_window, "agora", clock):
                dash._registrar_saida_batch(
                    [
                        (r_aluno, "Aluno", None),
                        (r_srv, "Servidor Joao", None),
                        (r_vis, "Visitante", None),
                    ]
                )

            regs_after = _read_registros(prof.db_file)
            for rid in (r_aluno, r_srv, r_vis):
                self.assertEqual((regs_after[rid][5], regs_after[rid][8]), ("14:25", "FINALIZADO"))

            self.assertEqual(
                dash._undo_stack,
                [
                    {"tipo": "saida", "rid": r_aluno, "nome": "Aluno"},
                    {"tipo": "saida", "rid": r_srv, "nome": "Servidor Joao"},
                    {"tipo": "saida", "rid": r_vis, "nome": "Visitante"},
                ],
            )

            # Desfaz um por vez em ordem LIFO.
            dash._desfazer()
            regs = _read_registros(prof.db_file)
            self.assertEqual(regs[r_vis][8], "ATIVO")
            self.assertIsNone(regs[r_vis][5])
            self.assertEqual(regs[r_srv][8], "FINALIZADO")
            self.assertEqual(regs[r_aluno][8], "FINALIZADO")
            self.assertEqual(len(dash._undo_stack), 2)

            dash._desfazer()
            regs = _read_registros(prof.db_file)
            self.assertEqual(regs[r_srv][8], "ATIVO")
            self.assertEqual(regs[r_aluno][8], "FINALIZADO")
            self.assertEqual(len(dash._undo_stack), 1)

            dash._desfazer()
            regs = _read_registros(prof.db_file)
            self.assertEqual(regs[r_aluno][8], "ATIVO")
            self.assertEqual(dash._undo_stack, [])

    def test_dashboard_desfazer_peek_then_pop_on_g4_refusal_and_transient_db_error(self) -> None:
        from core import database as db
        from core import services
        from ui import app_window

        clock = FakeClock(datetime(2026, 12, 28, 15, 0, 0))
        with IsolatedProfile(
            initial_config=self._base_config(),
            init_db=True,
            fake_now=clock,
        ) as prof:
            # 1) Recusa G4 (ja_ativo) recuperável: mantém ação na pilha até liberar.
            rid_ant = _insert_registro(
                prof.db_file,
                matricula="123456",
                nome="Aluno G4",
                data="28/12/2026",
                entrada="08:00",
                saida="10:00",
                maquina="01",
                status="FINALIZADO",
            )
            rid_nova = _insert_registro(
                prof.db_file,
                matricula="123456",
                nome="Aluno G4",
                data="28/12/2026",
                entrada="11:00",
                maquina="02",
                status="ATIVO",
            )
            dash = _make_fake_dashboard(app_window)
            acao_g4 = {"tipo": "saida", "rid": rid_ant, "nome": "Aluno G4"}
            dash._undo_stack = [acao_g4]

            dash._desfazer()
            self.assertEqual(dash._undo_stack, [acao_g4], "Recusa G4 não pode consumir a ação da pilha.")
            self.assertEqual(_read_registros(prof.db_file)[rid_ant][8], "FINALIZADO")
            self.assertTrue(dash.status.call_args.kwargs.get("erro"))

            # Segunda tentativa enquanto bloqueado: sem efeito e continua na pilha.
            dash._desfazer()
            self.assertEqual(dash._undo_stack, [acao_g4])
            self.assertEqual(_read_registros(prof.db_file)[rid_ant][8], "FINALIZADO")

            # Encerra visita conflitante -> retry conclui e remove da pilha.
            db.finalizar_registro(rid_nova, "12:00")
            dash._desfazer()
            self.assertEqual(dash._undo_stack, [])
            self.assertEqual(_read_registros(prof.db_file)[rid_ant][8], "ATIVO")

            # 2) Recusa G4 (data_anterior): mantém na pilha.
            rid_ontem = _insert_registro(
                prof.db_file,
                matricula="654321",
                nome="Ontem",
                data="27/12/2026",
                entrada="08:00",
                saida="09:00",
                maquina="03",
                status="FINALIZADO",
            )
            acao_ontem = {"tipo": "saida", "rid": rid_ontem, "nome": "Ontem"}
            dash._undo_stack = [acao_ontem]
            dash._desfazer()
            self.assertEqual(dash._undo_stack, [acao_ontem])
            self.assertEqual(_read_registros(prof.db_file)[rid_ontem][8], "FINALIZADO")

            # 3) Erro transitório SQLite em undo de saída -> mantém ação, retry funciona.
            rid_trans = _insert_registro(
                prof.db_file,
                matricula="222222",
                nome="Transitorio",
                data="28/12/2026",
                entrada="09:00",
                saida="10:00",
                maquina="04",
                status="FINALIZADO",
            )
            acao_trans = {"tipo": "saida", "rid": rid_trans, "nome": "Transitorio"}
            dash._undo_stack = [acao_trans]
            real_connect = sqlite3.connect
            state_s = {"count": 0}

            def fail_first_update(*args, **kwargs):
                return _FailingNthSqlConn(
                    real_connect(*args, **kwargs),
                    state_s,
                    "update registros",
                    1,
                    "transient sqlite failure on undo saida",
                )

            with mock.patch.object(db.sqlite3, "connect", side_effect=fail_first_update):
                dash._desfazer()
            self.assertEqual(dash._undo_stack, [acao_trans])
            self.assertEqual(_read_registros(prof.db_file)[rid_trans][8], "FINALIZADO")

            dash._desfazer()
            self.assertEqual(dash._undo_stack, [])
            self.assertEqual(_read_registros(prof.db_file)[rid_trans][8], "ATIVO")

            # 4) Erro transitório SQLite no UPDATE alunos dentro de undo de edição -> rollback total.
            _insert_aluno(prof.db_file, "333333", "Nome Editado")
            rid_ed = _insert_registro(
                prof.db_file,
                matricula="333333",
                nome="Nome Editado",
                data="28/12/2026",
                entrada="09:00",
                maquina="05",
                status="ATIVO",
            )
            acao_ed = {
                "tipo": "edicao",
                "nome": "Nome Original",
                "antes": {
                    "id": rid_ed,
                    "matricula": "333333",
                    "nome": "Nome Original",
                    "data": "28/12/2026",
                    "entrada": "09:00",
                    "saida": None,
                    "maquina": "05",
                    "status": "ATIVO",
                },
            }
            dash._undo_stack = [acao_ed]
            state_ed = {"count": 0}

            def fail_update_alunos(*args, **kwargs):
                return _FailingNthSqlConn(
                    real_connect(*args, **kwargs),
                    state_ed,
                    "update alunos",
                    1,
                    "transient sqlite failure on undo edicao",
                )

            with mock.patch.object(db.sqlite3, "connect", side_effect=fail_update_alunos):
                dash._desfazer()

            self.assertEqual(dash._undo_stack, [acao_ed])
            self.assertEqual(_read_registros(prof.db_file)[rid_ed][2], "Nome Editado")
            self.assertEqual(_read_alunos(prof.db_file)["333333"][1], "Nome Editado")

            dash._desfazer()
            self.assertEqual(dash._undo_stack, [])
            self.assertEqual(_read_registros(prof.db_file)[rid_ed][2], "Nome Original")
            self.assertEqual(_read_alunos(prof.db_file)["333333"][1], "Nome Original")

    def test_stale_ids_rejected_and_preserved_in_dashboard_and_kiosk(self) -> None:
        from core import services
        from ui import app_window
        from ui import kiosk as kiosk_mod

        clock = FakeClock(datetime(2026, 12, 28, 16, 0, 0))
        with IsolatedProfile(
            initial_config=self._base_config(orfaos=["777777"]),
            init_db=True,
            fake_now=clock,
        ) as prof:
            self.assertTrue(
                hasattr(services, "UndoObsoletoError"),
                "core.services.UndoObsoletoError deve existir.",
            )
            stale_err = services.UndoObsoletoError

            rid_fin = _insert_registro(
                prof.db_file,
                matricula="111111",
                nome="Ja Finalizado",
                data="28/12/2026",
                entrada="08:00",
                saida="09:00",
                maquina="01",
                status="FINALIZADO",
            )
            rid_ativo = _insert_registro(
                prof.db_file,
                matricula="222222",
                nome="Ja Ativo",
                data="28/12/2026",
                entrada="09:00",
                maquina="02",
                status="ATIVO",
            )
            rid_ant = _insert_registro(
                prof.db_file,
                matricula="777777",
                nome="Ocupante Antigo",
                data="28/12/2026",
                entrada="08:00",
                saida="10:00",
                maquina="03",
                status="FINALIZADO",
            )
            regs_before = _read_registros(prof.db_file)
            cfg_before = _read_disk_config(prof.config_file)

            stale_cases = [
                ("entrada_inexistente", {"tipo": "entrada", "rid": 90001, "nome": "Sumido"}),
                ("entrada_finalizada", {"tipo": "entrada", "rid": rid_fin, "nome": "Ja Finalizado"}),
                ("saida_ja_ativa", {"tipo": "saida", "rid": rid_ativo, "nome": "Ja Ativo"}),
                (
                    "edicao_inexistente",
                    {
                        "tipo": "edicao",
                        "nome": "Sumido",
                        "antes": {
                            "id": 90002,
                            "matricula": "333333",
                            "nome": "Sumido",
                            "data": "28/12/2026",
                            "entrada": "08:00",
                            "saida": None,
                            "maquina": "04",
                            "status": "ATIVO",
                        },
                    },
                ),
                (
                    "despejo_novo_inexistente",
                    {
                        "tipo": "despejo_entrada",
                        "rid": 90003,
                        "nome": "Novo Sumido",
                        "encerrados": [rid_ant],
                        "orfaos_adicionados": ["777777"],
                    },
                ),
            ]

            for label, acao in stale_cases:
                with self.subTest(case=label):
                    with self.assertRaises(stale_err):
                        services.reverter_acao(acao)
                    self.assertEqual(_read_registros(prof.db_file), regs_before)
                    self.assertEqual(_read_outbox(prof.db_file), [])
                    self.assertEqual(_read_disk_config(prof.config_file), cfg_before)

                    # Dashboard preserva ação na pilha mesmo em tentativa repetida.
                    dash = _make_fake_dashboard(app_window)
                    dash._undo_stack = [acao]
                    dash._desfazer()
                    dash._desfazer()
                    self.assertEqual(dash._undo_stack, [acao])
                    self.assertTrue(dash.status.call_args.kwargs.get("erro"))

                    # Kiosk preserva _undo_action mesmo em tentativa repetida.
                    k = _make_fake_kiosk(kiosk_mod, services.load_config())
                    k._undo_action = acao
                    k._desfazer()
                    k._desfazer()
                    self.assertEqual(k._undo_action, acao)
                    self.assertTrue(k._flash_feedback.called)

            # Saída deletada -> ReaberturaBloqueadaError(reason='nao_encontrado') (contrato G4).
            acao_saida_miss = {"tipo": "saida", "rid": 90004, "nome": "Saida Sumida"}
            with self.assertRaises(services.ReaberturaBloqueadaError) as ctx_s:
                services.reverter_acao(acao_saida_miss)
            self.assertEqual(ctx_s.exception.reason, "nao_encontrado")
            dash = _make_fake_dashboard(app_window)
            dash._undo_stack = [acao_saida_miss]
            dash._desfazer()
            self.assertEqual(dash._undo_stack, [acao_saida_miss])

            # Remoção com ID ocupado -> RestauracaoConflitoError preservada em Dashboard e Kiosk.
            acao_rem_ocup = {
                "tipo": "remocao",
                "nome": "Ocupado",
                "campos": {
                    "id": rid_ativo,
                    "matricula": "222222",
                    "nome": "Ocupado",
                    "data": "28/12/2026",
                    "entrada": "09:00",
                    "saida": None,
                    "maquina": "02",
                    "bolsista": "Ana",
                    "status": "ATIVO",
                    "ignorar": 0,
                    "exportado": 0,
                },
            }
            dash._undo_stack = [acao_rem_ocup]
            dash._desfazer()
            self.assertEqual(dash._undo_stack, [acao_rem_ocup])
            k = _make_fake_kiosk(kiosk_mod, services.load_config())
            k._undo_action = acao_rem_ocup
            k._desfazer()
            self.assertEqual(k._undo_action, acao_rem_ocup)
            self.assertEqual(_read_registros(prof.db_file), regs_before)

    def test_kiosk_open_occupant_panel_regression_and_debounce(self) -> None:
        from core import services

        clock = FakeClock(datetime(2026, 12, 28, 16, 30, 0))
        with IsolatedProfile(
            initial_config=self._base_config(),
            init_db=True,
            fake_now=clock,
        ):
            from ui import kiosk as kiosk_mod

            # 1) PC normal
            k = _make_fake_kiosk(kiosk_mod, services.load_config())
            k._occupants = {
                "01": [
                    ("Maria Silva", "111111", 10),
                    ("João Pedro Souza Oliveira", "222222", 11),
                ]
            }
            with mock.patch.object(kiosk_mod.tk, "Label", side_effect=_DummyWidget), \
                 mock.patch.object(kiosk_mod.tk, "Frame", side_effect=_DummyWidget), \
                 mock.patch.object(kiosk_mod.tk, "Button", side_effect=_DummyWidget):
                k._open_occupant_panel("01", ignore_debounce=True)

            self.assertEqual(k._confirm_target, "01")
            self.assertEqual(k._panel_kind, "occupant")
            self.assertEqual(k._panel_machine, "01")
            self.assertEqual(k._panel_occupant_rids, {10, 11})
            self.assertFalse(k._panel_defect_had_occupants)
            k._set_state.assert_called_once_with(kiosk_mod.PANEL)
            k._show_slot.assert_called_once_with("panel")
            k._set_feedback.assert_called_once_with("Selecione uma ação para o ocupante.", "active")
            k._start_deadline.assert_called_once_with(k._reset, kiosk_mod.CONFIRM_TIMEOUT_S)

            # 2) Mesa Livre (ML-1)
            k_ml = _make_fake_kiosk(kiosk_mod, services.load_config())
            k_ml._occupants = {"ML-1": [("Visitante", None, 20)]}
            with mock.patch.object(kiosk_mod.tk, "Label", side_effect=_DummyWidget), \
                 mock.patch.object(kiosk_mod.tk, "Frame", side_effect=_DummyWidget), \
                 mock.patch.object(kiosk_mod.tk, "Button", side_effect=_DummyWidget):
                k_ml._open_occupant_panel("ML-1", ignore_debounce=True)

            self.assertEqual(k_ml._panel_kind, "occupant")
            self.assertEqual(k_ml._panel_machine, "ML-1")
            self.assertEqual(k_ml._panel_occupant_rids, {20})
            k_ml._show_slot.assert_called_once_with("panel")

            # 3) Debounce ativo bloqueia abertura quando ignore_debounce=False e libera quando True.
            k_deb = _make_fake_kiosk(kiosk_mod, services.load_config())
            k_deb._occupants = {"02": [("Ana", "333333", 30)]}
            k_deb._last_exit_ts = 100.0
            with mock.patch.object(kiosk_mod.time, "monotonic", return_value=100.1), \
                 mock.patch.object(kiosk_mod.tk, "Label", side_effect=_DummyWidget), \
                 mock.patch.object(kiosk_mod.tk, "Frame", side_effect=_DummyWidget), \
                 mock.patch.object(kiosk_mod.tk, "Button", side_effect=_DummyWidget):
                k_deb._open_occupant_panel("02", ignore_debounce=False)
                k_deb._show_slot.assert_not_called()

                k_deb._open_occupant_panel("02", ignore_debounce=True)
                self.assertEqual(k_deb._panel_kind, "occupant")
                self.assertEqual(k_deb._panel_machine, "02")
                k_deb._show_slot.assert_called_once_with("panel")


if __name__ == "__main__":
    unittest.main()
