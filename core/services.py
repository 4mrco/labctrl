import sqlite3
import copy
import hashlib
import json
import os
import queue
import re
import shutil
import glob
import stat
import subprocess
import tempfile
import csv
import logging
import threading
import urllib.request
import urllib.error
import zipfile
from collections import defaultdict, deque
from datetime import date, datetime, timedelta

from core.config import CONFIG_FILE, EXPORT_DIR, DB_FILE, LOG_FILE, BASE_DIR, VERSAO_ATUAL, NOMES_MESES
from core.database import (
    BolsistaConflitoError,
    ReaberturaBloqueadaError,
    RestauracaoConflitoError,
    SaidaLoteInvalidaError,
    UndoObsoletoError,
)

log = logging.getLogger(__name__)


def configurar_logging(log_path: str | None = None) -> str:
    """Configura de forma idempotente o FileHandler global para lab.log no diretório da instalação."""
    target_path = os.path.abspath(log_path or LOG_FILE)
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.ERROR)

    for h in list(root_logger.handlers):
        if isinstance(h, logging.FileHandler):
            h_path = os.path.abspath(getattr(h, "baseFilename", ""))
            if h_path == target_path:
                if os.path.exists(target_path):
                    return target_path
                try:
                    h.close()
                except Exception:
                    pass
                root_logger.removeHandler(h)

    os.makedirs(os.path.dirname(target_path), exist_ok=True)
    handler = logging.FileHandler(target_path, mode="a", encoding="utf-8", delay=False)
    handler.setLevel(logging.ERROR)
    handler.setFormatter(
        logging.Formatter(
            fmt="%(asctime)s [%(levelname)s] %(message)s",
            datefmt="%d/%m/%Y %H:%M:%S",
        )
    )
    root_logger.addHandler(handler)
    return target_path


# ─────────────────────────────────────────────
# Importações de database ficam aqui para evitar
# importação circular (database ← config, services ← database)
# ─────────────────────────────────────────────
def _get_db():
    from core import database as db
    return db


DEFAULT_CONFIG = {
    "exported_months": [],
    "ultimo_bolsista": None,
    "turno_inicio_iso": "",
    "modo_ui": "kiosk",
    "kiosk_fullscreen": False,
    "kiosk_enter_confirm": True,
    "layout": "lab_informatica",
    "open_export_folder": True,
    "escolher_maquina_entrada": False,
    "ultimo_backup": "",
    "versao_registrada": "",
    "popup_expira_em": "",
    "confirmar_saida": True,
    "dashboard_idle_kiosk_ativo": True,
    "dashboard_idle_kiosk_s": 180,
    "backups_diarios": {},
    "orfaos_sem_saida": [],
    "maquinas_defeito": {},
    "repo_updater_owner": "4mrco",
    "repo_updater_name": "labctrl",
    "ota_postergado_em": "",
    "sheets_webhook_url": "",
    "sheets_webhook_token": "",
    "sheets_synced_months": [],
}


class ConfigWriteBlockedError(OSError):
    """Impede sobrescrever config.json quando leitura ou preservação do original falhou."""


_config_blocked_paths: dict[str, dict] = {}
_ultimo_diagnostico_config: dict | None = None


def resetar_estado_config_runtime() -> None:
    """Limpa bloqueios e diagnóstico em memória da configuração (útil em testes/reinício)."""
    global _ultimo_diagnostico_config
    _config_blocked_paths.clear()
    _ultimo_diagnostico_config = None


def config_escrita_bloqueada(config_path: str | None = None) -> bool:
    """Retorna True se a gravação no arquivo de configuração estiver bloqueada."""
    abs_path = os.path.abspath(config_path or CONFIG_FILE)
    return abs_path in _config_blocked_paths


def obter_diagnostico_config() -> dict | None:
    """Retorna cópia do último diagnóstico sanitizado de leitura/recuperação do config.json."""
    if _ultimo_diagnostico_config is None:
        return None
    return copy.deepcopy(_ultimo_diagnostico_config)


def _registrar_diagnostico_config(
    status: str,
    reason: str,
    message: str,
    *,
    config_path: str,
    backup_path: str | None = None,
    write_blocked: bool = False,
) -> None:
    global _ultimo_diagnostico_config
    _ultimo_diagnostico_config = {
        "status": status,
        "reason": reason,
        "message": message,
        "config_path": config_path,
        "backup_path": backup_path,
        "write_blocked": write_blocked,
    }


def _aplicar_permissao_privada(path: str) -> None:
    if os.name == "posix":
        os.chmod(path, 0o600)


def _escrever_bytes_atomico(dest_path: str, data: bytes, *, prefix: str) -> None:
    parent = os.path.dirname(os.path.abspath(dest_path))
    os.makedirs(parent, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=parent,
            prefix=prefix,
            suffix=".tmp",
            delete=False,
        ) as f:
            tmp_path = f.name
            _aplicar_permissao_privada(tmp_path)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        _aplicar_permissao_privada(tmp_path)
        os.replace(tmp_path, dest_path)
        tmp_path = None
        _aplicar_permissao_privada(dest_path)
    finally:
        if tmp_path is not None and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _preservar_config_corrompido(config_path: str, raw_bytes: bytes) -> str:
    ts = agora().strftime("%Y%m%d_%H%M%S")
    backup_path = f"{config_path}.corrupt.{ts}"
    suffix = 1
    while os.path.exists(backup_path):
        backup_path = f"{config_path}.corrupt.{ts}_{suffix}"
        suffix += 1
    _escrever_bytes_atomico(
        backup_path,
        raw_bytes,
        prefix=f".{os.path.basename(config_path)}.corrupt.",
    )
    return backup_path


def save_config(cfg: dict) -> None:
    abs_path = os.path.abspath(CONFIG_FILE)
    blocked = _config_blocked_paths.get(abs_path)
    if blocked is not None:
        raise ConfigWriteBlockedError(blocked["message"])
    payload = json.dumps(cfg, indent=2, ensure_ascii=False).encode("utf-8")
    _escrever_bytes_atomico(
        abs_path,
        payload,
        prefix=f".{os.path.basename(abs_path)}.",
    )


def load_config() -> dict:
    abs_path = os.path.abspath(CONFIG_FILE)
    default = copy.deepcopy(DEFAULT_CONFIG)

    try:
        with open(abs_path, "rb") as f:
            raw_bytes = f.read()
    except FileNotFoundError:
        _config_blocked_paths.pop(abs_path, None)
        try:
            save_config(default)
            _registrar_diagnostico_config(
                "created",
                "missing",
                "Arquivo config.json ausente; configuração padrão criada.",
                config_path=abs_path,
            )
        except OSError as exc:
            err_info = exc.strerror or type(exc).__name__
            msg = f"Não foi possível criar config.json padrão ({err_info})."
            log.error("%s", msg)
            _registrar_diagnostico_config(
                "write_error",
                "missing",
                msg,
                config_path=abs_path,
            )
        return default
    except OSError as exc:
        err_info = exc.strerror or type(exc).__name__
        msg = (
            f"Falha ao ler config.json ({err_info}). "
            "Gravação bloqueada para preservar o arquivo original; "
            "verifique permissões/disco e reinicie."
        )
        _config_blocked_paths[abs_path] = {"reason": "read_error", "message": msg}
        log.error("%s", msg)
        _registrar_diagnostico_config(
            "read_error",
            "read_error",
            msg,
            config_path=abs_path,
            write_blocked=True,
        )
        return default

    cfg = None
    corrupt_reason: str | None = None
    corrupt_detail = ""

    if not raw_bytes.strip():
        corrupt_reason = "empty"
        corrupt_detail = "arquivo vazio"
    else:
        raw_text: str | None = None
        try:
            raw_text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            corrupt_reason = "invalid_encoding"
            corrupt_detail = "codificação UTF-8 inválida"

        if raw_text is not None:
            try:
                cfg = json.loads(raw_text)
            except json.JSONDecodeError as exc:
                corrupt_reason = "invalid_json"
                corrupt_detail = f"JSON inválido (linha {exc.lineno}, coluna {exc.colno})"
            else:
                if not isinstance(cfg, dict):
                    corrupt_reason = "invalid_root"
                    corrupt_detail = f"raiz incompatível ({type(cfg).__name__})"

    if corrupt_reason is not None:
        try:
            backup_path = _preservar_config_corrompido(abs_path, raw_bytes)
        except OSError as exc:
            err_info = exc.strerror or type(exc).__name__
            msg = (
                f"config.json corrompido ({corrupt_detail}) e falha ao preservar "
                f"backup .corrupt ({err_info}). Gravação bloqueada para evitar perda do original."
            )
            _config_blocked_paths[abs_path] = {"reason": "preserve_error", "message": msg}
            log.error("%s", msg)
            _registrar_diagnostico_config(
                "preserve_error",
                corrupt_reason,
                msg,
                config_path=abs_path,
                write_blocked=True,
            )
            return default

        _config_blocked_paths.pop(abs_path, None)
        try:
            save_config(default)
            msg = (
                f"config.json recuperado ({corrupt_detail}); "
                f"original preservado em {os.path.basename(backup_path)}."
            )
            log.error("%s", msg)
            _registrar_diagnostico_config(
                "recovered",
                corrupt_reason,
                msg,
                config_path=abs_path,
                backup_path=backup_path,
            )
        except OSError as exc:
            err_info = exc.strerror or type(exc).__name__
            msg = (
                f"Original preservado em {os.path.basename(backup_path)}, "
                f"mas falhou ao gravar config.json padrão ({err_info})."
            )
            log.error("%s", msg)
            _registrar_diagnostico_config(
                "write_error",
                corrupt_reason,
                msg,
                config_path=abs_path,
                backup_path=backup_path,
            )
        return default

    _config_blocked_paths.pop(abs_path, None)
    if os.name == "posix":
        try:
            if stat.S_IMODE(os.stat(abs_path).st_mode) & 0o077:
                os.chmod(abs_path, 0o600)
        except OSError:
            pass

    if "backups_diarios" not in cfg or not isinstance(cfg["backups_diarios"], dict):
        legacy = cfg.get("ultimo_backup", "")
        legacy_str = legacy.strip() if isinstance(legacy, str) else ""
        cfg["backups_diarios"] = {"12": legacy_str, "17": legacy_str} if legacy_str else {}

    for k, v in DEFAULT_CONFIG.items():
        if k not in cfg:
            cfg[k] = copy.deepcopy(v)

    if not isinstance(cfg.get("maquinas_defeito"), dict):
        cfg["maquinas_defeito"] = {}

    for list_key in ("sheets_synced_months", "exported_months", "orfaos_sem_saida"):
        if not isinstance(cfg.get(list_key), list):
            cfg[list_key] = []

    for str_key in ("sheets_webhook_url", "sheets_webhook_token"):
        val = cfg.get(str_key)
        cfg[str_key] = val.strip() if isinstance(val, str) else ""

    _registrar_diagnostico_config(
        "ok",
        "ok",
        "Configuração carregada.",
        config_path=abs_path,
    )
    return cfg


def _validar_coord_par(val, contexto: str) -> bool:
    return (
        isinstance(val, (list, tuple))
        and len(val) == 2
        and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in val)
    )


def load_layout(name: str = "lab_informatica") -> dict:
    """Carrega e valida os dados de planta física confinados em layouts/<name>.json."""
    if not isinstance(name, str):
        raise ValueError(f"Nome de layout inválido: {name!r}")
    clean = name.strip()
    if clean.lower().endswith(".json"):
        clean = clean[:-5]
    if (
        not clean
        or "\x00" in clean
        or "/" in clean
        or "\\" in clean
        or ".." in clean
        or os.path.basename(clean) != clean
    ):
        raise ValueError(f"Nome de layout inválido ou fora de layouts/: {name!r}")

    layouts_dir = os.path.realpath(os.path.join(BASE_DIR, "layouts"))
    candidate = os.path.join(layouts_dir, f"{clean}.json")
    layout_path = os.path.realpath(candidate)
    try:
        common = os.path.commonpath([layouts_dir, layout_path])
    except ValueError as e:
        raise ValueError(f"Caminho de layout fora de layouts/: {name!r}") from e
    if common != layouts_dir or layout_path == layouts_dir:
        raise ValueError(f"Caminho de layout fora de layouts/: {name!r}")

    if not os.path.isfile(layout_path):
        raise FileNotFoundError(f"Arquivo de layout não encontrado: {layout_path}")
    try:
        with open(layout_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise ValueError(f"Layout '{clean}' inválido (JSON corrompido): {e}") from e
    if not isinstance(data, dict):
        raise ValueError(f"Layout '{clean}' malformado: raiz deve ser objeto JSON.")

    required_keys = {"width", "height", "table_size", "tables", "desk_poly", "bolsista_pos", "pcs", "ml_slots"}
    missing = required_keys - set(data.keys())
    if missing:
        raise ValueError(f"Layout '{clean}' malformado. Chaves ausentes: {', '.join(sorted(missing))}")

    for dim in ("width", "height"):
        val = data[dim]
        if not isinstance(val, (int, float)) or isinstance(val, bool) or val <= 0:
            raise ValueError(f"Layout '{clean}' malformado: '{dim}' deve ser número positivo.")
    if not _validar_coord_par(data["table_size"], "table_size"):
        raise ValueError(f"Layout '{clean}' malformado: 'table_size' inválido.")
    if not isinstance(data["tables"], list) or not all(_validar_coord_par(t, "tables") for t in data["tables"]):
        raise ValueError(f"Layout '{clean}' malformado: 'tables' inválido.")
    if (
        not isinstance(data["desk_poly"], list)
        or len(data["desk_poly"]) < 6
        or len(data["desk_poly"]) % 2 != 0
        or not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in data["desk_poly"])
    ):
        raise ValueError(f"Layout '{clean}' malformado: 'desk_poly' inválido.")
    if not _validar_coord_par(data["bolsista_pos"], "bolsista_pos"):
        raise ValueError(f"Layout '{clean}' malformado: 'bolsista_pos' inválido.")
    for mapa_key in ("pcs", "ml_slots"):
        mapa = data[mapa_key]
        if not isinstance(mapa, dict) or not all(_validar_coord_par(pos, mapa_key) for pos in mapa.values()):
            raise ValueError(f"Layout '{clean}' malformado: '{mapa_key}' inválido.")
    return data


def obter_maquinas_layout(config: dict | None = None) -> list[str]:
    """Retorna as opções de máquina alinhadas com a planta ativa (com fallback seguro)."""
    layout_name = (config or {}).get("layout", "lab_informatica") if isinstance(config, dict) else "lab_informatica"
    try:
        data = load_layout(layout_name)
    except Exception as e:
        log.warning("Falha ao carregar layout '%s' para opções de máquina: %s", layout_name, e)
        return ["-", "ML"] + [f"{i:02}" for i in range(1, 21)]
    pcs = sorted(
        data["pcs"].keys(),
        key=lambda k: (0, int(k)) if str(k).isdigit() else (1, str(k)),
    )
    opcoes = ["-"]
    if data.get("ml_slots"):
        opcoes.append("ML")
    opcoes.extend(pcs)
    return opcoes


def get_export_dir() -> str:
    """Get the base export directory, creating it if needed."""
    os.makedirs(EXPORT_DIR, exist_ok=True)
    return EXPORT_DIR


def get_month_export_dir(mes: str | None = None) -> str:
    """Get the export directory for a specific month (YYYY-MM format).

    Creates the directory if it doesn't exist.
    """
    if mes is None:
        mes = agora().strftime("%Y-%m")
    month_dir = os.path.join(EXPORT_DIR, mes)
    os.makedirs(month_dir, exist_ok=True)
    return month_dir


_DATA_BR_RE = re.compile(r"^(\d{1,2})/(\d{1,2})/([1-9]\d{3})$")
_MES_ANO_RE = re.compile(r"^(\d{1,2})/([1-9]\d{3})$")


def parse_data_br(valor: str) -> date | None:
    """Interpreta string D/M/YYYY ou DD/MM/YYYY válida no calendário (ano de 4 dígitos)."""
    if not valor or not isinstance(valor, str):
        return None
    s = valor.strip()
    m = _DATA_BR_RE.fullmatch(s)
    if not m:
        return None
    try:
        return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    except ValueError:
        return None


def normalizar_data_br(valor: str) -> str:
    """Valida e retorna a data no formato canônico DD/MM/YYYY ou lança ValueError."""
    dt = parse_data_br(valor)
    if dt is None:
        raise ValueError(f"Data inválida (esperado DD/MM/AAAA): {valor!r}")
    return dt.strftime("%d/%m/%Y")


def parse_mes_ano(mes: str) -> tuple[int, int] | None:
    """Interpreta 'MM/YYYY' ou 'M/YYYY' retornando (ano, mes)."""
    if not mes or not isinstance(mes, str):
        return None
    m = _MES_ANO_RE.fullmatch(mes.strip())
    if not m:
        return None
    mm, yyyy = int(m.group(1)), int(m.group(2))
    if not (1 <= mm <= 12):
        return None
    return (yyyy, mm)


def normalizar_mes_ano(mes: str) -> str:
    """Valida e retorna o mês no formato canônico MM/YYYY ou lança ValueError."""
    ym = parse_mes_ano(mes)
    if ym is None:
        raise ValueError(f"Mês inválido (esperado MM/YYYY): {mes!r}")
    return f"{ym[1]:02d}/{ym[0]:04d}"


def agora() -> datetime:
    return datetime.now()


def calcular_tempo(entrada: str, saida: str, data: str) -> str:
    if not entrada or not saida:
        return ""
    fmt = "%d/%m/%Y %H:%M"
    try:
        d_norm = normalizar_data_br(data) if parse_data_br(str(data or "")) else data
        delta = (
            datetime.strptime(f"{d_norm} {saida}", fmt)
            - datetime.strptime(f"{d_norm} {entrada}", fmt)
        )
        total_seconds = delta.total_seconds()
        if total_seconds < 0:
            return "—"
        m = int(total_seconds // 60)
        return f"{m // 60:02}:{m % 60:02}"
    except Exception:
        return ""


def mes_anterior() -> str:
    hoje = agora().date()
    if hoje.month == 1:
        return f"12/{hoje.year - 1}"
    return f"{hoje.month - 1:02}/{hoje.year}"


PORTUGUESE_CONNECTORS = {"da", "de", "do", "das", "dos", "e"}
_ML_SLOT_RE = re.compile(r"^ML[\s\-]*(\d+)$", re.IGNORECASE)


def formatar_maquina_edicao(valor: str) -> str:
    """Formata o identificador da máquina preservando ML e slots ML-X."""
    if not valor:
        return ""
    s = str(valor).strip()
    if not s:
        return ""
    if s == "-":
        return "-"
    upper = s.upper()
    if upper == "ML":
        return "ML"
    m = _ML_SLOT_RE.fullmatch(s)
    if m:
        return f"ML-{int(m.group(1))}"
    if upper.startswith("ML"):
        return upper
    if s.isascii() and s.isdigit() and len(s) == 1:
        return s.zfill(2)
    return s


def obter_config_idle_dashboard(config: dict | None) -> tuple[bool, int]:
    """Retorna (ativo, timeout_segundos) para o retorno automático Dashboard → Kiosk."""
    cfg = config if isinstance(config, dict) else {}
    ativo = bool(cfg.get("dashboard_idle_kiosk_ativo", True))
    raw_s = cfg.get("dashboard_idle_kiosk_s", 180)
    if isinstance(raw_s, int) and not isinstance(raw_s, bool):
        timeout_s = max(30, min(3600, raw_s))
    else:
        timeout_s = 180
    return ativo, timeout_s


def validar_matricula_comum(matricula: str) -> bool:
    """Aceita matrícula comum com exatamente 6 dígitos ASCII (inclusive zero à esquerda)."""
    return (
        isinstance(matricula, str)
        and len(matricula) == 6
        and matricula.isascii()
        and matricula.isdigit()
    )


def validar_entrada_nome(proposed: str, max_len: int = 60) -> bool:
    if not isinstance(proposed, str) or len(proposed) > max_len:
        return False
    return all(ch.isalpha() or ch in (" ", "-", "'") for ch in proposed)


def validar_nome_completo(nome: str, min_letras: int = 3, max_len: int = 60) -> tuple[bool, str]:
    """Valida nome no envio/salvamento (vazio, caracteres permitidos e mínimo de letras)."""
    s = (nome or "").strip()
    if not s:
        return False, "Informe o nome para continuar."
    if not validar_entrada_nome(s, max_len=max_len):
        return False, "Use apenas letras, espaços, hífen (-) ou apóstrofo (')."
    if sum(1 for ch in s if ch.isalpha()) < min_letras:
        return False, f"O nome deve ter pelo menos {min_letras} letras."
    return True, ""


def normalizar_nome(nome: str) -> str:
    """Normalize a name: capitalize first letter of each word, keep connectors lowercase."""
    if not nome:
        return nome
    # Remove extra spaces and split
    palavras = nome.strip().split()
    if not palavras:
        return nome
    resultado = []
    for i, palavra in enumerate(palavras):
        palavra_lower = palavra.lower()
        # First word always capitalized, or non-connectors
        if i == 0 or palavra_lower not in PORTUGUESE_CONNECTORS:
            resultado.append(palavra.capitalize())
        else:
            resultado.append(palavra_lower)
    return " ".join(resultado)


def formatar_dois_nomes(nome_completo: str) -> str:
    """Retorna apenas os 2 primeiros nomes do bolsista, ignorando conectores."""
    if not nome_completo:
        return ""
    palavras = [p for p in nome_completo.strip().split() if p.lower() not in PORTUGUESE_CONNECTORS]
    if not palavras:
        palavras = nome_completo.strip().split()
    return " ".join(palavras[:2])


def normalizar_hora_turno(dt: datetime | None = None) -> str:
    """Zera minutos, segundos e microssegundos da hora base do turno."""
    if dt is None:
        dt = agora()
    return dt.replace(minute=0, second=0, microsecond=0).isoformat()


def iniciar_turno_bolsista(nome: str, config: dict) -> None:
    """Define o bolsista ativo e grava a hora cheia normalizada do início do turno."""
    config["ultimo_bolsista"] = nome
    config["turno_inicio_iso"] = normalizar_hora_turno()
    save_config(config)


def renomear_bolsista(
    nome_atual: str,
    novo_nome: str,
    config: dict | None = None,
) -> dict:
    """Renomeia bolsista atomicamente e atualiza ultimo_bolsista se for o turno ativo."""
    db = _get_db()
    renomeado = db.renomear_bolsista_db(nome_atual, novo_nome)
    novo_limpo = novo_nome.strip() if isinstance(novo_nome, str) else ""
    turno_atualizado = False
    config_persist_error: str | None = None

    if renomeado:
        try:
            cfg_exists = os.path.exists(CONFIG_FILE)
            if cfg_exists:
                cfg_disco = load_config()
                if config_escrita_bloqueada():
                    if config is None or config.get("ultimo_bolsista") == nome_atual:
                        diag = obter_diagnostico_config()
                        config_persist_error = (
                            diag["message"]
                            if diag and diag.get("message")
                            else "Gravação de config.json bloqueada."
                        )
                elif cfg_disco.get("ultimo_bolsista") == nome_atual:
                    cfg_disco["ultimo_bolsista"] = novo_limpo
                    save_config(cfg_disco)
                    turno_atualizado = True
                    if isinstance(config, dict):
                        config["ultimo_bolsista"] = novo_limpo
            elif isinstance(config, dict) and config.get("ultimo_bolsista") == nome_atual:
                cfg_disco = load_config()
                cfg_disco["ultimo_bolsista"] = novo_limpo
                save_config(cfg_disco)
                turno_atualizado = True
                config["ultimo_bolsista"] = novo_limpo
        except Exception as exc:
            config_persist_error = str(exc)
            turno_atualizado = False
            log.error(
                "Falha ao atualizar ultimo_bolsista em config.json após renomear '%s' -> '%s': %s",
                nome_atual,
                novo_limpo,
                exc,
            )

    return {
        "renomeado": renomeado,
        "nome_anterior": nome_atual,
        "novo_nome": novo_limpo,
        "turno_atualizado": turno_atualizado,
        "config_persist_error": config_persist_error,
    }


def importar_bolsistas_csv(caminho_csv: str) -> dict:
    """Lê todo o CSV e importa bolsistas em transação única, contando apenas inserções reais."""
    if not isinstance(caminho_csv, str) or not caminho_csv.strip():
        raise ValueError("Caminho do arquivo CSV inválido.")
    nomes: list[str] = []
    with open(caminho_csv, newline="", encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        for row in reader:
            if row:
                nome = row[0].strip()
                if nome:
                    nomes.append(nome)
    res = _get_db().importar_bolsistas_db(nomes)
    return {
        "inseridos": res["inseridos"],
        "ignorados": res["ignorados"],
        "total_lidos": len(nomes),
    }


def verificar_alerta_turno(config: dict, duracao_horas: int = 2) -> bool:
    """Retorna True se o turno atual atingiu/ultrapassou duracao_horas ou está ausente/vencido."""
    iso_str = config.get("turno_inicio_iso")
    if not iso_str or not isinstance(iso_str, str):
        return True
    try:
        dt_inicio = datetime.fromisoformat(iso_str)
    except Exception:
        return True
    now = agora()
    if dt_inicio.date() < now.date():
        return True
    return (now - dt_inicio) >= timedelta(hours=duracao_horas)


def registrar_defeito_maquina(config: dict, maquina: str, motivo: str) -> None:
    """Registra defeito ativo para uma máquina em config['maquinas_defeito']."""
    defeitos = config.setdefault("maquinas_defeito", {})
    if not isinstance(defeitos, dict):
        defeitos = {}
        config["maquinas_defeito"] = defeitos
    defeitos[str(maquina)] = str(motivo)
    save_config(config)


def resolver_defeito_maquina(config: dict, maquina: str) -> None:
    """Remove o defeito registrado de uma máquina em config['maquinas_defeito']."""
    defeitos = config.get("maquinas_defeito")
    if isinstance(defeitos, dict) and str(maquina) in defeitos:
        defeitos.pop(str(maquina), None)
        save_config(config)


def datas_semana_atual() -> list[str]:
    hoje    = date.today()
    segunda = hoje - timedelta(days=hoje.weekday())
    return [(segunda + timedelta(days=i)).strftime("%d/%m/%Y") for i in range(7)]


def gerar_id_servidor(nome: str) -> str:
    slug = nome.strip().lower().replace(" ", "-")
    return f"SRV-{slug}"


def calcular_estatisticas(dados: list[tuple]) -> dict:
    minutos_por_pessoa: dict[str, int] = defaultdict(int)
    visitas_por_pessoa: dict[str, int] = defaultdict(int)
    uso_maquinas:       dict[str, int] = defaultdict(int)
    horas_entrada:      dict[int, int]  = defaultdict(int)
    visitas_por_dia:    dict[str, int] = defaultdict(int)

    for data, entrada, saida, nome, matricula, maquina, _ in dados:
        chave = f"{nome} ({matricula})"
        visitas_por_pessoa[chave] += 1
        
        if data:
            visitas_por_dia[data] += 1

        if maquina and maquina not in ("-", ""):
            maq_exib = "ML" if str(maquina).startswith("ML-") else maquina
            # We track all machines, but we will exclude ML/ML-X from the top 3 later
            uso_maquinas[maq_exib] += 1
            
        if entrada:
            try:
                horas_entrada[int(entrada.split(":")[0])] += 1
            except Exception:
                pass
                
        if saida and entrada and data:
            try:
                fmt = "%d/%m/%Y %H:%M"
                delta = (
                    datetime.strptime(f"{data} {saida}", fmt)
                    - datetime.strptime(f"{data} {entrada}", fmt)
                )
                minutos_por_pessoa[chave] += int(delta.total_seconds() // 60)
            except Exception:
                pass

    total_minutos = sum(minutos_por_pessoa.values())
    tempo_total_formatado = f"{total_minutos // 60}h{total_minutos % 60:02}m"

    # Top 3 machines (excluding ML and ML-X)
    maquinas_validas = {k: v for k, v in uso_maquinas.items() if not k.startswith("ML")}
    top3 = sorted(maquinas_validas.items(), key=lambda x: -x[1])[:3]
    top3_maquinas = ", ".join(f"{k} ({v})" for k, v in top3) if top3 else "-"

    return {
        "total_visitas":      sum(visitas_por_pessoa.values()),
        "total_pessoas":      len(visitas_por_pessoa),
        "tempo_total":        tempo_total_formatado,
        "dia_pico":           max(visitas_por_dia, key=visitas_por_dia.get) if visitas_por_dia else "-",
        "top3_maquinas":      top3_maquinas,
        "visitas_por_pessoa": sorted(visitas_por_pessoa.items(), key=lambda x: -x[1]),
        "horas_por_pessoa": {
            k: f"{v // 60}h{v % 60:02}m"
            for k, v in sorted(minutos_por_pessoa.items(), key=lambda x: -x[1])
        },
        "horario_pico": (
            f"{max(horas_entrada, key=horas_entrada.get):02}:00"
            if horas_entrada else "-"
        ),
    }


# ─────────────────────────────────────────────
# SERVIÇO: BACKUP & SISTEMA
# ─────────────────────────────────────────────

DEFAULT_BACKUP_SLOTS = [(12, "12"), (17, "17")]
_MANAGED_BACKUP_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{4}(_\d{2})?$")
_ultimo_status_backup: dict | None = None


def resetar_estado_backup_runtime() -> None:
    """Limpa o último status em memória das rotinas de backup (útil para testes/reinício)."""
    global _ultimo_status_backup
    _ultimo_status_backup = None


def obter_ultimo_status_backup() -> dict | None:
    """Retorna cópia do último status estruturado de backup/manutenção/marcador."""
    if _ultimo_status_backup is None:
        return None
    return copy.deepcopy(_ultimo_status_backup)


def _registrar_status_backup(
    *,
    copia_concluida: bool,
    backup_dir: str | None = None,
    backup_db: str | None = None,
    folder_name: str | None = None,
    rotacao_pendente: bool = False,
    rotacao_erro: str | None = None,
    marcador_pendente: bool = False,
    marcador_erro: str | None = None,
    origem_ausente: bool = False,
    erro: str | None = None,
    slots_marcados: list[str] | None = None,
    slots_pendentes: list[str] | None = None,
) -> None:
    global _ultimo_status_backup
    _ultimo_status_backup = {
        "copia_concluida": bool(copia_concluida),
        "backup_dir": backup_dir,
        "backup_db": backup_db,
        "folder_name": folder_name,
        "rotacao_pendente": bool(rotacao_pendente),
        "rotacao_erro": rotacao_erro,
        "marcador_pendente": bool(marcador_pendente),
        "marcador_erro": marcador_erro,
        "origem_ausente": bool(origem_ausente),
        "erro": erro,
        "slots_marcados": list(slots_marcados) if slots_marcados else [],
        "slots_pendentes": list(slots_pendentes) if slots_pendentes else [],
    }


def _eh_diretorio_backup_gerido(backup_dir: str, entry: str) -> bool:
    """Identifica exclusivamente cópias geridas pelo app (nome no regex e apenas lab.db dentro)."""
    if not _MANAGED_BACKUP_DIR_RE.fullmatch(entry):
        return False
    full = os.path.join(backup_dir, entry)
    if not os.path.isdir(full) or os.path.islink(full):
        return False
    try:
        itens = os.listdir(full)
    except OSError:
        return False
    if itens != ["lab.db"]:
        return False
    db_file = os.path.join(full, "lab.db")
    return os.path.isfile(db_file) and not os.path.islink(db_file)


def _listar_backups_geridos(backup_dir: str) -> list[str]:
    """Lista diretórios geridos ordenados do mais antigo ao mais novo por (mtime, nome)."""
    candidatos: list[str] = []
    for entry in os.listdir(backup_dir):
        if _eh_diretorio_backup_gerido(backup_dir, entry):
            candidatos.append(os.path.join(backup_dir, entry))
    return sorted(candidatos, key=lambda p: (os.path.getmtime(p), os.path.basename(p)))


def _existe_backup_gerido_para_slot(backup_dir: str, today_str: str, min_hour: int) -> str | None:
    """Retorna o backup gerido válido mais recente do dia que atenda hora >= min_hour, ou None."""
    prefixo = f"{today_str}_"
    try:
        backups = _listar_backups_geridos(backup_dir)
    except OSError:
        return None
    for path in reversed(backups):
        nome = os.path.basename(path)
        if not nome.startswith(prefixo):
            continue
        try:
            hora = int(nome[11:13])
        except ValueError:
            continue
        if hora < min_hour:
            continue
        db_file = os.path.join(path, "lab.db")
        try:
            if os.path.getsize(db_file) > 0:
                return path
        except OSError:
            continue
    return None


def _reservar_diretorio_backup(backup_dir: str, now: datetime) -> tuple[str, str]:
    """Reserva atomicamente uma pasta de backup única, desambiguando colisões por segundo/sufixo."""
    base = now.strftime("%Y-%m-%d_%H%M")
    candidatos = [base, f"{base}_{now.second:02d}"]
    for seq in range(1, 100):
        if seq != now.second:
            candidatos.append(f"{base}_{seq:02d}")
    for nome in candidatos:
        caminho = os.path.join(backup_dir, nome)
        try:
            os.mkdir(caminho)
            return caminho, nome
        except FileExistsError:
            continue
    raise FileExistsError(f"Não foi possível reservar pasta única de backup para {base}.")


def _rotacionar_backups_geridos(
    backup_dir: str,
    max_backups: int,
    *,
    preservar: str | None = None,
) -> tuple[bool, str | None]:
    """Aplica Keep N apenas sobre backups geridos; nunca propaga falha para invalidar cópia pronta."""
    try:
        backups = _listar_backups_geridos(backup_dir)
    except OSError as e:
        log.error("Falha ao listar backups para rotação: %s", e)
        return True, str(e)

    excesso = len(backups) - max_backups
    if excesso <= 0:
        return False, None

    preservar_abs = os.path.abspath(preservar) if preservar and max_backups >= 1 else None
    rotacao_pendente = False
    erros: list[str] = []
    removidos = 0

    for path in backups:
        if removidos >= excesso:
            break
        if preservar_abs and os.path.abspath(path) == preservar_abs:
            continue
        try:
            shutil.rmtree(path)
            removidos += 1
        except OSError as e:
            rotacao_pendente = True
            erros.append(str(e))
            log.error("Falha ao remover backup antigo '%s' na rotação: %s", path, e)

    return rotacao_pendente, ("; ".join(erros) if erros else None)


def executar_backup_diario(db_path=None, max_backups=5, *, atualizar_config: bool = True) -> str:
    """Creates a timestamped backup directory using SQLite online backup and keeps only max_backups
    managed backups without deleting operator directories or failing a ready copy on maintenance errors.
    """
    if db_path is None:
        db_path = DB_FILE

    backup_dir = os.path.join(BASE_DIR, "backups")
    now = agora()
    today_str = now.strftime("%Y-%m-%d")

    if not os.path.isfile(db_path):
        msg = f"Banco de dados não encontrado para backup: {db_path}"
        log.error("%s", msg)
        _registrar_status_backup(copia_concluida=False, origem_ausente=True, erro=msg)
        raise FileNotFoundError(msg)

    os.makedirs(backup_dir, exist_ok=True)
    specific_backup_dir, folder_name = _reservar_diretorio_backup(backup_dir, now)

    dest_db = os.path.join(specific_backup_dir, "lab.db")
    tmp_dest_db = os.path.join(specific_backup_dir, "lab.db.tmp")

    src_conn = None
    dst_conn = None
    try:
        src_conn = sqlite3.connect(db_path)
        dst_conn = sqlite3.connect(tmp_dest_db)
        src_conn.backup(dst_conn)
        dst_conn.close()
        dst_conn = None
        src_conn.close()
        src_conn = None

        os.replace(tmp_dest_db, dest_db)
    except Exception as e:
        log.error("Falha ao criar backup do banco de dados: %s", e)
        if dst_conn:
            try:
                dst_conn.close()
            except Exception:
                pass
        if src_conn:
            try:
                src_conn.close()
            except Exception:
                pass
        if os.path.exists(tmp_dest_db):
            try:
                os.remove(tmp_dest_db)
            except OSError:
                pass
        try:
            os.rmdir(specific_backup_dir)
        except OSError:
            pass
        _registrar_status_backup(copia_concluida=False, erro=str(e))
        raise

    rotacao_pendente, rotacao_erro = _rotacionar_backups_geridos(
        backup_dir,
        max_backups=max_backups,
        preservar=specific_backup_dir,
    )

    marcador_pendente = False
    marcador_erro = None
    if atualizar_config:
        try:
            cfg = load_config()
            cfg["ultimo_backup"] = today_str
            save_config(cfg)
        except Exception as e:
            marcador_pendente = True
            marcador_erro = str(e)
            log.error("Backup concluído (%s), mas falhou ao atualizar config.json: %s", folder_name, e)

    _registrar_status_backup(
        copia_concluida=True,
        backup_dir=specific_backup_dir,
        backup_db=dest_db,
        folder_name=folder_name,
        rotacao_pendente=rotacao_pendente,
        rotacao_erro=rotacao_erro,
        marcador_pendente=marcador_pendente,
        marcador_erro=marcador_erro,
    )

    if rotacao_pendente or marcador_pendente:
        return f"Backup realizado ({folder_name}), com pendência de manutenção/configuração."
    return f"Backup realizado com sucesso: {folder_name}"


def verificar_e_executar_backups(config: dict) -> list[str]:
    """Checks scheduled daily backup slots (12h, 17h) and executes due backups.

    A single late backup after 17h marks both '12' and '17' for the day.
    Returns a list of newly executed & persisted slot keys (e.g. ['12'], ['12', '17'], or []).
    Avoids duplicate copies across ticks/restarts when only marker or rotation failed.
    """
    now = agora()
    today_str = now.strftime("%Y-%m-%d")
    backup_dir = os.path.join(BASE_DIR, "backups")

    if "backups_diarios" not in config or not isinstance(config.get("backups_diarios"), dict):
        legacy = config.get("ultimo_backup", "")
        legacy_str = legacy.strip() if isinstance(legacy, str) else ""
        slots = {"12": legacy_str, "17": legacy_str} if legacy_str else {}
    else:
        slots = dict(config["backups_diarios"])

    due = [
        (slot_hour, slot_key)
        for slot_hour, slot_key in DEFAULT_BACKUP_SLOTS
        if now.hour >= slot_hour and slots.get(slot_key) != today_str
    ]
    if not due:
        return []

    due_keys = [slot_key for _, slot_key in due]
    min_hour_needed = max(slot_hour for slot_hour, _ in due)
    existing_dir = (
        _existe_backup_gerido_para_slot(backup_dir, today_str, min_hour_needed)
        if os.path.isdir(backup_dir)
        else None
    )

    if existing_dir is None:
        try:
            executar_backup_diario(atualizar_config=False)
        except Exception as e:
            log.error("Falha ao executar backup automático dos slots %s: %s", due_keys, e)
            return []
        status_copy = obter_ultimo_status_backup() or {}
        backup_dir_path = status_copy.get("backup_dir")
        backup_db_path = status_copy.get("backup_db")
        folder_name = status_copy.get("folder_name")
        rotacao_pendente = bool(status_copy.get("rotacao_pendente"))
        rotacao_erro = status_copy.get("rotacao_erro")
        criou_nova_copia = True
    else:
        criou_nova_copia = False
        rotacao_pendente, rotacao_erro = _rotacionar_backups_geridos(
            backup_dir,
            max_backups=5,
            preservar=existing_dir,
        )
        backup_dir_path = existing_dir
        backup_db_path = os.path.join(existing_dir, "lab.db")
        folder_name = os.path.basename(existing_dir)

    try:
        fresh_cfg = load_config()
    except Exception:
        fresh_cfg = copy.deepcopy(config)
    fresh_slots = fresh_cfg.get("backups_diarios")
    if not isinstance(fresh_slots, dict):
        fresh_slots = {}
        fresh_cfg["backups_diarios"] = fresh_slots
    fresh_slots.update(slots)
    for k in due_keys:
        fresh_slots[k] = today_str
    fresh_cfg["ultimo_backup"] = today_str

    try:
        save_config(fresh_cfg)
    except Exception as e:
        log.error("Falha ao salvar configuração após backups automáticos: %s", e)
        _registrar_status_backup(
            copia_concluida=True,
            backup_dir=backup_dir_path,
            backup_db=backup_db_path,
            folder_name=folder_name,
            rotacao_pendente=rotacao_pendente,
            rotacao_erro=rotacao_erro,
            marcador_pendente=True,
            marcador_erro=str(e),
            slots_marcados=[],
            slots_pendentes=list(due_keys),
        )
        return []

    config.update(fresh_cfg)
    _registrar_status_backup(
        copia_concluida=True,
        backup_dir=backup_dir_path,
        backup_db=backup_db_path,
        folder_name=folder_name,
        rotacao_pendente=rotacao_pendente,
        rotacao_erro=rotacao_erro,
        marcador_pendente=False,
        slots_marcados=list(due_keys),
        slots_pendentes=[],
    )
    return due_keys if criou_nova_copia else []

def abrir_diretorio_so(caminho_relativo: str):
    """Opens a directory in the host OS file explorer."""
    abs_path = os.path.join(BASE_DIR, caminho_relativo)
    os.makedirs(abs_path, exist_ok=True)
    try:
        if os.name == 'nt':
            os.startfile(abs_path)
        else:
            subprocess.Popen(['xdg-open', abs_path])
    except Exception as e:
        print(f"Erro ao abrir {caminho_relativo}: {e}")


# ─────────────────────────────────────────────
# SERVIÇO: FLUXO DE ENTRADA
# ─────────────────────────────────────────────

def processar_entrada(
    matricula: str | None,
    nome: str,
    maquina: str,
    bolsista: str,
    *,
    novo_cadastro: bool = False,
    tipo_cadastro: str = "aluno",
    config: dict | None = None,
) -> dict:
    """Executa o fluxo de negócio da entrada no laboratório em transação SQLite única.

    Quando ``novo_cadastro=True`` e ``matricula`` não for vazia, cria o aluno/servidor
    na mesma transação da primeira visita (rollback conjunto em caso de falha).

    Retorna um dict com 'status' indicando o resultado:
      - {"status": "ja_ativo",           "rid_ativo": int, "nome": str}
      - {"status": "entrada_registrada", "rid": int, "nome": str, "hora": str, ...}

    Não acessa self, não abre janelas Tkinter, não toca na pilha de undo.
    Lança exceção em caso de falha de banco de dados.
    """
    db = _get_db()
    now = agora()
    limpar_aviso = bool(
        matricula
        and isinstance(config, dict)
        and isinstance(config.get("orfaos_sem_saida"), list)
        and matricula in config["orfaos_sem_saida"]
    )
    res = db.registrar_entrada_db(
        matricula,
        nome,
        now.strftime("%d/%m/%Y"),
        now.strftime("%H:%M"),
        maquina,
        bolsista,
        novo_cadastro=novo_cadastro,
        tipo_cadastro=tipo_cadastro,
        limpar_aviso_orfao=limpar_aviso,
    )
    if res["status"] == "entrada_registrada" and res.get("aviso_orfao_removido"):
        avisos_ok = sincronizar_avisos_orfaos_pendentes(config)
        res["avisos_pendentes"] = not avisos_ok
    return res


def processar_entrada_com_despejo(
    matricula: str | None,
    nome: str,
    machine: str,
    bolsista: str,
    ocupantes_atuais: list[tuple[str, str, int]],
    config: dict,
    *,
    novo_cadastro: bool = False,
    tipo_cadastro: str = "aluno",
) -> dict:
    """Revalida ocupantes, finaliza sessões abandonadas da máquina, cadastra aluno
    novo (opcional), registra a nova entrada e enfileira avisos na outbox SQLite em
    uma única transação.

    Retorna resultado explícito com 'status' em:
      - 'entrada_registrada'
      - 'ja_ativo'
      - 'ocupacao_alterada'
    """
    db = _get_db()
    now = agora()
    orfaos_cfg = config.get("orfaos_sem_saida", []) if isinstance(config, dict) else []
    orfaos_existentes = (
        {m.strip() for m in orfaos_cfg if isinstance(m, str) and m.strip()}
        if isinstance(orfaos_cfg, list)
        else set()
    )
    res = db.executar_entrada_com_despejo_db(
        matricula,
        nome,
        now.strftime("%d/%m/%Y"),
        now.strftime("%H:%M"),
        machine,
        bolsista,
        ocupantes_atuais,
        novo_cadastro=novo_cadastro,
        tipo_cadastro=tipo_cadastro,
        orfaos_existentes=orfaos_existentes,
    )
    if res["status"] != "entrada_registrada":
        return res

    if res.get("orfaos_adicionados") or res.get("orfaos_removidos"):
        avisos_ok = sincronizar_avisos_orfaos_pendentes(config)
        res["avisos_pendentes"] = not avisos_ok
    else:
        res["avisos_pendentes"] = False
    return res


# ─────────────────────────────────────────────
# SERVIÇO: DESFAZER (UNDO)
# ─────────────────────────────────────────────

def atualizar_registro_servico(
    rid: int,
    nome: str,
    data: str,
    entrada: str,
    saida: str,
    maquina: str,
    *,
    status: str | None = None,
    data_ref: date | datetime | None = None,
) -> None:
    """Atualiza um registro aplicando validações de nome/horário e travas do Lote G4."""
    nome_limpo = (nome or "").strip()
    if not nome_limpo:
        raise ValueError("Nome não pode ficar vazio.")
    saida_limpa = (saida or "").strip()
    entrada_limpa = (entrada or "").strip()
    if saida_limpa and entrada_limpa:
        try:
            dt_e = datetime.strptime(entrada_limpa, "%H:%M")
            dt_s = datetime.strptime(saida_limpa, "%H:%M")
        except ValueError:
            dt_e = dt_s = None
        if dt_e is not None and dt_s is not None and dt_s < dt_e:
            raise ValueError("A saída não pode ser anterior à entrada.")
    db = _get_db()
    ref_dt = data_ref if data_ref is not None else agora().date()
    db.atualizar_registro(
        rid,
        nome_limpo,
        data,
        entrada,
        saida,
        maquina,
        status=status,
        data_ref=ref_dt,
    )


def registrar_saida_lote(rids: list[int], hora_saida: str | None = None) -> dict:
    """Valida e finaliza um lote de visitas em transação SQLite única.

    Só constrói as entradas individuais de undo após o commit bem-sucedido.
    """
    db = _get_db()
    hora = hora_saida if hora_saida is not None else agora().strftime("%H:%M")
    encerrados = db.finalizar_registros_lote(rids, hora)
    undo_entries = [
        {"tipo": "saida", "rid": item["rid"], "nome": item["nome"]}
        for item in encerrados
    ]
    return {
        "hora": hora,
        "encerrados": encerrados,
        "undo_entries": undo_entries,
    }


def reverter_acao(acao: dict) -> str:
    """Reverte uma ação na base de dados com base no dict da pilha de undo.

    Retorna a mensagem de status a ser exibida pela UI.
    Lança exceção em caso de recusa de domínio ou falha de banco de dados.
    Não acessa self, não toca em Tkinter.
    """
    db = _get_db()
    tipo = acao["tipo"]
    hoje = agora().date()

    if tipo == "entrada":
        # desfaz: remove atomicamente a entrada ainda ativa
        db.reverter_entrada_db(acao["rid"])
        return f"Entrada de {acao['nome']} desfeita."

    elif tipo == "saida":
        # desfaz: volta status ATIVO, apaga saída (respeitando trava G4)
        db.reabrir_registro(acao["rid"], data_ref=hoje)
        return f"Saída de {acao['nome']} desfeita."

    elif tipo == "despejo_entrada":
        db.reverter_despejo_entrada_db(
            acao["rid"],
            acao.get("encerrados", []),
            orfaos_remover=acao.get("orfaos_adicionados", []),
            orfaos_restaurar=acao.get("orfaos_removidos", []),
            data_ref=hoje,
        )
        if acao.get("orfaos_adicionados") or acao.get("orfaos_removidos"):
            sincronizar_avisos_orfaos_pendentes(None)
        return f"Entrada de {acao['nome']} desfeita e sessão anterior restaurada."

    elif tipo == "remocao":
        # desfaz: recria o registro deletado com todas as 11 colunas originais
        db.restaurar_registro_db(acao["campos"], data_ref=hoje)
        return f"Remoção de {acao['nome']} desfeita."

    elif tipo == "edicao":
        # desfaz: restaura valores anteriores em transação única (preservando status e trava G4)
        db.reverter_edicao_db(acao["antes"], data_ref=hoje)
        return f"Edição de {acao['nome']} desfeita."

    raise ValueError(f"Tipo de undo desconhecido: {tipo!r}")


# ─────────────────────────────────────────────
# SERVIÇO: REMOÇÃO DE REGISTRO
# ─────────────────────────────────────────────

def remover_registro(rid: int) -> dict:
    """Captura as 11 colunas do registro e o apaga atomicamente, retornando snapshot para undo.

    Retorna dict pronto para ser passado ao _push_undo() da UI:
      {"tipo": "remocao", "nome": str, "campos": {...}}

    Lança exceção em caso de falha de banco de dados.
    Não acessa self, não abre janelas Tkinter.
    """
    db = _get_db()
    campos = db.capturar_e_deletar_registro(rid)
    if not campos:
        raise ValueError(f"Registro {rid} não encontrado.")

    return {
        "tipo": "remocao",
        "nome": campos["nome"],
        "campos": campos,
    }


# ─────────────────────────────────────────────
# ─────────────────────────────────────────────
# SERVIÇO: BOOT OPERATIONS & VIRADA DE DIA (6b)
# ─────────────────────────────────────────────

_ultima_data_observada: date | None = None
_avisos_orfaos_pendentes_retry: bool = False


def resetar_estado_virada_runtime() -> None:
    """Limpa estado em memória de virada de dia e retentativa de avisos (uso em testes/restart)."""
    global _ultima_data_observada, _avisos_orfaos_pendentes_retry
    _ultima_data_observada = None
    _avisos_orfaos_pendentes_retry = False


def inicializar_data_observada(dt: date | datetime | None = None) -> date:
    """Inicializa ou atualiza explicitamente a referência em memória da última data local observada."""
    global _ultima_data_observada
    if isinstance(dt, datetime):
        ref = dt.date()
    elif isinstance(dt, date):
        ref = dt
    else:
        ref = agora().date()
    _ultima_data_observada = ref
    return ref


def obter_ultima_data_observada() -> date | None:
    """Retorna a última data local observada em memória."""
    return _ultima_data_observada


def sincronizar_avisos_orfaos_pendentes(config: dict | None = None) -> bool:
    """Drena a outbox SQLite ``orfaos_avisos_pendentes`` para ``config['orfaos_sem_saida']``.

    Suporta operações ``'add'`` e ``'remove'``. Retorna True quando não há pendências
    remanescentes (ou após gravar e limpar a outbox). Retorna False se a persistência
    em JSON falhar, mantendo as operações na outbox para recuperação posterior.
    """
    global _avisos_orfaos_pendentes_retry
    db = _get_db()
    try:
        pendentes = db.buscar_operacoes_orfaos_pendentes()
    except Exception as e:
        log.error("Erro ao consultar outbox de avisos de órfãos: %s", e)
        _avisos_orfaos_pendentes_retry = True
        return False

    if not pendentes:
        _avisos_orfaos_pendentes_retry = False
        return True

    try:
        fresh_cfg = load_config()
    except Exception:
        fresh_cfg = copy.deepcopy(config) if isinstance(config, dict) else copy.deepcopy(DEFAULT_CONFIG)

    fresh_orfaos = fresh_cfg.get("orfaos_sem_saida", [])
    if not isinstance(fresh_orfaos, list):
        fresh_orfaos = []

    for m, acao in pendentes:
        if not m:
            continue
        if acao == "remove":
            fresh_orfaos = [item for item in fresh_orfaos if item != m]
        elif m not in fresh_orfaos:
            fresh_orfaos.append(m)

    fresh_cfg["orfaos_sem_saida"] = fresh_orfaos
    try:
        save_config(fresh_cfg)
    except Exception as e:
        log.error("Falha ao persistir avisos de órfãos em config.json (mantidos na outbox): %s", e)
        _avisos_orfaos_pendentes_retry = True
        return False

    if isinstance(config, dict):
        config.update(fresh_cfg)
        config["orfaos_sem_saida"] = list(fresh_orfaos)

    try:
        db.limpar_operacoes_orfaos_pendentes(pendentes)
    except Exception as e:
        log.error("Falha ao limpar outbox de avisos de órfãos: %s", e)
        _avisos_orfaos_pendentes_retry = True
        return False

    _avisos_orfaos_pendentes_retry = False
    return True


def encerrar_orfaos_anteriores(config: dict, data_ref: date | datetime | None = None) -> list[dict]:
    """Encerra registros ATIVOS cuja data válida no calendário seja estritamente anterior a data_ref.

    Grava saída desconhecida (NULL) com status FINALIZADO em transação única SQLite e
    sincroniza a outbox ``orfaos_avisos_pendentes`` em ``config['orfaos_sem_saida']``.
    Sessões sem matrícula também são encerradas sem gerar aviso individual.
    """
    db = _get_db()
    if isinstance(data_ref, datetime):
        ref_dt = data_ref.date()
    elif isinstance(data_ref, date):
        ref_dt = data_ref
    else:
        ref_dt = agora().date()

    encerrados = db.encerrar_registros_orfaos_db(ref_dt)
    sincronizar_avisos_orfaos_pendentes(config)
    return encerrados


def verificar_virada_dia_orfaos(config: dict, now: datetime | date | None = None) -> list[dict]:
    """Avalia a data local observada nos ticks de relógio (Dashboard e Totem).

    - Se ainda não inicializada, define a referência sem encerrar sessões.
    - Se a data observada for menor (ajuste de relógio para trás), atualiza a referência sem encerrar sessões.
    - Se a data observada avançar, encerra sessões ativas com data válida < nova data e só então
      avança a referência (permitindo nova tentativa no próximo tick em caso de falha SQL).
    """
    global _ultima_data_observada
    if isinstance(now, datetime):
        hoje = now.date()
    elif isinstance(now, date):
        hoje = now
    else:
        hoje = agora().date()

    if _avisos_orfaos_pendentes_retry:
        sincronizar_avisos_orfaos_pendentes(config)

    if _ultima_data_observada is None:
        _ultima_data_observada = hoje
        return []

    if hoje == _ultima_data_observada:
        return []

    if hoje < _ultima_data_observada:
        _ultima_data_observada = hoje
        return []

    encerrados = encerrar_orfaos_anteriores(config, hoje)
    _ultima_data_observada = hoje
    return encerrados


def run_boot_operations(config: dict) -> dict:
    """
    Executa as verificações de inicialização:
    - Backups pendentes
    - Órfãos auto-encerrados (data válida < hoje)
    - Exportação local CSV do mês anterior
    - Descoberta de meses fechados pendentes para Google Sheets
    - Verificação de relógio (comparação com último registro)
    
    Retorna um dicionário de resultados. A UI decide como exibir.
    """
    db = _get_db()
    now = agora()
    inicializar_data_observada(now.date())
    results = {
        "backups": [],
        "orfaos": [],
        "export": None,
        "sheets_pending": None,
        "sheets_pending_months": [],
        "relogio": None
    }
    
    # 1. Backups
    results["backups"] = verificar_e_executar_backups(config)
    
    # 2. Órfãos
    results["orfaos"] = encerrar_orfaos_anteriores(config, now.date())
        
    # 3A. Export Local Pendente (CSV - Mês Anterior)
    mes_ant = mes_anterior()
    precisa_csv = mes_ant not in config.get("exported_months", [])
    if precisa_csv:
        try:
            dados_csv = db.buscar_export_mes(mes_ant)
            if dados_csv:
                results["export"] = {"mes": mes_ant, "dados": dados_csv}
        except Exception as e:
            log.error("Erro ao consultar export CSV de %s no boot: %s", mes_ant, e)

    # 3B. Google Sheets — todos os meses fechados pendentes em ordem cronológica
    if sheets_configurado(config):
        pendentes = listar_meses_pendentes_sheets(config)
        results["sheets_pending_months"] = pendentes
        for m_pend in pendentes:
            try:
                dados_sh = db.buscar_export_mes(m_pend)
                if dados_sh:
                    results["sheets_pending"] = {"mes": m_pend, "dados": dados_sh}
                    break
            except Exception as e:
                log.error("Erro ao ler dados do mês pendente %s no boot: %s", m_pend, e)
            
    # 4. Relógio
    reg = db.buscar_ultimo_registro()
    if reg:
        data_ant, entrada_ant = reg
        try:
            d_norm = normalizar_data_br(str(data_ant))
            dt_ant = datetime.strptime(f"{d_norm} {entrada_ant}", "%d/%m/%Y %H:%M")
            dt_novo = now.replace(second=0, microsecond=0)
            if dt_novo < dt_ant - timedelta(minutes=5):
                results["relogio"] = {"dt_ant": dt_ant, "dt_novo": dt_novo}
        except Exception:
            pass
            
    return results


def encerrar_ativos_fechamento(hora_saida: str, config: dict) -> list[str]:
    """Finaliza todos os registros ativos com hora_saida e adiciona suas
    matrículas em config['orfaos_sem_saida'] para lembrete no próximo acesso.
    Retorna a lista de matrículas adicionadas.
    """
    db = _get_db()
    regs = db.buscar_registros_ativos_detalhes()
    orfaos_sem_saida = config.setdefault("orfaos_sem_saida", [])
    if not isinstance(orfaos_sem_saida, list):
        orfaos_sem_saida = []
        config["orfaos_sem_saida"] = orfaos_sem_saida
    adicionados: list[str] = []
    for r in regs:
        rid = r[0]
        matricula = r[2] if len(r) > 2 else ""
        db.finalizar_registro(rid, hora_saida)
        if matricula and matricula not in orfaos_sem_saida:
            orfaos_sem_saida.append(matricula)
            adicionados.append(matricula)
    if regs:
        save_config(config)
    return adicionados


def normalizar_matricula_export(m: str | None) -> str:
    """Normaliza matrícula para exportação de forma consistente e idempotente.

    None / vazio -> ''
    'SERVIDOR' / 'Servidor' -> 'Servidor'
    qualquer outra string -> preserva (ex: '123456', 'SRV-slug')
    """
    if not m:
        return ""
    m_str = str(m).strip()
    if m_str.upper() == "SERVIDOR":
        return "Servidor"
    return m_str


def normalizar_linhas_export(dados: list[tuple]) -> list[tuple]:
    """Normaliza as linhas brutas de 7 colunas para exportação local (CSV) e nuvem (Google Sheets)."""
    linhas = []
    for data, entrada, saida, nome, mat, maquina, bolsista in dados:
        dt = parse_data_br(str(data or ""))
        data_canon = dt.strftime("%d/%m/%Y") if dt is not None else data
        linhas.append(
            (
                data_canon,
                entrada,
                saida,
                nome,
                normalizar_matricula_export(mat),
                "ML" if str(maquina).startswith("ML-") else maquina,
                bolsista,
            )
        )
    return linhas


def gerar_relatorio_csv(dados: list[tuple], label: str, titulo: str) -> str:
    """Gera o arquivo CSV canônico de relatório do laboratório.

    Contém:
      1. Cabeçalho com métricas gerais do laboratório
      2. Resumo individual por pessoa em blocos de 10 (paginados em grupos de até 50)
      3. Seção 'Registros detalhados' com todas as linhas brutas de atendimento

    Retorna o caminho do arquivo gerado.
    Garante escrita atômica via arquivo .tmp e limpeza em caso de falha.
    """
    dados_norm = normalizar_linhas_export(dados)

    stats = calcular_estatisticas(dados_norm)
    nome_arquivo = f"lab_{label}.csv"

    if dados:
        primeira_data = str(dados[0][0])
        partes = primeira_data.split("/")
        if len(partes) >= 3:
            mes_pasta = f"{partes[2]}-{partes[1]}"
        else:
            mes_pasta = agora().strftime("%Y-%m")
    else:
        mes_pasta = agora().strftime("%Y-%m")

    month_dir = get_month_export_dir(mes_pasta)
    caminho = os.path.join(month_dir, nome_arquivo)
    caminho_tmp = f"{caminho}.tmp"

    try:
        with open(caminho_tmp, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow([f"Relatório do Laboratório — {titulo}"])
            w.writerow([
                f"Total de visitas: {stats.get('total_visitas', 0)}",
                f"Pessoas distintas: {stats.get('total_pessoas', 0)}",
                f"Tempo total: {stats.get('tempo_total', '-')}",
                f"Horário de pico: {stats.get('horario_pico', '-')}",
                f"Dia mais movim.: {stats.get('dia_pico', '-')}",
                f"Top 3 máquinas: {stats.get('top3_maquinas', '-')}",
            ])
            w.writerow([])
            w.writerow(["Resumo por pessoa (blocos de 10)"])

            def _write_blocks(writer, chunk_of_50):
                cols = [chunk_of_50[i:i + 10] for i in range(0, len(chunk_of_50), 10)]
                header = []
                for c in cols:
                    if c:
                        header.extend(["Nome (Matrícula)", "Visitas", "Tempo total", ""])
                writer.writerow(header)

                for row_idx in range(10):
                    row_data = []
                    has_data = False
                    for c in cols:
                        if c:
                            if row_idx < len(c):
                                pessoa, visitas = c[row_idx]
                                tempo = stats.get("horas_por_pessoa", {}).get(pessoa, "-")
                                row_data.extend([pessoa, visitas, tempo, ""])
                                has_data = True
                            else:
                                row_data.extend(["", "", "", ""])
                    if has_data:
                        writer.writerow(row_data)
                writer.writerow([])

            pessoas = stats.get("visitas_por_pessoa", [])
            for i in range(0, len(pessoas), 50):
                _write_blocks(w, pessoas[i:i + 50])

            if not pessoas:
                w.writerow([])

            w.writerow(["Registros detalhados"])
            w.writerow([
                "Data", "Entrada", "Saída", "Nome",
                "Matrícula", "Máquina(Nº)", "Bolsista presente"
            ])
            w.writerows(dados_norm)
            f.flush()
            os.fsync(f.fileno())

        os.replace(caminho_tmp, caminho)
    except Exception:
        if os.path.exists(caminho_tmp):
            try:
                os.remove(caminho_tmp)
            except OSError:
                pass
        raise

    return caminho


def finalizar_export_silencioso(mes: str, dados: list, config: dict) -> str | None:
    """Gera o CSV do mês anterior de forma silenciosa e atualiza config['exported_months'].

    Retorna o nome do arquivo gerado (ex: 'lab_10_2026.csv') se sucesso, ou None se falha.
    Garante que falhas de escrita ou falhas de gravação em config.json não deixem
    um falso positivo de sucesso em memória.
    """
    label = mes.replace("/", "_")
    titulo = f"Mês {mes}"
    try:
        caminho = gerar_relatorio_csv(dados, label, titulo)
    except Exception as e:
        log.error("Falha ao gerar CSV de exportação silenciosa para %s: %s", mes, e)
        return None

    nome_arquivo = os.path.basename(caminho)
    if mes not in config.get("exported_months", []):
        config.setdefault("exported_months", []).append(mes)
        try:
            save_config(config)
        except Exception as e:
            log.error("Falha ao salvar config após exportar %s: %s", mes, e)
            if mes in config.get("exported_months", []):
                config["exported_months"].remove(mes)
            return None

    return nome_arquivo


# ─────────────────────────────────────────────
# SERVIÇO: INTEGRAÇÃO GOOGLE SHEETS
# ─────────────────────────────────────────────

_sheets_dest_lock = threading.Lock()
_sheets_dest_epoch: int = 0
_sheets_last_known_url: str | None = None

_SHEETS_ACTIVE_JOBS: list[dict] = []
_SHEETS_COMPLETED_EVENTS: list[dict] = []
_SHEETS_AUTO_CYCLE: dict = {
    "destino_id": None,
    "queue": deque(),
    "attempted": set(),
    "timeout": 10,
    "opener": None,
}


def resetar_estado_sheets_runtime() -> None:
    """Reseta estado em memória da fila e época de destino do Google Sheets (útil para testes)."""
    global _sheets_dest_epoch, _sheets_last_known_url
    with _sheets_dest_lock:
        _sheets_dest_epoch = 0
        _sheets_last_known_url = None
        _SHEETS_ACTIVE_JOBS.clear()
        _SHEETS_COMPLETED_EVENTS.clear()
        _SHEETS_AUTO_CYCLE["destino_id"] = None
        _SHEETS_AUTO_CYCLE["queue"].clear()
        _SHEETS_AUTO_CYCLE["attempted"].clear()
        _SHEETS_AUTO_CYCLE["timeout"] = 10
        _SHEETS_AUTO_CYCLE["opener"] = None


def obter_identidade_destino_sheets(config: dict | None = None) -> tuple[int, str]:
    """Retorna a identidade em memória (epoch, url_limpa) do destino vigente do Google Sheets."""
    global _sheets_dest_epoch, _sheets_last_known_url
    if isinstance(config, dict):
        url = str(config.get("sheets_webhook_url") or "").strip()
    else:
        try:
            cfg = load_config()
            url = str(cfg.get("sheets_webhook_url") or "").strip()
        except Exception:
            url = ""
    with _sheets_dest_lock:
        if _sheets_last_known_url is None:
            _sheets_last_known_url = url
        elif url != _sheets_last_known_url:
            _sheets_dest_epoch += 1
            _sheets_last_known_url = url
            if _SHEETS_AUTO_CYCLE["destino_id"] != (_sheets_dest_epoch, url):
                _SHEETS_AUTO_CYCLE["queue"].clear()
        return (_sheets_dest_epoch, url)


def destino_sheets_vigente(
    res_ou_destino,
    config: dict | None = None,
) -> bool:
    """Valida se o destino associado a um envio ainda corresponde ao destino ativo e configurado."""
    try:
        fresh_cfg = load_config()
    except Exception:
        fresh_cfg = config if isinstance(config, dict) else {}

    if not sheets_configurado(fresh_cfg):
        return False

    dest_atual = obter_identidade_destino_sheets(fresh_cfg)
    if isinstance(res_ou_destino, dict):
        dest_id = res_ou_destino.get("destino_id")
        w_url = res_ou_destino.get("webhook_url")
        if dest_id is not None:
            if dest_id != dest_atual:
                return False
            if w_url is not None and str(w_url).strip() != dest_atual[1]:
                return False
            return True
        if w_url is not None:
            return str(w_url).strip() == dest_atual[1]
        return False
    if isinstance(res_ou_destino, tuple) and len(res_ou_destino) == 2:
        return res_ou_destino == dest_atual
    if isinstance(res_ou_destino, str):
        return res_ou_destino.strip() == dest_atual[1]
    return False


def sheets_configurado(config: dict) -> bool:
    """Retorna True se URL oficial do Apps Script e Token do Google Sheets estiverem preenchidos."""
    from core.sheets import url_webhook_sheets_valida

    if not isinstance(config, dict):
        return False
    url = str(config.get("sheets_webhook_url") or "").strip()
    token = str(config.get("sheets_webhook_token") or "").strip()
    return bool(url_webhook_sheets_valida(url) and token)


def _formatar_mes_aba_seguro(mes: str) -> str:
    try:
        return formatar_mes_aba_sheets(mes)
    except Exception:
        return (mes or "").strip()


def formatar_mes_aba_sheets(mes: str) -> str:
    """Converte mês ('MM/YYYY' ou 'YYYY-MM') para o formato por extenso 'Mês Ano' (ex: 'Outubro 2026')."""
    if not mes or not isinstance(mes, str):
        raise ValueError(f"Mês inválido para aba do Sheets: {mes!r}")
    s = mes.strip()
    if "/" in s:
        partes = s.split("/")
        if (
            len(partes) == 2
            and partes[0].isdigit()
            and partes[1].isdigit()
            and 1 <= int(partes[0]) <= 12
            and len(partes[1]) == 4
        ):
            m_key = f"{int(partes[0]):02d}"
            return f"{NOMES_MESES[m_key]} {partes[1]}"
    if "-" in s:
        partes = s.split("-")
        if (
            len(partes) == 2
            and partes[0].isdigit()
            and partes[1].isdigit()
            and len(partes[0]) == 4
            and 1 <= int(partes[1]) <= 12
        ):
            m_key = f"{int(partes[1]):02d}"
            return f"{NOMES_MESES[m_key]} {partes[0]}"
    partes_espaco = s.split()
    if len(partes_espaco) == 2 and partes_espaco[1].isdigit() and len(partes_espaco[1]) == 4:
        for m_nome in NOMES_MESES.values():
            if partes_espaco[0].lower() == m_nome.lower():
                return f"{m_nome} {partes_espaco[1]}"
    raise ValueError(f"Formato de mês inválido (esperado MM/YYYY ou 'Mês Ano'): {mes!r}")


def salvar_credenciais_sheets(config: dict, url: str, token: str) -> None:
    """Persiste atomicamente a URL e o Token do Google Sheets em config.json.

    - Permite limpar ambos os campos para desativar (preservando sheets_synced_months).
    - Se preenchidos, exige URL oficial do Apps Script (urlparse) e token não vazio.
    - Se uma nova URL não vazia for informada (diferente da URL salva anteriormente,
      inclusive quando antes estava vazia/desativada), limpa sheets_synced_months = []
      na mesma escrita atômica de config.json e avança a identidade de destino em memória.
    - Atualizar apenas o token da mesma URL ou desativar com campos vazios preserva
      sheets_synced_months.
    - Aplica a mudança em memória somente após o sucesso de save_config().
    """
    from core.sheets import validar_url_webhook_sheets

    global _sheets_dest_epoch, _sheets_last_known_url
    url_clean = (url or "").strip()
    token_clean = (token or "").strip()
    if url_clean or token_clean:
        url_ok, url_res = validar_url_webhook_sheets(url_clean)
        if not url_ok:
            raise ValueError(url_res)
        if not token_clean:
            raise ValueError("Token do webhook não informado.")
        url_clean = url_res

    try:
        fresh_cfg = load_config()
    except Exception:
        fresh_cfg = copy.deepcopy(config) if isinstance(config, dict) else copy.deepcopy(DEFAULT_CONFIG)

    old_url = str(fresh_cfg.get("sheets_webhook_url") or "").strip()
    if not old_url and isinstance(config, dict):
        old_url = str(config.get("sheets_webhook_url") or "").strip()

    with _sheets_dest_lock:
        if _sheets_last_known_url is None:
            _sheets_last_known_url = old_url

    mudou_url = (url_clean != old_url)
    novo_destino = bool(url_clean and mudou_url)

    fresh_cfg["sheets_webhook_url"] = url_clean
    fresh_cfg["sheets_webhook_token"] = token_clean
    if novo_destino:
        fresh_cfg["sheets_synced_months"] = []

    save_config(fresh_cfg)

    with _sheets_dest_lock:
        if mudou_url or url_clean != _sheets_last_known_url:
            _sheets_dest_epoch += 1
            _sheets_last_known_url = url_clean
            _SHEETS_AUTO_CYCLE["destino_id"] = None
            _SHEETS_AUTO_CYCLE["queue"].clear()
            _SHEETS_AUTO_CYCLE["attempted"].clear()

    if isinstance(config, dict):
        config.update(fresh_cfg)


def registrar_sucesso_sync_sheets(
    mes: str,
    config: dict,
    marcar_mes: bool = True,
    *,
    destino_id=None,
    webhook_url: str | None = None,
) -> bool:
    """Registra na main thread a conclusão com sucesso do envio ao Google Sheets.

    1. Recarrega fresh_cfg = load_config() do disco (preservando edições concorrentes).
    2. Valida se o destino do envio (destino_id / webhook_url) ainda é o destino vigente.
    3. Adiciona mes ('MM/YYYY') em fresh_cfg['sheets_synced_months'] somente se
       marcar_mes=True e o mês for estritamente anterior ao mês atual.
    4. Persiste atomicamente via save_config(fresh_cfg) e atualiza config em memória.

    Retorna True se o mês foi marcado em sheets_synced_months, False caso contrário.
    """
    mes_raw = (mes or "").strip()
    ym = parse_mes_ano(mes_raw)
    mes_clean = f"{ym[1]:02d}/{ym[0]:04d}" if ym is not None else mes_raw

    try:
        fresh_cfg = load_config()
    except Exception as e:
        log.error("Falha ao recarregar config antes de marcar Sheets (%s): %s", mes_clean, e)
        return False

    if destino_id is not None or webhook_url is not None:
        if not sheets_configurado(fresh_cfg):
            return False
        dest_atual = obter_identidade_destino_sheets(fresh_cfg)
        if destino_id is not None and destino_id != dest_atual:
            return False
        if webhook_url is not None and str(webhook_url).strip() != dest_atual[1]:
            return False

    now = agora()
    ym_atual = (now.year, now.month)
    if ym is not None:
        eh_mes_fechado = (ym < ym_atual)
    else:
        eh_mes_fechado = bool(mes_clean and mes_clean != now.strftime("%m/%Y"))

    deve_marcar = bool(marcar_mes and mes_clean and eh_mes_fechado)

    synced = fresh_cfg.setdefault("sheets_synced_months", [])
    if not isinstance(synced, list):
        synced = []
        fresh_cfg["sheets_synced_months"] = synced

    marcado = False
    if deve_marcar:
        adicionado_agora = False
        if mes_clean not in synced:
            synced.append(mes_clean)
            adicionado_agora = True
        try:
            save_config(fresh_cfg)
            marcado = True
        except Exception as e:
            log.error("Falha ao salvar config após sincronizar Sheets (%s): %s", mes_clean, e)
            if adicionado_agora and mes_clean in synced:
                synced.remove(mes_clean)
            return False

    if isinstance(config, dict):
        config.update(fresh_cfg)
    return marcado


def disparar_sync_sheets_async(
    mes: str,
    dados: list[tuple],
    config: dict,
    *,
    marcar_mes: bool = True,
    destino_id=None,
    timeout: int = 10,
    opener=None,
):
    """Prepara a matriz normalizada de 7 colunas e dispara o worker assíncrono do Sheets.

    Em caso de erro antes do início da thread, retorna uma fila já populada com um
    único resultado terminal sanitizado.
    """
    import queue as _q
    from core.sheets import (
        iniciar_sync_sheets_async,
        montar_matriz_sheets,
        sanitizar_erro_sheets,
    )

    url = str(config.get("sheets_webhook_url") or "").strip()
    token = str(config.get("sheets_webhook_token") or "").strip()
    if destino_id is None:
        destino_id = obter_identidade_destino_sheets(config)
    ym = parse_mes_ano(mes)
    mes_canon = f"{ym[1]:02d}/{ym[0]:04d}" if ym is not None else (mes or "").strip()
    mes_aba_safe = _formatar_mes_aba_seguro(mes_canon)
    try:
        mes_aba = formatar_mes_aba_sheets(mes_canon)
        mes_aba_safe = mes_aba
        dados_norm = normalizar_linhas_export(dados)
        rows = montar_matriz_sheets(dados_norm)
        return iniciar_sync_sheets_async(
            webhook_url=url,
            token=token,
            mes_aba=mes_aba,
            rows=rows,
            mes_ref=mes_canon,
            marcar_mes=marcar_mes,
            destino_id=destino_id,
            timeout=timeout,
            opener=opener,
        )
    except Exception as e:
        err = sanitizar_erro_sheets(e, token)
        log.error("Falha ao preparar sincronização Google Sheets (%s): %s", mes_canon, err)
        q_err: _q.Queue = _q.Queue()
        q_err.put(
            {
                "ok": False,
                "remote_confirmed": False,
                "error_kind": "local_error",
                "mes": mes_canon,
                "mes_aba": mes_aba_safe,
                "error": err,
                "marcar_mes": bool(marcar_mes),
                "webhook_url": url,
                "destino_id": destino_id,
            }
        )
        return q_err


def listar_meses_pendentes_sheets(config: dict, max_meses_atras: int = 2) -> list[str]:
    """Retorna os meses fechados recentes (até max_meses_atras antes do mês atual) com
    registros no banco e ausentes de config['sheets_synced_months'], em ordem cronológica.

    Meses com mais de max_meses_atras de antiguidade ficam fora da sincronização automática
    para evitar sobrescrever abas históricas da planilha oficial com dados legados/incompletos.
    """
    if not sheets_configurado(config):
        return []
    now = agora()
    idx_atual = now.year * 12 + (now.month - 1)

    synced_raw = config.get("sheets_synced_months", [])
    synced_ym: set[tuple[int, int]] = set()
    if isinstance(synced_raw, list):
        for item in synced_raw:
            ym = parse_mes_ano(str(item))
            if ym is not None:
                synced_ym.add(ym)

    db = _get_db()
    try:
        ym_banco = db.buscar_meses_com_registros()
    except Exception as e:
        log.error("Erro ao consultar meses com registros para sincronização Sheets: %s", e)
        return []

    pendentes_ym = [
        (yyyy, mm) for yyyy, mm in ym_banco
        if 1 <= (idx_atual - (yyyy * 12 + (mm - 1))) <= max_meses_atras
        and (yyyy, mm) not in synced_ym
    ]
    pendentes_ym.sort()
    return [f"{mm:02d}/{yyyy:04d}" for yyyy, mm in pendentes_ym]


def verificar_pendencia_sheets_mes_anterior(config: dict) -> dict | None:
    """Retorna o primeiro mês fechado pendente de sincronização {'mes': 'MM/YYYY', 'dados': [...]}
    em ordem cronológica, ou None se não houver pendências.
    """
    pendentes = listar_meses_pendentes_sheets(config)
    if not pendentes:
        return None
    db = _get_db()
    for mes in pendentes:
        try:
            dados = db.buscar_export_mes(mes)
            if dados:
                return {"mes": mes, "dados": dados}
        except Exception as e:
            log.error("Erro ao carregar dados do mês pendente %s: %s", mes, e)
    return None


def tem_sync_sheets_ativo() -> bool:
    """Retorna True se houver workers assíncronos, eventos concluídos ou fila automática pendente."""
    return bool(
        _SHEETS_ACTIVE_JOBS
        or _SHEETS_COMPLETED_EVENTS
        or _SHEETS_AUTO_CYCLE["queue"]
    )


def enfileirar_envio_sheets(
    mes: str,
    dados: list[tuple],
    config: dict,
    *,
    marcar_mes: bool = True,
    manual: bool = False,
    auto_cycle: bool = False,
    timeout: int = 10,
    opener=None,
) -> bool:
    """Enfileira um envio mensal para o destino vigente evitando envios concorrentes duplicados
    para o mesmo mês e mesmo destino. Retorna True se um novo worker (ou evento terminal
    de erro pré-início) foi registrado.
    """
    from core.sheets import sanitizar_erro_sheets

    if not sheets_configurado(config):
        return False
    ym = parse_mes_ano(mes)
    mes_canon = f"{ym[1]:02d}/{ym[0]:04d}" if ym is not None else (mes or "").strip()
    mes_aba = _formatar_mes_aba_seguro(mes_canon)
    destino_id = obter_identidade_destino_sheets(config)
    token = str(config.get("sheets_webhook_token") or "").strip()

    for job in _SHEETS_ACTIVE_JOBS:
        if job["mes"] == mes_canon and job["destino_id"] == destino_id:
            if manual:
                job["manual"] = True
            return False

    try:
        q = disparar_sync_sheets_async(
            mes_canon,
            dados,
            config,
            marcar_mes=marcar_mes,
            destino_id=destino_id,
            timeout=timeout,
            opener=opener,
        )
    except Exception as e:
        err = sanitizar_erro_sheets(e, token)
        log.error("Erro pré-início ao enfileirar Google Sheets (%s): %s", mes_canon, err)
        _SHEETS_COMPLETED_EVENTS.append(
            {
                "ok": False,
                "remote_confirmed": False,
                "persist_error": False,
                "marcado": False,
                "vigente": True,
                "error_kind": "local_error",
                "outcome": "local_error",
                "mes": mes_canon,
                "mes_aba": mes_aba,
                "error": err,
                "marcar_mes": bool(marcar_mes),
                "webhook_url": destino_id[1],
                "destino_id": destino_id,
                "manual": bool(manual),
                "auto_cycle": bool(auto_cycle),
            }
        )
        return True

    _SHEETS_ACTIVE_JOBS.append(
        {
            "queue": q,
            "mes": mes_canon,
            "mes_aba": mes_aba,
            "marcar_mes": bool(marcar_mes),
            "manual": bool(manual),
            "auto_cycle": bool(auto_cycle),
            "destino_id": destino_id,
            "webhook_url": destino_id[1],
        }
    )
    return True


def _avancar_ciclo_auto_sheets(config: dict) -> None:
    """Dispara o próximo mês pendente da fila automática caso nenhum envio automático esteja em voo."""
    from core.sheets import sanitizar_erro_sheets

    dest_id = _SHEETS_AUTO_CYCLE.get("destino_id")
    if dest_id is None:
        return

    if not sheets_configurado(config) or obter_identidade_destino_sheets(config) != dest_id:
        _SHEETS_AUTO_CYCLE["queue"].clear()
        return

    for job in _SHEETS_ACTIVE_JOBS:
        if job.get("auto_cycle") and job["destino_id"] == dest_id:
            return

    synced_raw = config.get("sheets_synced_months", [])
    synced_canon = {
        f"{ym[1]:02d}/{ym[0]:04d}"
        for s in (synced_raw if isinstance(synced_raw, list) else [])
        if (ym := parse_mes_ano(str(s))) is not None
    }
    token = str(config.get("sheets_webhook_token") or "").strip()

    db = _get_db()
    while _SHEETS_AUTO_CYCLE["queue"]:
        mes = _SHEETS_AUTO_CYCLE["queue"].popleft()
        if mes in _SHEETS_AUTO_CYCLE["attempted"]:
            continue
        if mes in synced_canon:
            continue
        if any(j["mes"] == mes and j["destino_id"] == dest_id for j in _SHEETS_ACTIVE_JOBS):
            _SHEETS_AUTO_CYCLE["attempted"].add(mes)
            continue

        _SHEETS_AUTO_CYCLE["attempted"].add(mes)
        mes_aba_safe = _formatar_mes_aba_seguro(mes)
        try:
            with db.get_conn() as conn:
                conn.execute("SELECT 1 FROM registros LIMIT 1").fetchone()
            dados = db.buscar_export_mes(mes)
        except Exception as e:
            log.error("Erro ao ler banco de dados para o mês pendente %s: %s", mes, e)
            _SHEETS_COMPLETED_EVENTS.append(
                {
                    "ok": False,
                    "remote_confirmed": False,
                    "persist_error": False,
                    "error_kind": "local_error",
                    "outcome": "local_error",
                    "mes": mes,
                    "mes_aba": mes_aba_safe,
                    "error": "Erro ao ler banco de dados",
                    "marcar_mes": True,
                    "webhook_url": dest_id[1],
                    "destino_id": dest_id,
                    "vigente": True,
                    "marcado": False,
                    "manual": False,
                    "auto_cycle": True,
                }
            )
            continue

        if not dados:
            continue

        try:
            enfileirar_envio_sheets(
                mes,
                dados,
                config,
                marcar_mes=True,
                manual=False,
                auto_cycle=True,
                timeout=_SHEETS_AUTO_CYCLE.get("timeout", 10),
                opener=_SHEETS_AUTO_CYCLE.get("opener"),
            )
            if any(j.get("auto_cycle") and j["destino_id"] == dest_id for j in _SHEETS_ACTIVE_JOBS):
                return
            continue
        except Exception as e:
            err = sanitizar_erro_sheets(e, token)
            log.error("Erro ao disparar sincronização automática do mês %s: %s", mes, err)
            _SHEETS_COMPLETED_EVENTS.append(
                {
                    "ok": False,
                    "remote_confirmed": False,
                    "persist_error": False,
                    "error_kind": "local_error",
                    "outcome": "local_error",
                    "mes": mes,
                    "mes_aba": mes_aba_safe,
                    "error": err or "Erro ao iniciar sincronização",
                    "marcar_mes": True,
                    "webhook_url": dest_id[1],
                    "destino_id": dest_id,
                    "vigente": True,
                    "marcado": False,
                    "manual": False,
                    "auto_cycle": True,
                }
            )
            continue


def iniciar_ciclo_recuperacao_sheets(
    config: dict,
    *,
    timeout: int = 10,
    opener=None,
) -> bool:
    """Inicia ou alimenta um ciclo de recuperação automática de meses fechados pendentes
    em ordem cronológica (1 tentativa por mês por ciclo).
    """
    if not sheets_configurado(config):
        return False

    dest_id = obter_identidade_destino_sheets(config)
    meses_pendentes = listar_meses_pendentes_sheets(config)
    if not meses_pendentes:
        return False

    auto_em_voo = any(
        j.get("auto_cycle") and j["destino_id"] == dest_id
        for j in _SHEETS_ACTIVE_JOBS
    )
    ciclo_ativo = (
        _SHEETS_AUTO_CYCLE["destino_id"] == dest_id
        and (bool(_SHEETS_AUTO_CYCLE["queue"]) or auto_em_voo)
    )

    if not ciclo_ativo:
        _SHEETS_AUTO_CYCLE["destino_id"] = dest_id
        _SHEETS_AUTO_CYCLE["queue"] = deque(meses_pendentes)
        _SHEETS_AUTO_CYCLE["attempted"] = set()
        _SHEETS_AUTO_CYCLE["timeout"] = timeout
        _SHEETS_AUTO_CYCLE["opener"] = opener
    else:
        _SHEETS_AUTO_CYCLE["timeout"] = timeout
        if opener is not None:
            _SHEETS_AUTO_CYCLE["opener"] = opener
        for m in meses_pendentes:
            if (
                m not in _SHEETS_AUTO_CYCLE["attempted"]
                and m not in _SHEETS_AUTO_CYCLE["queue"]
                and not any(j["mes"] == m and j["destino_id"] == dest_id for j in _SHEETS_ACTIVE_JOBS)
            ):
                _SHEETS_AUTO_CYCLE["queue"].append(m)

    _avancar_ciclo_auto_sheets(config)
    return tem_sync_sheets_ativo()


def processar_fila_sheets(config: dict) -> list[dict]:
    """Drena na main thread as conclusões de envios em segundo plano, validando o destino vigente,
    persistindo marcações individuais e avançando a fila cronológica automática.
    """
    import queue as _q
    from core.sheets import sanitizar_erro_sheets

    token_atual = str(config.get("sheets_webhook_token") or "").strip() if isinstance(config, dict) else ""

    concluidos: list[dict] = []
    if _SHEETS_COMPLETED_EVENTS:
        for ev in _SHEETS_COMPLETED_EVENTS:
            if isinstance(ev, dict) and ev.get("error"):
                ev["error"] = sanitizar_erro_sheets(ev["error"], token_atual)
            concluidos.append(ev)
        _SHEETS_COMPLETED_EVENTS.clear()

    restantes: list[dict] = []
    precisa_avancar_auto = False

    for job in list(_SHEETS_ACTIVE_JOBS):
        try:
            res = job["queue"].get_nowait()
        except _q.Empty:
            restantes.append(job)
            continue

        if not isinstance(res, dict):
            res = {
                "ok": False,
                "remote_confirmed": False,
                "error_kind": "local_error",
                "mes": job.get("mes", ""),
                "mes_aba": job.get("mes_aba", ""),
                "marcar_mes": bool(job.get("marcar_mes", True)),
                "webhook_url": job.get("webhook_url", ""),
                "destino_id": job.get("destino_id"),
                "error": "Resultado inválido retornado pelo worker.",
            }
        else:
            res = dict(res)
            if res.get("error"):
                res["error"] = sanitizar_erro_sheets(res["error"], token_atual)

        vigente = destino_sheets_vigente(res, config)
        marcado = False
        persist_error = False
        ok_strict = res.get("ok") is True
        remote_confirmed = bool(ok_strict and res.get("remote_confirmed", True) is True)
        outcome = "stale_destination"

        if vigente:
            if remote_confirmed:
                deve_marcar = bool(res.get("marcar_mes", True))
                ym = parse_mes_ano(res.get("mes", ""))
                now = agora()
                eh_fechado = (ym < (now.year, now.month)) if ym else (res.get("mes") != now.strftime("%m/%Y"))
                marcado = registrar_sucesso_sync_sheets(
                    res.get("mes", ""),
                    config,
                    marcar_mes=deve_marcar,
                    destino_id=res.get("destino_id"),
                    webhook_url=res.get("webhook_url"),
                )
                if deve_marcar and eh_fechado and not marcado:
                    if not destino_sheets_vigente(res, config):
                        vigente = False
                        outcome = "stale_destination"
                        remote_confirmed = True
                    else:
                        persist_error = True
                        res["ok"] = False
                        res["error"] = (
                            "Envio confirmado no Google Sheets, mas falhou ao salvar "
                            "marcação local em config.json."
                        )
                        outcome = "local_save_failed"
                else:
                    res["ok"] = True
                    outcome = "synced" if marcado else "updated"
            else:
                res["ok"] = False
                remote_confirmed = False
                outcome = str(res.get("error_kind") or "transport_error")

            if job.get("auto_cycle") and vigente:
                precisa_avancar_auto = True
        else:
            if _SHEETS_AUTO_CYCLE.get("destino_id") == job.get("destino_id"):
                _SHEETS_AUTO_CYCLE["queue"].clear()

        res["vigente"] = vigente
        res["marcado"] = marcado
        res["persist_error"] = persist_error
        res["remote_confirmed"] = remote_confirmed
        res["outcome"] = outcome
        res["manual"] = bool(job.get("manual", False))
        res["auto_cycle"] = bool(job.get("auto_cycle", False))
        concluidos.append(res)

    _SHEETS_ACTIVE_JOBS[:] = restantes

    if precisa_avancar_auto or (_SHEETS_AUTO_CYCLE["queue"] and not any(j.get("auto_cycle") for j in _SHEETS_ACTIVE_JOBS)):
        _avancar_ciclo_auto_sheets(config)
        if _SHEETS_COMPLETED_EVENTS:
            for ev in _SHEETS_COMPLETED_EVENTS:
                if isinstance(ev, dict) and ev.get("error"):
                    ev["error"] = sanitizar_erro_sheets(ev["error"], token_atual)
                concluidos.append(ev)
            _SHEETS_COMPLETED_EVENTS.clear()

    return concluidos


# ─────────────────────────────────────────────
# SERVIÇO: ATUALIZAÇÃO OTA (GITHUB RELEASES)
# ─────────────────────────────────────────────

_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")

OTA_ROOT_FILES = ("app.py", "CHANGELOG.md", "README.md", "LICENSE")
OTA_DIRS_EXTS = {
    "core": (".py",),
    "ui": (".py",),
    "layouts": (".json",),
    "hardware": (".py",),
    "scripts": (".gs",),
}
OTA_REQUIRED_FILES = (
    "app.py",
    "core/config.py",
    "core/database.py",
    "core/services.py",
    "core/sheets.py",
    "ui/app_window.py",
    "ui/kiosk.py",
    "ui/dialogs.py",
    "layouts/lab_informatica.json",
    "scripts/sheets_webhook.gs",
)
OTA_PROTECTED_NAMES = {
    "lab.db",
    "lab.log",
    "config.json",
    "exports",
    "backups",
    ".git",
    ".gitignore",
    ".agents",
    "PROJECT_STATE.md",
    "docs",
    "temp",
}


def parse_semver(ver_str: str) -> tuple[int, int, int] | None:
    """Converte string SemVer estrita ('v1.4.0' ou '1.4.0') em tupla (major, minor, patch)."""
    if not ver_str or not isinstance(ver_str, str):
        return None
    s = ver_str.strip()
    if s.startswith(("v", "V")):
        s = s[1:]
    m = _SEMVER_RE.fullmatch(s)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def comparar_versoes_ota(remote_tag: str, local_ver: str = VERSAO_ATUAL) -> bool:
    """Retorna True se remote_tag for uma versão SemVer estrita maior que local_ver."""
    rem = parse_semver(remote_tag)
    loc = parse_semver(local_ver)
    if rem is None or loc is None:
        return False
    return rem > loc


def postergar_ota_hoje(config: dict) -> None:
    """Grava a data de hoje em config['ota_postergado_em'] para suprimir novos avisos no dia."""
    config["ota_postergado_em"] = agora().strftime("%Y-%m-%d")
    save_config(config)


class OtaUpdateError(RuntimeError):
    """Erro estruturado da aplicação OTA com status verificável do rollback."""

    def __init__(
        self,
        message: str,
        *,
        rollback_executed: bool = False,
        rollback_ok: bool | None = None,
        rollback_failures: list[str] | None = None,
        rollback_dir: str = "",
        recovery_guidance: str | None = None,
        cause: Exception | None = None,
    ) -> None:
        super().__init__(message)
        self.rollback_executed = bool(rollback_executed)
        self.rollback_ok = rollback_ok
        self.rollback_failures = list(rollback_failures or [])
        self.rollback_dir = rollback_dir
        self.recovery_guidance = recovery_guidance
        self.cause = cause


def _sha256_file_ota(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def verificar_atualizacao_ota(config: dict, opener=None) -> dict:
    """Consulta a última release no GitHub (timeout 5s).

    Retorna dict distinguindo claramente atualização disponível, sem atualização e erro:
      - {"ok": True,  "status": "update_available", "disponivel": True,
         "versao_nova": str, "tag_name": str, "zipball_url": str, "notas": str, "erro": None}
      - {"ok": True,  "status": "up_to_date",       "disponivel": False, "erro": None}
      - {"ok": False, "status": "error",            "disponivel": False, "erro": str}
    """
    if not isinstance(config, dict):
        return {
            "ok": False,
            "status": "error",
            "disponivel": False,
            "erro": "Configuração inválida para verificação OTA.",
        }

    owner = (config.get("repo_updater_owner") or "4mrco").strip()
    repo = (config.get("repo_updater_name") or "labctrl").strip()
    if not owner or not repo:
        return {
            "ok": False,
            "status": "error",
            "disponivel": False,
            "erro": "Repositório OTA não configurado.",
        }

    open_fn = opener if opener is not None else urllib.request.urlopen

    try:
        url = f"https://api.github.com/repos/{owner}/{repo}/releases/latest"
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": "LabCTRL-OTA",
            },
        )
        with open_fn(req, timeout=5) as resp:
            status = getattr(resp, "status", 200)
            if status != 200:
                return {
                    "ok": False,
                    "status": "error",
                    "disponivel": False,
                    "erro": f"Consulta de atualização retornou HTTP {status}.",
                }
            raw = resp.read().decode("utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict):
            return {
                "ok": False,
                "status": "error",
                "disponivel": False,
                "erro": "Resposta inválida ao consultar atualizações.",
            }
        tag_name = str(data.get("tag_name") or "").strip()
        if not tag_name:
            return {
                "ok": False,
                "status": "error",
                "disponivel": False,
                "erro": "Resposta da release sem tag de versão.",
            }
        if not comparar_versoes_ota(tag_name, VERSAO_ATUAL):
            return {
                "ok": True,
                "status": "up_to_date",
                "disponivel": False,
                "erro": None,
            }
        zipball_url = str(data.get("zipball_url") or "").strip()
        if not zipball_url:
            return {
                "ok": False,
                "status": "error",
                "disponivel": False,
                "erro": "Release mais nova sem URL de pacote ZIP.",
            }
        rem_tuple = parse_semver(tag_name)
        versao_str = f"{rem_tuple[0]}.{rem_tuple[1]}.{rem_tuple[2]}"
        return {
            "ok": True,
            "status": "update_available",
            "disponivel": True,
            "versao_nova": versao_str,
            "tag_name": tag_name,
            "zipball_url": zipball_url,
            "notas": str(data.get("body") or ""),
            "erro": None,
        }
    except Exception as e:
        return {
            "ok": False,
            "status": "error",
            "disponivel": False,
            "erro": str(e) or type(e).__name__,
        }


def iniciar_verificacao_ota_async(config: dict, *, opener=None) -> queue.Queue:
    """Dispara verificação OTA em thread daemon e publica exatamente 1 resultado na fila."""
    result_queue: queue.Queue = queue.Queue()
    cfg_snapshot = copy.deepcopy(config) if isinstance(config, dict) else {}

    def _worker():
        try:
            res = verificar_atualizacao_ota(cfg_snapshot, opener=opener)
            if not isinstance(res, dict):
                res = {
                    "ok": False,
                    "status": "error",
                    "disponivel": False,
                    "erro": "Retorno inválido na verificação OTA.",
                }
            else:
                res = dict(res)
                if "status" not in res:
                    if res.get("disponivel") is True:
                        res["ok"] = True
                        res["status"] = "update_available"
                        res.setdefault("erro", None)
                    elif res.get("ok") is False:
                        res["status"] = "error"
                        res["disponivel"] = False
                        res.setdefault("erro", "Falha ao verificar atualizações.")
                    else:
                        res["ok"] = True
                        res["status"] = "up_to_date"
                        res["disponivel"] = False
                        res.setdefault("erro", None)
        except Exception as e:
            log.error("Exceção no worker de verificação OTA: %s", e)
            res = {
                "ok": False,
                "status": "error",
                "disponivel": False,
                "erro": str(e) or type(e).__name__,
            }
        result_queue.put(res)

    try:
        t = threading.Thread(target=_worker, daemon=True)
        t.start()
    except Exception as e:
        log.error("Falha ao iniciar thread de verificação OTA: %s", e)
        result_queue.put(
            {
                "ok": False,
                "status": "error",
                "disponivel": False,
                "erro": str(e) or type(e).__name__,
            }
        )
    return result_queue


def baixar_pacote_ota(zipball_url: str, dest_zip_path: str, opener=None) -> str:
    """Baixa zipball_url via HTTPS de forma atômica para dest_zip_path."""
    if not zipball_url or not str(zipball_url).startswith("https://"):
        raise ValueError("URL de atualização inválida (deve utilizar HTTPS).")
    os.makedirs(os.path.dirname(os.path.abspath(dest_zip_path)), exist_ok=True)
    tmp_zip = f"{dest_zip_path}.tmp"
    req = urllib.request.Request(
        zipball_url,
        headers={"User-Agent": "LabCTRL-OTA"},
    )
    open_fn = opener if opener is not None else urllib.request.urlopen
    try:
        with open_fn(req, timeout=30) as resp:
            status = getattr(resp, "status", 200)
            if status != 200:
                raise RuntimeError(f"Download falhou com status HTTP {status}.")
            with open(tmp_zip, "wb") as f:
                shutil.copyfileobj(resp, f)
                f.flush()
                os.fsync(f.fileno())
        os.replace(tmp_zip, dest_zip_path)
    except Exception:
        if os.path.exists(tmp_zip):
            try:
                os.remove(tmp_zip)
            except OSError:
                pass
        raise
    return dest_zip_path


def validar_e_extrair_zip_ota(zip_path: str, extract_dir: str) -> str:
    """Valida integridade e segurança do ZIP (rejeitando path traversal e symlinks),
    extrai em extract_dir, localiza o diretório-raiz único do GitHub e valida arquivos essenciais.
    Retorna o caminho de candidate_root.
    """
    if not os.path.isfile(zip_path) or not zipfile.is_zipfile(zip_path):
        raise ValueError("O arquivo de atualização não é um arquivo ZIP válido.")

    shutil.rmtree(extract_dir, ignore_errors=True)
    os.makedirs(extract_dir, exist_ok=True)
    real_extract_dir = os.path.realpath(extract_dir)

    with zipfile.ZipFile(zip_path, "r") as zf:
        corrompido = zf.testzip()
        if corrompido is not None:
            raise ValueError(f"Arquivo corrompido dentro do ZIP: {corrompido}")

        infos = zf.infolist()
        if not infos:
            raise ValueError("Arquivo ZIP vazio.")

        for info in infos:
            raw_name = info.filename
            if not raw_name or raw_name.startswith(("/", "\\")) or "\\" in raw_name:
                raise ValueError(f"Entrada de caminho inseguro no ZIP: {raw_name!r}")
            parts = [p for p in raw_name.split("/") if p]
            if not parts or ".." in parts or "." in parts:
                raise ValueError(f"Segmento de path traversal detectado no ZIP: {raw_name!r}")
            unix_mode = (info.external_attr >> 16) & 0o170000
            if unix_mode == 0o120000:
                raise ValueError(f"Link simbólico rejeitado no ZIP: {raw_name!r}")
            target_path = os.path.realpath(os.path.join(real_extract_dir, *parts))
            if os.path.commonpath([real_extract_dir, target_path]) != real_extract_dir or target_path == real_extract_dir:
                raise ValueError(f"Tentativa de extração fora do diretório de staging: {raw_name!r}")

        for info in infos:
            parts = [p for p in info.filename.split("/") if p]
            target_path = os.path.join(real_extract_dir, *parts)
            if info.is_dir() or info.filename.endswith("/"):
                os.makedirs(target_path, exist_ok=True)
            else:
                os.makedirs(os.path.dirname(target_path), exist_ok=True)
                with zf.open(info, "r") as src, open(target_path, "wb") as dst:
                    shutil.copyfileobj(src, dst)

    top_entries = [os.path.join(real_extract_dir, e) for e in os.listdir(real_extract_dir)]
    top_dirs = [d for d in top_entries if os.path.isdir(d)]
    if len(top_dirs) == 1 and len(top_entries) == 1:
        candidate_root = top_dirs[0]
    else:
        raise ValueError("Pacote de release inválido: deve conter um único diretório-raiz.")

    for req_rel in OTA_REQUIRED_FILES:
        req_abs = os.path.join(candidate_root, *req_rel.split("/"))
        if not os.path.isfile(req_abs):
            raise ValueError(f"Arquivo essencial ausente no pacote OTA: {req_rel}")

    return candidate_root


def coletar_arquivos_whitelist(root_dir: str) -> list[str]:
    """Retorna lista ordenada de caminhos relativos pertencentes à whitelist existentes em root_dir."""
    elegiveis: list[str] = []
    for fname in OTA_ROOT_FILES:
        fpath = os.path.join(root_dir, fname)
        if os.path.isfile(fpath) and not os.path.islink(fpath):
            elegiveis.append(fname)

    for subdir, exts in OTA_DIRS_EXTS.items():
        dpath = os.path.join(root_dir, subdir)
        if not os.path.isdir(dpath) or os.path.islink(dpath):
            continue
        for entry in sorted(os.listdir(dpath)):
            full = os.path.join(dpath, entry)
            if os.path.isfile(full) and not os.path.islink(full) and entry.endswith(exts):
                elegiveis.append(f"{subdir}/{entry}")

    return elegiveis


def _copiar_arquivo_atomico_ota(src_file: str, dst_file: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(dst_file)), exist_ok=True)
    tmp_dst = f"{dst_file}.ota.tmp"
    try:
        with open(src_file, "rb") as fsrc, open(tmp_dst, "wb") as fdst:
            shutil.copyfileobj(fsrc, fdst)
            fdst.flush()
            os.fsync(fdst.fileno())
        os.replace(tmp_dst, dst_file)
    except Exception:
        if os.path.exists(tmp_dst):
            try:
                os.remove(tmp_dst)
            except OSError:
                pass
        raise


def aplicar_atualizacao_ota(candidate_root: str, base_dir: str | None = None) -> None:
    """Cria snapshot de rollback em temp/ota/rollback/ e substitui atomicamente
    apenas os arquivos da whitelist em base_dir. Em caso de falha parcial,
    restaura originais, remove criações da tentativa e verifica o estado em disco.
    """
    target_base = BASE_DIR if base_dir is None else base_dir
    for req_rel in OTA_REQUIRED_FILES:
        req_abs = os.path.join(candidate_root, *req_rel.split("/"))
        if not os.path.isfile(req_abs):
            raise ValueError(f"Arquivo essencial ausente em candidate_root: {req_rel}")

    novos_rel = coletar_arquivos_whitelist(candidate_root)
    if not novos_rel:
        raise ValueError("Nenhum arquivo elegível encontrado na whitelist do pacote.")

    elegiveis_aplicar = [
        rel for rel in novos_rel
        if rel.split("/")[0] not in OTA_PROTECTED_NAMES
        and not rel.endswith((".db", ".log", ".tmp"))
    ]
    if not elegiveis_aplicar:
        raise ValueError("Nenhum arquivo elegível encontrado na whitelist do pacote.")

    rollback_dir = os.path.join(target_base, "temp", "ota", "rollback")
    atuais_rel = coletar_arquivos_whitelist(target_base)
    atuais_set = set(atuais_rel)
    criacoes_previstas = [rel for rel in elegiveis_aplicar if rel not in atuais_set]
    dirs_existentes_antes = {
        d for d in OTA_DIRS_EXTS if os.path.isdir(os.path.join(target_base, d))
    }

    hashes_originais: dict[str, str] = {}
    try:
        shutil.rmtree(rollback_dir, ignore_errors=True)
        os.makedirs(rollback_dir, exist_ok=True)
        for rel in atuais_rel:
            src_cur = os.path.join(target_base, *rel.split("/"))
            dst_rb = os.path.join(rollback_dir, *rel.split("/"))
            orig_hash = _sha256_file_ota(src_cur)
            _copiar_arquivo_atomico_ota(src_cur, dst_rb)
            rb_hash = _sha256_file_ota(dst_rb)
            if rb_hash != orig_hash:
                raise IOError(f"Snapshot de rollback inconsistente para {rel}.")
            hashes_originais[rel] = orig_hash
    except Exception as e:
        log.error("Falha ao criar snapshot de rollback OTA: %s", e)
        raise OtaUpdateError(
            f"A atualização foi interrompida antes de alterar arquivos locais ({e}).",
            rollback_executed=False,
            rollback_ok=None,
            rollback_failures=[],
            rollback_dir=rollback_dir,
            cause=e,
        ) from e

    tocados_originais: set[str] = set()
    tocados_criados: set[str] = set()

    try:
        for rel in elegiveis_aplicar:
            src_new = os.path.join(candidate_root, *rel.split("/"))
            dst_inst = os.path.join(target_base, *rel.split("/"))
            if rel in atuais_set:
                tocados_originais.add(rel)
            else:
                tocados_criados.add(rel)
            _copiar_arquivo_atomico_ota(src_new, dst_inst)
    except Exception as e:
        log.error("Falha durante aplicação OTA; iniciando rollback verificável: %s", e)
        rollback_failures: list[str] = []

        # 1. Restaurar originais alterados ou divergentes
        for rel in atuais_rel:
            rb_src = os.path.join(rollback_dir, *rel.split("/"))
            rb_dst = os.path.join(target_base, *rel.split("/"))
            expected_hash = hashes_originais.get(rel)
            precisa_restaurar = rel in tocados_originais
            if not precisa_restaurar:
                if not os.path.isfile(rb_dst):
                    precisa_restaurar = True
                else:
                    try:
                        precisa_restaurar = (
                            expected_hash is not None and _sha256_file_ota(rb_dst) != expected_hash
                        )
                    except OSError:
                        precisa_restaurar = True
            if not precisa_restaurar:
                continue
            if not os.path.isfile(rb_src):
                rollback_failures.append(rel)
                log.error("Backup de rollback ausente para %s", rel)
                continue
            try:
                _copiar_arquivo_atomico_ota(rb_src, rb_dst)
            except Exception as rb_err:
                rollback_failures.append(rel)
                log.error("Erro ao restaurar %s no rollback: %s", rel, rb_err)

        # 2. Remover criações da tentativa e eventuais .ota.tmp
        for rel in criacoes_previstas:
            dst_new = os.path.join(target_base, *rel.split("/"))
            if os.path.lexists(dst_new):
                try:
                    os.remove(dst_new)
                except Exception as rm_err:
                    rollback_failures.append(rel)
                    log.error("Erro ao remover criação %s no rollback: %s", rel, rm_err)
            tmp_new = f"{dst_new}.ota.tmp"
            if os.path.lexists(tmp_new):
                try:
                    os.remove(tmp_new)
                except Exception as rm_err:
                    rollback_failures.append(f"{rel}.ota.tmp")
                    log.error("Erro ao remover temporário %s no rollback: %s", tmp_new, rm_err)

        # 3. Remover diretórios da whitelist criados vazios pela tentativa
        for subdir in OTA_DIRS_EXTS:
            if subdir in dirs_existentes_antes:
                continue
            dir_path = os.path.join(target_base, subdir)
            if os.path.isdir(dir_path):
                try:
                    if not os.listdir(dir_path):
                        os.rmdir(dir_path)
                except OSError as rm_dir_err:
                    log.error("Aviso ao remover diretório vazio %s no rollback: %s", dir_path, rm_dir_err)

        # 4. Verificação pós-rollback em disco
        for rel, expected_hash in hashes_originais.items():
            dst_path = os.path.join(target_base, *rel.split("/"))
            if not os.path.isfile(dst_path):
                rollback_failures.append(rel)
                continue
            try:
                if _sha256_file_ota(dst_path) != expected_hash:
                    rollback_failures.append(rel)
            except OSError:
                rollback_failures.append(rel)

        for rel in criacoes_previstas:
            dst_path = os.path.join(target_base, *rel.split("/"))
            if os.path.lexists(dst_path):
                rollback_failures.append(rel)
            if os.path.lexists(f"{dst_path}.ota.tmp"):
                rollback_failures.append(f"{rel}.ota.tmp")

        failures_dedup = list(dict.fromkeys(rollback_failures))
        if not failures_dedup:
            raise OtaUpdateError(
                f"A atualização falhou e a versão anterior foi restaurada e verificada ({e}).",
                rollback_executed=True,
                rollback_ok=True,
                rollback_failures=[],
                rollback_dir=rollback_dir,
                cause=e,
            ) from e

        guidance = (
            "Recuperação manual necessária: baixe e extraia um pacote ZIP conhecido da versão "
            "anterior sobre esta pasta preservando lab.db, config.json, backups/ e exports/. "
            f"O snapshot de rollback permanece em {rollback_dir}."
        )
        arquivos_txt = ", ".join(failures_dedup)
        raise OtaUpdateError(
            f"A atualização falhou e a recuperação automática ficou incompleta "
            f"(arquivos afetados: {arquivos_txt}). {guidance}",
            rollback_executed=True,
            rollback_ok=False,
            rollback_failures=failures_dedup,
            rollback_dir=rollback_dir,
            recovery_guidance=guidance,
            cause=e,
        ) from e


def baixar_e_aplicar_ota(zipball_url: str, base_dir: str | None = None, opener=None) -> None:
    """Executa o fluxo completo de download, validação, extração, backup de rollback,
    aplicação da whitelist e limpeza de staging.
    """
    target_base = BASE_DIR if base_dir is None else base_dir
    ota_dir = os.path.join(target_base, "temp", "ota")
    os.makedirs(ota_dir, exist_ok=True)
    zip_path = os.path.join(ota_dir, "release.zip")
    extract_dir = os.path.join(ota_dir, "extracted")

    baixar_pacote_ota(zipball_url, zip_path, opener=opener)
    candidate_root = validar_e_extrair_zip_ota(zip_path, extract_dir)
    aplicar_atualizacao_ota(candidate_root, base_dir=target_base)

    # Limpeza pós-sucesso (preservando temp/ota/rollback/)
    if os.path.exists(zip_path):
        try:
            os.remove(zip_path)
        except OSError:
            pass
    shutil.rmtree(extract_dir, ignore_errors=True)


def iniciar_aplicacao_ota_async(
    zipball_url: str,
    *,
    base_dir: str | None = None,
    opener=None,
    versao_nova: str = "",
) -> queue.Queue:
    """Executa baixar_e_aplicar_ota em thread daemon e publica exatamente 1 resultado na fila."""
    result_queue: queue.Queue = queue.Queue()

    def _result_from_exc(exc: Exception) -> dict:
        if isinstance(exc, OtaUpdateError):
            if exc.rollback_executed and exc.rollback_ok is False:
                status = "rollback_incomplete"
            elif exc.rollback_executed and exc.rollback_ok is True:
                status = "rolled_back"
            else:
                status = "failed"
            return {
                "ok": False,
                "status": status,
                "versao_nova": versao_nova,
                "rollback_executed": exc.rollback_executed,
                "rollback_ok": exc.rollback_ok,
                "rollback_failures": list(exc.rollback_failures),
                "rollback_dir": exc.rollback_dir,
                "erro": str(exc),
                "orientacao": exc.recovery_guidance,
            }
        return {
            "ok": False,
            "status": "failed",
            "versao_nova": versao_nova,
            "rollback_executed": False,
            "rollback_ok": None,
            "rollback_failures": [],
            "rollback_dir": "",
            "erro": str(exc) or type(exc).__name__,
            "orientacao": None,
        }

    def _worker():
        try:
            baixar_e_aplicar_ota(zipball_url, base_dir=base_dir, opener=opener)
            res = {
                "ok": True,
                "status": "applied",
                "versao_nova": versao_nova,
                "rollback_executed": False,
                "rollback_ok": None,
                "rollback_failures": [],
                "rollback_dir": "",
                "erro": None,
                "orientacao": None,
            }
        except Exception as e:
            log.error("Exceção no worker de aplicação OTA: %s", e)
            res = _result_from_exc(e)
        result_queue.put(res)

    try:
        t = threading.Thread(target=_worker, daemon=True)
        t.start()
    except Exception as e:
        log.error("Falha ao iniciar thread de aplicação OTA: %s", e)
        result_queue.put(_result_from_exc(e))
    return result_queue
