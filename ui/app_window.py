"""
Controle de Laboratório
"""

import csv
import json
import os
import time
import logging
from datetime import datetime, date, timedelta
from contextlib import contextmanager
from collections import defaultdict

import tkinter as tk
from tkinter import ttk, messagebox

# ─────────────────────────────────────────────
# LOGGING
# ─────────────────────────────────────────────

log = logging.getLogger(__name__)

# ─────────────────────────────────────────────
# CONFIGURAÇÃO
# ─────────────────────────────────────────────

from core.config import (
    BASE_DIR,
    CONFIG_FILE,
    DB_FILE,
    SCHEMA_VERSION,
    EXPORT_DIR,
    TEMAS,
    COL_NAMES,
    VERSAO_ATUAL,
    NOMES_MESES,
    NOMES_MESES_REV,
)

from core.database import (
    get_conn,
    init_db,
    buscar_aluno,
    inserir_aluno,
    buscar_todos_alunos,
    atualizar_aluno,
    deletar_aluno,
    inserir_registro,
    finalizar_registro,
    buscar_registro_ativo,
    buscar_registro_por_id,
    atualizar_registro,
    deletar_registro,
    restaurar_registro_db,
    buscar_registros_por_mes,
    buscar_registros_orfaos,
    buscar_ultimo_registro,
    contar_registros_hoje,
    contar_ativos,
    buscar_registros_ativos_detalhes,
    buscar_meses,
    buscar_export_mes,
    buscar_export_dia,
    buscar_export_ontem,
    buscar_export_semana,
    buscar_bolsistas,
    inserir_bolsista,
    deletar_bolsista,
)



from core.services import (
    load_config,
    save_config,
    get_export_dir,
    get_month_export_dir,
    agora,
    calcular_tempo,
    formatar_maquina_edicao,
    mes_anterior,
    obter_config_idle_dashboard,
    obter_maquinas_layout,
    parse_data_br,
    PORTUGUESE_CONNECTORS,
    validar_matricula_comum,
    normalizar_nome,
    datas_semana_atual,
    gerar_id_servidor,
    calcular_estatisticas,
    processar_entrada,
    registrar_saida_lote,
    reverter_acao,
    ReaberturaBloqueadaError,
    RestauracaoConflitoError,
    SaidaLoteInvalidaError,
    UndoObsoletoError,
    remover_registro as servico_remover_registro,
    executar_backup_diario,
    verificar_e_executar_backups,
    abrir_diretorio_so,
    gerar_relatorio_csv,
    iniciar_turno_bolsista,
    encerrar_ativos_fechamento,
    inicializar_data_observada,
    obter_ultima_data_observada,
    verificar_virada_dia_orfaos,
    sheets_configurado,
    formatar_mes_aba_sheets,
    registrar_sucesso_sync_sheets,
    disparar_sync_sheets_async,
    verificar_pendencia_sheets_mes_anterior,
    iniciar_ciclo_recuperacao_sheets,
    enfileirar_envio_sheets,
    processar_fila_sheets,
    tem_sync_sheets_ativo,
    destino_sheets_vigente,
)
from ui.dialogs import (
    mostrar_sobre, pedir_input, popup_sem_matricula,
    setup_dialog, focus_first_field, bind_enter_to_button,
    visualizar_db, abrir_bolsistas,
    abrir_alunos, abrir_form_edicao, copiar_periodo,
    mostrar_toast, pedir_nome_com_matricula,
    dialog_fechar_com_ativos,
    dialog_atualizacao_disponivel,
    abrir_configuracao_sheets,
    popup_confirmar_token_sheets,
)




# ─────────────────────────────────────────────
# APLICAÇÃO (UI)
# ─────────────────────────────────────────────

class App:
    def __init__(self, root: tk.Tk, on_switch_mode=None, config=None, on_sheets_activity=None):
        self.on_switch_mode = on_switch_mode
        self._on_sheets_activity = on_sheets_activity
        self.root = root
        self.root.title("")
        self.root.minsize(820, 400)
        self.config = config if config is not None else load_config()
        self._relogio_initial_tick = True
        self._destroyed: bool = False
        _now_init = agora()
        self._ultimo_mes_observado: str | None = _now_init.strftime("%m/%Y")
        self._ultima_data_ui = _now_init.date()

        # estado de ordenação por coluna
        self._sort_state: dict = {}
        self._status_job = None
        self._relogio_job = None
        self._from_dialog_job = None
        self._novidades_job = None
        self._sheets_poll_job = None
        self._sheets_queue = None
        self._focus_out_bind = None
        self._global_binds: list[tuple[str, str]] = []
        self._idle_kiosk_job = None
        self._idle_binds: list[tuple[str, str]] = []
        self._idle_now = time.monotonic
        self._idle_last_activity: float = self._idle_now()
        self._idle_warned_60 = False
        self._idle_warned_15 = False
        # pilha de undo: lista de dicts {tipo, ...dados para reverter}
        self._undo_stack: list[dict] = []
        # bolsista reminder: {nome: (first_ts, last_ts)} em segundos (time.monotonic)
        self._bolsista_ts: dict[str, tuple[float, float]] = {}
        self._ultima_entrada_ts: float = 0.0
        self._boot_ts: float = time.monotonic()
        self._ota_info: dict | None = None
        self._on_trigger_ota = None
        self._ota_menu_added: bool = False

        self._build_ui()
        self._build_menu()
        self._rebuild_abas()
        self._aplicar_tema()
        self._atualizar_lista()
        if obter_ultima_data_observada() is None:
            inicializar_data_observada(agora().date())
        self._tick_relogio()
        if tem_sync_sheets_ativo():
            self._agendar_poll_sheets()
        self._reconfigurar_retorno_kiosk()

        self.root.protocol("WM_DELETE_WINDOW", self.fechar_aplicacao)
        self._global_binds.clear()
        for seq in ("<Control-z>", "<Control-Z>", "<Control-Key-z>"):
            fid = self.root.bind_all(seq, self._desfazer)
            self._global_binds.append((seq, fid))
        
        # Track active popup to fix Linux WM dangling menus
        self._active_popup = None
        self._focus_out_bind = self.root.bind("<FocusOut>", self._on_focus_out, add="+")

        # Expose _from_dialog on root so setup_dialog can call it without coupling
        self.root._from_dialog = self._from_dialog
        
        


        # Boot checks are scheduled exclusively by AppController (app.py)
        # to prevent duplicate execution on initial launch or mode switches.

    def _on_focus_out(self, event):
        """Forcefully unpost menus when the app loses focus to fix Linux WM quirks."""
        if getattr(self, '_active_popup', None):
            try:
                # If no widget in our app has focus, the app itself lost focus
                if not self.root.focus_get():
                    self._active_popup.unpost()
            except Exception:
                pass

    # ── Version / Patch Notes ─────────────────

    def _verificar_novidades(self):
        """Show a patch-notes popup for 2 days after a new version is detected."""
        self._novidades_job = None
        versao_gravada = self.config.get("versao_registrada", "")
        expira_str     = self.config.get("popup_expira_em", "")

        changelog_path = os.path.join(BASE_DIR, "CHANGELOG.md")
        try:
            with open(changelog_path, "r", encoding="utf-8") as f:
                conteudo = f.read()
        except Exception:
            conteudo = ""

        if not conteudo.strip():
            if versao_gravada != VERSAO_ATUAL:
                self.config["versao_registrada"] = VERSAO_ATUAL
                save_config(self.config)
            return

        # New version detected → reset 2-day window
        if versao_gravada != VERSAO_ATUAL:
            self.config["versao_registrada"] = VERSAO_ATUAL
            expira = date.today() + timedelta(days=2)
            self.config["popup_expira_em"] = expira.isoformat()
            save_config(self.config)
        else:
            if not expira_str:
                return
            expira = date.fromisoformat(expira_str)

        # Within visibility window?
        if date.today() > expira:
            return

        self._abrir_popup_novidades()

    def _abrir_popup_novidades(self):
        """Render the patch-notes Toplevel."""
        from tkinter.scrolledtext import ScrolledText
        from ui.dialogs import renderizar_changelog
        t = TEMAS["default"]
        bg, fg, field = t["bg"], t["fg"], t["field"]

        win = tk.Toplevel(self.root)
        win.title(f"Novidades da Versão {VERSAO_ATUAL}")
        win.configure(bg=bg)
        setup_dialog(win, self.root, min_width=520, min_height=400,
                     resizable=(False, False), escape_close=True)

        tk.Label(win, text=f"O que há de novo — v{VERSAO_ATUAL}",
                 bg=bg, fg=fg, font=("Segoe UI", 12, "bold")).pack(pady=(14, 4), padx=20)

        # Read CHANGELOG.md
        changelog_path = os.path.join(BASE_DIR, "CHANGELOG.md")
        try:
            with open(changelog_path, "r", encoding="utf-8") as f:
                conteudo = f.read()
        except Exception:
            conteudo = "(Não foi possível carregar o changelog.)"

        txt = ScrolledText(win, wrap="word", width=62, height=18,
                           bg=field, fg=fg, relief="flat",
                           highlightthickness=0, font=("Segoe UI", 9),
                           padx=10, pady=8, bd=0)
        txt.pack(padx=16, pady=(0, 8))
        renderizar_changelog(txt, conteudo)

        tk.Button(win, text="Entendi", command=win.destroy,
                  bd=0, highlightthickness=0, bg="#35383e", fg=fg,
                  padx=30, pady=6, font=("Segoe UI", 10, "bold")).pack(pady=(0, 14))

    # ── UI base ──────────────────────────────


    def _build_ui(self):
        # HEADER
        self.header = tk.Frame(self.root, height=40)
        self.header.pack(fill="x", side="top")
        self.header.pack_propagate(False)

        # Header title
        self.lbl_title = tk.Label(self.header, text="LabCTRL", font=("Segoe UI", 12, "bold"))
        self.lbl_title.pack(side="left", padx=(12, 4))

        self.btn_switch = tk.Button(
            self.header, text="⇋ Kiosk", command=self.on_switch_mode,
            cursor="hand2", font=("Segoe UI", 9, "bold"), bd=0, highlightthickness=0,
            bg="#1E4D8C", fg="#FFFFFF", activebackground="#2A62AB", activeforeground="#FFFFFF",
            padx=8, pady=2
        )
        if self.on_switch_mode:
            self.btn_switch.pack(side="left", padx=4)

        # ── Tooltip Switch ───────────────────────
        if self.on_switch_mode:
            self._switch_tooltip = None
            def _show_sw_tip(e):
                _hide_sw_tip()
                self._switch_tooltip = tk.Toplevel(self.root)
                self._switch_tooltip.overrideredirect(True)
                self._switch_tooltip.attributes("-topmost", True)
                tk.Label(self._switch_tooltip, text="Mudar para interface de totem",
                         bg="#333", fg="#FFF", font=("Segoe UI", 9), padx=6, pady=3).pack()
                self._switch_tooltip.geometry(f"+{e.x_root + 10}+{e.y_root + 10}")
            def _hide_sw_tip(e=None):
                if getattr(self, "_switch_tooltip", None):
                    self._switch_tooltip.destroy()
                    self._switch_tooltip = None
            self.btn_switch.bind("<Enter>", _show_sw_tip)
            self.btn_switch.bind("<Leave>", _hide_sw_tip)
            self.btn_switch.bind("<Button-1>", _hide_sw_tip)

        # Separator line
        self.sep_header = tk.Frame(self.root, height=1)
        self.sep_header.pack(fill="x", side="top")

        # Filter buttons with integrated counters
        self.var_filtro = tk.StringVar(value="Hoje")
        self._btns_filtro = {}
        self._filter_frame = tk.Frame(self.header)
        self._filter_frame.pack(side="left", padx=2)

        
        def make_filter_button(text, width=10, command=None):
            return tk.Button(
                self._filter_frame, text=text, width=width,
                command=command, bd=0, highlightthickness=0, pady=1,
            )

        self._btns_filtro["Hoje"] = make_filter_button(
            "Hoje", 14, command=lambda: self._set_filtro("Hoje")
        )
        self._btns_filtro["Hoje"].pack(side="left", padx=2)

        self._btns_filtro["Ativos"] = make_filter_button(
            "Ativos", 14, command=lambda: self._set_filtro("Ativos")
        )
        self._btns_filtro["Ativos"].pack(side="left", padx=2)

        # Month selector: split button with month on left, dropdown arrow on right
        self._month_btn = tk.Button(
            self.header, text="", width=12, anchor="center",
            bd=0, highlightthickness=0, pady=1
        )
        self._month_btn.pack(side="left", padx=2)

        # Dropdown arrow button - compact, same style as month button
        self._month_dropdown_btn = tk.Button(
            self.header, text="▾", width=1,
            bd=0, highlightthickness=0, pady=1
        )
        self._month_dropdown_btn.pack(side="left", padx=(0, 2))

        # Create month menu
        self._month_menu = tk.Menu(self.header, tearoff=0, bd=0,)
        self._month_dropdown_btn.config(command=lambda: self._show_month_menu())

        self.lbl_clock = tk.Label(self.header, text="")
        self.lbl_clock.pack(side="right", padx=12)

        
        # CONTROLS TOOLBAR
        self.toolbar = tk.Frame(self.root)
        self.toolbar.pack(fill="x", padx=12, pady=8)

        # Matrícula entry with placeholder
        self.entry_matricula = tk.Entry(self.toolbar, width=16, bd=0, highlightthickness=0)
        self.entry_matricula.pack(side="left", padx=(0, 8))
        self.entry_matricula.bind("<Return>", self.registrar_entrada)
        self.entry_matricula.bind("<KP_Enter>", self.registrar_entrada)
        self.entry_matricula.bind("<Tab>", self._focus_maquina)
        self.entry_matricula.bind("<KeyRelease>", self._validate_matricula)
        self.entry_matricula.focus()

        # Placeholder handling - entry uses normal text variable, placeholder drawn manually
        self._ph_matricula = tk.StringVar(value="Matrícula")
        self.entry_matricula.configure(textvariable=self._ph_matricula, fg="#B5BAC1")
        self.entry_matricula.bind("<FocusIn>", lambda e: self._on_entry_focus(e))
        self.entry_matricula.bind("<FocusOut>", lambda e: self._on_entry_focus_out(e))

        # Máquina combobox alinhada à planta ativa
        self._maquinas_layout = obter_maquinas_layout(self.config)
        self.combo_maquina = ttk.Combobox(
            self.toolbar, values=self._maquinas_layout,
            width=6, state="normal",
        )
        self.combo_maquina.set("-")
        self.combo_maquina.bind("<Return>", self.registrar_entrada)
        self.combo_maquina.bind("<KP_Enter>", self.registrar_entrada)
        self.combo_maquina.bind("<Tab>", self._focus_bolsista)
        self.combo_maquina.bind("<FocusIn>", self._on_maquina_focus_in)
        self.combo_maquina.bind("<KeyRelease>", self._validate_maquina)
        self.combo_maquina.pack(side="left", padx=8)

        # Bolsista combobox
        bolsistas = buscar_bolsistas()
        self.combo_bolsista = ttk.Combobox(
            self.toolbar, values=bolsistas, width=28, state="readonly"
        )
        ultimo = self.config.get("ultimo_bolsista")
        if ultimo and ultimo in bolsistas:
            self.combo_bolsista.set(ultimo)
        elif bolsistas:
            self.combo_bolsista.set(bolsistas[0])
        self.combo_bolsista.bind("<<ComboboxSelected>>", self._on_bolsista_change)
        self.combo_bolsista.bind("<Return>", self.registrar_entrada)
        self.combo_bolsista.bind("<KP_Enter>", self.registrar_entrada)
        self.combo_bolsista.bind("<Tab>", self._focus_matricula_from_bolsista)
        self.combo_bolsista.bind("<FocusIn>", self._on_bolsista_focus_in)
        self.combo_bolsista.pack(side="left", padx=8)

        # Bolsista reminder label (*)
        t = TEMAS["default"]
        self.lbl_bolsista_reminder = tk.Label(
            self.toolbar, text="*", fg="#F0A500", bg=t["bg"],
            font=("Arial", 13, "bold"), cursor="hand2"
        )
        # Do not pack yet — shown only when reminder is active
        self._bolsista_reminder_visible = False
        self._bolsista_tooltip_win = None
        self.lbl_bolsista_reminder.bind("<Enter>", self._show_bolsista_tooltip)
        self.lbl_bolsista_reminder.bind("<Leave>", self._hide_bolsista_tooltip)

        # ENTRADA button
        self.btn_entrada = tk.Button(self.toolbar, text="ENTRADA",
                                     command=self.registrar_entrada, width=10,
                                     bd=0, highlightthickness=0)
        self.btn_entrada.pack(side="left", padx=(12, 0))

        # ── MENU POPUP ──────────────────────────
        self.btn_menu = tk.Button(self.header, text="⋮", width=1, relief="flat", bd=0, highlightthickness=0, font=(None, -20), command=self._abrir_menu)
        self.btn_menu.pack(side="right", padx=8)

        # MAIN CONTENT - Tree frame
        self.tree_frame = tk.Frame(self.root)
        self.tree_frame.pack(fill="both", expand=True, padx=12, pady=(4, 0))

        self.tree = ttk.Treeview(self.tree_frame, columns=COL_NAMES, show="headings")
        for col in COL_NAMES:
            self.tree.heading(
                col, text=col,
                command=lambda c=col: self._ordenar(c),
            )
        self.tree.pack(fill="both", expand=True, side="left")

        # Tree scrollbar
        self.tree_scroll = ttk.Scrollbar(self.tree_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=self.tree_scroll.set)
        self.tree_scroll.pack(fill="y", side="right")

        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        self.tree.bind("<Double-1>", self._on_double_click)
        self.tree.bind("<BackSpace>", lambda e: self._saida_selecionado())

        # Click on tree to clear selection if on empty area
        self.tree.bind("<Button-1>", self._on_root_click)

        # BOTTOM STATUS BAR
        self.bottom_bar = tk.Frame(self.root, height=26)
        self.bottom_bar.pack(fill="x", side="bottom")
        self.bottom_bar.pack_propagate(False)

        self.lbl_selecionados = tk.Label(self.bottom_bar, text="Selecionados: 0", anchor="w", padx=8)
        self.lbl_selecionados.pack(side="left")

        self.lbl_registros = tk.Label(self.bottom_bar, text="Registros: 0", anchor="w", padx=8)
        self.lbl_registros.pack(side="left")

        self.lbl_status = tk.Label(self.bottom_bar, text="Pronto", anchor="w", padx=8)
        self.lbl_status.pack(side="left", padx=12)

        # Bottom bar action buttons
        self.btn_saida = tk.Button(self.bottom_bar, text="Registrar Saída",
                                   command=self._saida_selecionado, state="disabled", width=12,
                                   bd=0, highlightthickness=0)
        self.btn_saida.pack(side="right", padx=6)

        self.btn_desfazer = tk.Button(self.bottom_bar, text="↶",
                                      command=self._desfazer, width=3,
                                      bd=0, highlightthickness=0)
        self.btn_desfazer.pack(side="right", padx=4)

    def _on_entry_focus(self, event):
        if self._ph_matricula.get() == "Matrícula":
            self._ph_matricula.set("")
            self.entry_matricula.configure(fg="#FFFFFF")

    def _on_entry_focus_out(self, event):
        if not self._ph_matricula.get():
            self._ph_matricula.set("Matrícula")
            self.entry_matricula.configure(fg="#B5BAC1")

    def _focus_maquina(self, event):
        self.combo_maquina.focus()
        self.combo_maquina.selection_range(0, tk.END)
        return "break"

    def _focus_bolsista(self, event):
        self.combo_bolsista.focus()
        self.combo_bolsista.selection_range(0, tk.END)
        return "break"

    def _focus_matricula_from_bolsista(self, event):
        self.entry_matricula.focus()
        self.entry_matricula.selection_range(0, tk.END)
        return "break"

    def _on_maquina_focus_in(self, event):
        self.combo_maquina.selection_range(0, tk.END)

    def _on_bolsista_focus_in(self, event):
        self.combo_bolsista.selection_range(0, tk.END)

    def _validate_matricula(self, event):
        """Filter matricula input to allow only digits, max 6 chars."""
        valor = self.entry_matricula.get()
        if valor == "" or valor.isdigit():
            if len(valor) > 6:
                self.entry_matricula.delete(0, tk.END)
                self.entry_matricula.insert(0, valor[:6])
        else:
            # Remove non-digits
            cleaned = "".join(c for c in valor if c.isdigit())
            self.entry_matricula.delete(0, tk.END)
            self.entry_matricula.insert(0, cleaned[:6])

    def _validate_maquina(self, event):
        """Filter maquina input to allow only valid values from the active layout."""
        valor = self.combo_maquina.get().upper()
        valid_values = getattr(self, "_maquinas_layout", ["-", "ML"] + [f"{i:02}" for i in range(1, 21)])
        if valor in valid_values or valor == "":
            return True
        has_ml = "ML" in valid_values
        if has_ml and valor in ("M", "ML"):
            return True
        if has_ml and valor.startswith("ML") and valor[2:].replace("-", "").replace(" ", "").isdigit():
            return True
        if valor.isascii() and valor.isdigit():
            pcs_nums = [int(v) for v in valid_values if v.isascii() and v.isdigit()]
            max_pc = max(pcs_nums) if pcs_nums else 20
            try:
                num = int(valor)
                if 1 <= num <= max_pc:
                    return True
                elif num < 1:
                    self.combo_maquina.set("-")
                else:
                    self.combo_maquina.set(f"{max_pc:02}")
            except ValueError:
                self.combo_maquina.set("-")
        else:
            self.combo_maquina.set("-")
        return True

    def _build_menu(self):
        self.menu = tk.Menu(self.root, tearoff=0)
        self.menu.add_command(label="Editar selecionado",  command=self._editar_registro)
        self.menu.add_command(label="Remover selecionado", command=self._remover_registro)
        self.menu.add_separator()
        from ui.dialogs import abrir_janela_exportar
        self.menu.add_command(label="Exportar Dados...", 
                              command=lambda: abrir_janela_exportar(self.root, self._mes_ativo(), self._handle_export_action))
        self.menu.add_separator()
        
        self.menu.add_command(label="Visualizar DB", command=lambda: visualizar_db(self.root))
        self.menu.add_separator()
        
        def on_bolsistas_changed():
            bolsistas = buscar_bolsistas()
            self.combo_bolsista["values"] = bolsistas
            ultimo = self.config.get("ultimo_bolsista")
            atual = self.combo_bolsista.get()
            if ultimo and ultimo in bolsistas:
                self.combo_bolsista.set(ultimo)
            elif atual not in bolsistas:
                self.combo_bolsista.set(bolsistas[0] if bolsistas else "")
            self._focus_matricula()

        self.menu.add_command(
            label="Bolsistas",
            command=lambda: abrir_bolsistas(self.root, on_bolsistas_changed, config=self.config),
        )
        self.menu.add_command(label="Alunos / Servidores", command=lambda: abrir_alunos(self.root, lambda: (self._atualizar_lista(), self._focus_matricula())))
        self.menu.add_separator()
        self.menu.add_command(label="Configurações",       command=self._abrir_configuracoes)
        self.menu.add_command(label="Sobre",               command=lambda: mostrar_sobre(self.root))

    def _abrir_menu(self):
        """Open the menu using the button's screen position."""
        self._active_popup = self.menu
        self.menu.tk_popup(self.btn_menu.winfo_rootx(), self.btn_menu.winfo_rooty() + 20)
        self.root.after_idle(self.menu.grab_release)



    # ── Filtro ───────────────────────────────

    def _set_filtro(self, opcao: str):
        self.var_filtro.set(opcao)
        # Reset month to current when selecting Hoje or Ativos filters
        if opcao in ("Hoje", "Ativos"):
            self._reset_month_to_current()
        self._aplicar_tema()  # Re-color filter buttons
        self._atualizar_lista()

    def _reset_month_to_current(self):
        """Reset month button and key to current month."""
        hoje = agora().strftime("%d/%m/%Y")
        mes_atual = hoje[3:]
        for f in self._meses_formatados():
            if self._parse_mes_combo(f) == mes_atual:
                self._month_btn.config(text=f)
                self._current_month_key = f
                break

    # ── Popup entrada sem matrícula ──────────



    def status(self, msg: str, erro: bool = False):
        if self._status_job:
            self.root.after_cancel(self._status_job)

        t = TEMAS["default"]
        cor = "#c0392b" if erro else t["fg"]

        self.lbl_status.config(text=msg, fg=cor)

        self._status_job = self.root.after(
            4000,
            lambda: self.lbl_status.config(text="")
        )
    # ── Mês formatting ─────────────────────────

    def _meses_formatados(self) -> list[str]:
        """Return months in format 'Junho 2026' for combobox, sempre incluindo o mês atual."""
        raw_meses = list(buscar_meses())
        mes_atual = agora().strftime("%m/%Y")
        if mes_atual not in raw_meses:
            raw_meses.insert(0, mes_atual)
        return [f"{NOMES_MESES.get(m[:2], m[:2])} {m[3:]}" for m in raw_meses]

    def _parse_mes_combo(self, texto: str) -> str:
        """Convert 'Junho 2026' back to '06/2026' format."""
        partes = texto.split()
        return f"{NOMES_MESES_REV.get(partes[0], partes[0])}/{partes[1]}"

    # ── Abas (simplified) ───────────────────

    def _rebuild_abas(self):
        """Initialize month button and populate menu, then clear sort state."""
        meses = self._meses_formatados()
        self._populate_month_menu(meses)

        # Select current month if available, update button text
        hoje = agora().strftime("%d/%m/%Y")
        mes_atual = hoje[3:]
        for f in meses:
            if self._parse_mes_combo(f) == mes_atual:
                self._month_btn.config(text=f)
                self._current_month_key = f
                break
        if not hasattr(self, '_current_month_key') and meses:
            self._month_btn.config(text=meses[0])
            self._current_month_key = meses[0]

        self._sort_state.clear()
        self._atualizar_lista()
        self._month_btn.config(command=self._set_month_to_current)

    def _mes_ativo(self) -> str:
        """Return the currently selected month in DD/MM/YYYY format (using current day)."""
        if hasattr(self, '_current_month_key') and self._current_month_key:
            return self._parse_mes_combo(self._current_month_key)
        return agora().strftime("%m/%Y")

    def _populate_month_menu(self, meses):
        """Populate the month selection menu with year-grouped submenus."""
        from collections import OrderedDict
        for child in list(self._month_menu.winfo_children()):
            if isinstance(child, tk.Menu):
                try:
                    child.destroy()
                except tk.TclError:
                    pass
        self._month_menu.delete(0, tk.END)

        # Group: {"2026": ["Setembro 2026", "Agosto 2026", ...], ...}
        groups = OrderedDict()
        for m in meses:
            year = m.split()[-1]
            groups.setdefault(year, []).append(m)

        current = getattr(self, '_current_month_key', '')
        t = TEMAS["default"]

        for year, months in groups.items():
            sub = tk.Menu(self._month_menu, tearoff=0,
                          bg=t["field"], fg=t["fg"],
                          activebackground=t["select"], activeforeground=t["fg"])
            for month_name in months:
                label = month_name.split()[0]  # "Setembro"
                prefix = "✓ " if month_name == current else "   "
                sub.add_command(
                    label=f"{prefix}{label}",
                    command=lambda sel=month_name: self._select_month(sel))
            self._month_menu.add_cascade(label=year, menu=sub)

    def _show_month_menu(self):
        """Display the month selection menu (rebuilt each time for checkmark accuracy)."""
        self._populate_month_menu(self._meses_formatados())
        self._active_popup = self._month_menu
        self._month_menu.tk_popup(self._month_dropdown_btn.winfo_rootx(),
                                   self._month_dropdown_btn.winfo_rooty() + 20)
        self.root.after_idle(self._month_menu.grab_release)

    def _select_month(self, month_name):
        """Handle month selection from menu."""
        self._month_btn.config(text=month_name)
        self._current_month_key = month_name
        self.var_filtro.set("Mês")  # Ensure month filter is active
        self._atualizar_lista()

    def _set_month_to_current(self):
        """Set month selector to current month and refresh."""
        hoje = agora().strftime("%d/%m/%Y")
        mes_atual = hoje[3:]
        for f in self._meses_formatados():
            if self._parse_mes_combo(f) == mes_atual:
                self._month_btn.config(text=f)
                self._current_month_key = f
                break
        self.var_filtro.set("Mês")  # Ensure month filter is active
        self._atualizar_lista()

    # ── Ordenação por coluna ─────────────────

    def _aplicar_ordenacao_atual(self):
        estado = self._sort_state.get("current")
        if not estado:
            for c in COL_NAMES:
                self.tree.heading(c, text=c, command=lambda cc=c: self._ordenar(cc))
            return
        col, reverse = estado
        idx = COL_NAMES.index(col)
        items = [(self.tree.item(i)["values"][idx] or "", i) for i in self.tree.get_children()]
        items.sort(key=lambda x: str(x[0]).lower(), reverse=reverse)
        for order, (_, item) in enumerate(items):
            self.tree.move(item, "", order)
        for c in COL_NAMES:
            arrow = (" ↓" if reverse else " ↑") if c == col else ""
            self.tree.heading(c, text=c + arrow, command=lambda cc=c: self._ordenar(cc))

    def _ordenar(self, col: str, evento=None):
        if not hasattr(self, '_current_month_key') or not self._current_month_key:
            return
        reverse = False
        estado = self._sort_state.get("current")
        if estado and estado[0] == col:
            reverse = not estado[1]
        self._sort_state["current"] = (col, reverse)
        self._aplicar_ordenacao_atual()

    # ── Seleção na tabela ────────────────────

    def _on_select(self, event=None):
        sel = self.tree.selection()
        if sel:
            tem_ativo = any(
                len(self.tree.item(item)["tags"]) > 1
                and self.tree.item(item)["tags"][1] == "ATIVO"
                for item in sel
            )
            self.btn_saida.configure(state="normal" if tem_ativo else "disabled")
            self.lbl_selecionados.config(text=f"Selecionados: {len(sel)}")
        else:
            self.btn_saida.configure(state="disabled")
            self.lbl_selecionados.config(text="Selecionados: 0")

    def _on_root_click(self, event=None):
        """Clear tree selection when clicking on empty area of tree."""
        if not event:
            return
        try:
            # identify() takes x, y as separate arguments
            region = self.tree.identify("item", event.x, event.y)
            if region == "nothing":  # Clicked on empty area
                self.tree.selection_remove(self.tree.selection())
        except (tk.TclError, TypeError):
            pass  # Ignore errors during click handling

    def _abrir_form_edicao_wrapper(self, rid: int):
        def on_success(undo_payload, status_msg, erro=False):
            if undo_payload:
                self._push_undo(undo_payload)
            self.status(status_msg, erro=erro)
            if not erro:
                self._rebuild_abas()
                self._atualizar_lista()
        abrir_form_edicao(self.root, rid, on_success)

    def _on_double_click(self, event=None):
        item = self.tree.identify_row(event.y)
        if item:
            rid = int(self.tree.item(item)["tags"][0])
            self._abrir_form_edicao_wrapper(rid)

    def _saida_selecionado(self):
        sel = self.tree.selection()
        if not sel:
            return

        # Get all selected records that are active
        reg_items = []
        for item in sel:
            rid = int(self.tree.item(item)["tags"][0])
            reg = buscar_registro_por_id(rid)
            if reg and reg[8] == "ATIVO":  # Only active records
                reg_items.append((rid, reg[1], item))

        if not reg_items:
            return

        # Confirmation for multiple records or if config asks for it
        if len(reg_items) > 1:
            # multiple always ask
            if not messagebox.askyesno(
                "Confirmar Saída",
                f"Tem certeza que deseja registrar saída para {len(reg_items)} aluno(s)?",
                parent=self.root
            ):
                return
        elif len(reg_items) == 1:
            if self.config.get("confirmar_saida", True):
                if not messagebox.askyesno(
                    "Confirmar Saída",
                    f"Tem certeza que deseja registrar saída selecionada?",
                    parent=self.root
                ):
                    return

        # Perform all operations
        self._registrar_saida_batch(reg_items)

    def _registrar_saida_por_rid(self, rid: int):
        """Register exit for a single record (helper for backward compatibility)."""
        reg = buscar_registro_por_id(rid)
        if not reg or reg[8] != "ATIVO":
            return
        self._registrar_saida_batch([(rid, reg[1], None)])

    def _registrar_saida_batch(self, reg_items: list):
        """Register exit for multiple records in a single SQLite transaction."""
        if not reg_items:
            return

        rids = [item[0] for item in reg_items]
        try:
            res = registrar_saida_lote(rids)
        except SaidaLoteInvalidaError as e:
            self.status(str(e), erro=True)
        except Exception as e:
            log.error("Falha ao registrar saída em lote: %s", e)
            self.status("Erro ao registrar saída.", erro=True)
        else:
            for entry in res["undo_entries"]:
                self._push_undo(entry)
            total = len(res["encerrados"])
            self.status(f"Saída de {total} aluno(s) registrada(s).")
            self._show_toast(f"Saída de {total} aluno(s) registrada(s).", cor="#4a5a78")

        # Always refresh UI
        self._atualizar_lista()
        self._focus_matricula()

    def _push_undo(self, acao: dict):
        self._undo_stack.append(acao)

    def _focus_matricula(self):
        """Retorna foco para entry_matricula com texto selecionado se houver."""
        try:
            self.entry_matricula.focus()
            mat = self._ph_matricula.get()
            # Only select if it's actual input (not placeholder)
            if mat and mat != "Matrícula":
                self.entry_matricula.select_range(0, tk.END)
        except tk.TclError:
            pass

    def _from_dialog(self):
        """Devolve foco ao campo de matrícula após todos os diálogos liberarem o grab."""
        if getattr(self, "_from_dialog_job", None):
            self.root.after_cancel(self._from_dialog_job)
        
        def _check():
            try:
                if self.root.grab_current():
                    self._from_dialog_job = self.root.after(50, _check)
                else:
                    self._focus_matricula()
            except tk.TclError:
                pass
                
        self._from_dialog_job = self.root.after(50, _check)

    def _show_toast(self, message, cor="#e74c3c"):
        toast = tk.Toplevel(self.root)
        toast.overrideredirect(True)
        toast.transient(self.root)
        toast.configure(bg=cor)
        tk.Label(toast, text=message, bg=cor, fg="white", font=("Arial", 10, "bold"), padx=15, pady=8).pack()
        toast.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - toast.winfo_width()) // 2
        y = self.root.winfo_rooty() + self.root.winfo_height() - toast.winfo_height() - 50
        toast.geometry(f"+{x}+{y}")
        self.root.after(2500, toast.destroy)

    def _on_bolsista_change(self, event=None):
        """Salva o bolsista selecionado ao mudar a escolha e reseta o reminder."""
        selecionado = self.combo_bolsista.get()
        if selecionado:
            iniciar_turno_bolsista(selecionado, self.config)
        # Reset tracking for new bolsista
        self._bolsista_ts.pop(selecionado, None)
        self._set_bolsista_reminder(False)

    def atualizar_bolsista_ui(self):
        """Sincroniza combo_bolsista com ultimo_bolsista salvo em config."""
        try:
            bolsistas = buscar_bolsistas()
            self.combo_bolsista["values"] = bolsistas
            ultimo = self.config.get("ultimo_bolsista")
            if ultimo and ultimo in bolsistas:
                self.combo_bolsista.set(ultimo)
            elif bolsistas:
                self.combo_bolsista.set(bolsistas[0])
            self._set_bolsista_reminder(False)
        except tk.TclError:
            pass

    def notificar_ota_disponivel(self, info_ota: dict, on_trigger_ota=None, abrir_popup: bool = True):
        """Adiciona opção de atualização OTA no menu (⋮) e exibe diálogo se não postergado."""
        if not info_ota or not info_ota.get("disponivel"):
            return
        self._ota_info = info_ota
        self._on_trigger_ota = on_trigger_ota
        versao_nova = info_ota.get("versao_nova", "")
        if not self._ota_menu_added:
            try:
                self.menu.add_separator()
                self.menu.add_command(
                    label=f"Atualização disponível (v{versao_nova})",
                    command=lambda: on_trigger_ota() if on_trigger_ota else None,
                )
                self._ota_menu_added = True
            except tk.TclError:
                pass
        if abrir_popup:
            hoje_iso = agora().strftime("%Y-%m-%d")
            if self.config.get("ota_postergado_em") != hoje_iso:
                dialog_atualizacao_disponivel(
                    self.root, info_ota, self.config, on_confirm_update=on_trigger_ota
                )

    def _set_bolsista_reminder(self, visible: bool):
        """Show or hide the * reminder label next to combo_bolsista."""
        if visible and not self._bolsista_reminder_visible:
            self.lbl_bolsista_reminder.pack(side="left", padx=(0, 4))
            self._bolsista_reminder_visible = True
        elif not visible and self._bolsista_reminder_visible:
            self.lbl_bolsista_reminder.pack_forget()
            self._bolsista_reminder_visible = False
            self._hide_bolsista_tooltip()

    def _update_bolsista_reminder(self):
        """Called after every successful entry. Updates timestamps and shows/hides *."""
        import time
        LIMIAR_SEGUNDOS = 2 * 3600  # 2 hours
        bolsista = self.combo_bolsista.get()
        if not bolsista:
            return
        agora_mono = time.monotonic()
        if bolsista in self._bolsista_ts:
            first_ts, _ = self._bolsista_ts[bolsista]
            self._bolsista_ts[bolsista] = (first_ts, agora_mono)
            elapsed = agora_mono - first_ts
            self._set_bolsista_reminder(elapsed >= LIMIAR_SEGUNDOS)
        else:
            self._bolsista_ts[bolsista] = (agora_mono, agora_mono)
            self._set_bolsista_reminder(False)

    def _show_bolsista_tooltip(self, event=None):
        """Show a lightweight tooltip next to the * reminder label."""
        if self._bolsista_tooltip_win:
            return
        try:
            tip = tk.Toplevel(self.root)
            tip.overrideredirect(True)
            tip.transient(self.root)
            t = TEMAS["default"]
            tk.Label(tip, text="Confira se o bolsista selecionado está correto.",
                     bg="#3A3A1E", fg="#F0D080", font=("Arial", 9),
                     padx=8, pady=4, relief="flat").pack()
            tip.update_idletasks()
            x = self.lbl_bolsista_reminder.winfo_rootx()
            y = self.lbl_bolsista_reminder.winfo_rooty() + self.lbl_bolsista_reminder.winfo_height() + 2
            tip.geometry(f"+{x}+{y}")
            self._bolsista_tooltip_win = tip
        except tk.TclError:
            pass

    def _hide_bolsista_tooltip(self, event=None):
        """Destroy the tooltip window."""
        if self._bolsista_tooltip_win:
            try:
                self._bolsista_tooltip_win.destroy()
            except tk.TclError:
                pass
            self._bolsista_tooltip_win = None

    def _deve_ignorar_ctrl_z(self, event) -> bool:
        if event is None:
            return False
        try:
            if self.root.grab_current() is not None:
                return True
            for child in self.root.winfo_children():
                if isinstance(child, tk.Toplevel) and child.winfo_exists():
                    try:
                        if not child.overrideredirect():
                            return True
                    except tk.TclError:
                        return True
            focused = self.root.focus_get()
            if focused is None:
                focused = getattr(event, "widget", None)
            if focused is not None:
                try:
                    if focused.winfo_toplevel() is not self.root:
                        return True
                    if focused.winfo_class() in (
                        "Entry", "TEntry", "Text", "Spinbox", "TSpinbox", "TCombobox"
                    ):
                        return True
                except (tk.TclError, AttributeError):
                    pass
        except (tk.TclError, AttributeError):
            pass
        return False

    def _desfazer(self, event=None):
        if self._deve_ignorar_ctrl_z(event):
            return None
        if not self._undo_stack:
            self.status("Nada para desfazer.", erro=True)
            if event: return "break"
            return

        # Peek-then-pop: só remove da pilha após reversão confirmada.
        acao = self._undo_stack[-1]

        try:
            msg = reverter_acao(acao)
        except (ReaberturaBloqueadaError, RestauracaoConflitoError, UndoObsoletoError) as e:
            self.status(str(e), erro=True)
            if event: return "break"
            return
        except Exception as e:
            log.error("Falha no undo: %s", e)
            self.status("Erro ao desfazer.", erro=True)
            if event: return "break"
            return

        if self._undo_stack and self._undo_stack[-1] is acao:
            self._undo_stack.pop()
        self.status(msg)
        self._rebuild_abas()
        self._atualizar_lista()
        self._focus_matricula()
        if event: return "break"

    # ── Retorno automático Dashboard → Kiosk ──

    def _on_dashboard_activity(self, event=None):
        self._idle_last_activity = self._idle_now()
        self._idle_warned_60 = False
        self._idle_warned_15 = False

    def _deve_pausar_retorno_kiosk(self) -> bool:
        try:
            if self.root.grab_current() is not None:
                return True
            for child in self.root.winfo_children():
                if isinstance(child, tk.Toplevel) and child.winfo_exists():
                    try:
                        if not child.overrideredirect():
                            return True
                    except tk.TclError:
                        return True
            val = self._ph_matricula.get().strip() if hasattr(self, "_ph_matricula") else ""
            if val and val != "Matrícula":
                return True
        except (tk.TclError, AttributeError):
            pass
        return False

    def _iniciar_monitor_idle_kiosk(self):
        if getattr(self, "_destroyed", False) or self.on_switch_mode is None:
            return
        ativo, _timeout_s = obter_config_idle_dashboard(self.config)
        if not ativo:
            return
        if not self._idle_binds:
            for seq in ("<KeyPress>", "<ButtonPress>", "<MouseWheel>", "<Button-4>", "<Button-5>"):
                try:
                    fid = self.root.bind(seq, self._on_dashboard_activity, add="+")
                    self._idle_binds.append((seq, fid))
                except tk.TclError:
                    pass
        if self._idle_kiosk_job is None:
            try:
                if self.root.winfo_exists():
                    self._idle_kiosk_job = self.root.after(1000, self._tick_idle_kiosk)
            except (tk.TclError, AttributeError):
                pass

    def _parar_monitor_idle_kiosk(self):
        if self._idle_kiosk_job:
            try:
                self.root.after_cancel(self._idle_kiosk_job)
            except (tk.TclError, ValueError, AttributeError):
                pass
            self._idle_kiosk_job = None
        for seq, fid in list(self._idle_binds):
            try:
                # Filtragem segura da string de binding para não remover callbacks de terceiros.
                current = self.root.bind(seq)
                if current and fid:
                    lines = [ln for ln in current.splitlines() if fid not in ln]
                    self.root.bind(seq, "\n".join(lines))
            except (tk.TclError, AttributeError):
                pass
        self._idle_binds.clear()

    def _reconfigurar_retorno_kiosk(self):
        self._parar_monitor_idle_kiosk()
        self._idle_last_activity = self._idle_now()
        self._idle_warned_60 = False
        self._idle_warned_15 = False
        self._iniciar_monitor_idle_kiosk()

    def _tick_idle_kiosk(self):
        self._idle_kiosk_job = None
        if getattr(self, "_destroyed", False) or self.on_switch_mode is None:
            return
        ativo, timeout_s = obter_config_idle_dashboard(self.config)
        if not ativo:
            return
        now = self._idle_now()
        try:
            if self._deve_pausar_retorno_kiosk():
                self._idle_last_activity = now
                self._idle_warned_60 = False
                self._idle_warned_15 = False
                return
            remaining = timeout_s - (now - self._idle_last_activity)
            if remaining <= 0:
                self._parar_monitor_idle_kiosk()
                self.on_switch_mode()
                return
            if timeout_s > 15 and remaining <= 15 and not self._idle_warned_15:
                self._idle_warned_15 = True
                self._idle_warned_60 = True
                mostrar_toast(self.root, "Inatividade no Dashboard: voltando ao Totem em 15 segundos.")
            elif timeout_s > 60 and remaining <= 60 and not self._idle_warned_60:
                self._idle_warned_60 = True
                mostrar_toast(self.root, "Inatividade no Dashboard: voltando ao Totem em 1 minuto.")
        except Exception as e:
            log.error("Erro no monitor de inatividade do Dashboard: %s", e)
        finally:
            if not getattr(self, "_destroyed", False) and self.on_switch_mode is not None:
                try:
                    if self.root.winfo_exists():
                        self._idle_kiosk_job = self.root.after(1000, self._tick_idle_kiosk)
                except (tk.TclError, AttributeError):
                    pass

    def _abrir_configuracoes(self):
        """Abre o diálogo de configurações."""
        t = TEMAS["default"]
        bg, fg, field, select = t["bg"], t["fg"], t["field"], t["select"]
        win = tk.Toplevel(self.root)
        win.title("Configurações")
        win.configure(bg=bg)
        setup_dialog(win, self.root, min_width=450, min_height=430,
                     resizable=(False, False), escape_close=True)

        def forcar_backup():
            try:
                msg = executar_backup_diario()
                self.config["ultimo_backup"] = agora().strftime("%Y-%m-%d")
                lbl_backup.config(text=f"Último backup: {self.config.get('ultimo_backup')}")
                mostrar_toast(self.root, msg)
            except FileNotFoundError as e:
                log.error("Origem ausente ao forçar backup: %s", e)
                mostrar_toast(self.root, "Banco de dados não encontrado para backup.")
            except Exception as e:
                log.error("Falha ao forçar backup: %s", e)
                mostrar_toast(self.root, "Erro ao gerar backup.")

        # Build grid
        grid_frame = tk.Frame(win, bg=bg)
        grid_frame.pack(fill="both", expand=True, padx=20, pady=15)
        
        # Row 1: Confirmar Saída
        var_confirma = tk.BooleanVar(value=bool(self.config.get("confirmar_saida", True)))
        r1 = tk.Frame(grid_frame, bg=bg)
        r1.pack(fill="x", pady=5)
        tk.Label(r1, text="Confirmar saída de usuário (popup)", bg=bg, fg=fg, font=("Arial", 10), anchor="w").pack(side="left")
        tk.Checkbutton(r1, variable=var_confirma, bd=0, highlightthickness=0, bg=bg, selectcolor=select, activebackground=bg).pack(side="right")
        
        # Separator
        tk.Frame(grid_frame, bg="#444", height=1).pack(fill="x", pady=10)
        
        # Row 2: Exportações
        r2 = tk.Frame(grid_frame, bg=bg)
        r2.pack(fill="x", pady=5)
        tk.Label(r2, text="Pasta de Exportações", bg=bg, fg=fg, font=("Arial", 10), anchor="w").pack(side="left")
        tk.Button(r2, text="ABRIR", command=lambda: abrir_diretorio_so("exports"), bd=0, bg=field, fg=fg, padx=15, pady=4).pack(side="right")
        
        # Row 3: Backups
        r3 = tk.Frame(grid_frame, bg=bg)
        r3.pack(fill="x", pady=5)
        tk.Label(r3, text="Pasta de Backups", bg=bg, fg=fg, font=("Arial", 10), anchor="w").pack(side="left")
        tk.Button(r3, text="ABRIR", command=lambda: abrir_diretorio_so("backups"), bd=0, bg=field, fg=fg, padx=15, pady=4).pack(side="right")
        
        # Row 4: Gerar Backup
        r4 = tk.Frame(grid_frame, bg=bg)
        r4.pack(fill="x", pady=5)
        ultimo_bkp = self.config.get("ultimo_backup", "")
        if not ultimo_bkp: ultimo_bkp = "Nunca"
        lbl_backup = tk.Label(r4, text=f"Último backup: {ultimo_bkp}", bg=bg, fg="#aaa", font=("Arial", 10), anchor="w")
        lbl_backup.pack(side="left")
        tk.Button(r4, text="GERAR AGORA", command=forcar_backup, bd=0, bg=field, fg=fg, padx=15, pady=4).pack(side="right")

        # Row 5: Google Sheets
        r5 = tk.Frame(grid_frame, bg=bg)
        r5.pack(fill="x", pady=5)
        tk.Label(r5, text="Google Sheets:", bg=bg, fg=fg, font=("Arial", 10), anchor="w").pack(side="left")
        lbl_sheets_status = tk.Label(r5, text="", bg=bg, font=("Arial", 10, "bold"), anchor="w")
        lbl_sheets_status.pack(side="left", padx=(6, 0))

        def _atualizar_status_sheets():
            if not lbl_sheets_status.winfo_exists():
                return
            if sheets_configurado(self.config):
                lbl_sheets_status.config(text="Ativo", fg="#5B9BD5")
            else:
                lbl_sheets_status.config(text="Não configurado", fg="#888888")

        _atualizar_status_sheets()
        tk.Button(
            r5, text="CONFIGURAR",
            command=lambda: abrir_configuracao_sheets(win, self.config, on_save_callback=_atualizar_status_sheets),
            bd=0, bg=field, fg=fg, activebackground=select, activeforeground=fg,
            padx=15, pady=4, cursor="hand2",
        ).pack(side="right")

        # Separator
        tk.Frame(grid_frame, bg="#444", height=1).pack(fill="x", pady=10)

        # Row 6: Retorno automático ao Totem (Kiosk)
        idle_ativo_atual, idle_s_atual = obter_config_idle_dashboard(self.config)
        var_idle_ativo = tk.BooleanVar(value=idle_ativo_atual)
        r6 = tk.Frame(grid_frame, bg=bg)
        r6.pack(fill="x", pady=5)
        tk.Label(r6, text="Retornar ao Totem por inatividade", bg=bg, fg=fg, font=("Arial", 10), anchor="w").pack(side="left")
        tk.Checkbutton(r6, variable=var_idle_ativo, bd=0, highlightthickness=0, bg=bg, selectcolor=select, activebackground=bg).pack(side="right")

        r7 = tk.Frame(grid_frame, bg=bg)
        r7.pack(fill="x", pady=5)
        tk.Label(r7, text="Tempo de inatividade (segundos, 30–3600)", bg=bg, fg=fg, font=("Arial", 10), anchor="w").pack(side="left")
        entry_idle_s = tk.Entry(r7, width=7, bd=0, highlightthickness=0, bg=field, fg=fg, insertbackground=fg, justify="center")
        entry_idle_s.insert(0, str(idle_s_atual))
        entry_idle_s.pack(side="right", ipady=3)
        
        def salvar():
            raw_idle_s = entry_idle_s.get().strip()
            if not raw_idle_s.isascii() or not raw_idle_s.isdigit():
                messagebox.showerror(
                    "Valor inválido",
                    "Informe um número inteiro entre 30 e 3600 segundos para o retorno automático.",
                    parent=win,
                )
                entry_idle_s.focus_set()
                return
            idle_s_val = int(raw_idle_s)
            if not (30 <= idle_s_val <= 3600):
                messagebox.showerror(
                    "Valor inválido",
                    "O tempo de inatividade deve ficar entre 30 e 3600 segundos.",
                    parent=win,
                )
                entry_idle_s.focus_set()
                return
            self.config.pop("escolher_maquina_entrada", None)
            self.config["confirmar_saida"] = var_confirma.get()
            self.config["dashboard_idle_kiosk_ativo"] = bool(var_idle_ativo.get())
            self.config["dashboard_idle_kiosk_s"] = idle_s_val
            save_config(self.config)
            self._reconfigurar_retorno_kiosk()
            win.destroy()

        # Bottom Bar
        bottom = tk.Frame(win, bg=bg)
        bottom.pack(fill="x", pady=10)
        tk.Button(bottom, text="Salvar", command=salvar, bd=0, highlightthickness=0,
                  bg="#35383e", fg=fg, padx=25, pady=6, font=("Arial", 10, "bold")).pack()
                  
        win.bind("<Return>", lambda _: salvar())
        win.bind("<KP_Enter>", lambda _: salvar())

    def _verificar_relogio(self) -> bool:
        JANELA = 15 * 60
        TOLERANCIA = timedelta(minutes=5)
        if time.monotonic() - self._boot_ts > JANELA:
            return True
        reg = buscar_ultimo_registro()
        if not reg:
            return True
        data_ant, entrada_ant = reg
        try:
            dt_ant = datetime.strptime(f"{data_ant} {entrada_ant}", "%d/%m/%Y %H:%M")
            dt_novo = agora().replace(second=0, microsecond=0)
            if dt_novo < dt_ant - TOLERANCIA:
                from ui.dialogs import confirmar_data_hora_suspeita
                return confirmar_data_hora_suspeita(self.root, dt_ant, dt_novo)
        except Exception:
            pass
        return True

    def _fluxo_entrada(
        self,
        matricula: str | None,
        nome: str,
        *,
        novo_cadastro: bool = False,
        tipo_cadastro: str = "aluno",
    ) -> bool:
        """UI glue: chama o serviço de entrada e reage ao resultado."""
        # Check for active session FIRST, before showing the map
        if matricula:
            rid_ativo = buscar_registro_ativo(matricula)
            if rid_ativo:
                if self.config.get("confirmar_saida", True):
                    resp = messagebox.askyesno(
                        "Já dentro",
                        f"{nome} já tem entrada ativa.\nRegistrar saída agora?",
                        parent=self.root
                    )
                else:
                    resp = True

                if resp:
                    finalizar_registro(rid_ativo, agora().strftime("%H:%M"))
                    self._push_undo({"tipo": "saida", "rid": rid_ativo, "nome": nome})
                    self.status(f"Saída de {nome} registrada.")
                    self._show_toast(f"Saída de {nome} registrada.", cor="#4a5a78")
                    self._atualizar_lista()
                return False

        if not self._verificar_relogio():
            return False

        # User is entering — determine machine from combobox
        maquina_real = formatar_maquina_edicao(self.combo_maquina.get()) or "-"

        try:
            resultado = processar_entrada(
                matricula,
                nome,
                maquina_real,
                self.combo_bolsista.get(),
                novo_cadastro=novo_cadastro,
                tipo_cadastro=tipo_cadastro,
                config=self.config,
            )
        except Exception as e:
            log.error("Falha ao registrar entrada: %s", e)
            self.status("Erro ao registrar entrada.", erro=True)
            return False

        if resultado["status"] == "ja_ativo":
            self.status(f"{nome} já tem entrada ativa.", erro=True)
            return False

        # status == "entrada_registrada"
        self._push_undo({"tipo": "entrada", "rid": resultado["rid"], "nome": nome})
        self.status(f"Entrada de {nome} registrada às {resultado['hora']}.")
        self.combo_maquina.set("-")
        self._update_bolsista_reminder()
        return True

    def registrar_entrada(self, event=None):
        agora_mono = time.monotonic()
        if agora_mono - self._ultima_entrada_ts < 1.0:
            return
        self._ultima_entrada_ts = agora_mono
        matricula = self.entry_matricula.get().strip()
        # Handle placeholder text
        if matricula == "Matrícula" or matricula == "":
            matricula = ""

        if matricula and not validar_matricula_comum(matricula):
            self._show_toast("A matrícula deve ter 6 dígitos.")
            return

        if not matricula:
            res = popup_sem_matricula(self.root)
            if not res:
                return
            nome, tipo = res
            if tipo == "Servidor":
                mat_db = gerar_id_servidor(nome)
                eh_novo = buscar_aluno(mat_db) is None
                tipo_cad = "servidor"
            else:
                mat_db = None
                eh_novo = False
                tipo_cad = "aluno"
            if self._fluxo_entrada(mat_db, nome, novo_cadastro=eh_novo, tipo_cadastro=tipo_cad):
                self._rebuild_abas()
                self._ph_matricula.set("Matrícula")
            self._focus_matricula()
            return

        resultado = buscar_aluno(matricula)
        eh_novo = False
        if not resultado:
            res = pedir_nome_com_matricula(self.root, matricula)
            if not res:
                return
            nome, matricula = res
            if not validar_matricula_comum(matricula):
                self._show_toast("A matrícula deve ter 6 dígitos.")
                return
            nome = normalizar_nome(nome)
            resultado = buscar_aluno(matricula)
            if resultado:
                nome = resultado[0]
            else:
                eh_novo = True
        else:
            nome = resultado[0]

        if self._fluxo_entrada(matricula, nome, novo_cadastro=eh_novo, tipo_cadastro="aluno"):
            self._rebuild_abas()
            # Reset fields for next registration
            self._ph_matricula.set("")
            self.combo_maquina.set("-")
            self.entry_matricula.focus()
            self.entry_matricula.selection_range(0, tk.END)
        else:
            # Only reset to placeholder if registration failed
            self._ph_matricula.set("Matrícula")
            self._focus_matricula()

    def _remover_registro(self):
        tree = self.tree
        sel  = tree.selection()
        if not sel:
            return
        rid = int(tree.item(sel[0])["tags"][0])
        if not messagebox.askyesno("Confirmar", "Remover registro?", parent=self.root):
            return
        try:
            snapshot = servico_remover_registro(rid)
            self._push_undo(snapshot)
            self.status("Registro removido.")
            self._focus_matricula()
        except Exception as e:
            log.error("Falha ao remover: %s", e)
            self.status("Erro ao remover registro.", erro=True)
        self._rebuild_abas()
        self._atualizar_lista()

    def registrar_servidor(self):
        nome = pedir_input(self.root, "Servidor", "Nome completo:")
        if not nome:
            return

        matricula = gerar_id_servidor(nome)
        eh_novo = buscar_aluno(matricula) is None

        if self._fluxo_entrada(matricula, nome, novo_cadastro=eh_novo, tipo_cadastro="servidor"):
            self._rebuild_abas()
            self._atualizar_lista()

    # ── Atualização da lista ──────────────────

    def _atualizar_lista(self):
        t = TEMAS["default"]
        hoje = agora().strftime("%d/%m/%Y")

        # Get selected month from the current_month_key
        if hasattr(self, '_current_month_key') and self._current_month_key:
            mes = self._parse_mes_combo(self._current_month_key)
        else:
            return

        # Clear and configure tree
        self.tree.delete(*self.tree.get_children())

        self.tree.tag_configure("ATIVO",     background=t["ativo_bg"])
        self.tree.tag_configure("FINALIZADO", background=t["bg"])

        registros = buscar_registros_por_mes(mes)

        # Sort by entrada (column index 4): oldest first (empty last)
        registros = sorted(registros, key=lambda r: r[4] if r[4] else "99:99")

        # Apply filters based on var_filtro (comparação canônica de datas sem regravar histórico)
        hoje_dt = agora().date()
        filtro = self.var_filtro.get() if hasattr(self, 'var_filtro') else "Mês"
        if filtro == "Hoje":
            registros = [r for r in registros if parse_data_br(r[3]) == hoje_dt]
        elif filtro == "Ativos":
            registros = [r for r in registros if r[8] == "ATIVO"]

        # Populate with zebra striping
        for i, r in enumerate(registros):
            rid, nome, matricula, data, entrada, saida, maquina, bolsista, status = r
            tempo = calcular_tempo(entrada, saida, data) if saida else ""

            if not matricula:
                mat_exib = ""
            elif matricula == "SERVIDOR":
                mat_exib = "Servidor"
            elif matricula.startswith("SRV-"):
                mat_exib = "servidor"
            else:
                mat_exib = matricula

            # Zebra striping: ATIVO rows get special background, others get zebra
            if status == "ATIVO":
                tags = (str(rid), status)
            else:
                tags = (str(rid), "other", str(i % 2))

            maq_exib = "ML" if str(maquina).startswith("ML-") else (maquina or "-")

            self.tree.insert(
                "", "end",
                values=(nome, mat_exib, entrada, saida or "", tempo, maq_exib),
                tags=tags,
            )

        self._aplicar_ordenacao_atual()
        self.lbl_registros.config(text=f"Registros: {len(registros)}")
        self._atualizar_dashboard()

    def _atualizar_dashboard(self):
        hoje   = agora().strftime("%d/%m/%Y")
        total  = contar_registros_hoje(hoje)
        ativos = contar_ativos()
        # Update filter button counts
        self._btns_filtro["Hoje"].config(text=f"Hoje ({total})")
        self._btns_filtro["Ativos"].config(text=f"Ativos ({ativos})")

    def _tick_relogio(self):
        if getattr(self, "_destroyed", False):
            return
        try:
            now = agora()
            self.lbl_clock.config(text=now.strftime("%H:%M"))

            if not self._relogio_initial_tick:
                orfaos_virada = []
                try:
                    orfaos_virada = verificar_virada_dia_orfaos(self.config, now)
                except Exception as e:
                    log.error("Erro na verificação de virada de dia no Dashboard: %s", e)

                mes_atual = now.strftime("%m/%Y")
                data_atual = now.date()
                mes_mudou = mes_atual != getattr(self, "_ultimo_mes_observado", None)
                dia_mudou = data_atual != getattr(self, "_ultima_data_ui", None)

                if mes_mudou:
                    self._ultimo_mes_observado = mes_atual
                    self._ultima_data_ui = data_atual
                    try:
                        self._rebuild_abas()
                    except Exception as e:
                        log.error("Erro ao reconstruir abas na virada de mês: %s", e)
                elif dia_mudou or orfaos_virada:
                    self._ultima_data_ui = data_atual
                    self._atualizar_lista()
                    self._atualizar_dashboard()

                if orfaos_virada:
                    msg = f"{len(orfaos_virada)} registro(s) órfão(s) encerrado(s) automaticamente."
                    self.status(msg)
                    mostrar_toast(self.root, msg)

                try:
                    novos_backups = verificar_e_executar_backups(self.config)
                    for slot_key in novos_backups:
                        mostrar_toast(self.root, f"Backup das {slot_key}h realizado!")
                    if novos_backups:
                        self._verificar_contingencia_sheets()
                except Exception as e:
                    log.error("Erro na verificação de backups no Dashboard: %s", e)

                if tem_sync_sheets_ativo():
                    self._agendar_poll_sheets()
            self._relogio_initial_tick = False
        except Exception as e:
            log.error("Erro inesperado no _tick_relogio do Dashboard: %s", e)
        finally:
            if not getattr(self, "_destroyed", False):
                try:
                    if self.root.winfo_exists():
                        self._relogio_job = self.root.after(1000, self._tick_relogio)
                except (tk.TclError, AttributeError):
                    pass

    # ── Tema ─────────────────────────────────

    def _apply_tk_colors(self, widget, bg: str, fg: str, field: str, select: str):
        """Recursively apply bg/fg to all classic tk.* widgets under `widget`.

        Skips ttk widgets (they are handled by ttk.Style) and the
        entry_matricula (handled separately for placeholder logic).
        """
        for child in widget.winfo_children():
            cls = child.winfo_class()
            if cls in ("Frame",):
                child.configure(bg=bg)
            elif cls in ("Label",):
                child.configure(bg=bg, fg=fg)
            elif cls in ("Button",):
                child.configure(bg=field, fg=fg, activebackground=select,
                                activeforeground=fg,
                                disabledforeground="#888888",
                                relief="flat", bd=0, highlightthickness=0)
            elif cls in ("Entry",) and child is not self.entry_matricula:
                child.configure(bg=field, fg=fg, insertbackground=fg,
                                disabledbackground=field,
                                bd=0, highlightthickness=0)
            # Recurse into children
            if child.winfo_children():
                self._apply_tk_colors(child, bg, fg, field, select)

    def _aplicar_tema(self):
        t = TEMAS["default"]
        bg, fg, field, select, row_a, row_b, ativo_bg = (
            t["bg"], t["fg"], t["field"], t["select"], t["row_a"], t["row_b"], t["ativo_bg"]
        )

        # ── 1. Global option_add ─────────────────────────────────────────
        self.root.option_add("*Background",       bg,    "interactive")
        self.root.option_add("*Foreground",       fg,    "interactive")
        self.root.option_add("*Entry.Background", field, "interactive")
        self.root.option_add("*Entry.Foreground", fg,    "interactive")
        self.root.option_add("*Entry.insertBackground", fg, "interactive")
        self.root.option_add("*Button.Background",       field,  "interactive")
        self.root.option_add("*Button.Foreground",       fg,     "interactive")
        self.root.option_add("*Button.activeBackground", select, "interactive")
        self.root.option_add("*Button.activeForeground", fg,     "interactive")
        self.root.option_add("*Button.relief",           "flat", "interactive")
        self.root.option_add("*Button.bd",               0,      "interactive")
        self.root.option_add("*Button.highlightThickness", 0,    "interactive")
        self.root.option_add("*Menu.Background",         bg,     "interactive")
        self.root.option_add("*Menu.Foreground",         fg,     "interactive")
        self.root.option_add("*Menu.activeBackground",   select, "interactive")
        self.root.option_add("*Menu.activeForeground",   fg,     "interactive")
        # Combobox internal Listbox
        self.root.option_add("*TCombobox*Listbox.Background",      field,  "interactive")
        self.root.option_add("*TCombobox*Listbox.Foreground",      fg,     "interactive")
        self.root.option_add("*TCombobox*Listbox.SelectBackground", select, "interactive")
        self.root.option_add("*TCombobox*Listbox.SelectForeground", fg,     "interactive")

        # ── 2. ttk.Style ────────────────────────────────────────────────
        style = ttk.Style()
        style.theme_use("clam")  # "clam" respects bordercolor/lightcolor/darkcolor on Linux

        style.configure("TFrame",  background=bg)
        style.configure("TLabel",  background=bg, foreground=fg)
        style.configure("TButton", background=field, foreground=fg,
                        borderwidth=0, highlightthickness=0,
                        bordercolor=bg, lightcolor=bg, darkcolor=bg)
        style.map("TButton",
            background=[("active", select)],
            foreground=[("active", fg)])
        style.configure("TCombobox",
            fieldbackground=field, background=field, foreground=fg,
            bordercolor=bg, lightcolor=bg, darkcolor=bg, arrowcolor=fg,
            borderwidth=0, relief="flat", highlightthickness=0)
        style.map("TCombobox",
            fieldbackground=[("readonly", field), ("disabled", bg)],
            background=[("readonly", field), ("active", field)],
            foreground=[("readonly", fg)],
            bordercolor=[("focus", bg)],
            lightcolor=[("focus", bg)],
            darkcolor=[("focus", bg)])
        style.configure("Treeview",
            background=field, foreground=fg, fieldbackground=field,
            bordercolor=bg, lightcolor=bg, darkcolor=bg,
            borderwidth=0, relief="flat", highlightthickness=0)
        style.map("Treeview",
            background=[("selected", select)],
            foreground=[("selected", fg)])
        style.configure("Treeview.Heading",
            background=bg, foreground=fg,
            bordercolor=bg, lightcolor=bg, darkcolor=bg,
            borderwidth=0, highlightthickness=0, relief="flat")
        style.map("Treeview.Heading",
            background=[("active", bg)])
        style.configure("Vertical.TScrollbar",
            background=field, troughcolor=bg, arrowcolor=fg,
            bordercolor=bg, lightcolor=bg, darkcolor=bg,
            borderwidth=0, relief="flat", highlightthickness=0)
        style.map("Vertical.TScrollbar",
            background=[("active", select)],
            arrowcolor=[("active", select)])
        style.configure("TScrollbar",
            background=field, troughcolor=bg, arrowcolor=fg,
            bordercolor=bg, lightcolor=bg, darkcolor=bg,
            borderwidth=0, relief="flat", highlightthickness=0)
        style.configure("TNotebook",
            background=bg, bordercolor=bg, lightcolor=bg, darkcolor=bg)
        style.configure("TNotebook.Tab",
            background=field, foreground=fg,
            bordercolor=bg, lightcolor=bg, darkcolor=bg, padding=[8, 4])
        style.map("TNotebook.Tab",
            background=[("selected", select)],
            foreground=[("selected", fg)])
        self.tree_scroll.configure(style="Vertical.TScrollbar")

        # ── 3. Recursive walk: main-window tk.* widgets ─────────────────
        # Applies colours to already-created widgets without naming each one.
        self.root.configure(bg=bg)
        self._apply_tk_colors(self.root, bg, fg, field, select)

        # ── 4. Widgets requiring conditional / special logic ─────────────

        # Separator uses `field`, not `bg`
        self.sep_header.configure(bg=field)
        self.lbl_bolsista_reminder.configure(bg=bg, fg="#F0A500")

        # Mode switch button (blue highlight)
        if getattr(self, "btn_switch", None):
            self.btn_switch.configure(
                bg="#1E4D8C", fg="#FFFFFF",
                activebackground="#2A62AB", activeforeground="#FFFFFF",
                relief="flat", bd=0, highlightthickness=0,
            )

        # Filter buttons: active button gets select bg + sunken relief
        for nome, btn in self._btns_filtro.items():
            ativo = nome == self.var_filtro.get()
            btn.configure(
                bg=select if ativo else field, fg=fg,
                activebackground=select,
                relief="sunken" if ativo else "raised",
                bd=0, highlightthickness=0,
            )

        # Month selector buttons always look like inactive filter buttons
        self._month_btn.configure(
            bg=field, fg=fg, activebackground=select,
            relief="raised", bd=0, highlightthickness=0,
        )
        self._month_dropdown_btn.configure(
            bg=field, fg=fg, activebackground=select,
            relief="raised", bd=0, highlightthickness=0,
        )

        # Month drop-down menu
        self._month_menu.config(
            bg=field, fg=fg,
            activebackground=select, activeforeground=fg,
            tearoff=0,
        )

        # Entry placeholder: grey when showing placeholder text, normal fg otherwise
        if not self.entry_matricula.get() or self.entry_matricula.get() == "Matrícula":
            self.entry_matricula.configure(bg=field, fg="#B5BAC1",
                                           insertbackground=fg,
                                           disabledbackground=field,
                                           bd=0, highlightthickness=0)
        else:
            self.entry_matricula.configure(bg=field, fg=fg,
                                           insertbackground=fg,
                                           disabledbackground=field,
                                           bd=0, highlightthickness=0)

        # Application menu and its sub-menus
        self.menu.configure(background=bg, foreground=fg,
                            activebackground=select, activeforeground=fg,
                            bd=0, relief="flat")
        for item in self.menu.winfo_children():
            if isinstance(item, tk.Menu):
                item.configure(background=bg, foreground=fg,
                               activebackground=select, activeforeground=fg,
                               bd=0, relief="flat")

        # Treeview row tags (Treeview-specific API, not covered by Style)
        self.tree.tag_configure("0",           background=row_a)
        self.tree.tag_configure("1",           background=row_b)
        self.tree.tag_configure("ATIVO",       background=ativo_bg)
        self.tree.tag_configure("FINALIZADO",  background=bg)

    def fechar_aplicacao(self):
        try:
            ativos = contar_ativos()
            if ativos > 0:
                opcao = dialog_fechar_com_ativos(self.root, ativos)
                if opcao == "cancelar":
                    return
                elif opcao == "registrar_e_sair":
                    hora_saida = agora().strftime("%H:%M")
                    encerrar_ativos_fechamento(hora_saida, self.config)
                elif opcao == "sair_sem_registrar":
                    pass
        except Exception as e:
            log.error("Erro ao fechar aplicação: %s", e)

        self._destroyed = True
        self._parar_monitor_idle_kiosk()
        if getattr(self, "_status_job", None):
            self.root.after_cancel(self._status_job)
        if getattr(self, "_relogio_job", None):
            self.root.after_cancel(self._relogio_job)
        if getattr(self, "_sheets_poll_job", None):
            self.root.after_cancel(self._sheets_poll_job)

        self.root.destroy()

    # ── Verificações no startup ───────────────

    def _boot_checks(self):
        from core.services import run_boot_operations, finalizar_export_silencioso
        res = run_boot_operations(self.config)
        
        if res.get("export"):
            nome_arq = finalizar_export_silencioso(res["export"]["mes"], res["export"]["dados"], self.config)
            if nome_arq:
                mostrar_toast(self.root, f"Exportação automática: {nome_arq}")
            else:
                mostrar_toast(self.root, "Erro na exportação automática.")

        if res.get("sheets_pending") or res.get("sheets_pending_months"):
            self._iniciar_recuperacao_sheets_auto()
            
        if res.get("orfaos"):
            self._atualizar_lista()
            msg = f"{len(res['orfaos'])} registro(s) órfão(s) encerrado(s) automaticamente."
            self.status(msg)
            mostrar_toast(self.root, msg)
            
        # Backups
        for b in res.get("backups", []):
            mostrar_toast(self.root, f"Backup das {b}h realizado!")

        if res.get("relogio"):
            mostrar_toast(self.root, "Atenção: Relógio do sistema parece atrasado!")
            
        self._novidades_job = self.root.after(400, self._verificar_novidades)


    # ── Google Sheets Sync ───────────────────

    def _agendar_poll_sheets(self):
        on_activity = getattr(self, "_on_sheets_activity", None)
        if on_activity is not None:
            on_activity()
            return
        if self._sheets_poll_job is None and not getattr(self, "_destroyed", False):
            self._sheets_poll_job = self.root.after(200, self._poll_sheets_sync)

    def _apresentar_resultado_sheets(self, res: dict):
        from core.sheets import sanitizar_erro_sheets

        if not res.get("vigente", True) or not destino_sheets_vigente(res, self.config):
            return
        mes = res.get("mes", "")
        mes_aba = res.get("mes_aba")
        if not mes_aba:
            try:
                mes_aba = formatar_mes_aba_sheets(mes)
            except Exception:
                mes_aba = str(mes or "").strip()
        if res.get("ok") is True:
            if res.get("marcado"):
                msg = f"Google Sheets sincronizado ({mes_aba})"
            else:
                msg = f"Google Sheets atualizado ({mes_aba})"
            self.status(msg)
            mostrar_toast(self.root, msg)
        elif res.get("persist_error"):
            msg = (
                f"Google Sheets confirmado ({mes_aba}), mas falhou ao salvar marcação local."
            )
            self.status(msg, erro=True)
            mostrar_toast(self.root, msg)
        else:
            token = str(self.config.get("sheets_webhook_token") or "").strip()
            err = sanitizar_erro_sheets(res.get("error") or "Erro de conexão", token)
            msg = f"Falha ao sincronizar Google Sheets ({err})"
            self.status(msg, erro=True)
            mostrar_toast(self.root, msg)

    def _iniciar_recuperacao_sheets_auto(self):
        """Inicia ou alimenta o ciclo cronológico de recuperação automática de meses fechados."""
        try:
            iniciou = iniciar_ciclo_recuperacao_sheets(self.config)
        except Exception as e:
            log.error("Erro ao iniciar recuperação automática do Google Sheets: %s", e)
            return
        if iniciou or tem_sync_sheets_ativo():
            self.status("Sincronizando com Google Sheets...")
            self._agendar_poll_sheets()

    def _iniciar_sync_sheets(
        self,
        mes: str,
        dados: list[tuple],
        marcar_mes: bool = True,
        manual: bool = False,
    ):
        """Enfileira sincronização assíncrona com o Google Sheets e monitora via after(200)."""
        from core.sheets import sanitizar_erro_sheets

        self.status("Sincronizando com Google Sheets...")
        try:
            enfileirou = enfileirar_envio_sheets(
                mes, dados, self.config, marcar_mes=marcar_mes, manual=manual
            )
        except Exception as e:
            token = str(self.config.get("sheets_webhook_token") or "").strip()
            err = sanitizar_erro_sheets(e, token)
            log.error("Erro ao iniciar sincronização Google Sheets (%s): %s", mes, err)
            self.status("Erro ao sincronizar com Google Sheets.", erro=True)
            mostrar_toast(self.root, "Falha ao sincronizar Google Sheets.")
            return

        if not enfileirou and not tem_sync_sheets_ativo():
            self.status("Google Sheets não configurado ou URL inválida.", erro=True)
            mostrar_toast(self.root, "Google Sheets não configurado ou URL inválida.")
            return

        self._agendar_poll_sheets()

    def _poll_sheets_sync(self):
        import queue
        self._sheets_poll_job = None

        resultados = processar_fila_sheets(self.config)

        if not resultados and self._sheets_queue is not None:
            try:
                res = self._sheets_queue.get_nowait()
                self._sheets_queue = None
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
                self._sheets_poll_job = self.root.after(200, self._poll_sheets_sync)
                return

        for res in resultados:
            self._apresentar_resultado_sheets(res)

        if tem_sync_sheets_ativo() or self._sheets_queue is not None:
            self._sheets_poll_job = self.root.after(200, self._poll_sheets_sync)

    def _verificar_contingencia_sheets(self):
        """Retenta silenciosamente o envio dos meses fechados pendentes após execução dos backups de 12h/17h."""
        self._iniciar_recuperacao_sheets_auto()


    # ── Export ───────────────────────────────

    def _fazer_export(self, dados: list[tuple], label: str, titulo: str,
                      marcar_mes: str | None = None, silencioso: bool = False):
        if not dados:
            messagebox.showinfo("Exportar", f"Nenhum registro para {titulo}.", parent=self.root)
            return

        try:
            caminho = gerar_relatorio_csv(dados, label, titulo)
            nome_arquivo = os.path.basename(caminho)
        except Exception as e:
            log.error("Falha ao exportar: %s", e)
            self.status("Erro ao exportar.", erro=True)
            if silencioso:
                mostrar_toast(self.root, "Erro na exportação automática.")
            return

        mes_atual = agora().strftime("%m/%Y")
        if marcar_mes and marcar_mes != mes_atual and marcar_mes not in self.config.get("exported_months", []):
            self.config.setdefault("exported_months", []).append(marcar_mes)
            try:
                save_config(self.config)
            except Exception as e:
                log.error("Falha ao salvar config após exportar %s: %s", marcar_mes, e)
                if marcar_mes in self.config.get("exported_months", []):
                    self.config["exported_months"].remove(marcar_mes)

        self.status(f"Exportado: {nome_arquivo}")

        if silencioso:
            mostrar_toast(self.root, f"Exportação automática: {nome_arquivo}")
        else:
            export_folder = os.path.dirname(os.path.abspath(caminho))

            def abrir_pasta():
                import subprocess
                try:
                    subprocess.Popen(["xdg-open", export_folder])
                except Exception:
                    pass

            t = TEMAS["default"]
            info_win = tk.Toplevel(self.root)
            info_win.title("Exportado")
            info_win.configure(bg=t["bg"])
            setup_dialog(info_win, self.root, min_width=300, min_height=120, resizable=(False, False), escape_close=True)

            tk.Label(info_win, text=f"Arquivo salvo:\n{nome_arquivo}", bg=t["bg"], fg=t["fg"],
                     justify="center").pack(pady=10)

            btn_frame = tk.Frame(info_win, bg=t["bg"])
            btn_frame.pack(pady=10)
            tk.Button(btn_frame, text="Abrir Pasta", command=abrir_pasta,
                      bg="#35383e", fg=t["fg"], bd=0, highlightthickness=0).pack(side="left", padx=5)
            tk.Button(btn_frame, text="OK", command=info_win.destroy,
                      bg="#35383e", fg=t["fg"], bd=0, highlightthickness=0).pack(side="left", padx=5)

    def _handle_export_action(self, modo: str, periodo: str, mes_str: str = None):
        """Callback da janela unificada de exportação/cópia."""
        if periodo == "Hoje":
            dia = agora().strftime("%d/%m/%Y")
            dados = buscar_export_dia(dia)
            label = dia.replace("/", "_")
            titulo = f"Dia {dia}"
            marcar_mes = None
        elif periodo == "Ontem":
            dados, lbl_ontem = buscar_export_ontem()
            label = lbl_ontem.replace("/", "_")
            titulo = f"Dia {lbl_ontem}"
            marcar_mes = None
        elif periodo == "Semana":
            datas = datas_semana_atual()
            dados = buscar_export_semana(datas)
            label = f"semana_{datas[0].replace('/','')[:4]}_{datas[-1].replace('/','')[2:]}"
            titulo = f"Semana {datas[0][:5]} a {datas[-1][:5]}"
            marcar_mes = None
        elif periodo == "Mês":
            if not mes_str:
                self.status("Mês inválido selecionado.", erro=True)
                return
            dados = buscar_export_mes(mes_str)
            label = mes_str.replace("/", "_")
            titulo = f"Mês {mes_str}"
            mes_atual = agora().strftime("%m/%Y")
            marcar_mes = mes_str if mes_str != mes_atual else None
        else:
            return

        if modo == "exportar":
            self._fazer_export(dados, label, titulo, marcar_mes)
        elif modo == "sheets":
            if periodo != "Mês" or not mes_str:
                self.status("A exportação para Google Sheets é exclusiva por Mês.", erro=True)
                return
            if not sheets_configurado(self.config):
                self.status("Google Sheets não configurado.", erro=True)
                mostrar_toast(self.root, "Google Sheets não configurado.")
                return
            if not dados:
                self.status("Nenhum registro para o mês selecionado.", erro=True)
                mostrar_toast(self.root, "Nenhum registro para o mês selecionado.")
                return
            if not popup_confirmar_token_sheets(self.root, self.config):
                return
            mes_atual = agora().strftime("%m/%Y")
            deve_marcar = (mes_str != mes_atual)
            self._iniciar_sync_sheets(mes_str, dados, marcar_mes=deve_marcar, manual=True)
        elif modo == "copiar":
            if dados:
                linhas = []
                for data, entrada, saida, nome, matricula, maquina, bolsista in dados:
                    mat_fmt = "" if not matricula or matricula == "SERVIDOR" else matricula
                    maq_exib = "ML" if str(maquina).startswith("ML-") else maquina
                    linhas.append(f"{data}\t{entrada}\t{saida or ''}\t{nome}\t{mat_fmt}\t{maq_exib or ''}\t{bolsista or ''}")
                texto = "\n".join(linhas)
                self.root.clipboard_clear()
                self.root.clipboard_append(texto)
                self.status("Copiado para a área de transferência.")
                mostrar_toast(self.root, "Copiado para a área de transferência!")
            else:
                self.status("Nenhum registro para copiar.", erro=True)
                mostrar_toast(self.root, "Nenhum registro para copiar.")

    # ── Copiar Dados ───────────────────────────────

    def _editar_registro(self):
        tree = self.tree
        sel  = tree.selection()
        if not sel:
            messagebox.showinfo("Editar", "Selecione um registro primeiro.", parent=self.root)
            return
        rid = int(tree.item(sel[0])["tags"][0])
        self._abrir_form_edicao_wrapper(rid)



    def destroy(self):
        self._destroyed = True
        self._parar_monitor_idle_kiosk()
        for job_attr in [
            "_status_job", "_relogio_job", "_from_dialog_job",
            "_novidades_job", "_sheets_poll_job",
        ]:
            job_id = getattr(self, job_attr, None)
            if job_id:
                try:
                    self.root.after_cancel(job_id)
                except (tk.TclError, ValueError):
                    pass
                setattr(self, job_attr, None)
        self._sheets_queue = None

        # Unbind global Ctrl+Z if they still point to our handler
        for seq, fid in getattr(self, "_global_binds", []):
            try:
                current = self.root.bind_all(seq)
                if fid and current and fid in current:
                    self.root.unbind_all(seq)
            except Exception:
                pass
        self._global_binds.clear()

        # Unbind FocusOut handler on root
        focus_bind = getattr(self, "_focus_out_bind", None)
        if focus_bind:
            try:
                self.root.unbind("<FocusOut>", focus_bind)
            except Exception:
                pass
            self._focus_out_bind = None

        # Clean up root._from_dialog only if it still references this instance
        if getattr(self.root, "_from_dialog", None) == self._from_dialog:
            try:
                delattr(self.root, "_from_dialog")
            except (AttributeError, tk.TclError):
                pass

        # Reset WM_DELETE_WINDOW protocol so closing root doesn't call destroyed App.fechar_aplicacao
        try:
            self.root.protocol("WM_DELETE_WINDOW", self.root.destroy)
        except (tk.TclError, AttributeError):
            pass
