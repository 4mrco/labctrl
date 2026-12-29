"""Testes de regressão do Lote G1 — despejo, nova entrada e desfazer.

Todos os testes operam exclusivamente dentro de ``IsolatedProfile`` (com ``FakeClock``)
e validam persistência externa reabrindo ``lab.db`` com ``sqlite3.connect`` novo e
relendo ``config.json`` direto do disco. ``ui.kiosk`` nunca é importado no topo do
módulo porque executa ``load_config()`` em tempo de importação.
"""

from __future__ import annotations

import inspect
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


def _make_fake_kiosk(kiosk_mod, cfg: dict):
    k = object.__new__(kiosk_mod.KioskFrame)
    k.config = cfg
    k._state = kiosk_mod.AWAITING
    k._pending = None
    k._occupants = {}
    k._awaiting_ready_ts = 0.0
    k._boot_ts = 0.0
    k._undo_action = None
    k._undo_job = None
    k._defeitos = {}
    k._has_defect = mock.MagicMock(return_value=False)
    k._stop_deadline = mock.MagicMock()
    k._set_state = mock.MagicMock(side_effect=lambda s: setattr(k, "_state", s))
    k._busy = mock.MagicMock()
    k._reset = mock.MagicMock(side_effect=lambda: setattr(k, "_pending", None))
    k._flash_feedback = mock.MagicMock()
    k._toast = mock.MagicMock()
    k._push_undo = mock.MagicMock(side_effect=lambda a: setattr(k, "_undo_action", a))
    k._refresh_map = mock.MagicMock()
    k._bolsista = mock.MagicMock(return_value="Ana")
    k._verificar_relogio = mock.MagicMock(return_value=True)
    k._open_eviction_panel = mock.MagicMock()
    k._open_defect_resolution_panel = mock.MagicMock()
    return k


class TestBatchG1EvictionEntry(unittest.TestCase):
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

    def test_eviction_rolls_back_completely_on_second_exit_and_on_visit_insert_including_new_student(
        self,
    ) -> None:
        from core import database as db
        from core import services

        clock = FakeClock(datetime(2026, 12, 28, 10, 30, 0))
        with IsolatedProfile(
            initial_config=self._base_config(),
            init_db=True,
            fake_now=clock,
        ) as prof:
            r1 = _insert_registro(
                prof.db_file,
                matricula="111111",
                nome="Ocupante 1",
                data="28/12/2026",
                entrada="08:00",
                maquina="01",
            )
            r2 = _insert_registro(
                prof.db_file,
                matricula="222222",
                nome="Ocupante 2",
                data="28/12/2026",
                entrada="08:15",
                maquina="01",
            )
            ocupantes = [("Ocupante 1", "111111", r1), ("Ocupante 2", "222222", r2)]
            regs_before = _read_registros(prof.db_file)
            cfg_before = _read_disk_config(prof.config_file)

            sig = inspect.signature(services.processar_entrada_com_despejo)
            self.assertIn(
                "novo_cadastro",
                sig.parameters,
                "processar_entrada_com_despejo deve aceitar novo_cadastro para transação única.",
            )

            real_connect = sqlite3.connect

            # Caso 1: falha no 2º UPDATE de registros -> rollback integral.
            state_upd = {"count": 0}

            def fail_second_update(*args, **kwargs):
                return _FailingNthSqlConn(
                    real_connect(*args, **kwargs),
                    state_upd,
                    "update registros",
                    2,
                    "simulated 2nd exit failure",
                )

            cfg = services.load_config()
            with mock.patch.object(db.sqlite3, "connect", side_effect=fail_second_update):
                with self.assertRaises(sqlite3.OperationalError):
                    services.processar_entrada_com_despejo(
                        "333333",
                        "Entrante Novo",
                        "01",
                        "Ana",
                        ocupantes,
                        cfg,
                        novo_cadastro=True,
                        tipo_cadastro="aluno",
                    )

            self.assertEqual(_read_registros(prof.db_file), regs_before)
            self.assertEqual(_read_alunos(prof.db_file), {})
            self.assertEqual(_read_outbox(prof.db_file), [])
            self.assertEqual(_read_disk_config(prof.config_file), cfg_before)

            # Caso 2: falha no INSERT da nova visita -> rollback inclusive do aluno novo.
            state_ins = {"count": 0}

            def fail_insert_reg(*args, **kwargs):
                return _FailingNthSqlConn(
                    real_connect(*args, **kwargs),
                    state_ins,
                    "insert into registros",
                    1,
                    "simulated visit insert failure",
                )

            cfg = services.load_config()
            with mock.patch.object(db.sqlite3, "connect", side_effect=fail_insert_reg):
                with self.assertRaises(sqlite3.OperationalError):
                    services.processar_entrada_com_despejo(
                        "333333",
                        "Entrante Novo",
                        "01",
                        "Ana",
                        ocupantes,
                        cfg,
                        novo_cadastro=True,
                        tipo_cadastro="aluno",
                    )

            self.assertEqual(_read_registros(prof.db_file), regs_before)
            self.assertEqual(_read_alunos(prof.db_file), {})
            self.assertEqual(_read_outbox(prof.db_file), [])
            self.assertEqual(_read_disk_config(prof.config_file), cfg_before)

    def test_new_student_and_first_visit_rollback_together_in_normal_entry_kiosk_and_dashboard(
        self,
    ) -> None:
        from core import database as db
        from core import services

        clock = FakeClock(datetime(2026, 12, 28, 10, 30, 0))
        with IsolatedProfile(
            initial_config=self._base_config(),
            init_db=True,
            fake_now=clock,
        ) as prof:
            sig = inspect.signature(services.processar_entrada)
            self.assertIn(
                "novo_cadastro",
                sig.parameters,
                "processar_entrada deve aceitar novo_cadastro para transação única.",
            )

            real_connect = sqlite3.connect

            def make_fail_insert():
                state = {"count": 0}

                def _connect(*args, **kwargs):
                    return _FailingNthSqlConn(
                        real_connect(*args, **kwargs),
                        state,
                        "insert into registros",
                        1,
                        "simulated insert failure",
                    )

                return _connect

            # 1) Serviço direto
            with mock.patch.object(db.sqlite3, "connect", side_effect=make_fail_insert()):
                with self.assertRaises(sqlite3.OperationalError):
                    services.processar_entrada(
                        "444444",
                        "Aluno Servico",
                        "02",
                        "Ana",
                        novo_cadastro=True,
                        tipo_cadastro="aluno",
                    )
            self.assertEqual(_read_alunos(prof.db_file), {})
            self.assertEqual(_read_registros(prof.db_file), {})

            # 2) Kiosk _on_machine_selected
            from ui import kiosk as kiosk_mod

            k = _make_fake_kiosk(kiosk_mod, services.load_config())
            k._pending = {
                "matricula": "444444",
                "nome": "Novo Kiosk",
                "novo": True,
                "tipo": "aluno",
            }
            with mock.patch.object(kiosk_mod, "agora", clock), \
                 mock.patch.object(db.sqlite3, "connect", side_effect=make_fail_insert()):
                k._on_machine_selected("02")

            self.assertEqual(_read_alunos(prof.db_file), {})
            self.assertEqual(_read_registros(prof.db_file), {})
            self.assertIsNone(k._undo_action)
            k._refresh_map.assert_called_once()
            k._flash_feedback.assert_called_once()

            # Caminho feliz no Kiosk
            k2 = _make_fake_kiosk(kiosk_mod, services.load_config())
            k2._pending = {
                "matricula": "444444",
                "nome": "Novo Kiosk",
                "novo": True,
                "tipo": "aluno",
            }
            with mock.patch.object(kiosk_mod, "agora", clock):
                k2._on_machine_selected("02")
            self.assertEqual(
                _read_alunos(prof.db_file)["444444"],
                ("444444", "Novo Kiosk", "aluno"),
            )
            self.assertEqual(len(_read_registros(prof.db_file)), 1)

            # 3) Dashboard registrar_entrada (aluno novo) e registrar_servidor (servidor novo)
            from ui import app_window

            def make_fake_dash(mat_val: str):
                d = object.__new__(app_window.App)
                d.root = mock.MagicMock()
                d.config = services.load_config()
                d._boot_ts = 0.0
                d._ultima_entrada_ts = -10.0
                d._undo_stack = []
                d.entry_matricula = mock.MagicMock()
                d.entry_matricula.get.return_value = mat_val
                d._ph_matricula = mock.MagicMock()
                d.combo_maquina = mock.MagicMock()
                d.combo_maquina.get.return_value = "03"
                d.combo_bolsista = mock.MagicMock()
                d.combo_bolsista.get.return_value = "Ana"
                d.status = mock.MagicMock()
                d._show_toast = mock.MagicMock()
                d._rebuild_abas = mock.MagicMock()
                d._atualizar_lista = mock.MagicMock()
                d._focus_matricula = mock.MagicMock()
                d._update_bolsista_reminder = mock.MagicMock()
                d._verificar_relogio = mock.MagicMock(return_value=True)
                return d

            dash_aluno = make_fake_dash("555555")
            with mock.patch.object(
                app_window,
                "pedir_nome_com_matricula",
                return_value=("Aluno Dash", "555555"),
            ), mock.patch.object(db.sqlite3, "connect", side_effect=make_fail_insert()):
                dash_aluno.registrar_entrada()

            self.assertNotIn("555555", _read_alunos(prof.db_file))
            self.assertEqual(len(_read_registros(prof.db_file)), 1)

            dash_srv = make_fake_dash("")
            with mock.patch.object(
                app_window,
                "pedir_input",
                return_value="Servidor Dash",
            ), mock.patch.object(db.sqlite3, "connect", side_effect=make_fail_insert()):
                dash_srv.registrar_servidor()

            self.assertNotIn("SRV-servidor-dash", _read_alunos(prof.db_file))
            self.assertEqual(len(_read_registros(prof.db_file)), 1)

            # Caminho feliz Dashboard
            dash_aluno._ultima_entrada_ts = -10.0
            with mock.patch.object(
                app_window,
                "pedir_nome_com_matricula",
                return_value=("Aluno Dash", "555555"),
            ):
                dash_aluno.registrar_entrada()
            self.assertEqual(
                _read_alunos(prof.db_file)["555555"],
                ("555555", "Aluno Dash", "aluno"),
            )
            self.assertEqual(len(_read_registros(prof.db_file)), 2)

            with mock.patch.object(
                app_window,
                "pedir_input",
                return_value="Servidor Dash",
            ):
                dash_srv.registrar_servidor()
            self.assertEqual(
                _read_alunos(prof.db_file)["SRV-servidor-dash"],
                ("SRV-servidor-dash", "Servidor Dash", "servidor"),
            )
            self.assertEqual(len(_read_registros(prof.db_file)), 3)

    def test_eviction_revalidates_occupants_and_returns_explicit_outcomes_preserving_guests_and_sharing(
        self,
    ) -> None:
        from core import services

        clock = FakeClock(datetime(2026, 12, 28, 10, 30, 0))
        with IsolatedProfile(
            initial_config=self._base_config(),
            init_db=True,
            fake_now=clock,
        ) as prof:
            r1 = _insert_registro(
                prof.db_file,
                matricula="111111",
                nome="Ocupante 1",
                data="28/12/2026",
                entrada="08:00",
                maquina="01",
            )
            r_ja_ativo = _insert_registro(
                prof.db_file,
                matricula="333333",
                nome="Entrante Ativo",
                data="28/12/2026",
                entrada="09:00",
                maquina="04",
            )
            regs_before = _read_registros(prof.db_file)
            cfg_before = _read_disk_config(prof.config_file)

            # 1) ja_ativo
            res_ja = services.processar_entrada_com_despejo(
                "333333",
                "Entrante Ativo",
                "01",
                "Ana",
                [("Ocupante 1", "111111", r1)],
                services.load_config(),
                novo_cadastro=True,
            )
            self.assertEqual(res_ja["status"], "ja_ativo")
            self.assertEqual(res_ja["rid_ativo"], r_ja_ativo)
            self.assertEqual(_read_registros(prof.db_file), regs_before)
            self.assertEqual(_read_alunos(prof.db_file), {})
            self.assertEqual(_read_disk_config(prof.config_file), cfg_before)

            # 2) ocupacao_alterada (novo ocupante entrou no PC 01 antes da confirmação)
            r_inesp = _insert_registro(
                prof.db_file,
                matricula="888888",
                nome="Inesperado",
                data="28/12/2026",
                entrada="10:25",
                maquina="01",
            )
            regs_before_alt = _read_registros(prof.db_file)
            res_alt = services.processar_entrada_com_despejo(
                "555555",
                "Entrante 5",
                "01",
                "Ana",
                [("Ocupante 1", "111111", r1)],
                services.load_config(),
            )
            self.assertEqual(res_alt["status"], "ocupacao_alterada")
            self.assertEqual(_read_registros(prof.db_file), regs_before_alt)
            self.assertEqual(_read_disk_config(prof.config_file), cfg_before)

            # 3) Ocupante desatualizado (um já saiu) + visitante sem matrícula despejado por visitante
            r_saiu = _insert_registro(
                prof.db_file,
                matricula="777777",
                nome="Ja Saiu",
                data="28/12/2026",
                entrada="08:00",
                saida="09:30",
                maquina="01",
                status="FINALIZADO",
            )
            r_vis_occ = _insert_registro(
                prof.db_file,
                matricula=None,
                nome="Visitante Ocupante",
                data="28/12/2026",
                entrada="09:00",
                maquina="01",
            )
            res_ok = services.processar_entrada_com_despejo(
                None,
                "Visitante Entrante",
                "01",
                "Ana",
                [
                    ("Ocupante 1", "111111", r1),
                    ("Inesperado", "888888", r_inesp),
                    ("Ja Saiu", "777777", r_saiu),
                    ("Visitante Ocupante", "", r_vis_occ),
                ],
                services.load_config(),
            )
            self.assertEqual(res_ok["status"], "entrada_registrada")
            self.assertEqual(set(res_ok["encerrados"]), {r1, r_inesp, r_vis_occ})
            self.assertNotIn(r_saiu, res_ok["encerrados"])
            self.assertEqual(res_ok["orfaos_adicionados"], ["111111", "888888"])
            self.assertEqual(
                _read_disk_config(prof.config_file)["orfaos_sem_saida"],
                ["111111", "888888"],
            )
            self.assertEqual(_read_alunos(prof.db_file), {})

            # 4) Compartilhamento intencional (force_share=True) no Kiosk preserva ocupante ATIVO.
            from ui import kiosk as kiosk_mod

            r_vis_entrante = res_ok["rid"]
            k = _make_fake_kiosk(kiosk_mod, services.load_config())
            k._occupants = {"01": [("Visitante Entrante", "", r_vis_entrante)]}
            k._pending = {
                "matricula": "666666",
                "nome": "Compartilha",
                "novo": True,
                "tipo": "aluno",
            }
            with mock.patch.object(kiosk_mod, "agora", clock):
                k._on_machine_selected("01", force_share=True)

            regs_after = _read_registros(prof.db_file)
            self.assertEqual(regs_after[r_vis_entrante][8], "ATIVO")
            ativos_pc01 = [
                r for r in regs_after.values() if r[6] == "01" and r[8] == "ATIVO"
            ]
            self.assertEqual(len(ativos_pc01), 2)

    def test_eviction_undo_is_atomic_on_second_reopen_failure_aligned_with_g4_and_removes_dead_config_key(
        self,
    ) -> None:
        from core import database as db
        from core import services

        clock = FakeClock(datetime(2026, 12, 28, 10, 30, 0))
        with IsolatedProfile(
            initial_config=self._base_config(),
            init_db=True,
            fake_now=clock,
        ) as prof:
            r1 = _insert_registro(
                prof.db_file,
                matricula="111111",
                nome="Ocupante 1",
                data="28/12/2026",
                entrada="08:00",
                maquina="01",
            )
            r2 = _insert_registro(
                prof.db_file,
                matricula="222222",
                nome="Ocupante 2",
                data="28/12/2026",
                entrada="08:10",
                maquina="01",
            )
            r_vis = _insert_registro(
                prof.db_file,
                matricula=None,
                nome="Visitante",
                data="28/12/2026",
                entrada="08:20",
                maquina="01",
            )
            acao = services.processar_entrada_com_despejo(
                "333333",
                "Novo",
                "01",
                "Ana",
                [
                    ("Ocupante 1", "111111", r1),
                    ("Ocupante 2", "222222", r2),
                    ("Visitante", "", r_vis),
                ],
                services.load_config(),
                novo_cadastro=True,
            )
            self.assertEqual(acao["status"], "entrada_registrada")
            regs_after_evict = _read_registros(prof.db_file)
            cfg_after_evict = _read_disk_config(prof.config_file)

            # 1) Falha no 2º UPDATE (2ª reabertura) -> rollback integral.
            real_connect = sqlite3.connect
            state = {"count": 0}

            def fail_second_reopen(*args, **kwargs):
                return _FailingNthSqlConn(
                    real_connect(*args, **kwargs),
                    state,
                    "update registros",
                    2,
                    "simulated 2nd reopen failure",
                )

            with mock.patch.object(db.sqlite3, "connect", side_effect=fail_second_reopen):
                with self.assertRaises(sqlite3.OperationalError):
                    services.reverter_acao(acao)

            self.assertEqual(_read_registros(prof.db_file), regs_after_evict)
            self.assertEqual(_read_outbox(prof.db_file), [])
            self.assertEqual(_read_disk_config(prof.config_file), cfg_after_evict)

            # 2) G4: ocupante reabriu nova visita ATIVA -> ReaberturaBloqueadaError sem mutar nada.
            r_dup = _insert_registro(
                prof.db_file,
                matricula="222222",
                nome="Ocupante 2",
                data="28/12/2026",
                entrada="10:40",
                maquina="05",
            )
            with self.assertRaises(services.ReaberturaBloqueadaError):
                services.reverter_acao(acao)
            self.assertIn(acao["rid"], _read_registros(prof.db_file))
            self.assertEqual(_read_registros(prof.db_file)[r1][8], "FINALIZADO")
            self.assertEqual(_read_registros(prof.db_file)[r2][8], "FINALIZADO")
            self.assertEqual(
                _read_disk_config(prof.config_file)["orfaos_sem_saida"],
                ["111111", "222222"],
            )

            # Encerra visita duplicada e testa remoção da chave morta acao["config"].
            conn = sqlite3.connect(str(prof.db_file))
            try:
                conn.execute(
                    "UPDATE registros SET saida='10:45', status='FINALIZADO' WHERE id=?",
                    (r_dup,),
                )
                conn.commit()
            finally:
                conn.close()

            sentinela = {"orfaos_sem_saida": ["sentinela"]}
            acao_com_config_morta = dict(acao)
            acao_com_config_morta["config"] = sentinela

            services.reverter_acao(acao_com_config_morta)

            self.assertEqual(
                sentinela["orfaos_sem_saida"],
                ["sentinela"],
                "reverter_acao não deve mais ler/mutar acao['config'] morto.",
            )
            regs_final = _read_registros(prof.db_file)
            self.assertNotIn(acao["rid"], regs_final)
            self.assertEqual(regs_final[r1][8], "ATIVO")
            self.assertEqual(regs_final[r2][8], "ATIVO")
            self.assertEqual(regs_final[r_vis][8], "ATIVO")
            self.assertEqual(_read_disk_config(prof.config_file)["orfaos_sem_saida"], [])

    def test_json_failure_after_commit_recovers_only_pertinent_warnings_after_restart_without_repeating_sql(
        self,
    ) -> None:
        from core import services

        clock = FakeClock(datetime(2026, 12, 28, 10, 30, 0))
        initial_orfaos = ["999999", "111111"]
        with IsolatedProfile(
            initial_config=self._base_config(orfaos=initial_orfaos),
            init_db=True,
            fake_now=clock,
        ) as prof:
            r1 = _insert_registro(
                prof.db_file,
                matricula="111111",
                nome="Ocupante Previo",
                data="28/12/2026",
                entrada="08:00",
                maquina="01",
            )
            r2 = _insert_registro(
                prof.db_file,
                matricula="222222",
                nome="Ocupante Novo",
                data="28/12/2026",
                entrada="08:15",
                maquina="01",
            )

            # Cenário A: falha JSON após commit do despejo.
            with mock.patch.object(services, "save_config", side_effect=OSError("disk full")):
                res = services.processar_entrada_com_despejo(
                    "333333",
                    "Entrante",
                    "01",
                    "Ana",
                    [("Ocupante Previo", "111111", r1), ("Ocupante Novo", "222222", r2)],
                    services.load_config(),
                    novo_cadastro=True,
                )

            self.assertEqual(res["status"], "entrada_registrada")
            self.assertTrue(res.get("avisos_pendentes"))
            regs_committed = _read_registros(prof.db_file)
            self.assertEqual(regs_committed[r1][8], "FINALIZADO")
            self.assertEqual(regs_committed[r2][8], "FINALIZADO")
            self.assertIn(("222222", "add"), _read_outbox(prof.db_file))
            self.assertEqual(
                _read_disk_config(prof.config_file)["orfaos_sem_saida"],
                ["999999", "111111"],
            )

            # Simula reinício -> recupera apenas o aviso pendente '222222', sem repetir SQL.
            services.resetar_estado_virada_runtime()
            services.resetar_estado_config_runtime()
            services.run_boot_operations(services.load_config())

            self.assertEqual(_read_outbox(prof.db_file), [])
            self.assertEqual(
                _read_disk_config(prof.config_file)["orfaos_sem_saida"],
                ["999999", "111111", "222222"],
            )
            self.assertEqual(_read_registros(prof.db_file), regs_committed)

            # Cenário B: falha JSON após commit do undo do despejo.
            with mock.patch.object(services, "save_config", side_effect=OSError("disk full")):
                services.reverter_acao(res)

            regs_undone = _read_registros(prof.db_file)
            self.assertNotIn(res["rid"], regs_undone)
            self.assertEqual(regs_undone[r1][8], "ATIVO")
            self.assertEqual(regs_undone[r2][8], "ATIVO")
            self.assertIn(("222222", "remove"), _read_outbox(prof.db_file))
            self.assertEqual(
                _read_disk_config(prof.config_file)["orfaos_sem_saida"],
                ["999999", "111111", "222222"],
            )

            # Reinício -> remove apenas '222222', preservando '999999' e '111111'.
            services.resetar_estado_virada_runtime()
            services.resetar_estado_config_runtime()
            services.run_boot_operations(services.load_config())

            self.assertEqual(_read_outbox(prof.db_file), [])
            self.assertEqual(
                _read_disk_config(prof.config_file)["orfaos_sem_saida"],
                ["999999", "111111"],
            )
            self.assertEqual(_read_registros(prof.db_file), regs_undone)

    def test_kiosk_eviction_ui_map_feedback_and_undo_for_every_outcome(self) -> None:
        from core import database as db
        from core import services
        from ui import kiosk as kiosk_mod

        clock = FakeClock(datetime(2026, 12, 28, 10, 30, 0))
        with IsolatedProfile(
            initial_config=self._base_config(),
            init_db=True,
            fake_now=clock,
        ) as prof:
            r1 = _insert_registro(
                prof.db_file,
                matricula="111111",
                nome="Ocupante 1",
                data="28/12/2026",
                entrada="08:00",
                maquina="01",
            )
            ocupantes = [("Ocupante 1", "111111", r1)]

            # 1) Falha SQL -> sem undo, feedback de erro, aluno novo revertido, mapa atualizado.
            real_connect = sqlite3.connect
            state = {"count": 0}

            def fail_insert(*args, **kwargs):
                return _FailingNthSqlConn(
                    real_connect(*args, **kwargs),
                    state,
                    "insert into registros",
                    1,
                    "simulated insert failure",
                )

            k_err = _make_fake_kiosk(kiosk_mod, services.load_config())
            k_err._pending = {
                "matricula": "333333",
                "nome": "Novo Despejo",
                "novo": True,
                "tipo": "aluno",
            }
            with mock.patch.object(kiosk_mod, "agora", clock), \
                 mock.patch.object(db.sqlite3, "connect", side_effect=fail_insert):
                k_err._confirm_despejo_entrada("01", ocupantes)

            self.assertIsNone(k_err._undo_action)
            k_err._flash_feedback.assert_called_once()
            k_err._refresh_map.assert_called_once()
            self.assertEqual(_read_alunos(prof.db_file), {})
            self.assertEqual(_read_registros(prof.db_file)[r1][8], "ATIVO")

            # 2) ja_ativo -> sem undo, toast de erro, mapa atualizado.
            _insert_registro(
                prof.db_file,
                matricula="444444",
                nome="Ja Dentro",
                data="28/12/2026",
                entrada="09:00",
                maquina="03",
            )
            k_ja = _make_fake_kiosk(kiosk_mod, services.load_config())
            k_ja._pending = {
                "matricula": "444444",
                "nome": "Ja Dentro",
                "novo": False,
                "tipo": "aluno",
            }
            with mock.patch.object(kiosk_mod, "agora", clock):
                k_ja._confirm_despejo_entrada("01", ocupantes)

            self.assertIsNone(k_ja._undo_action)
            k_ja._toast.assert_called_once()
            self.assertEqual(k_ja._toast.call_args[0][1], "error")
            k_ja._refresh_map.assert_called_once()

            # 3) ocupacao_alterada -> sem undo, feedback warn, mapa atualizado.
            r_novo_occ = _insert_registro(
                prof.db_file,
                matricula="888888",
                nome="Novo Ocupante",
                data="28/12/2026",
                entrada="10:20",
                maquina="01",
            )
            k_alt = _make_fake_kiosk(kiosk_mod, services.load_config())
            k_alt._pending = {
                "matricula": "333333",
                "nome": "Novo Despejo",
                "novo": True,
                "tipo": "aluno",
            }
            with mock.patch.object(kiosk_mod, "agora", clock):
                k_alt._confirm_despejo_entrada("01", ocupantes)

            self.assertIsNone(k_alt._undo_action)
            k_alt._flash_feedback.assert_called_once()
            self.assertEqual(k_alt._flash_feedback.call_args.kwargs.get("kind"), "warn")
            k_alt._refresh_map.assert_called_once()
            self.assertEqual(_read_alunos(prof.db_file), {})

            # 4) Sucesso -> undo despejo_entrada, toast sucesso, mapa atualizado, aluno+visita persistidos.
            k_ok = _make_fake_kiosk(kiosk_mod, services.load_config())
            k_ok._pending = {
                "matricula": "333333",
                "nome": "Novo Despejo",
                "novo": True,
                "tipo": "aluno",
            }
            with mock.patch.object(kiosk_mod, "agora", clock):
                k_ok._confirm_despejo_entrada(
                    "01",
                    [("Ocupante 1", "111111", r1), ("Novo Ocupante", "888888", r_novo_occ)],
                )

            self.assertIsNotNone(k_ok._undo_action)
            self.assertEqual(k_ok._undo_action["tipo"], "despejo_entrada")
            k_ok._toast.assert_called_once()
            k_ok._refresh_map.assert_called_once()
            self.assertEqual(
                _read_alunos(prof.db_file)["333333"],
                ("333333", "Novo Despejo", "aluno"),
            )
            regs_final = _read_registros(prof.db_file)
            self.assertEqual(regs_final[r1][8], "FINALIZADO")
            self.assertEqual(regs_final[r_novo_occ][8], "FINALIZADO")
            self.assertEqual(regs_final[k_ok._undo_action["rid"]][8], "ATIVO")


if __name__ == "__main__":
    unittest.main()
