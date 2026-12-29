import argparse
import json
import logging
import queue
import tkinter as tk
from core.database import init_db
from core.services import (
    ConfigWriteBlockedError,
    configurar_logging,
    load_config,
    save_config,
    run_boot_operations,
    finalizar_export_silencioso,
    iniciar_verificacao_ota_async,
    disparar_sync_sheets_async,
    registrar_sucesso_sync_sheets,
    formatar_mes_aba_sheets,
    iniciar_ciclo_recuperacao_sheets,
    processar_fila_sheets,
    tem_sync_sheets_ativo,
    destino_sheets_vigente,
)

class AppController:
    def __init__(self, root, initial_mode):
        self.root = root
        self.mode = initial_mode
        self.current_app = None
        self.boot_results = None
        self.boot_completed = False
        self._boot_executed = False
        self._boot_job = None
        self._bolsista_job = None
        self._destroyed = False
        self.bolsista_prompted = False
        self.ota_check_started = False
        self.ota_info = None
        self.ota_check_status = None
        self.ota_check_error = None
        self._ota_check_job = None
        self._ota_check_queue = None
        self._ota_apply_in_progress = False
        self._sheets_boot_job = None
        self._sheets_boot_queue = None
        self.layout_fallback_error: str | None = None

        try:
            self.root.bind("<Destroy>", self._on_root_destroy, add="+")
        except Exception:
            pass
        
        # Load theme colors
        self.config = load_config()
        
        self.switch_mode(self.mode)

    def _root_exists(self) -> bool:
        if getattr(self, "_destroyed", False):
            return False
        try:
            return bool(self.root.winfo_exists())
        except (tk.TclError, AttributeError):
            return False

    def _on_root_destroy(self, event=None):
        if event is not None and getattr(event, "widget", None) is not self.root:
            return
        self.cleanup()

    def cleanup(self):
        self._destroyed = True
        for job_attr in ("_boot_job", "_bolsista_job", "_sheets_boot_job", "_ota_check_job"):
            job_id = getattr(self, job_attr, None)
            if job_id:
                try:
                    self.root.after_cancel(job_id)
                except (tk.TclError, ValueError, AttributeError):
                    pass
                setattr(self, job_attr, None)
        self._sheets_boot_queue = None
        self._ota_check_queue = None

    def _schedule_boot_once(self):
        if self.boot_completed or getattr(self, "_destroyed", False):
            return
        self.boot_completed = True
        self._boot_job = self.root.after(500, self._execute_boot)

    def _execute_boot(self):
        self._boot_job = None
        if self._boot_executed or not self._root_exists():
            return
        self._boot_executed = True
        if self.mode == "dashboard" and self.current_app and hasattr(self.current_app, "_boot_checks"):
            self._run_dashboard_boot()
        else:
            self.run_boot_silently()

    def ensure_sheets_poller(self):
        if not self._root_exists():
            return
        if self._sheets_boot_job is None and (
            tem_sync_sheets_ativo() or self._sheets_boot_queue is not None
        ):
            self._sheets_boot_job = self.root.after(200, self._poll_boot_sheets_sync)

    def _formatar_toast_sheets(self, res: dict) -> str:
        from core.sheets import sanitizar_erro_sheets

        aba = res.get("mes_aba")
        if not aba:
            try:
                aba = formatar_mes_aba_sheets(res.get("mes", ""))
            except Exception:
                aba = str(res.get("mes") or "").strip()
        if res.get("ok") is True:
            return f"Google Sheets sincronizado ({aba})"
        if res.get("persist_error"):
            return f"Google Sheets confirmado ({aba}), mas falhou ao salvar marcação local."
        token = str(self.config.get("sheets_webhook_token") or "").strip()
        err = sanitizar_erro_sheets(res.get("error") or "Erro de conexão", token)
        return f"Falha ao sincronizar Google Sheets ({err})"

    def _deliver_sheets_result(self, res: dict):
        if (
            self.mode == "dashboard"
            and self.current_app
            and not getattr(self.current_app, "_destroyed", False)
        ):
            if hasattr(self.current_app, "_apresentar_resultado_sheets"):
                self.current_app._apresentar_resultado_sheets(res)
            else:
                from ui.dialogs import mostrar_toast
                mostrar_toast(self.root, self._formatar_toast_sheets(res))
        else:
            if not isinstance(self.boot_results, dict):
                self.boot_results = {}
            self.boot_results["sheets_sync"] = res
            self.boot_results.setdefault("sheets_sync_list", []).append(res)
        
    def switch_mode(self, new_mode):
        if self.current_app:
            if hasattr(self.current_app, 'destroy'):
                try:
                    self.current_app.destroy()
                except:
                    pass
            for widget in self.root.winfo_children():
                widget.destroy()
            
        self.mode = new_mode
        self.config = load_config()
        
        if self.mode == "kiosk":
            self.setup_kiosk()
        else:
            self.setup_dashboard()

        # Persist modo_ui somente se o modo solicitado abriu de fato (fallback por layout
        # corrompido não deve sobrescrever a preferência salva do operador).
        if self.mode == new_mode and self.config.get("modo_ui") != self.mode:
            self.config["modo_ui"] = self.mode
            try:
                save_config(self.config)
            except ConfigWriteBlockedError as e:
                logging.getLogger(__name__).error("Gravação de modo_ui bloqueada: %s", e)
            
    def setup_kiosk(self):
        from core.config import TEMAS
        from ui.kiosk import KioskFrame
        
        self.root.title("LabCTRL — Auto Registro")
        self.root.configure(bg=TEMAS["default"]["bg"])
        self.root.geometry("1200x800")
        
        def _maximize(e=None):
            self.root.attributes("-fullscreen", False)
            try:
                self.root.state("zoomed")
            except Exception:
                try:
                    self.root.attributes("-zoomed", True)
                except Exception:
                    pass

        is_full = self.config.get("kiosk_fullscreen", False)
        if is_full:
            self.root.attributes("-fullscreen", True)
            self.root.bind("<Escape>", _maximize)
        else:
            self.root.attributes("-fullscreen", False)
            _maximize()
            self.root.unbind("<Escape>")
        
        try:
            self.current_app = KioskFrame(
                self.root,
                on_switch_mode=lambda: self.switch_mode("dashboard"),
                config=self.config,
                on_sheets_activity=self.ensure_sheets_poller,
            )
            self.current_app.pack(fill="both", expand=True)
        except (FileNotFoundError, ValueError, json.JSONDecodeError, OSError) as exc:
            for widget in self.root.winfo_children():
                try:
                    widget.destroy()
                except Exception:
                    pass
            self.current_app = None
            self.layout_fallback_error = str(exc)
            logging.getLogger(__name__).error(
                "Falha ao carregar layout do Kiosk; abrindo Dashboard: %s", exc
            )
            self.mode = "dashboard"
            self.setup_dashboard()
            msg = f"Layout do Totem indisponível: abrindo Dashboard ({exc})"
            if self.current_app and hasattr(self.current_app, "status"):
                self.current_app.status(msg, erro=True)
            try:
                from ui.dialogs import mostrar_toast
                mostrar_toast(self.root, msg, duration=7000)
            except Exception:
                pass
            return

        self.layout_fallback_error = None

        if self.ota_info and self.ota_info.get("disponivel"):
            self.current_app.registrar_ota_disponivel(self.ota_info, on_trigger_ota=self._trigger_ota)
        
        # Reserve boot execution once before scheduling after(500)
        self._schedule_boot_once()
            
    def run_boot_silently(self):
        if not self._root_exists():
            return
        self.boot_completed = True
        self._boot_executed = True
        self.boot_results = run_boot_operations(self.config)
        if self.boot_results.get("export"):
            nome_arq = finalizar_export_silencioso(
                self.boot_results["export"]["mes"],
                self.boot_results["export"]["dados"],
                self.config,
            )
            self.boot_results["export_result"] = nome_arq
        if self.boot_results.get("sheets_pending") or self.boot_results.get("sheets_pending_months"):
            if iniciar_ciclo_recuperacao_sheets(self.config):
                self.ensure_sheets_poller()
        elif tem_sync_sheets_ativo():
            self.ensure_sheets_poller()
        self._schedule_post_boot_tasks()

    def _poll_boot_sheets_sync(self):
        self._sheets_boot_job = None
        if not self._root_exists():
            return
        try:
            resultados = processar_fila_sheets(self.config)

            if not resultados and self._sheets_boot_queue is not None:
                import queue
                try:
                    res = self._sheets_boot_queue.get_nowait()
                    self._sheets_boot_queue = None
                    vigente = destino_sheets_vigente(res, self.config)
                    marcado = False
                    if vigente and res.get("ok") is True and res.get("remote_confirmed", True) is True:
                        marcado = registrar_sucesso_sync_sheets(
                            res.get("mes", ""),
                            self.config,
                            marcar_mes=bool(res.get("marcar_mes", True)),
                            destino_id=res.get("destino_id"),
                            webhook_url=res.get("webhook_url"),
                        )
                    res["vigente"] = vigente
                    res["marcado"] = marcado
                    resultados = [res]
                except queue.Empty:
                    return

            for res in resultados:
                if not res.get("vigente", True) or not destino_sheets_vigente(res, self.config):
                    continue
                self._deliver_sheets_result(res)
        except Exception as e:
            logging.getLogger(__name__).error("Erro no poller de Google Sheets da raiz: %s", e)
        finally:
            if self._root_exists() and (
                tem_sync_sheets_ativo() or self._sheets_boot_queue is not None
            ):
                self._sheets_boot_job = self.root.after(200, self._poll_boot_sheets_sync)
        
    def setup_dashboard(self):
        from core.config import TEMAS
        from ui.app_window import App
        
        self.root.title("LabCTRL — Dashboard")
        tema = self.config.get("tema", "default")
        bg = TEMAS.get(tema, TEMAS["default"])["bg"]
        self.root.configure(bg=bg)
        self.root.geometry("1024x768")
        self.root.attributes("-fullscreen", False)
        self.root.unbind("<Escape>")
        
        self.current_app = App(
            self.root,
            on_switch_mode=lambda: self.switch_mode("kiosk"),
            config=self.config,
            on_sheets_activity=self.ensure_sheets_poller,
        )
        
        if not self.boot_completed:
            self._schedule_boot_once()
        else:
            if self.boot_results:
                # We switched from kiosk to dashboard, show held results
                self.show_held_boot_results()
            if self.ota_info and self.ota_info.get("disponivel") and hasattr(self.current_app, "notificar_ota_disponivel"):
                self.current_app.notificar_ota_disponivel(
                    self.ota_info, on_trigger_ota=self._trigger_ota, abrir_popup=True
                )

    def _run_dashboard_boot(self):
        if not self._root_exists():
            return
        self.boot_completed = True
        self._boot_executed = True
        if self.current_app and hasattr(self.current_app, "_boot_checks"):
            self.current_app._boot_checks()
        if tem_sync_sheets_ativo():
            self.ensure_sheets_poller()
        self._schedule_post_boot_tasks()

    def _schedule_post_boot_tasks(self):
        if not self._root_exists():
            return
        if not self.bolsista_prompted:
            self.bolsista_prompted = True
            self._bolsista_job = self.root.after(600, self._prompt_bolsista_boot)
        if not self.ota_check_started:
            self.ota_check_started = True
            ota_q = iniciar_verificacao_ota_async(self.config)
            if isinstance(ota_q, queue.Queue):
                self._ota_check_queue = ota_q
                if self._root_exists() and self._ota_check_job is None:
                    self._ota_check_job = self.root.after(150, self._poll_ota_check)

    def _poll_ota_check(self):
        self._ota_check_job = None
        if not self._root_exists() or self._ota_check_queue is None:
            return
        try:
            res = self._ota_check_queue.get_nowait()
        except queue.Empty:
            if self._root_exists():
                self._ota_check_job = self.root.after(150, self._poll_ota_check)
            return
        self._ota_check_queue = None
        self._on_ota_result(res)

    def _prompt_bolsista_boot(self):
        self._bolsista_job = None
        if not self._root_exists():
            return
        cur = self.current_app
        if cur and hasattr(cur, "pause_deadline"):
            cur.pause_deadline()
        try:
            from ui.dialogs import popup_selecionar_bolsista
            popup_selecionar_bolsista(self.root, self.config)
            if self.current_app:
                if hasattr(self.current_app, "atualizar_pill_bolsista"):
                    self.current_app.atualizar_pill_bolsista()
                elif hasattr(self.current_app, "atualizar_bolsista_ui"):
                    self.current_app.atualizar_bolsista_ui()
        finally:
            if cur and hasattr(cur, "resume_deadline") and not getattr(cur, "_destroyed", False):
                cur.resume_deadline(reset=True)

    def _trigger_ota(self):
        if not self.ota_info or not self.ota_info.get("disponivel"):
            return
        if self._ota_apply_in_progress:
            return
        self._ota_apply_in_progress = True
        cur = self.current_app
        if cur and hasattr(cur, "pause_deadline"):
            cur.pause_deadline()

        def _on_apply_done(_res):
            self._ota_apply_in_progress = False
            if cur and hasattr(cur, "resume_deadline") and not getattr(cur, "_destroyed", False):
                cur.resume_deadline(reset=True)

        from ui.dialogs import executar_fluxo_ota_ui
        try:
            handle = executar_fluxo_ota_ui(
                self.root,
                self.ota_info,
                self.config,
                on_done=_on_apply_done,
            )
            if handle is None:
                self._ota_apply_in_progress = False
                if cur and hasattr(cur, "resume_deadline") and not getattr(cur, "_destroyed", False):
                    cur.resume_deadline(reset=True)
        except Exception:
            self._ota_apply_in_progress = False
            if cur and hasattr(cur, "resume_deadline") and not getattr(cur, "_destroyed", False):
                cur.resume_deadline(reset=True)
            raise

    def _on_ota_result(self, info_ota):
        if not self._root_exists():
            return
        if (
            not isinstance(info_ota, dict)
            or info_ota.get("status") == "error"
            or info_ota.get("ok") is False
        ):
            self.ota_info = None
            self.ota_check_status = "error"
            self.ota_check_error = (
                info_ota.get("erro")
                if isinstance(info_ota, dict)
                else "Resposta inválida na verificação OTA."
            ) or "Falha ao verificar atualizações."
            logging.getLogger(__name__).warning("Falha na verificação OTA: %s", self.ota_check_error)
            return
        if not info_ota.get("disponivel"):
            self.ota_info = None
            self.ota_check_status = "up_to_date"
            self.ota_check_error = None
            return
        self.ota_check_status = "update_available"
        self.ota_check_error = None
        self.ota_info = info_ota
        if not self.current_app or getattr(self.current_app, "_destroyed", False):
            return
        if self.mode == "kiosk" and hasattr(self.current_app, "registrar_ota_disponivel"):
            self.current_app.registrar_ota_disponivel(info_ota, on_trigger_ota=self._trigger_ota)
        elif self.mode == "dashboard" and hasattr(self.current_app, "notificar_ota_disponivel"):
            self.current_app.notificar_ota_disponivel(
                info_ota, on_trigger_ota=self._trigger_ota, abrir_popup=True
            )
            
    def show_held_boot_results(self):
        # We process self.boot_results and show toasts via Dashboard
        from ui.dialogs import mostrar_toast
        res = self.boot_results
        if not res:
            return

        if "export_result" in res:
            if res["export_result"]:
                mostrar_toast(self.root, f"Exportação automática: {res['export_result']}")
            else:
                mostrar_toast(self.root, "Erro na exportação automática.")

        if res.get("orfaos"):
            msg = f"{len(res['orfaos'])} registro(s) órfão(s) encerrado(s) automaticamente."
            if self.current_app and hasattr(self.current_app, "status"):
                self.current_app.status(msg)
            mostrar_toast(self.root, msg)
            
        for b in res.get("backups", []):
            mostrar_toast(self.root, f"Backup das {b}h realizado (silencioso)!")
            
        if res.get("relogio"):
            mostrar_toast(self.root, "Atenção: Relógio parece atrasado (verificado no Kiosk)")

        if res.get("sheets_sync_list"):
            for s_res in res["sheets_sync_list"]:
                if not s_res.get("vigente", True) or not destino_sheets_vigente(s_res, self.config):
                    continue
                if self.current_app and hasattr(self.current_app, "_apresentar_resultado_sheets"):
                    self.current_app._apresentar_resultado_sheets(s_res)
                else:
                    mostrar_toast(self.root, self._formatar_toast_sheets(s_res))
        elif res.get("sheets_sync"):
            s_res = res["sheets_sync"]
            if s_res.get("vigente", True) and destino_sheets_vigente(s_res, self.config):
                if self.current_app and hasattr(self.current_app, "_apresentar_resultado_sheets"):
                    self.current_app._apresentar_resultado_sheets(s_res)
                else:
                    mostrar_toast(self.root, self._formatar_toast_sheets(s_res))
            
        self.boot_results = None

def main():
    configurar_logging()
    init_db()
    parser = argparse.ArgumentParser(description="LabCTRL")
    parser.add_argument("--mode", choices=["kiosk", "dashboard"], help="UI mode to start")
    args = parser.parse_args()
    
    config = load_config()
    mode = args.mode or config.get("modo_ui", "kiosk")
    
    root = tk.Tk()
    controller = AppController(root, mode)
    root.mainloop()

if __name__ == "__main__":
    main()
