import copy
import functools
import sqlite3
import logging
from contextlib import contextmanager
from datetime import datetime, date, timedelta

from core.config import DB_FILE, SCHEMA_VERSION

log = logging.getLogger(__name__)


class ReaberturaBloqueadaError(ValueError):
    """Indica que uma reabertura violaria as regras de domínio do Lote G4."""

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        rid: int | None = None,
        matricula: str | None = None,
        rid_ativo: int | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.rid = rid
        self.matricula = matricula
        self.rid_ativo = rid_ativo


class RestauracaoConflitoError(ValueError):
    """Indica conflito ao restituir um snapshot de registro (ex.: ID já ocupado)."""

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        rid: int | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.rid = rid


class SaidaLoteInvalidaError(ValueError):
    """Indica que o conjunto de visitas informado para saída coletiva é inválido."""

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        rids_invalidos: list[int] | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.rids_invalidos = list(rids_invalidos or [])


class UndoObsoletoError(ValueError):
    """Indica que a ação de desfazer não corresponde mais ao estado atual do banco."""

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        rid: int | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.rid = rid


class BolsistaConflitoError(ValueError):
    """Indica conflito ou entrada inválida ao renomear um bolsista."""

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        nome_atual: str | None = None,
        novo_nome: str | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.nome_atual = nome_atual
        self.novo_nome = novo_nome


@contextmanager
def get_conn():
    conn = sqlite3.connect(DB_FILE)
    try:
        yield conn
        conn.commit()
    except Exception as e:
        conn.rollback()
        log.error("Erro no banco: %s", e)
        raise
    finally:
        conn.close()


@contextmanager
def _transacao_imediata():
    conn = sqlite3.connect(DB_FILE, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except Exception as e:
        if getattr(conn, "in_transaction", True):
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
        if not isinstance(
            e,
            (
                ReaberturaBloqueadaError,
                RestauracaoConflitoError,
                SaidaLoteInvalidaError,
                UndoObsoletoError,
                BolsistaConflitoError,
            ),
        ):
            log.error("Erro no banco: %s", e)
        raise
    finally:
        conn.close()


def safe_query(default_return):
    """
    Decorator to catch 'no such table' errors during background reads,
    silently run init_db() to auto-heal the schema, and return a safe default.
    """
    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            try:
                return func(*args, **kwargs)
            except sqlite3.OperationalError as e:
                if "no such table" in str(e).lower():
                    log.error("Auto-healing do esquema SQLite acionado por erro: %s", e)
                    init_db()
                    return copy.deepcopy(default_return)
                raise
        return wrapper
    return decorator


_BASE_SCHEMA_STATEMENTS: tuple[str, ...] = (
    "CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY)",
    """CREATE TABLE IF NOT EXISTS alunos (
        matricula TEXT PRIMARY KEY,
        nome      TEXT,
        tipo      TEXT DEFAULT 'aluno'
    )""",
    """CREATE TABLE IF NOT EXISTS registros (
        id        INTEGER PRIMARY KEY AUTOINCREMENT,
        matricula TEXT,
        nome      TEXT,
        data      TEXT,
        entrada   TEXT,
        saida     TEXT,
        maquina   TEXT,
        bolsista  TEXT,
        status    TEXT,
        ignorar   INTEGER DEFAULT 0,
        exportado INTEGER DEFAULT 0
    )""",
    "CREATE TABLE IF NOT EXISTS bolsistas (nome TEXT PRIMARY KEY)",
    "CREATE TABLE IF NOT EXISTS orfaos_avisos_pendentes (matricula TEXT PRIMARY KEY, acao TEXT NOT NULL DEFAULT 'add')",
    "CREATE INDEX IF NOT EXISTS idx_registros_data ON registros(data)",
    "CREATE INDEX IF NOT EXISTS idx_registros_matricula ON registros(matricula)",
)

_REQUIRED_SCHEMA_COLUMNS: dict[str, set[str]] = {
    "schema_version": {"version"},
    "alunos": {"matricula", "nome", "tipo"},
    "registros": {
        "id",
        "matricula",
        "nome",
        "data",
        "entrada",
        "saida",
        "maquina",
        "bolsista",
        "status",
        "ignorar",
        "exportado",
    },
    "bolsistas": {"nome"},
    "orfaos_avisos_pendentes": {"matricula", "acao"},
}


def _obter_colunas_tabela(c, tabela: str) -> set[str]:
    if tabela not in _REQUIRED_SCHEMA_COLUMNS:
        raise ValueError(f"Tabela de esquema desconhecida: {tabela!r}")
    rows = c.execute(f"PRAGMA table_info({tabela})").fetchall()
    return {row[1] for row in rows}


def _validar_pos_condicoes_schema(c) -> None:
    for tabela, esperadas in _REQUIRED_SCHEMA_COLUMNS.items():
        atuais = _obter_colunas_tabela(c, tabela)
        missing = esperadas - atuais
        if missing:
            raise sqlite3.OperationalError(
                f"Pós-condição de esquema não atendida em '{tabela}': "
                f"colunas ausentes {sorted(missing)}"
            )


def init_db() -> None:
    conn = sqlite3.connect(DB_FILE, isolation_level=None)
    try:
        c = conn.cursor()
        c.execute("BEGIN IMMEDIATE")
        for stmt in _BASE_SCHEMA_STATEMENTS:
            c.execute(stmt)
        _migrar_schema(c)
        c.execute("COMMIT")
    except Exception as e:
        if conn.in_transaction:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
        log.error("Erro ao inicializar/migrar banco de dados: %s", e)
        raise
    finally:
        conn.close()


def _migrar_schema(c) -> None:
    rows = c.execute("SELECT version FROM schema_version").fetchall()
    versao_atual = rows[0][0] if len(rows) == 1 else 0

    cols_alunos = _obter_colunas_tabela(c, "alunos")
    if "tipo" not in cols_alunos:
        c.execute("ALTER TABLE alunos ADD COLUMN tipo TEXT DEFAULT 'aluno'")
        if "tipo" not in _obter_colunas_tabela(c, "alunos"):
            raise sqlite3.OperationalError(
                "Falha ao confirmar coluna 'tipo' em 'alunos' após migração."
            )

    cols_registros = _obter_colunas_tabela(c, "registros")
    if "ignorar" not in cols_registros:
        c.execute("ALTER TABLE registros ADD COLUMN ignorar INTEGER DEFAULT 0")
        cols_registros = _obter_colunas_tabela(c, "registros")
        if "ignorar" not in cols_registros:
            raise sqlite3.OperationalError(
                "Falha ao confirmar coluna 'ignorar' em 'registros' após migração."
            )

    if "exportado" not in cols_registros:
        c.execute("ALTER TABLE registros ADD COLUMN exportado INTEGER DEFAULT 0")
        if "exportado" not in _obter_colunas_tabela(c, "registros"):
            raise sqlite3.OperationalError(
                "Falha ao confirmar coluna 'exportado' em 'registros' após migração."
            )

    cols_outbox = _obter_colunas_tabela(c, "orfaos_avisos_pendentes")
    if "acao" not in cols_outbox:
        c.execute("ALTER TABLE orfaos_avisos_pendentes ADD COLUMN acao TEXT NOT NULL DEFAULT 'add'")
        if "acao" not in _obter_colunas_tabela(c, "orfaos_avisos_pendentes"):
            raise sqlite3.OperationalError(
                "Falha ao confirmar coluna 'acao' em 'orfaos_avisos_pendentes' após migração."
            )

    _validar_pos_condicoes_schema(c)

    if len(rows) != 1 or versao_atual < SCHEMA_VERSION:
        c.execute("DELETE FROM schema_version")
        c.execute("INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,))


# ── Alunos ──

@safe_query(None)
def buscar_aluno(matricula: str) -> tuple | None:
    with get_conn() as conn:
        return conn.execute(
            "SELECT nome, tipo FROM alunos WHERE matricula=?", (matricula,)
        ).fetchone()


def inserir_aluno(matricula: str, nome: str, tipo: str = "aluno") -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO alunos (matricula, nome, tipo) VALUES (?,?,?)",
            (matricula, nome, tipo),
        )


@safe_query([])
def buscar_todos_alunos() -> list[tuple]:
    with get_conn() as conn:
        return conn.execute(
            "SELECT matricula, nome, tipo FROM alunos ORDER BY nome"
        ).fetchall()


def atualizar_aluno(matricula: str, novo_nome: str) -> None:
    with get_conn() as conn:
        conn.execute("UPDATE alunos SET nome=? WHERE matricula=?", (novo_nome, matricula))
        conn.execute("UPDATE registros SET nome=? WHERE matricula=?", (novo_nome, matricula))


def deletar_aluno(matricula: str) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM alunos WHERE matricula=?", (matricula,))


# ── Registros ──

def inserir_registro(matricula, nome, data, hora, maquina, bolsista) -> int:
    with get_conn() as conn:
        cursor = conn.execute(
            """INSERT INTO registros
               (matricula,nome,data,entrada,maquina,bolsista,status)
               VALUES (?,?,?,?,?,?,'ATIVO')""",
            (matricula, nome, data, hora, maquina, bolsista),
        )
        return cursor.lastrowid


def finalizar_registro(rid: int, hora_saida: str | None) -> None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE registros SET saida=?, status='FINALIZADO' WHERE id=?",
            (hora_saida, rid),
        )


def finalizar_registros_lote(rids: list[int], hora_saida: str | None) -> list[dict]:
    """Valida todo o conjunto e finaliza as visitas ativas em uma única transação SQLite."""
    if not rids:
        return []

    dedup: list[int] = []
    vistos: set[int] = set()
    for rid in rids:
        if isinstance(rid, bool) or not isinstance(rid, int):
            raise SaidaLoteInvalidaError(
                f"Identificador de registro inválido para saída coletiva: {rid!r}.",
                reason="id_invalido",
                rids_invalidos=[],
            )
        if rid not in vistos:
            vistos.add(rid)
            dedup.append(rid)

    with _transacao_imediata() as conn:
        validados: list[tuple[int, str]] = []
        nao_encontrados: list[int] = []
        nao_ativos: list[int] = []
        for rid in dedup:
            row = conn.execute(
                "SELECT id, nome, status FROM registros WHERE id=?",
                (rid,),
            ).fetchone()
            if not row:
                nao_encontrados.append(rid)
            elif row[2] != "ATIVO":
                nao_ativos.append(rid)
            else:
                validados.append((row[0], row[1]))

        if nao_encontrados:
            invalidos = nao_encontrados + nao_ativos
            ids_str = ", ".join(f"#{r}" for r in nao_encontrados)
            raise SaidaLoteInvalidaError(
                f"Não é possível registrar saída coletiva: registro(s) não encontrado(s) ({ids_str}).",
                reason="nao_encontrado",
                rids_invalidos=invalidos,
            )
        if nao_ativos:
            ids_str = ", ".join(f"#{r}" for r in nao_ativos)
            raise SaidaLoteInvalidaError(
                f"Não é possível registrar saída coletiva: registro(s) não está(ão) ativo(s) ({ids_str}).",
                reason="nao_ativo",
                rids_invalidos=nao_ativos,
            )

        encerrados: list[dict] = []
        for rid, nome in validados:
            cur = conn.execute(
                "UPDATE registros SET saida=?, status='FINALIZADO' WHERE id=? AND status='ATIVO'",
                (hora_saida, rid),
            )
            if cur.rowcount != 1:
                raise sqlite3.OperationalError(
                    f"Falha ao finalizar registro #{rid} no lote: {cur.rowcount} linha(s) afetada(s)."
                )
            encerrados.append({"rid": rid, "nome": nome, "saida": hora_saida})
        return encerrados


def reverter_entrada_db(rid: int) -> None:
    """Remove atomicamente uma entrada recém-registrada ainda ativa."""
    with _transacao_imediata() as conn:
        row = conn.execute(
            "SELECT id, status FROM registros WHERE id=?",
            (rid,),
        ).fetchone()
        if not row:
            raise UndoObsoletoError(
                f"Não é possível desfazer a entrada: registro #{rid} não encontrado.",
                reason="nao_encontrado",
                rid=rid,
            )
        if row[1] != "ATIVO":
            raise UndoObsoletoError(
                f"Não é possível desfazer a entrada: registro #{rid} já foi finalizado.",
                reason="ja_finalizado",
                rid=rid,
            )
        cur = conn.execute(
            "DELETE FROM registros WHERE id=? AND status='ATIVO'",
            (rid,),
        )
        if cur.rowcount != 1:
            raise sqlite3.OperationalError(
                f"Falha ao reverter entrada #{rid}: {cur.rowcount} linha(s) afetada(s)."
            )


def _validar_reabertura_conn(
    conn,
    *,
    rid: int,
    matricula: str | None,
    data_str: str | None,
    ref_dt: date,
    data_original_str: str | None = None,
) -> None:
    if data_original_str is not None:
        dt_orig = _parse_data_calendario(data_original_str)
        if dt_orig is None:
            raise ReaberturaBloqueadaError(
                "Não é possível reabrir um registro com data inválida.",
                reason="data_invalida",
                rid=rid,
                matricula=matricula,
            )
        if dt_orig < ref_dt:
            raise ReaberturaBloqueadaError(
                "Não é possível reabrir um registro de dia anterior.",
                reason="data_anterior",
                rid=rid,
                matricula=matricula,
            )

    dt = _parse_data_calendario(data_str)
    if dt is None:
        raise ReaberturaBloqueadaError(
            "Não é possível reabrir um registro com data inválida.",
            reason="data_invalida",
            rid=rid,
            matricula=matricula,
        )
    if dt < ref_dt:
        raise ReaberturaBloqueadaError(
            "Não é possível reabrir um registro de dia anterior.",
            reason="data_anterior",
            rid=rid,
            matricula=matricula,
        )

    mat_norm = matricula.strip() if isinstance(matricula, str) else ""
    if mat_norm:
        row_ativo = conn.execute(
            """SELECT id FROM registros
               WHERE matricula=? AND status='ATIVO' AND id!=?
               ORDER BY id DESC LIMIT 1""",
            (mat_norm, rid),
        ).fetchone()
        if row_ativo:
            raise ReaberturaBloqueadaError(
                f"Não é possível reabrir: matrícula {mat_norm} já possui uma visita ativa (#{row_ativo[0]}).",
                reason="ja_ativo",
                rid=rid,
                matricula=mat_norm,
                rid_ativo=row_ativo[0],
            )


def reabrir_registro(rid: int, data_ref: str | date | datetime | None = None) -> None:
    ref_dt = _coercionar_data_ref(data_ref)
    with _transacao_imediata() as conn:
        row = conn.execute(
            "SELECT id, matricula, data, status FROM registros WHERE id=?",
            (rid,),
        ).fetchone()
        if not row:
            raise ReaberturaBloqueadaError(
                f"Registro {rid} não encontrado.",
                reason="nao_encontrado",
                rid=rid,
            )
        if row[3] == "ATIVO":
            raise UndoObsoletoError(
                f"Não é possível desfazer a saída: registro #{rid} já está ativo.",
                reason="ja_ativo_mesmo_registro",
                rid=rid,
            )
        _validar_reabertura_conn(
            conn,
            rid=rid,
            matricula=row[1],
            data_str=row[2],
            ref_dt=ref_dt,
        )
        cur = conn.execute(
            "UPDATE registros SET saida=NULL, status='ATIVO' WHERE id=? AND status!='ATIVO'",
            (rid,),
        )
        if cur.rowcount != 1:
            raise sqlite3.OperationalError(
                f"Falha ao reabrir registro #{rid}: {cur.rowcount} linha(s) afetada(s)."
            )


def registrar_entrada_db(
    matricula: str | None,
    nome: str,
    data: str,
    hora: str,
    maquina: str,
    bolsista: str,
    *,
    novo_cadastro: bool = False,
    tipo_cadastro: str = "aluno",
    limpar_aviso_orfao: bool = False,
) -> dict:
    """Registra entrada (e opcionalmente cria novo cadastro em alunos) em transação única."""
    with _transacao_imediata() as conn:
        if matricula:
            row_ativo = conn.execute(
                """SELECT id FROM registros
                   WHERE matricula=? AND status='ATIVO'
                   ORDER BY id DESC LIMIT 1""",
                (matricula,),
            ).fetchone()
            if row_ativo:
                return {
                    "status": "ja_ativo",
                    "rid_ativo": row_ativo[0],
                    "nome": nome,
                }

        aluno_criado = False
        if novo_cadastro and matricula:
            existente = conn.execute(
                "SELECT nome FROM alunos WHERE matricula=?",
                (matricula,),
            ).fetchone()
            if not existente:
                conn.execute(
                    "INSERT INTO alunos (matricula, nome, tipo) VALUES (?,?,?)",
                    (matricula, nome, tipo_cadastro),
                )
                aluno_criado = True

        cur = conn.execute(
            """INSERT INTO registros
               (matricula,nome,data,entrada,maquina,bolsista,status)
               VALUES (?,?,?,?,?,?,'ATIVO')""",
            (matricula, nome, data, hora, maquina, bolsista),
        )
        rid = int(cur.lastrowid)

        aviso_removido = False
        if matricula:
            pendente_add = conn.execute(
                "SELECT 1 FROM orfaos_avisos_pendentes WHERE matricula=? AND acao='add'",
                (matricula,),
            ).fetchone()
            if limpar_aviso_orfao or pendente_add:
                conn.execute(
                    """INSERT INTO orfaos_avisos_pendentes (matricula, acao)
                       VALUES (?, 'remove')
                       ON CONFLICT(matricula) DO UPDATE SET acao='remove'""",
                    (matricula,),
                )
                aviso_removido = True

        return {
            "status": "entrada_registrada",
            "rid": rid,
            "nome": nome,
            "hora": hora,
            "aluno_criado": aluno_criado,
            "aviso_orfao_removido": aviso_removido,
        }


def executar_entrada_com_despejo_db(
    matricula: str | None,
    nome: str,
    data: str,
    hora: str,
    machine: str,
    bolsista: str,
    ocupantes_esperados: list[tuple[str, str, int]],
    *,
    novo_cadastro: bool = False,
    tipo_cadastro: str = "aluno",
    orfaos_existentes: set[str] | None = None,
) -> dict:
    """Revalida ocupantes, finaliza saídas abandonadas, cadastra aluno novo (opcional),
    registra nova entrada e grava pendências de aviso na outbox em transação SQLite única.
    """
    with _transacao_imediata() as conn:
        if matricula:
            row_ativo = conn.execute(
                """SELECT id FROM registros
                   WHERE matricula=? AND status='ATIVO'
                   ORDER BY id DESC LIMIT 1""",
                (matricula,),
            ).fetchone()
            if row_ativo:
                return {
                    "status": "ja_ativo",
                    "rid_ativo": row_ativo[0],
                    "nome": nome,
                    "motivo": f"{nome} já possui uma visita ativa (#{row_ativo[0]}).",
                }

        rids_esperados: list[int] = []
        vistos: set[int] = set()
        for _nome_ant, _mat_ant, rid_ant in ocupantes_esperados:
            if rid_ant not in vistos:
                vistos.add(rid_ant)
                rids_esperados.append(rid_ant)

        ativos_maquina = conn.execute(
            """SELECT id, matricula, nome FROM registros
               WHERE status='ATIVO' AND maquina=?
               ORDER BY id""",
            (machine,),
        ).fetchall()
        inesperados = [r for r in ativos_maquina if r[0] not in vistos]
        if inesperados:
            nomes_novos = ", ".join(r[2] for r in inesperados)
            return {
                "status": "ocupacao_alterada",
                "nome": nome,
                "machine": machine,
                "ocupantes_atuais": [(r[2], r[1], r[0]) for r in ativos_maquina],
                "motivo": f"A ocupação do PC {machine} mudou ({nomes_novos}). Confirme novamente.",
            }

        pendentes_add = {
            r[0]
            for r in conn.execute(
                "SELECT matricula FROM orfaos_avisos_pendentes WHERE acao='add'"
            ).fetchall()
            if r[0]
        }
        existentes: set[str] = set(orfaos_existentes or set()) | pendentes_add

        encerrados: list[int] = []
        orfaos_adicionados: list[str] = []
        for rid_ant in rids_esperados:
            row = conn.execute(
                "SELECT id, matricula, maquina, status FROM registros WHERE id=?",
                (rid_ant,),
            ).fetchone()
            if not row or row[3] != "ATIVO" or row[2] != machine:
                continue
            cur = conn.execute(
                "UPDATE registros SET saida=?, status='FINALIZADO' WHERE id=? AND status='ATIVO'",
                (hora, rid_ant),
            )
            if cur.rowcount != 1:
                continue
            encerrados.append(rid_ant)
            mat_db = row[1].strip() if isinstance(row[1], str) else ""
            if mat_db and mat_db not in existentes:
                orfaos_adicionados.append(mat_db)
                existentes.add(mat_db)
                conn.execute(
                    """INSERT INTO orfaos_avisos_pendentes (matricula, acao)
                       VALUES (?, 'add')
                       ON CONFLICT(matricula) DO UPDATE SET acao='add'""",
                    (mat_db,),
                )

        aluno_criado = False
        if novo_cadastro and matricula:
            existente = conn.execute(
                "SELECT nome FROM alunos WHERE matricula=?",
                (matricula,),
            ).fetchone()
            if not existente:
                conn.execute(
                    "INSERT INTO alunos (matricula, nome, tipo) VALUES (?,?,?)",
                    (matricula, nome, tipo_cadastro),
                )
                aluno_criado = True

        cur = conn.execute(
            """INSERT INTO registros
               (matricula,nome,data,entrada,maquina,bolsista,status)
               VALUES (?,?,?,?,?,?,'ATIVO')""",
            (matricula, nome, data, hora, machine, bolsista),
        )
        novo_rid = int(cur.lastrowid)

        orfaos_removidos: list[str] = []
        mat_ent = matricula.strip() if isinstance(matricula, str) else ""
        if mat_ent and mat_ent in existentes:
            orfaos_removidos.append(mat_ent)
            conn.execute(
                """INSERT INTO orfaos_avisos_pendentes (matricula, acao)
                   VALUES (?, 'remove')
                   ON CONFLICT(matricula) DO UPDATE SET acao='remove'""",
                (mat_ent,),
            )

        return {
            "status": "entrada_registrada",
            "tipo": "despejo_entrada",
            "rid": novo_rid,
            "nome": nome,
            "hora": hora,
            "encerrados": encerrados,
            "orfaos_adicionados": orfaos_adicionados,
            "orfaos_removidos": orfaos_removidos,
            "aluno_criado": aluno_criado,
        }


def reverter_despejo_entrada_db(
    rid_novo: int,
    encerrados: list[int],
    *,
    orfaos_remover: list[str] | None = None,
    orfaos_restaurar: list[str] | None = None,
    data_ref: str | date | datetime | None = None,
) -> None:
    """Reverte em transação SQLite única a entrada do despejo, a reabertura dos ocupantes
    e grava operações pendentes de aviso na outbox."""
    ref_dt = _coercionar_data_ref(data_ref)
    with _transacao_imediata() as conn:
        row_novo = conn.execute(
            "SELECT id, status FROM registros WHERE id=?",
            (rid_novo,),
        ).fetchone()
        if not row_novo:
            raise UndoObsoletoError(
                f"Não é possível desfazer o despejo: registro #{rid_novo} não encontrado.",
                reason="nao_encontrado",
                rid=rid_novo,
            )
        if row_novo[1] != "ATIVO":
            raise UndoObsoletoError(
                f"Não é possível desfazer o despejo: registro #{rid_novo} já foi finalizado.",
                reason="ja_finalizado",
                rid=rid_novo,
            )
        cur_del = conn.execute(
            "DELETE FROM registros WHERE id=? AND status='ATIVO'",
            (rid_novo,),
        )
        if cur_del.rowcount != 1:
            raise sqlite3.OperationalError(
                f"Falha ao remover entrada do despejo #{rid_novo}: {cur_del.rowcount} linha(s) afetada(s)."
            )
        for rid_ant in encerrados:
            row = conn.execute(
                "SELECT id, matricula, data, status FROM registros WHERE id=?",
                (rid_ant,),
            ).fetchone()
            if not row:
                raise ReaberturaBloqueadaError(
                    f"Registro {rid_ant} não encontrado para reabertura.",
                    reason="nao_encontrado",
                    rid=rid_ant,
                )
            if row[3] == "ATIVO":
                raise UndoObsoletoError(
                    f"Não é possível desfazer o despejo: registro #{rid_ant} já está ativo.",
                    reason="ja_ativo_mesmo_registro",
                    rid=rid_ant,
                )
            _validar_reabertura_conn(
                conn,
                rid=rid_ant,
                matricula=row[1],
                data_str=row[2],
                ref_dt=ref_dt,
            )
            cur_upd = conn.execute(
                "UPDATE registros SET saida=NULL, status='ATIVO' WHERE id=? AND status!='ATIVO'",
                (rid_ant,),
            )
            if cur_upd.rowcount != 1:
                raise sqlite3.OperationalError(
                    f"Falha ao reabrir ocupante #{rid_ant} no despejo: {cur_upd.rowcount} linha(s) afetada(s)."
                )
        for m in orfaos_remover or []:
            m_norm = m.strip() if isinstance(m, str) else ""
            if m_norm:
                conn.execute(
                    """INSERT INTO orfaos_avisos_pendentes (matricula, acao)
                       VALUES (?, 'remove')
                       ON CONFLICT(matricula) DO UPDATE SET acao='remove'""",
                    (m_norm,),
                )
        for m in orfaos_restaurar or []:
            m_norm = m.strip() if isinstance(m, str) else ""
            if m_norm:
                conn.execute(
                    """INSERT INTO orfaos_avisos_pendentes (matricula, acao)
                       VALUES (?, 'add')
                       ON CONFLICT(matricula) DO UPDATE SET acao='add'""",
                    (m_norm,),
                )


@safe_query(None)
def buscar_registro_ativo(matricula: str) -> int | None:
    with get_conn() as conn:
        row = conn.execute(
            """SELECT id FROM registros
               WHERE matricula=? AND status='ATIVO'
               ORDER BY id DESC LIMIT 1""",
            (matricula,),
        ).fetchone()
    return row[0] if row else None


@safe_query(None)
def buscar_registro_por_id(rid: int) -> tuple | None:
    with get_conn() as conn:
        return conn.execute(
            """SELECT id,nome,matricula,data,entrada,saida,maquina,bolsista,status
               FROM registros WHERE id=?""",
            (rid,),
        ).fetchone()


def atualizar_registro(
    rid: int,
    nome: str,
    data: str,
    entrada: str,
    saida: str,
    maquina: str,
    *,
    status: str | None = None,
    data_ref: str | date | datetime | None = None,
) -> None:
    nova_saida = saida or None
    novo_status = (
        status
        if status in ("ATIVO", "FINALIZADO")
        else ("FINALIZADO" if nova_saida else "ATIVO")
    )
    ref_dt = _coercionar_data_ref(data_ref)
    with _transacao_imediata() as conn:
        row = conn.execute(
            "SELECT id, matricula, data, status FROM registros WHERE id=?",
            (rid,),
        ).fetchone()
        if not row:
            raise ValueError(f"Registro {rid} não encontrado.")
        if novo_status == "ATIVO":
            _validar_reabertura_conn(
                conn,
                rid=rid,
                matricula=row[1],
                data_str=data,
                ref_dt=ref_dt,
                data_original_str=(row[2] if row[3] != "ATIVO" else None),
            )
        conn.execute(
            "UPDATE registros SET nome=?, data=?, entrada=?, saida=?, maquina=?, status=? WHERE id=?",
            (nome, data, entrada, nova_saida, maquina, novo_status, rid),
        )


def reverter_edicao_db(
    antes: dict,
    data_ref: str | date | datetime | None = None,
) -> None:
    """Restaura o estado anterior de uma edição (e nome do aluno) em transação única."""
    if not isinstance(antes, dict) or antes.get("id") is None:
        raise UndoObsoletoError(
            "Não é possível desfazer a edição: snapshot inválido (ID ausente).",
            reason="snapshot_invalido",
            rid=None,
        )
    rid = antes["id"]
    nova_saida = antes.get("saida") or None
    status_orig = antes.get("status")
    novo_status = (
        status_orig
        if status_orig in ("ATIVO", "FINALIZADO")
        else ("FINALIZADO" if nova_saida else "ATIVO")
    )
    ref_dt = _coercionar_data_ref(data_ref)
    with _transacao_imediata() as conn:
        row = conn.execute(
            "SELECT id, matricula, data, status FROM registros WHERE id=?",
            (rid,),
        ).fetchone()
        if not row:
            raise UndoObsoletoError(
                f"Não é possível desfazer a edição: registro #{rid} não encontrado.",
                reason="nao_encontrado",
                rid=rid,
            )
        if novo_status == "ATIVO":
            _validar_reabertura_conn(
                conn,
                rid=rid,
                matricula=row[1],
                data_str=antes["data"],
                ref_dt=ref_dt,
                data_original_str=(row[2] if row[3] != "ATIVO" else None),
            )
        conn.execute(
            "UPDATE registros SET nome=?, data=?, entrada=?, saida=?, maquina=?, status=? WHERE id=?",
            (
                antes["nome"],
                antes["data"],
                antes["entrada"],
                nova_saida,
                antes.get("maquina") or "",
                novo_status,
                rid,
            ),
        )
        matricula = antes.get("matricula")
        if matricula:
            conn.execute(
                "UPDATE alunos SET nome=? WHERE matricula=?",
                (antes["nome"], matricula),
            )
            conn.execute(
                "UPDATE registros SET nome=? WHERE matricula=?",
                (antes["nome"], matricula),
            )


def capturar_e_deletar_registro(rid: int) -> dict | None:
    """Captura as 11 colunas do registro e o remove atomicamente na mesma transação."""
    with _transacao_imediata() as conn:
        row = conn.execute(
            """SELECT id, matricula, nome, data, entrada, saida, maquina,
                      bolsista, status, ignorar, exportado
               FROM registros WHERE id=?""",
            (rid,),
        ).fetchone()
        if not row:
            return None
        cur = conn.execute("DELETE FROM registros WHERE id=?", (rid,))
        if cur.rowcount != 1:
            raise sqlite3.OperationalError(
                f"Falha ao remover registro #{rid}: {cur.rowcount} linha(s) afetada(s)."
            )
        return {
            "id": row[0],
            "matricula": row[1],
            "nome": row[2],
            "data": row[3],
            "entrada": row[4],
            "saida": row[5],
            "maquina": row[6],
            "bolsista": row[7],
            "status": row[8],
            "ignorar": row[9],
            "exportado": row[10],
        }


def deletar_registro(rid: int) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM registros WHERE id=?", (rid,))


def restaurar_registro_db(campos: dict, data_ref: str | date | datetime | None = None) -> None:
    """Recria um registro deletado com todas as 11 colunas originais, sem sobrescrever IDs ocupados."""
    if not isinstance(campos, dict) or campos.get("id") is None:
        raise RestauracaoConflitoError(
            "Snapshot inválido para restauração (ID ausente).",
            reason="snapshot_invalido",
            rid=None,
        )
    rid = campos["id"]
    payload = {
        "id": rid,
        "matricula": campos.get("matricula"),
        "nome": campos.get("nome"),
        "data": campos.get("data"),
        "entrada": campos.get("entrada"),
        "saida": campos.get("saida"),
        "maquina": campos.get("maquina"),
        "bolsista": campos.get("bolsista"),
        "status": campos.get("status"),
        "ignorar": campos["ignorar"] if "ignorar" in campos else 0,
        "exportado": campos["exportado"] if "exportado" in campos else 0,
    }
    ref_dt = _coercionar_data_ref(data_ref)
    with _transacao_imediata() as conn:
        ocupado = conn.execute(
            "SELECT id FROM registros WHERE id=?",
            (rid,),
        ).fetchone()
        if ocupado:
            raise RestauracaoConflitoError(
                f"Não é possível restaurar o registro #{rid}: ID já está ocupado.",
                reason="id_ocupado",
                rid=rid,
            )
        if payload["status"] == "ATIVO":
            _validar_reabertura_conn(
                conn,
                rid=rid,
                matricula=payload["matricula"],
                data_str=payload["data"],
                ref_dt=ref_dt,
            )
        try:
            conn.execute(
                """INSERT INTO registros
                   (id,matricula,nome,data,entrada,saida,maquina,bolsista,status,ignorar,exportado)
                   VALUES (:id,:matricula,:nome,:data,:entrada,:saida,:maquina,:bolsista,:status,:ignorar,:exportado)""",
                payload,
            )
        except sqlite3.IntegrityError as exc:
            raise RestauracaoConflitoError(
                f"Não é possível restaurar o registro #{rid}: ID já está ocupado.",
                reason="id_ocupado",
                rid=rid,
            ) from exc


def _parse_data_calendario(valor: str) -> date | None:
    """Interpreta string D/M/YYYY ou DD/MM/YYYY válida no calendário (ano de 4 dígitos)."""
    if not valor or not isinstance(valor, str):
        return None
    s = valor.strip()
    partes = s.split("/")
    if len(partes) != 3:
        return None
    d_str, m_str, y_str = partes
    if not (1 <= len(d_str) <= 2 and d_str.isdigit()):
        return None
    if not (1 <= len(m_str) <= 2 and m_str.isdigit()):
        return None
    if not (len(y_str) == 4 and y_str.isdigit() and y_str[0] != "0"):
        return None
    try:
        return date(int(y_str), int(m_str), int(d_str))
    except ValueError:
        return None


def _parse_mes_ano_param(mes: str) -> tuple[int, int] | None:
    """Interpreta parâmetro mensal 'MM/YYYY' ou 'M/YYYY' retornando (ano, mes)."""
    if not mes or not isinstance(mes, str):
        return None
    partes = mes.strip().split("/")
    if len(partes) != 2:
        return None
    m_str, y_str = partes
    if not (1 <= len(m_str) <= 2 and m_str.isdigit()):
        return None
    if not (len(y_str) == 4 and y_str.isdigit() and y_str[0] != "0"):
        return None
    m_int, y_int = int(m_str), int(y_str)
    if not (1 <= m_int <= 12):
        return None
    return (y_int, m_int)


@safe_query([])
def buscar_registros_por_mes(mes: str) -> list[tuple]:
    ym = _parse_mes_ano_param(mes)
    if ym is None:
        return []
    yyyy, mm = ym
    p_pad = f"%/{mm:02d}/{yyyy:04d}"
    p_raw = f"%/{mm}/{yyyy:04d}"
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT id,nome,matricula,data,entrada,saida,maquina,bolsista,status
               FROM registros WHERE data LIKE ? OR data LIKE ? ORDER BY id DESC""",
            (p_pad, p_raw),
        ).fetchall()
    resultado = []
    for r in rows:
        dt = _parse_data_calendario(r[3])
        if dt is not None and dt.year == yyyy and dt.month == mm:
            resultado.append(r)
    return resultado


@safe_query([])
def buscar_registros_orfaos(data_ref: str | date | datetime | None = None) -> list[tuple]:
    if isinstance(data_ref, datetime):
        ref_dt = data_ref.date()
    elif isinstance(data_ref, date):
        ref_dt = data_ref
    elif isinstance(data_ref, str):
        ref_dt = _parse_data_calendario(data_ref) or datetime.now().date()
    else:
        ref_dt = datetime.now().date()

    with get_conn() as conn:
        rows = conn.execute(
            """SELECT id, nome, matricula, data, entrada FROM registros
               WHERE status='ATIVO'"""
        ).fetchall()

    orfaos = []
    for r in rows:
        dt = _parse_data_calendario(r[3])
        if dt is not None and dt < ref_dt:
            orfaos.append(r)
    return orfaos


def _coercionar_data_ref(data_ref: str | date | datetime | None) -> date:
    if isinstance(data_ref, datetime):
        return data_ref.date()
    if isinstance(data_ref, date):
        return data_ref
    if isinstance(data_ref, str):
        return _parse_data_calendario(data_ref) or datetime.now().date()
    return datetime.now().date()


def encerrar_registros_orfaos_db(data_ref: str | date | datetime | None = None) -> list[dict]:
    """Encerra atomicamente registros ATIVOS com data válida anterior a data_ref.

    Em transação única, marca ``saida=NULL, status='FINALIZADO'`` e grava matrículas
    não vazias na outbox ``orfaos_avisos_pendentes`` para entrega resiliente em JSON.
    """
    ref_dt = _coercionar_data_ref(data_ref)
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT id, nome, matricula, data, entrada FROM registros
               WHERE status='ATIVO'"""
        ).fetchall()
        orfaos = [
            r for r in rows
            if (dt := _parse_data_calendario(r[3])) is not None and dt < ref_dt
        ]
        if not orfaos:
            return []
        encerrados: list[dict] = []
        for r in orfaos:
            rid, nome = r[0], r[1]
            matricula = r[2] if len(r) > 2 else ""
            conn.execute(
                "UPDATE registros SET saida=NULL, status='FINALIZADO' WHERE id=?",
                (rid,),
            )
            if matricula:
                conn.execute(
                    """INSERT INTO orfaos_avisos_pendentes (matricula, acao)
                       VALUES (?, 'add')
                       ON CONFLICT(matricula) DO UPDATE SET acao='add'""",
                    (matricula,),
                )
            encerrados.append(
                {"tipo": "saida", "rid": rid, "nome": nome, "matricula": matricula}
            )
        return encerrados


@safe_query([])
def buscar_avisos_orfaos_pendentes() -> list[str]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT matricula FROM orfaos_avisos_pendentes WHERE acao='add' ORDER BY matricula"
        ).fetchall()
    return [r[0] for r in rows if r[0]]


@safe_query([])
def buscar_operacoes_orfaos_pendentes() -> list[tuple[str, str]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT matricula, acao FROM orfaos_avisos_pendentes ORDER BY matricula"
        ).fetchall()
    return [(r[0], r[1]) for r in rows if r[0]]


def limpar_avisos_orfaos_pendentes(matriculas: list[str]) -> None:
    if not matriculas:
        return
    with get_conn() as conn:
        conn.executemany(
            "DELETE FROM orfaos_avisos_pendentes WHERE matricula=?",
            [(m,) for m in matriculas if m],
        )


def limpar_operacoes_orfaos_pendentes(operacoes: list[tuple[str, str]]) -> None:
    if not operacoes:
        return
    with get_conn() as conn:
        conn.executemany(
            "DELETE FROM orfaos_avisos_pendentes WHERE matricula=? AND acao=?",
            [(m, a) for m, a in operacoes if m],
        )


@safe_query(0)
def contar_registros_hoje(hoje: str | date | datetime) -> int:
    if isinstance(hoje, datetime):
        ref_dt = hoje.date()
    elif isinstance(hoje, date):
        ref_dt = hoje
    elif isinstance(hoje, str):
        ref_dt = _parse_data_calendario(hoje)
        if ref_dt is None:
            return 0
    else:
        return 0
    p_pad = f"%/{ref_dt.month:02d}/{ref_dt.year:04d}%"
    p_raw = f"%/{ref_dt.month}/{ref_dt.year:04d}%"
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT data FROM registros WHERE data LIKE ? OR data LIKE ?",
            (p_pad, p_raw),
        ).fetchall()
    return sum(1 for (val,) in rows if _parse_data_calendario(val) == ref_dt)


@safe_query(0)
def contar_ativos() -> int:
    with get_conn() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM registros WHERE status='ATIVO'"
        ).fetchone()[0]


@safe_query([])
def buscar_registros_ativos_detalhes() -> list[tuple]:
    """Retorna [(id, nome, matricula, data, entrada), ...] de todos os registros com status ATIVO."""
    with get_conn() as conn:
        return conn.execute(
            """SELECT id, nome, matricula, data, entrada FROM registros
               WHERE status='ATIVO'"""
        ).fetchall()


@safe_query([])
def buscar_maquinas_ocupadas() -> list[str]:
    """Retorna lista de máquinas em uso (status ATIVO), incluindo repetições para ML."""
    with get_conn() as conn:
        return [r[0] for r in conn.execute(
            "SELECT maquina FROM registros WHERE status='ATIVO' AND maquina IS NOT NULL AND maquina != '-'"
        ).fetchall()]


@safe_query(None)
def buscar_ultimo_registro() -> tuple | None:
    with get_conn() as conn:
        return conn.execute(
            "SELECT data, entrada FROM registros ORDER BY id DESC LIMIT 1"
        ).fetchone()


@safe_query([])
def buscar_meses_com_registros() -> list[tuple[int, int]]:
    """Retorna lista de tuplas (ano, mes) decrescente dos meses que possuem registros com data válida."""
    with get_conn() as conn:
        datas = [r[0] for r in conn.execute(
            "SELECT DISTINCT data FROM registros"
        ).fetchall()]
    ym_set: set[tuple[int, int]] = set()
    for d in datas:
        dt = _parse_data_calendario(d)
        if dt is not None:
            ym_set.add((dt.year, dt.month))
    return sorted(ym_set, reverse=True)


@safe_query([])
def buscar_meses() -> list[str]:
    ym_list = buscar_meses_com_registros()
    meses = [f"{mm:02d}/{yyyy:04d}" for yyyy, mm in ym_list]
    return meses or [datetime.now().strftime("%m/%Y")]


# ── Export queries ──

@safe_query([])
def buscar_export_mes(mes: str) -> list[tuple]:
    ym = _parse_mes_ano_param(mes)
    if ym is None:
        return []
    yyyy, mm = ym
    p_pad = f"%/{mm:02d}/{yyyy:04d}"
    p_raw = f"%/{mm}/{yyyy:04d}"
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT id, data, entrada, saida, nome, matricula, maquina, bolsista
               FROM registros WHERE data LIKE ? OR data LIKE ?""",
            (p_pad, p_raw),
        ).fetchall()
    validos = []
    for rid, data, entrada, saida, nome, matricula, maquina, bolsista in rows:
        dt = _parse_data_calendario(data)
        if dt is not None and dt.year == yyyy and dt.month == mm:
            validos.append((dt, entrada or "", rid, dt.strftime("%d/%m/%Y"), entrada, saida, nome, matricula, maquina, bolsista))
    validos.sort(key=lambda item: (item[0], item[1], item[2]))
    return [item[3:] for item in validos]


@safe_query([])
def buscar_export_dia(dia: str) -> list[tuple]:
    with get_conn() as conn:
        return conn.execute(
            """SELECT data,entrada,saida,nome,matricula,maquina,bolsista
               FROM registros WHERE data=? ORDER BY entrada""",
            (dia,),
        ).fetchall()


@safe_query(([], ""))
def buscar_export_ontem() -> tuple[list[tuple], str]:
    """Retorna (dados, label_data) do dia anterior."""
    ontem = (date.today() - timedelta(days=1)).strftime("%d/%m/%Y")
    with get_conn() as conn:
        dados = conn.execute(
            """SELECT data,entrada,saida,nome,matricula,maquina,bolsista
               FROM registros WHERE data=? ORDER BY entrada""",
            (ontem,),
        ).fetchall()
    return dados, ontem


@safe_query([])
def buscar_export_semana(datas: list[str]) -> list[tuple]:
    ph = ",".join("?" * len(datas))
    with get_conn() as conn:
        return conn.execute(
            f"""SELECT data,entrada,saida,nome,matricula,maquina,bolsista
                FROM registros WHERE data IN ({ph}) ORDER BY data, entrada""",
            datas,
        ).fetchall()


# ── Bolsistas ──

@safe_query([])
def buscar_bolsistas() -> list[str]:
    with get_conn() as conn:
        return [r[0] for r in conn.execute("SELECT nome FROM bolsistas").fetchall()]


def inserir_bolsista(nome: str) -> None:
    with get_conn() as conn:
        conn.execute("INSERT OR IGNORE INTO bolsistas (nome) VALUES (?)", (nome,))


def deletar_bolsista(nome: str) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM bolsistas WHERE nome=?", (nome,))


def renomear_bolsista_db(nome_atual: str, novo_nome: str) -> bool:
    """Renomeia um bolsista via UPDATE transacional, sem alterar o histórico em registros."""
    if not isinstance(nome_atual, str) or not nome_atual.strip():
        raise BolsistaConflitoError(
            "Nome atual do bolsista é inválido.",
            reason="nome_invalido",
            nome_atual=nome_atual if isinstance(nome_atual, str) else None,
            novo_nome=novo_nome if isinstance(novo_nome, str) else None,
        )
    if not isinstance(novo_nome, str) or not novo_nome.strip():
        raise BolsistaConflitoError(
            "O novo nome do bolsista não pode ficar vazio.",
            reason="nome_invalido",
            nome_atual=nome_atual,
            novo_nome=novo_nome if isinstance(novo_nome, str) else None,
        )
    novo = novo_nome.strip()
    with _transacao_imediata() as conn:
        existe_atual = conn.execute(
            "SELECT 1 FROM bolsistas WHERE nome=?",
            (nome_atual,),
        ).fetchone()
        if not existe_atual:
            raise BolsistaConflitoError(
                f"Bolsista '{nome_atual}' não encontrado.",
                reason="nao_encontrado",
                nome_atual=nome_atual,
                novo_nome=novo,
            )
        if novo == nome_atual:
            return False
        existe_novo = conn.execute(
            "SELECT 1 FROM bolsistas WHERE nome=?",
            (novo,),
        ).fetchone()
        if existe_novo:
            raise BolsistaConflitoError(
                f"Já existe um bolsista cadastrado como '{novo}'. Os dois nomes foram preservados.",
                reason="ja_existe",
                nome_atual=nome_atual,
                novo_nome=novo,
            )
        try:
            cur = conn.execute(
                "UPDATE bolsistas SET nome=? WHERE nome=?",
                (novo, nome_atual),
            )
        except sqlite3.IntegrityError as exc:
            raise BolsistaConflitoError(
                f"Já existe um bolsista cadastrado como '{novo}'. Os dois nomes foram preservados.",
                reason="ja_existe",
                nome_atual=nome_atual,
                novo_nome=novo,
            ) from exc
        if cur.rowcount != 1:
            raise sqlite3.OperationalError(
                f"Falha ao renomear bolsista '{nome_atual}': {cur.rowcount} linha(s) afetada(s)."
            )
        return True


def importar_bolsistas_db(nomes: list[str]) -> dict:
    """Importa uma lista de nomes de bolsistas em transação única usando cursor.rowcount."""
    limpos = [n.strip() for n in nomes if isinstance(n, str) and n.strip()]
    if not limpos:
        return {"inseridos": 0, "ignorados": 0}
    inseridos = 0
    ignorados = 0
    with _transacao_imediata() as conn:
        for nome in limpos:
            cur = conn.execute(
                "INSERT OR IGNORE INTO bolsistas (nome) VALUES (?)",
                (nome,),
            )
            if cur.rowcount == 1:
                inseridos += 1
            else:
                ignorados += 1
    return {"inseridos": inseridos, "ignorados": ignorados}
