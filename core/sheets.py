"""
core/sheets.py — Cliente HTTP assíncrono para integração com Google Sheets via Apps Script Webhook.

Regras arquiteturais:
- Zero dependências externas (apenas stdlib: urllib.request, json, queue, threading, logging).
- Zero importações de tkinter ou core/database.py.
- Nunca recebe nem modifica config.json diretamente.
- Nunca expõe ou registra o token em logs.
"""

import json
import logging
import queue
import re
import threading
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger(__name__)

SHEETS_HEADER = [
    "Data",
    "Entrada",
    "Saída",
    "Nome",
    "Matrícula",
    "Máquina(Nº)",
    "Bolsista presente",
]

_FORMULA_PREFIXES = ("=", "+", "-", "@")
_PERSONAL_WEBAPP_PATH_RE = re.compile(r"^/macros/s/[A-Za-z0-9_-]+/exec$")
_WORKSPACE_WEBAPP_PATH_RE = re.compile(
    r"^/a/macros/[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+/s/[A-Za-z0-9_-]+/exec$"
)


def validar_url_webhook_sheets(webhook_url: str) -> tuple[bool, str]:
    """Valida URL oficial de Web App do Google Apps Script via urlparse.

    Aceita exclusivamente ``https://script.google.com`` nos formatos:
      - ``/macros/s/<deployment_id>/exec`` (contas pessoais)
      - ``/a/macros/<domínio>/s/<deployment_id>/exec`` (contas Google Workspace)
    """
    if not isinstance(webhook_url, str):
        return False, "URL do webhook inválida."
    url_clean = webhook_url.strip()
    if not url_clean:
        return False, "URL do webhook não informada."
    if any(ch.isspace() or ord(ch) < 32 for ch in url_clean):
        return False, "URL do webhook contém caracteres inválidos."

    parsed = urllib.parse.urlparse(url_clean)
    if parsed.scheme != "https":
        return False, "URL do webhook inválida (deve usar https://script.google.com)."
    if parsed.netloc.lower() != "script.google.com":
        return False, "URL do webhook inválida (domínio permitido: script.google.com)."
    if parsed.params or parsed.query or parsed.fragment:
        return False, "URL do webhook inválida (não pode conter parâmetros ou fragmentos)."
    if not (
        _PERSONAL_WEBAPP_PATH_RE.fullmatch(parsed.path)
        or _WORKSPACE_WEBAPP_PATH_RE.fullmatch(parsed.path)
    ):
        return (
            False,
            "URL do webhook inválida (use /macros/s/.../exec ou /a/macros/<domínio>/s/.../exec).",
        )
    return True, url_clean


def url_webhook_sheets_valida(webhook_url: str) -> bool:
    """Retorna True se a URL for um Web App oficial válido do Google Apps Script."""
    return validar_url_webhook_sheets(webhook_url)[0]


def sanitizar_erro_sheets(exc_or_msg, token: str = "") -> str:
    """Extrai mensagem segura de erro sem jamais vazar o token (cru ou URL-encoded)."""
    if isinstance(exc_or_msg, BaseException):
        msg = str(exc_or_msg) or exc_or_msg.__class__.__name__
    else:
        msg = str(exc_or_msg or "")
    token_clean = (token or "").strip()
    if token_clean:
        if token_clean in msg:
            msg = msg.replace(token_clean, "***")
        token_quoted = urllib.parse.quote(token_clean, safe="")
        if token_quoted and token_quoted != token_clean and token_quoted in msg:
            msg = msg.replace(token_quoted, "***")
    return msg


def sanitizar_celula_sheets(valor) -> str:
    """Converte o valor para string e previne Formula Injection no Google Sheets.

    Prefixa com apóstrofo (') textos iniciados por '=', '+', '-' ou '@',
    exceto números puros (ex.: -10, +3.14) e o marcador canônico '-' de sem máquina.
    """
    if valor is None:
        return ""
    if isinstance(valor, (int, float)) and not isinstance(valor, bool):
        return str(valor)
    s = str(valor)
    s_lstrip = s.lstrip()
    if not s_lstrip or s_lstrip == "-":
        return s
    if s_lstrip[0] in ("+", "-"):
        rest = s_lstrip[1:]
        if rest and rest.replace(".", "", 1).isdigit():
            return s
    if s_lstrip.startswith(_FORMULA_PREFIXES):
        return f"'{s}"
    return s


def montar_matriz_sheets(dados_normalizados: list[tuple]) -> list[list[str]]:
    """Constrói a matriz completa de 7 colunas (cabeçalho + linhas sanitizadas)."""
    if not isinstance(dados_normalizados, (list, tuple)):
        raise ValueError("Dados para Google Sheets devem ser uma lista ou tupla de linhas.")
    esperado = len(SHEETS_HEADER)
    matriz: list[list[str]] = [list(SHEETS_HEADER)]
    for idx, linha in enumerate(dados_normalizados, start=1):
        if not isinstance(linha, (list, tuple)) or len(linha) != esperado:
            qtd = len(linha) if isinstance(linha, (list, tuple)) else type(linha).__name__
            raise ValueError(
                f"Linha {idx} inválida para Google Sheets: esperado {esperado} colunas, recebido {qtd}."
            )
        matriz.append([sanitizar_celula_sheets(col) for col in linha])
    return matriz


def _sanitizar_erro_transporte(exc: Exception, token: str) -> str:
    """Extrai mensagem segura de erro sem jamais vazar o token."""
    return sanitizar_erro_sheets(exc, token)


def enviar_mes_sheets(
    webhook_url: str,
    token: str,
    mes_aba: str,
    rows: list[list[str]],
    timeout: int = 10,
    opener=None,
) -> dict:
    """Envia a matriz mensal completa via POST JSON para o Apps Script Web App.

    Retorna:
      {"ok": True, "mes": mes_aba, "rows_sent": int, "rows_written": int,
       "remote_confirmed": True, "error": None}
      ou
      {"ok": False, "mes": mes_aba, "remote_confirmed": False,
       "error_kind": str, "error": str}
    """
    url_clean = (webhook_url or "").strip()
    token_clean = (token or "").strip()
    mes_clean = (mes_aba or "").strip()

    url_ok, url_res = validar_url_webhook_sheets(url_clean)
    if not url_ok:
        log.error("Falha ao enviar para Google Sheets (%s): %s", mes_clean, url_res)
        return {
            "ok": False,
            "mes": mes_clean,
            "remote_confirmed": False,
            "error_kind": "local_error",
            "error": url_res,
        }

    if not token_clean:
        err = "Token do webhook não configurado."
        log.error("Falha ao enviar para Google Sheets (%s): %s", mes_clean, err)
        return {
            "ok": False,
            "mes": mes_clean,
            "remote_confirmed": False,
            "error_kind": "local_error",
            "error": err,
        }

    if not mes_clean:
        err = "Mês da aba não informado."
        log.error("Falha ao enviar para Google Sheets: %s", err)
        return {
            "ok": False,
            "mes": mes_clean,
            "remote_confirmed": False,
            "error_kind": "local_error",
            "error": err,
        }

    if not isinstance(rows, (list, tuple)) or len(rows) < 2:
        err = "Matriz de dados vazia ou sem registros para enviar."
        log.error("Falha ao enviar para Google Sheets (%s): %s", mes_clean, err)
        return {
            "ok": False,
            "mes": mes_clean,
            "remote_confirmed": False,
            "error_kind": "local_error",
            "error": err,
        }

    esperado_cols = len(SHEETS_HEADER)
    for idx, r in enumerate(rows):
        if not isinstance(r, (list, tuple)) or len(r) != esperado_cols:
            qtd = len(r) if isinstance(r, (list, tuple)) else type(r).__name__
            err = f"Largura de coluna inválida na linha {idx}: esperado {esperado_cols}, recebido {qtd}."
            log.error("Falha ao enviar para Google Sheets (%s): %s", mes_clean, err)
            return {
                "ok": False,
                "mes": mes_clean,
                "remote_confirmed": False,
                "error_kind": "local_error",
                "error": err,
            }

    try:
        rows_sanitizadas = [
            list(SHEETS_HEADER) if idx == 0 else [sanitizar_celula_sheets(c) for c in r]
            for idx, r in enumerate(rows)
        ]
        expected_rows_written = len(rows_sanitizadas) - 1

        payload_bytes = json.dumps(
            {
                "token": token_clean,
                "mes": mes_clean,
                "rows": rows_sanitizadas,
            },
            ensure_ascii=False,
        ).encode("utf-8")

        req = urllib.request.Request(
            url_res,
            data=payload_bytes,
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "Accept": "application/json",
                "User-Agent": "LabCTRL-Sheets",
            },
            method="POST",
        )
        open_fn = opener if opener is not None else urllib.request.urlopen

        with open_fn(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            raw = resp.read().decode("utf-8", errors="replace")
            if status != 200:
                err = f"HTTP {status}"
                log.error("Falha HTTP no Google Sheets (%s): %s", mes_clean, err)
                return {
                    "ok": False,
                    "mes": mes_clean,
                    "remote_confirmed": False,
                    "error_kind": "remote_rejected",
                    "error": err,
                }

        data = json.loads(raw)
        if not isinstance(data, dict):
            err = "Resposta JSON inválida do webhook."
            log.error("Falha no Google Sheets (%s): %s", mes_clean, err)
            return {
                "ok": False,
                "mes": mes_clean,
                "remote_confirmed": False,
                "error_kind": "invalid_receipt",
                "error": err,
            }

        ok_val = data.get("ok")
        if ok_val is False:
            err_code = sanitizar_erro_sheets(
                data.get("error") or "Erro retornado pelo Apps Script",
                token_clean,
            )
            log.error("Webhook Google Sheets recusou envio (%s): %s", mes_clean, err_code)
            return {
                "ok": False,
                "mes": mes_clean,
                "remote_confirmed": False,
                "error_kind": "remote_rejected",
                "error": err_code,
            }

        if ok_val is not True:
            err = "Recibo inválido do webhook (campo 'ok' deve ser booleano true)."
            log.error("Recibo incoerente no Google Sheets (%s): %s", mes_clean, err)
            return {
                "ok": False,
                "mes": mes_clean,
                "remote_confirmed": False,
                "error_kind": "invalid_receipt",
                "error": err,
            }

        rec_mes = data.get("mes")
        if not isinstance(rec_mes, str) or rec_mes != mes_clean:
            err = "Recibo inválido do webhook (mês divergente ou ausente)."
            log.error("Recibo incoerente no Google Sheets (%s): %s", mes_clean, err)
            return {
                "ok": False,
                "mes": mes_clean,
                "remote_confirmed": False,
                "error_kind": "invalid_receipt",
                "error": err,
            }

        rec_rows = data.get("rows_written")
        if (
            not isinstance(rec_rows, int)
            or isinstance(rec_rows, bool)
            or rec_rows != expected_rows_written
        ):
            err = "Recibo inválido do webhook (contagem de linhas divergente ou ausente)."
            log.error("Recibo incoerente no Google Sheets (%s): %s", mes_clean, err)
            return {
                "ok": False,
                "mes": mes_clean,
                "remote_confirmed": False,
                "error_kind": "invalid_receipt",
                "error": err,
            }

        return {
            "ok": True,
            "mes": mes_clean,
            "rows_sent": expected_rows_written,
            "rows_written": rec_rows,
            "remote_confirmed": True,
            "error": None,
        }
    except urllib.error.HTTPError as e:
        err = f"HTTP {e.code}"
        log.error("Erro HTTP ao sincronizar Google Sheets (%s): %s", mes_clean, err)
        return {
            "ok": False,
            "mes": mes_clean,
            "remote_confirmed": False,
            "error_kind": "remote_rejected",
            "error": err,
        }
    except urllib.error.URLError as e:
        reason = _sanitizar_erro_transporte(e.reason if hasattr(e, "reason") else e, token_clean)
        err = f"Falha de conexão ({reason})"
        log.error("Erro de rede ao sincronizar Google Sheets (%s): %s", mes_clean, err)
        return {
            "ok": False,
            "mes": mes_clean,
            "remote_confirmed": False,
            "error_kind": "transport_error",
            "error": err,
        }
    except TimeoutError:
        err = "Tempo limite de conexão esgotado (timeout)."
        log.error("Timeout ao sincronizar Google Sheets (%s).", mes_clean)
        return {
            "ok": False,
            "mes": mes_clean,
            "remote_confirmed": False,
            "error_kind": "transport_error",
            "error": err,
        }
    except json.JSONDecodeError:
        err = "Resposta inesperada do servidor (não é JSON válido)."
        log.error("Resposta não-JSON ao sincronizar Google Sheets (%s).", mes_clean)
        return {
            "ok": False,
            "mes": mes_clean,
            "remote_confirmed": False,
            "error_kind": "transport_error",
            "error": err,
        }
    except Exception as e:
        err = _sanitizar_erro_transporte(e, token_clean)
        log.error("Erro inesperado ao sincronizar Google Sheets (%s): %s", mes_clean, err)
        return {
            "ok": False,
            "mes": mes_clean,
            "remote_confirmed": False,
            "error_kind": "local_error",
            "error": err,
        }


def testar_conexao_sheets(
    webhook_url: str,
    token: str,
    timeout: int = 6,
    opener=None,
) -> dict:
    """Envia um ping leve {'token': token, 'ping': True} sem modificar nenhuma aba.

    Retorna:
      {"ok": True, "ping": True, "error": None}
      ou
      {"ok": False, "error_kind": str, "error": str}
    """
    url_clean = (webhook_url or "").strip()
    token_clean = (token or "").strip()

    url_ok, url_res = validar_url_webhook_sheets(url_clean)
    if not url_ok:
        return {"ok": False, "error_kind": "local_error", "error": url_res}

    if not token_clean:
        return {"ok": False, "error_kind": "local_error", "error": "Token não informado"}

    try:
        payload_bytes = json.dumps(
            {"token": token_clean, "ping": True},
            ensure_ascii=False,
        ).encode("utf-8")

        req = urllib.request.Request(
            url_res,
            data=payload_bytes,
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "Accept": "application/json",
                "User-Agent": "LabCTRL-Sheets",
            },
            method="POST",
        )
        open_fn = opener if opener is not None else urllib.request.urlopen

        with open_fn(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            raw = resp.read().decode("utf-8", errors="replace")
            if status != 200:
                return {"ok": False, "error_kind": "remote_rejected", "error": f"HTTP {status}"}

        data = json.loads(raw)
        if not isinstance(data, dict):
            return {"ok": False, "error_kind": "invalid_receipt", "error": "Resposta JSON inválida"}

        ok_val = data.get("ok")
        if ok_val is False:
            err_code = sanitizar_erro_sheets(
                data.get("error") or "Token incorreto ou recusado",
                token_clean,
            )
            return {"ok": False, "error_kind": "remote_rejected", "error": err_code}

        if ok_val is not True or data.get("ping") is not True:
            return {
                "ok": False,
                "error_kind": "invalid_receipt",
                "error": "Recibo de ping inválido do webhook.",
            }

        return {"ok": True, "ping": True, "error": None}
    except urllib.error.HTTPError as e:
        return {"ok": False, "error_kind": "remote_rejected", "error": f"HTTP {e.code}"}
    except urllib.error.URLError as e:
        reason = _sanitizar_erro_transporte(e.reason if hasattr(e, "reason") else e, token_clean)
        return {"ok": False, "error_kind": "transport_error", "error": f"Falha de rede ({reason})"}
    except TimeoutError:
        return {"ok": False, "error_kind": "transport_error", "error": "Timeout de conexão"}
    except json.JSONDecodeError:
        return {"ok": False, "error_kind": "transport_error", "error": "Resposta inválida do servidor"}
    except Exception as e:
        return {"ok": False, "error_kind": "local_error", "error": _sanitizar_erro_transporte(e, token_clean)}


def iniciar_sync_sheets_async(
    webhook_url: str,
    token: str,
    mes_aba: str,
    rows: list[list[str]],
    *,
    mes_ref: str | None = None,
    marcar_mes: bool = True,
    destino_id=None,
    timeout: int = 10,
    opener=None,
) -> queue.Queue:
    """Dispara enviar_mes_sheets em thread daemon e retorna a queue.Queue imediatamente.

    Garante exatamente um resultado terminal sanitizado na fila, mesmo em exceção.
    """
    result_queue: queue.Queue = queue.Queue()
    url_norm = (webhook_url or "").strip()
    token_clean = (token or "").strip()
    mes_out = mes_ref if mes_ref is not None else mes_aba

    def _terminal_error(exc: Exception) -> dict:
        return {
            "ok": False,
            "mes": mes_out,
            "mes_aba": mes_aba,
            "marcar_mes": bool(marcar_mes),
            "webhook_url": url_norm,
            "destino_id": destino_id,
            "remote_confirmed": False,
            "error_kind": "local_error",
            "error": sanitizar_erro_sheets(exc, token_clean),
        }

    def _worker():
        try:
            res = enviar_mes_sheets(
                webhook_url=webhook_url,
                token=token,
                mes_aba=mes_aba,
                rows=rows,
                timeout=timeout,
                opener=opener,
            )
            if not isinstance(res, dict):
                res = _terminal_error(ValueError("Retorno inválido do cliente Google Sheets."))
            else:
                res = dict(res)
                if res.get("error"):
                    res["error"] = sanitizar_erro_sheets(res["error"], token_clean)
                ok_strict = res.get("ok") is True
                res["ok"] = ok_strict
                res["remote_confirmed"] = bool(ok_strict and res.get("remote_confirmed") is True)
                res["mes"] = mes_out
                res["mes_aba"] = mes_aba
                res["marcar_mes"] = bool(marcar_mes)
                res["webhook_url"] = url_norm
                res["destino_id"] = destino_id
        except Exception as e:
            err_msg = sanitizar_erro_sheets(e, token_clean)
            log.error("Exceção no worker do Google Sheets (%s): %s", mes_aba, err_msg)
            res = _terminal_error(e)
        result_queue.put(res)

    try:
        t = threading.Thread(target=_worker, daemon=True)
        t.start()
    except Exception as e:
        err_msg = sanitizar_erro_sheets(e, token_clean)
        log.error("Falha ao iniciar thread do Google Sheets (%s): %s", mes_aba, err_msg)
        result_queue.put(_terminal_error(e))
    return result_queue


def iniciar_ping_sheets_async(
    webhook_url: str,
    token: str,
    *,
    timeout: int = 6,
    opener=None,
) -> queue.Queue:
    """Dispara testar_conexao_sheets em thread daemon garantindo 1 resultado terminal sanitizado."""
    result_queue: queue.Queue = queue.Queue()
    token_clean = (token or "").strip()

    def _terminal_error(exc: Exception) -> dict:
        return {
            "ok": False,
            "ping": False,
            "error_kind": "local_error",
            "error": sanitizar_erro_sheets(exc, token_clean),
        }

    def _worker():
        try:
            res = testar_conexao_sheets(
                webhook_url=webhook_url,
                token=token,
                timeout=timeout,
                opener=opener,
            )
            if not isinstance(res, dict):
                res = _terminal_error(ValueError("Retorno inválido no teste de conexão."))
            else:
                res = dict(res)
                if res.get("error"):
                    res["error"] = sanitizar_erro_sheets(res["error"], token_clean)
                ok_strict = res.get("ok") is True and res.get("ping") is True
                res["ok"] = ok_strict
                res["ping"] = bool(res.get("ping") is True)
        except Exception as e:
            err_msg = sanitizar_erro_sheets(e, token_clean)
            log.error("Exceção no worker de ping do Google Sheets: %s", err_msg)
            res = _terminal_error(e)
        result_queue.put(res)

    try:
        t = threading.Thread(target=_worker, daemon=True)
        t.start()
    except Exception as e:
        err_msg = sanitizar_erro_sheets(e, token_clean)
        log.error("Falha ao iniciar thread de ping do Google Sheets: %s", err_msg)
        result_queue.put(_terminal_error(e))
    return result_queue
