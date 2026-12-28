import argparse
import logging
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
        self.bolsista_prompted = False
        self.ota_check_started = False
        self.ota_info = None
        self._sheets_boot_job = None
        self._sheets_boot_queue = None
        
        # Load theme colors
        self.config = load_config()
        
        self.switch_mode(self.mode)
        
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
        
        # Save to config so it persists on restart
        if self.config.get("modo_ui") != self.mode:
            self.config["modo_ui"] = self.mode
            try:
                save_config(self.config)
            except ConfigWriteBlockedError as e:
                logging.getLogger(__name__).error("Gravação de modo_ui bloqueada: %s", e)
            
        if self.mode == "kiosk":
            self.setup_kiosk()
        else:
            self.setup_dashboard()
            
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
        
        self.current_app = KioskFrame(self.root, on_switch_mode=lambda: self.switch_mode("dashboard"), config=self.config)
        self.current_app.pack(fill="both", expand=True)

        if self.ota_info and self.ota_info.get("disponivel"):
            self.current_app.registrar_ota_disponivel(self.ota_info, on_trigger_ota=self._trigger_ota)
        
        # In kiosk, boot operations run silently in background
        if not self.boot_completed:
            self.root.after(500, self.run_boot_silently)
            
    def run_boot_silently(self):
        self.boot_results = run_boot_operations(self.config)
        if self.boot_results.get("export"):
            finalizar_export_silencioso(self.boot_results["export"]["mes"], self.boot_results["export"]["dados"], self.config)
        if self.boot_results.get("sheets_pending") or self.boot_results.get("sheets_pending_months"):
            if iniciar_ciclo_recuperacao_sheets(self.config):
                self._sheets_boot_job = self.root.after(200, self._poll_boot_sheets_sync)
        self.boot_completed = True
        self._schedule_post_boot_tasks()

    def _poll_boot_sheets_sync(self):
        self._sheets_boot_job = None
        resultados = processar_fila_sheets(self.config)

        if not resultados and self._sheets_boot_queue is not None:
            import queue
            try:
                res = self._sheets_boot_queue.get_nowait()
                self._sheets_boot_queue = None
                vigente = destino_sheets_vigente(res, self.config)
                marcado = False
                if vigente and res.get("ok"):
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
                self._sheets_boot_job = self.root.after(200, self._poll_boot_sheets_sync)
                return

        for res in resultados:
            if not res.get("vigente", True) or not destino_sheets_vigente(res, self.config):
                continue
            mes = res.get("mes", "")
            if isinstance(self.boot_results, dict):
                self.boot_results["sheets_sync"] = res
                self.boot_results.setdefault("sheets_sync_list", []).append(res)
            elif self.mode == "dashboard":
                if self.current_app and hasattr(self.current_app, "_apresentar_resultado_sheets"):
                    self.current_app._apresentar_resultado_sheets(res)
                else:
                    from ui.dialogs import mostrar_toast
                    aba = res.get("mes_aba") or formatar_mes_aba_sheets(mes)
                    if res.get("ok"):
                        mostrar_toast(self.root, f"Google Sheets sincronizado ({aba})")
                    else:
                        err = res.get("error") or "Erro de conexão"
                        mostrar_toast(self.root, f"Falha ao sincronizar Google Sheets ({err})")

        if tem_sync_sheets_ativo() or self._sheets_boot_queue is not None:
            self._sheets_boot_job = self.root.after(200, self._poll_boot_sheets_sync)
        
    def setup_dashboard(self):
        from core.config import TEMAS
        from ui.app_window import App
        
        self.root.title("LabCTRL — Dashboard")
        tema = self.config.get("tema", "claro")
        try:
            bg = TEMAS[tema]["bg"]
        except KeyError:
            bg = "#F5F6FA"
        self.root.configure(bg=bg)
        self.root.geometry("1024x768")
        self.root.attributes("-fullscreen", False)
        self.root.unbind("<Escape>")
        
        self.current_app = App(self.root, on_switch_mode=lambda: self.switch_mode("kiosk"), config=self.config)
        
        if not self.boot_completed:
            # First boot in dashboard
            self.root.after(500, self._run_dashboard_boot)
            self.boot_completed = True
        else:
            if self.boot_results:
                # We switched from kiosk to dashboard, show held results
                self.show_held_boot_results()
            if self.ota_info and self.ota_info.get("disponivel") and hasattr(self.current_app, "notificar_ota_disponivel"):
                self.current_app.notificar_ota_disponivel(
                    self.ota_info, on_trigger_ota=self._trigger_ota, abrir_popup=True
                )

    def _run_dashboard_boot(self):
        if self.current_app and hasattr(self.current_app, "_boot_checks"):
            self.current_app._boot_checks()
        self._schedule_post_boot_tasks()

    def _schedule_post_boot_tasks(self):
        if not self.bolsista_prompted:
            self.bolsista_prompted = True
            self.root.after(600, self._prompt_bolsista_boot)
        if not self.ota_check_started:
            self.ota_check_started = True
            iniciar_verificacao_ota_async(
                self.config,
                lambda res: self.root.after(0, lambda: self._on_ota_result(res)),
            )

    def _prompt_bolsista_boot(self):
        from ui.dialogs import popup_selecionar_bolsista
        popup_selecionar_bolsista(self.root, self.config)
        if self.current_app:
            if hasattr(self.current_app, "atualizar_pill_bolsista"):
                self.current_app.atualizar_pill_bolsista()
            elif hasattr(self.current_app, "atualizar_bolsista_ui"):
                self.current_app.atualizar_bolsista_ui()

    def _trigger_ota(self):
        if not self.ota_info or not self.ota_info.get("disponivel"):
            return
        from ui.dialogs import executar_fluxo_ota_ui
        executar_fluxo_ota_ui(self.root, self.ota_info, self.config)

    def _on_ota_result(self, info_ota):
        if not info_ota or not info_ota.get("disponivel"):
            self.ota_info = None
            return
        self.ota_info = info_ota
        if not self.current_app:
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
        
        if res.get("orfaos"):
            msg = f"{len(res['orfaos'])} registro(s) órfão(s) encerrado(s) silenciosamente. Use Ctrl+Z para reverter."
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
                    aba = s_res.get("mes_aba") or formatar_mes_aba_sheets(s_res.get("mes", ""))
                    if s_res.get("ok"):
                        mostrar_toast(self.root, f"Google Sheets sincronizado ({aba})")
                    else:
                        err = s_res.get("error") or "Erro de conexão"
                        mostrar_toast(self.root, f"Falha ao sincronizar Google Sheets ({err})")
        elif res.get("sheets_sync"):
            s_res = res["sheets_sync"]
            if s_res.get("vigente", True) and destino_sheets_vigente(s_res, self.config):
                aba = s_res.get("mes_aba") or formatar_mes_aba_sheets(s_res.get("mes", ""))
                if s_res.get("ok"):
                    mostrar_toast(self.root, f"Google Sheets sincronizado ({aba})")
                else:
                    err = s_res.get("error") or "Erro de conexão"
                    mostrar_toast(self.root, f"Falha ao sincronizar Google Sheets ({err})")
            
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
