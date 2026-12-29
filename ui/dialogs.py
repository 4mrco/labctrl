import os
import tkinter as tk
from datetime import datetime
from core.config import TEMAS, NOMES_MESES, NOMES_MESES_REV

def center_dialog(win: tk.Toplevel, parent: tk.Tk | tk.Toplevel):
    """Center dialog window relative to its parent window."""
    win.update_idletasks()
    px, py = parent.winfo_rootx(), parent.winfo_rooty()
    pw, ph = parent.winfo_width(), parent.winfo_height()
    wx, wh = win.winfo_width(), win.winfo_height()
    x = px + (pw - wx) // 2
    y = py + (ph - wh) // 2
    win.geometry(f"+{x}+{y}")


def setup_dialog(win: tk.Toplevel, parent: tk.Tk | tk.Toplevel, min_width: int = 300, min_height: int = 120,
                 resizable: tuple[bool, bool] = (True, True), escape_close: bool = True):
    """Configure common dialog properties: position, grab, focus handling.

    Args:
        win: The Toplevel window to configure
        parent: The parent window
        min_width: Minimum width for the dialog
        min_height: Minimum height for the dialog
        resizable: Tuple of (width_resizable, height_resizable)
        escape_close: Whether Escape key should close the dialog
    """
    win.transient(parent)
    win.resizable(*resizable)
    win.minsize(min_width, min_height)

    # Escape key handling
    if escape_close:
        win.bind("<Escape>", lambda e: win.destroy())

    # Center and grab after window is mapped (visible)
    mapped = [False]  # Use list to allow modification in closure
    def on_map(event=None):
        if mapped[0]:
            return
        center_dialog(win, parent)
        try:
            win.grab_set()
            mapped[0] = True
        except tk.TclError:
            win.after(30, on_map)  # Window already destroyed or grab failed, retry or let it die

    win.bind("<Map>", on_map, add='+')

    def on_destroy(event):
        if event.widget is not win:
            return
        try:
            if hasattr(parent, "_from_dialog"):
                parent._from_dialog()
            elif isinstance(parent, tk.Toplevel) and parent.winfo_exists():
                parent.grab_set()
        except tk.TclError:
            pass

    win.bind("<Destroy>", on_destroy, add='+')


def focus_first_field(*fields):
    """Set focus to the first editable field and select its content if applicable."""
    if fields:
        first = fields[0]
        first.focus_set()
        if isinstance(first, tk.Entry):
            first.select_range(0, tk.END)


def bind_enter_to_button(widget: tk.Widget, button: tk.Button):
    """Bind Enter key in widget to trigger button click."""
    def _on_enter(_e=None):
        button.invoke()
        return "break"
    widget.bind("<Return>", _on_enter)
    widget.bind("<KP_Enter>", _on_enter)


def mostrar_toast(parent: tk.Tk | tk.Toplevel, mensagem: str, duration: int = 4000):
    """Display a subtle, self-dismissing toast notification at the bottom-right."""
    toast = tk.Toplevel(parent)
    toast.overrideredirect(True)
    toast.transient(parent)
    toast.configure(bg="#222222")
    
    lbl = tk.Label(toast, text=mensagem, bg="#222222", fg="#FFFFFF", font=("Arial", 10), padx=15, pady=8)
    lbl.pack()
    
    toast.update_idletasks()
    
    # Position bottom-right of parent window
    px, py = parent.winfo_rootx(), parent.winfo_rooty()
    pw, ph = parent.winfo_width(), parent.winfo_height()
    tw, th = toast.winfo_width(), toast.winfo_height()
    
    # Padding from edges
    pad_x = 20
    pad_y = 20
    
    x = px + pw - tw - pad_x
    y = py + ph - th - pad_y
    toast.geometry(f"+{x}+{y}")
    
    toast.after(duration, toast.destroy)


def renderizar_changelog(widget: tk.Text, raw_text: str):
    """Lightweight Markdown renderer for CHANGELOG.md content.

    Supports only the syntax actually used in LabCTRL:
      # h1  ## h2  ### h3  - bullet  **bold**  `code`
    Everything else is plain text.
    """
    import re
    t = TEMAS["default"]
    fg  = t["fg"]
    bg  = t["bg"]
    field = t["field"]

    # ── Tag definitions ─────────────────────────────────────────────
    widget.tag_configure("h1",     font=("Segoe UI", 13, "bold"),   foreground=fg,        spacing1=12, spacing3=4)
    widget.tag_configure("h2",     font=("Segoe UI", 11, "bold"),   foreground=fg,        spacing1=10, spacing3=2)
    widget.tag_configure("h3",     font=("Segoe UI", 10, "bold"),   foreground="#b0c4de", spacing1=8,  spacing3=1)
    widget.tag_configure("bullet", font=("Segoe UI", 9),            foreground=fg,        lmargin1=12, lmargin2=24)
    widget.tag_configure("normal", font=("Segoe UI", 9),            foreground=fg)
    widget.tag_configure("bold",   font=("Segoe UI", 9, "bold"),   foreground=fg)
    widget.tag_configure("code",   font=("TkFixedFont",),           foreground="#a8d8ea",
                         background=field, relief="flat")
    widget.tag_configure("hr",     font=("Segoe UI", 5),            foreground="#555")

    # ── Inline parser: splits a line into (text, tag) chunks ────────
    _BOLD = re.compile(r"\*\*(.+?)\*\*")
    _CODE = re.compile(r"`([^`]+)`")
    _LINK = re.compile(r"!?\[([^\]]+)\]\([^)]+\)")  # strip markdown links

    def _insert_inline(line: str, base_tag: str):
        """Parse inline **bold** and `code`, inserting mixed chunks."""
        # Strip markdown link syntax, keep display text
        line = _LINK.sub(r"\1", line)
        pattern = re.compile(r"(\*\*[^*]+\*\*|`[^`]+`)")
        parts = pattern.split(line)
        for part in parts:
            if _BOLD.fullmatch(part):
                widget.insert("end", _BOLD.fullmatch(part).group(1), ("bold",))
            elif _CODE.fullmatch(part):
                widget.insert("end", _CODE.fullmatch(part).group(1), ("code",))
            elif part:
                widget.insert("end", part, (base_tag,))

    # ── Line-by-line rendering ───────────────────────────────────────
    widget.configure(state="normal")
    widget.delete("1.0", "end")

    for raw_line in raw_text.splitlines():
        line = raw_line.rstrip()

        if line.startswith("# "):
            widget.insert("end", line[2:] + "\n", ("h1",))
        elif line.startswith("## "):
            widget.insert("end", line[3:] + "\n", ("h2",))
        elif line.startswith("### "):
            widget.insert("end", line[4:] + "\n", ("h3",))
        elif line.startswith("---"):
            widget.insert("end", "\u2015" * 48 + "\n", ("hr",))
        elif line.startswith("- ") or line.startswith("* "):
            widget.insert("end", "\u2022 ", ("bullet",))
            _insert_inline(line[2:], "bullet")
            widget.insert("end", "\n")
        elif line == "":
            widget.insert("end", "\n")
        else:
            _insert_inline(line, "normal")
            widget.insert("end", "\n")

    widget.configure(state="disabled")


def mostrar_sobre(parent: tk.Tk | tk.Toplevel):
    """Open the about dialog."""
    from tkinter.scrolledtext import ScrolledText
    t = TEMAS["default"]
    bg, fg, field = t["bg"], t["fg"], t["field"]

    win = tk.Toplevel(parent)
    win.title("Sobre")
    win.configure(bg=bg)
    setup_dialog(win, parent, min_width=500, min_height=350, resizable=(True, True), escape_close=True)

    from tkinter import ttk
    notebook = ttk.Notebook(win)
    notebook.pack(fill="both", expand=True, padx=10, pady=10)

    frame_sobre = tk.Frame(notebook, bg=bg)
    notebook.add(frame_sobre, text=" Sobre ")

    # Title
    tk.Label(frame_sobre, text="LabCTRL", font=(None, 14, "bold"),
             bg=bg, fg=fg).pack(pady=(15, 5))

    # Subtitle
    tk.Label(frame_sobre, text="Sistema de Controle de Acesso de Laboratório",
             bg=bg, fg=fg).pack(pady=(0, 10))

    # Content - Text widget for selectable text (styled like a label)
    texto = (
        "Desenvolvido por Marco Aurélio do curso de Engenharia de Computação em 2026.1 durante a Bolsa de Iniciação Acadêmica, "
        "com o objetivo de substituir o processo antigo de controle de acesso realizado em papel e transcrito manualmente para planilhas.\n\n"
        "Este sistema encontra-se em desenvolvimento contínuo. Caso futuramente receba novas "
        "funcionalidades, correções ou passe a ser mantido por outras pessoas, preservar estas informações e registrar os novos responsáveis pela manutenção.\n\n"
        "Autor: Marco (@4mrco)\n"
        "Reportar problemas: github.com/4mrco/labctrl/issues"
    )
    text_widget = tk.Text(frame_sobre, wrap="word", bg=bg, fg=fg, relief="flat",
                          highlightthickness=0, font=(None, 9), padx=5, pady=5, bd=0, height=8)
    text_widget.pack(padx=15, pady=(0, 5), fill="x")
    text_widget.insert("1.0", texto)
    text_widget.configure(state="disabled", cursor="")  # Disabled but selectable

    # Tab 2: Changelog
    frame_notas = tk.Frame(notebook, bg=bg)
    notebook.add(frame_notas, text=" Notas da Versão ")

    # Embedded CHANGELOG.md
    from core.config import BASE_DIR
    changelog_path = os.path.join(BASE_DIR, "CHANGELOG.md")
    try:
        with open(changelog_path, "r", encoding="utf-8") as f:
            changelog_txt = f.read()
    except Exception:
        changelog_txt = "(Não foi possível carregar as notas de versão.)"

    cl = ScrolledText(frame_notas, wrap="word", bg=field, fg=fg, relief="flat",
                      highlightthickness=0, font=("Segoe UI", 9), padx=8, pady=6, bd=0)
    cl.pack(padx=10, pady=10, fill="both", expand=True)
    renderizar_changelog(cl, changelog_txt)

    # Close button
    close_btn = tk.Button(win, text="Fechar", width=10, command=win.destroy,
              bg="#35383e", fg=fg, bd=0, highlightthickness=0)
    close_btn.pack(pady=(0, 15))
    bind_enter_to_button(win, close_btn)



def pedir_input(parent: tk.Tk | tk.Toplevel, titulo: str, mensagem: str, valor_inicial: str = "",
                validar_nome: bool = True) -> str | None:
    from core.services import validar_entrada_nome, validar_nome_completo
    t = TEMAS["default"]
    bg, fg, field = t["bg"], t["fg"], t["field"]
    win = tk.Toplevel(parent)
    win.title(titulo)
    win.configure(bg=bg)
    setup_dialog(win, parent, min_width=320, min_height=120, escape_close=True)

    tk.Label(win, text=mensagem, bg=bg, fg=fg).pack(padx=10, pady=(10, 0))

    entry = tk.Entry(win, bd=0, highlightthickness=0, bg=field, fg=fg)
    entry.pack(padx=10, pady=(5, 2))
    if valor_inicial:
        entry.insert(0, valor_inicial)
        entry.select_range(0, tk.END)
    if validar_nome:
        vcmd = (win.register(validar_entrada_nome), "%P")
        entry.configure(validate="key", validatecommand=vcmd)

    lbl_erro = tk.Label(win, text="", bg=bg, fg="#E05A47", font=("Segoe UI", 9, "bold"))
    lbl_erro.pack(padx=10, pady=(0, 4))

    def _limpar_erro(*_):
        if lbl_erro.winfo_exists() and lbl_erro.cget("text"):
            lbl_erro.configure(text="")

    entry.bind("<KeyRelease>", _limpar_erro, add="+")

    resultado = {"valor": None}

    def confirmar():
        val = entry.get().strip()
        if validar_nome:
            valido, erro = validar_nome_completo(val)
            if not valido:
                lbl_erro.configure(text=erro)
                entry.focus_set()
                return "break"
        resultado["valor"] = val or None
        win.destroy()

    entry.bind("<Return>", lambda _: confirmar())
    select_btn = "#35383e"
    ok_btn = tk.Button(win, text="OK", command=confirmar, bd=0, highlightthickness=0,
              bg=select_btn, fg=fg)
    ok_btn.pack(pady=(0, 10))
    focus_first_field(entry)
    bind_enter_to_button(entry, ok_btn)
    win.wait_window()
    return resultado["valor"]


def pedir_nome_com_matricula(parent: tk.Tk | tk.Toplevel, matricula: str) -> tuple[str, str] | None:
    from core.services import validar_entrada_nome, validar_matricula_comum, validar_nome_completo
    t = TEMAS["default"]
    bg, fg, field = t["bg"], t["fg"], t["field"]
    win = tk.Toplevel(parent)
    win.title("Confira sua matrícula")
    win.configure(bg=bg)
    setup_dialog(win, parent, min_width=400, min_height=180,
                 resizable=(False, False), escape_close=True)

    def _validar_mat_key(proposed: str) -> bool:
        return proposed == "" or (proposed.isascii() and proposed.isdigit() and len(proposed) <= 6)

    tk.Label(win, text="Confira sua matrícula", bg=bg, fg=fg,
             font=("Segoe UI", 10, "bold")).grid(row=0, column=0, sticky="w", padx=12, pady=(14, 2))
    vcmd_mat = (win.register(_validar_mat_key), "%P")
    entry_mat = tk.Entry(win, width=20, bd=0, highlightthickness=0, bg=field, fg=fg,
                         validate="key", validatecommand=vcmd_mat)
    entry_mat.grid(row=0, column=1, padx=12, pady=(14, 2))
    entry_mat.insert(0, matricula)
    entry_mat.select_range(0, tk.END)

    tk.Label(win, text="Insira seu nome", bg=bg, fg=fg,
             font=("Segoe UI", 10, "bold")).grid(row=1, column=0, sticky="w", padx=12, pady=(8, 2))
    vcmd = (win.register(validar_entrada_nome), "%P")
    entry_nome = tk.Entry(win, width=28, bd=0, highlightthickness=0, bg=field, fg=fg,
                          validate="key", validatecommand=vcmd)
    entry_nome.grid(row=1, column=1, padx=12, pady=(8, 2))

    lbl_erro = tk.Label(win, text="", bg=bg, fg="#E05A47",
                        font=("Segoe UI", 9, "bold"), anchor="w")
    lbl_erro.grid(row=2, column=0, columnspan=2, sticky="w", padx=12, pady=(2, 0))

    def _limpar_erro(*_):
        if lbl_erro.winfo_exists() and lbl_erro.cget("text"):
            lbl_erro.configure(text="")

    entry_nome.bind("<KeyRelease>", _limpar_erro, add="+")
    entry_mat.bind("<KeyRelease>", _limpar_erro, add="+")

    resultado = {"valor": None}

    def confirmar(event=None):
        mat_final = entry_mat.get().strip()
        nome = entry_nome.get().strip()
        if not validar_matricula_comum(mat_final):
            lbl_erro.configure(text="A matrícula deve ter exatamente 6 dígitos.")
            entry_mat.focus_set()
            return "break"
        valido, erro_nome = validar_nome_completo(nome)
        if not valido:
            lbl_erro.configure(text=erro_nome)
            entry_nome.focus_set()
            return "break"
        resultado["valor"] = (nome, mat_final)
        win.destroy()
        return "break"

    entry_mat.bind("<Return>", lambda e: entry_nome.focus())
    entry_nome.bind("<Return>", confirmar)
    win.bind("<Return>", confirmar)
    win.bind("<KP_Enter>", confirmar)

    tk.Button(win, text="Salvar", command=confirmar, bd=0, highlightthickness=0,
              bg="#35383e", fg=fg).grid(row=3, column=0, columnspan=2, pady=(10, 14))

    focus_first_field(entry_nome)
    win.wait_window()
    return resultado["valor"]


def confirmar_data_hora_suspeita(parent: tk.Tk | tk.Toplevel,
                                  anterior: datetime,
                                  novo: datetime) -> bool:
    from datetime import datetime as _dt
    t = TEMAS["default"]
    bg, fg, field = t["bg"], t["fg"], t["field"]
    win = tk.Toplevel(parent)
    win.title("Data/hora suspeita")
    win.configure(bg=bg)
    setup_dialog(win, parent, min_width=380, min_height=160,
                 resizable=(False, False), escape_close=True)

    msg = (
        f"O último registro foi às {anterior.strftime('%d/%m/%Y %H:%M')}\n"
        f"e agora são {novo.strftime('%d/%m/%Y %H:%M')}.\n\n"
        f"Confira o relógio do computador."
    )
    tk.Label(win, text=msg, bg=bg, fg=fg, justify="center").pack(pady=(16, 8))

    resultado = {"proceder": False}

    def ignorar():
        resultado["proceder"] = True
        win.destroy()

    def verificar():
        resultado["proceder"] = False
        win.destroy()

    btn_frame = tk.Frame(win, bg=bg)
    btn_frame.pack(pady=(8, 16))
    tk.Button(btn_frame, text="Ignorar desta vez", command=ignorar,
              bd=0, highlightthickness=0, bg="#35383e", fg=fg,
              padx=15, pady=6).pack(side="left", padx=5)
    tk.Button(btn_frame, text="Verificar relógio", command=verificar,
              bd=0, highlightthickness=0, bg="#35383e", fg=fg,
              padx=15, pady=6).pack(side="left", padx=5)

    win.wait_window()
    return resultado["proceder"]


def dialog_fechar_com_ativos(parent: tk.Tk | tk.Toplevel, ativos: int) -> str:
    """
    Exibe diálogo de confirmação ao tentar fechar a aplicação com alunos no laboratório.
    Retorna:
      - 'registrar_e_sair': registra saída com a hora atual, programa lembrete de órfão e fecha.
      - 'sair_sem_registrar': fecha sem alterar os registros ativos (serão pegos como órfãos no próximo boot).
      - 'cancelar': cancela o fechamento e mantém a aplicação aberta.
    """
    t = TEMAS["default"]
    bg, fg, field = t["bg"], t["fg"], t["field"]
    win = tk.Toplevel(parent)
    win.title("Atenção — Pessoas no Laboratório")
    win.configure(bg=bg)
    setup_dialog(win, parent, min_width=440, min_height=175,
                 resizable=(False, False), escape_close=True)

    resultado = {"opcao": "cancelar"}

    def escolher(opcao):
        resultado["opcao"] = opcao
        win.destroy()

    msg = (
        f"Há {ativos} pessoa(s) ainda dentro do laboratório.\n"
        f"Como deseja proceder ao fechar o sistema?"
    )
    tk.Label(win, text=msg, bg=bg, fg=fg, justify="center", font=("Arial", 10)).pack(pady=(18, 12), padx=20)

    btn_frame = tk.Frame(win, bg=bg)
    btn_frame.pack(pady=(4, 16), padx=20, fill="x")

    btn_reg = tk.Button(
        btn_frame,
        text="Registrar saída dos ativos e sair",
        command=lambda: escolher("registrar_e_sair"),
        bd=0, highlightthickness=0, bg="#2e5b88", fg="#ffffff",
        padx=12, pady=7, font=("Arial", 10, "bold")
    )
    btn_reg.pack(side="top", fill="x", pady=(0, 8))

    row_bottom = tk.Frame(btn_frame, bg=bg)
    row_bottom.pack(side="top", fill="x")

    btn_sem_reg = tk.Button(
        row_bottom,
        text="Fechar sem registrar saída",
        command=lambda: escolher("sair_sem_registrar"),
        bd=0, highlightthickness=0, bg="#35383e", fg=fg,
        padx=10, pady=6, font=("Arial", 9)
    )
    btn_sem_reg.pack(side="left", expand=True, fill="x", padx=(0, 4))

    btn_cancel = tk.Button(
        row_bottom,
        text="Cancelar",
        command=lambda: escolher("cancelar"),
        bd=0, highlightthickness=0, bg="#2a2d32", fg="#aaa",
        padx=10, pady=6, font=("Arial", 9)
    )
    btn_cancel.pack(side="left", expand=True, fill="x", padx=(4, 0))

    win.wait_window()
    return resultado["opcao"]


def popup_sem_matricula(parent: tk.Tk | tk.Toplevel) -> tuple[str, str] | None:
    """Retorna (nome, tipo) ou None se cancelado."""
    from core.services import validar_entrada_nome
    t = TEMAS["default"]
    bg, fg, field, select = t["bg"], t["fg"], t["field"], t["select"]

    win = tk.Toplevel(parent)
    win.title("Entrada sem matrícula")
    win.configure(bg=bg)
    setup_dialog(
        win, parent, min_width=380, min_height=230,
        resizable=(False, False), escape_close=True,
    )

    body = tk.Frame(win, bg=bg)
    body.pack(fill="both", expand=True, padx=20, pady=(16, 6))

    tk.Label(
        body, text="Nome completo:",
        bg=bg, fg=fg, font=("Segoe UI", 10, "bold"), anchor="w",
    ).pack(fill="x", pady=(0, 4))

    vcmd = (win.register(validar_entrada_nome), "%P")
    entry_nome = tk.Entry(
        body, bd=0, highlightthickness=0, bg=field, fg=fg,
        insertbackground=fg, font=("Segoe UI", 10),
        validate="key", validatecommand=vcmd,
    )
    entry_nome.pack(fill="x", ipady=5, pady=(0, 12))

    tk.Label(
        body, text="Vínculo / Tipo:",
        bg=bg, fg=fg, font=("Segoe UI", 10, "bold"), anchor="w",
    ).pack(fill="x", pady=(0, 4))

    var_tipo = tk.StringVar(value="Aluno")
    frame_tipo = tk.Frame(body, bg=bg)
    frame_tipo.pack(fill="x", pady=(0, 6))

    for opcao in ("Aluno", "Servidor"):
        tk.Radiobutton(
            frame_tipo, text=opcao, variable=var_tipo, value=opcao,
            bg=bg, fg=fg, selectcolor=field, activebackground=bg,
            activeforeground=fg, bd=0, highlightthickness=0,
            font=("Segoe UI", 10), cursor="hand2",
        ).pack(side="left", padx=(0, 16))

    lbl_feedback = tk.Label(
        body, text="", bg=bg, fg="#E05A47",
        font=("Segoe UI", 9, "bold"), anchor="w",
    )
    lbl_feedback.pack(fill="x", pady=(2, 0))

    def _limpar_feedback(*_):
        if lbl_feedback.winfo_exists() and lbl_feedback.cget("text"):
            lbl_feedback.configure(text="")

    entry_nome.bind("<KeyRelease>", _limpar_feedback, add="+")

    resultado = {"valor": None}

    def confirmar(event=None):
        from core.services import validar_nome_completo
        nome = entry_nome.get().strip()
        valido, erro_nome = validar_nome_completo(nome)
        if not valido:
            lbl_feedback.configure(text=erro_nome, fg="#E05A47")
            entry_nome.focus_set()
            return "break"
        resultado["valor"] = (nome, var_tipo.get())
        win.destroy()
        return "break"

    entry_nome.bind("<Return>", confirmar)
    win.bind("<Return>", confirmar)
    win.bind("<KP_Enter>", confirmar)

    btn_frame = tk.Frame(win, bg=bg)
    btn_frame.pack(side="bottom", pady=(8, 16))

    btn_cancelar = tk.Button(
        btn_frame, text="Cancelar", command=win.destroy,
        bd=0, highlightthickness=0, bg="#35383e", fg=fg,
        activebackground=select, activeforeground=fg,
        padx=18, pady=6, font=("Segoe UI", 9, "bold"), cursor="hand2",
    )
    btn_cancelar.pack(side="left", padx=6)

    btn_confirmar = tk.Button(
        btn_frame, text="Confirmar", command=confirmar,
        bd=0, highlightthickness=0, bg="#1E4D8C", fg="#FFFFFF",
        activebackground="#2A62AB", activeforeground="#FFFFFF",
        padx=18, pady=6, font=("Segoe UI", 9, "bold"), cursor="hand2",
    )
    btn_confirmar.pack(side="left", padx=6)

    focus_first_field(entry_nome)
    win.wait_window()
    return resultado["valor"]


from tkinter import ttk, messagebox, filedialog
import logging
import queue
import threading
from datetime import datetime
from core.config import VERSAO_ATUAL
from core.database import (
    buscar_registro_por_id, atualizar_registro, buscar_meses,
    buscar_registros_por_mes, buscar_bolsistas, inserir_bolsista,
    deletar_bolsista, buscar_todos_alunos, atualizar_aluno, deletar_aluno,
    get_conn, buscar_export_mes, buscar_export_dia, buscar_export_ontem,
    buscar_export_semana
)
from core.services import (
    BolsistaConflitoError,
    agora, datas_semana_atual, iniciar_turno_bolsista,
    renomear_bolsista, importar_bolsistas_csv,
    postergar_ota_hoje, baixar_e_aplicar_ota, iniciar_aplicacao_ota_async
)

log = logging.getLogger(__name__)


def popup_selecionar_bolsista(parent: tk.Tk | tk.Toplevel, config: dict) -> str | None:
    """Modal compacto para selecionar o bolsista responsável pelo turno atual."""
    bolsistas = buscar_bolsistas()
    if not bolsistas:
        return None

    t = TEMAS["default"]
    bg, fg, field, select = t["bg"], t["fg"], t["field"], t["select"]

    win = tk.Toplevel(parent)
    win.title("Selecionar Bolsista do Turno")
    win.configure(bg=bg)
    setup_dialog(win, parent, min_width=360, min_height=160,
                 resizable=(False, False), escape_close=True)

    win.option_add("*TCombobox*Listbox.Background", field)
    win.option_add("*TCombobox*Listbox.Foreground", fg)
    win.option_add("*TCombobox*Listbox.SelectBackground", select)
    win.option_add("*TCombobox*Listbox.SelectForeground", fg)

    style = ttk.Style(win)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass
    style.configure(
        "Bolsista.TCombobox",
        fieldbackground=field,
        background=field,
        foreground=fg,
        bordercolor=bg,
        lightcolor=bg,
        darkcolor=bg,
        arrowcolor=fg,
        borderwidth=0,
        relief="flat",
        highlightthickness=0,
    )
    style.map(
        "Bolsista.TCombobox",
        fieldbackground=[("readonly", field), ("disabled", bg)],
        background=[("readonly", field), ("active", field)],
        foreground=[("readonly", fg)],
        bordercolor=[("focus", select)],
        lightcolor=[("focus", select)],
        darkcolor=[("focus", select)],
        arrowcolor=[("active", fg)],
    )

    tk.Label(win, text="Selecione o bolsista presente no turno:",
             bg=bg, fg=fg, font=("Segoe UI", 11, "bold")).pack(padx=20, pady=(16, 8))

    ultimo = config.get("ultimo_bolsista")
    default_bol = ultimo if ultimo in bolsistas else bolsistas[0]
    resultado = {"nome": None}

    combo_bol = ttk.Combobox(
        win, values=bolsistas, state="readonly",
        style="Bolsista.TCombobox", font=("Segoe UI", 10), width=30
    )
    combo_bol.set(default_bol)
    combo_bol.pack(padx=20, pady=(0, 16))
    combo_bol.focus_set()

    def confirmar(event=None):
        escolhido = combo_bol.get().strip()
        if escolhido and escolhido in bolsistas:
            iniciar_turno_bolsista(escolhido, config)
            resultado["nome"] = escolhido
            win.destroy()

    bottom = tk.Frame(win, bg=bg)
    bottom.pack(fill="x", padx=20, pady=(0, 16))

    btn_confirm = tk.Button(
        bottom,
        text="Confirmar",
        command=confirmar,
        bd=0,
        highlightthickness=0,
        bg="#1E4D8C",
        fg="#FFFFFF",
        activebackground="#2A62AB",
        activeforeground="#FFFFFF",
        padx=16,
        pady=6,
        font=("Segoe UI", 9, "bold"),
        cursor="hand2",
    )
    btn_confirm.pack(side="left", expand=True, fill="x", padx=(0, 6))

    btn_cancel = tk.Button(
        bottom,
        text="Fechar",
        command=win.destroy,
        bd=0,
        highlightthickness=0,
        bg="#2a2d32",
        fg="#aaa",
        padx=14,
        pady=6,
        font=("Segoe UI", 9),
        cursor="hand2",
    )
    btn_cancel.pack(side="right", padx=(6, 0))

    win.bind("<Return>", confirmar)
    win.bind("<KP_Enter>", confirmar)
    combo_bol.bind("<Return>", confirmar)
    combo_bol.bind("<KP_Enter>", confirmar)
    win.wait_window()
    return resultado["nome"]


def dialog_reinicio_obrigatorio_ota(parent: tk.Tk | tk.Toplevel, versao_nova: str) -> None:
    """Modal bloqueante exibido após aplicação OTA bem-sucedida."""
    t = TEMAS["default"]
    bg, fg = t["bg"], t["fg"]
    top_root = parent.winfo_toplevel()

    win = tk.Toplevel(top_root)
    win.title("Atualização Concluída")
    win.configure(bg=bg)
    setup_dialog(win, top_root, min_width=440, min_height=180,
                 resizable=(False, False), escape_close=False)

    def encerrar():
        try:
            top_root.destroy()
        except Exception:
            os._exit(0)

    win.protocol("WM_DELETE_WINDOW", encerrar)

    msg = (
        f"Atualização para a versão v{versao_nova} concluída com sucesso. "
        f"Feche o LabCTRL e abra-o novamente para carregar a nova versão."
    )
    tk.Label(win, text=msg, bg=bg, fg=fg, wraplength=400, justify="center",
             font=("Segoe UI", 10, "bold")).pack(padx=24, pady=(24, 18))

    btn_close = tk.Button(
        win,
        text="Fechar LabCTRL",
        command=encerrar,
        bd=0,
        highlightthickness=0,
        bg="#2e5b88",
        fg="#ffffff",
        padx=24,
        pady=8,
        font=("Segoe UI", 10, "bold"),
        cursor="hand2",
    )
    btn_close.pack(pady=(0, 20))
    win.bind("<Return>", lambda _: encerrar())
    win.bind("<KP_Enter>", lambda _: encerrar())
    win.wait_window()


def executar_fluxo_ota_ui(
    parent: tk.Tk | tk.Toplevel,
    info_ota: dict,
    config: dict | None = None,
    *,
    base_dir: str | None = None,
    opener=None,
    poll_ms: int = 100,
    on_done=None,
):
    """Exibe progresso do download/aplicação OTA consumindo resultado via queue.Queue na thread Tk."""
    t = TEMAS["default"]
    bg, fg = t["bg"], t["fg"]
    top_root = parent.winfo_toplevel()

    def _top_root_exists() -> bool:
        try:
            return bool(top_root.winfo_exists())
        except (tk.TclError, AttributeError):
            return False

    if not _top_root_exists():
        if on_done is not None:
            try:
                on_done(None)
            except Exception:
                pass
        return None

    versao_nova = info_ota.get("versao_nova", "")
    zipball_url = info_ota.get("zipball_url", "")

    wait_win = tk.Toplevel(top_root)
    wait_win.title("Atualizando LabCTRL")
    wait_win.configure(bg=bg)
    setup_dialog(wait_win, top_root, min_width=380, min_height=140,
                 resizable=(False, False), escape_close=False)
    wait_win.protocol("WM_DELETE_WINDOW", lambda: None)

    tk.Label(
        wait_win,
        text=f"Baixando e aplicando versão v{versao_nova}...\nNão desligue o computador.",
        bg=bg,
        fg=fg,
        justify="center",
        font=("Segoe UI", 10),
    ).pack(padx=24, pady=36)

    state = {"job": None, "cancelled": False, "done": False}
    result_queue = iniciar_aplicacao_ota_async(
        zipball_url,
        base_dir=base_dir,
        opener=opener,
        versao_nova=versao_nova,
    )

    def _on_root_destroy(event=None):
        if event is not None and getattr(event, "widget", None) is not top_root:
            return
        if state["done"]:
            return
        state["cancelled"] = True
        job_id = state.get("job")
        if job_id:
            try:
                top_root.after_cancel(job_id)
            except (tk.TclError, ValueError, AttributeError):
                pass
            state["job"] = None

    try:
        top_root.bind("<Destroy>", _on_root_destroy, add="+")
    except (tk.TclError, AttributeError):
        pass

    def _safe_destroy_wait_win():
        try:
            if wait_win.winfo_exists():
                wait_win.destroy()
        except (tk.TclError, AttributeError):
            pass

    def _finish(res: dict):
        state["done"] = True
        state["job"] = None
        if state["cancelled"] or not _top_root_exists():
            return
        _safe_destroy_wait_win()
        if not _top_root_exists():
            return

        if res.get("ok") is True and res.get("status") == "applied":
            dialog_reinicio_obrigatorio_ota(top_root, versao_nova)
        elif (
            res.get("status") == "rollback_incomplete"
            or (res.get("rollback_executed") and res.get("rollback_ok") is False)
        ):
            msg = str(res.get("erro") or "Recuperação automática incompleta após falha OTA.")
            orient = str(res.get("orientacao") or "").strip()
            if orient and orient not in msg:
                msg = f"{msg}\n\n{orient}"
            messagebox.showerror(
                "Recuperação Incompleta na Atualização",
                msg,
                parent=top_root,
            )
        else:
            msg = str(res.get("erro") or "Falha desconhecida ao aplicar a atualização.")
            messagebox.showerror("Falha na Atualização", msg, parent=top_root)

        if on_done is not None:
            try:
                on_done(res)
            except Exception:
                pass

    def _poll():
        state["job"] = None
        if state["cancelled"] or state["done"] or not _top_root_exists():
            return
        try:
            res = result_queue.get_nowait()
        except queue.Empty:
            if not state["cancelled"] and _top_root_exists():
                state["job"] = top_root.after(poll_ms, _poll)
            return
        _finish(res)

    state["job"] = top_root.after(poll_ms, _poll)
    return {"queue": result_queue, "wait_win": wait_win, "state": state}


def dialog_atualizacao_disponivel(parent: tk.Tk | tk.Toplevel, info_ota: dict, config: dict,
                                  on_confirm_update=None) -> bool:
    """Exibe aviso de nova versão OTA com opções 'Atualizar agora' e 'Agora não'."""
    if not info_ota or not info_ota.get("disponivel"):
        return False
    t = TEMAS["default"]
    bg, fg, field = t["bg"], t["fg"], t["field"]
    top_root = parent.winfo_toplevel()
    versao_nova = info_ota.get("versao_nova", "")

    win = tk.Toplevel(top_root)
    win.title("Atualização Disponível")
    win.configure(bg=bg)
    setup_dialog(win, top_root, min_width=420, min_height=180,
                 resizable=(False, False), escape_close=True)

    tk.Label(
        win,
        text=f"Nova versão disponível: v{versao_nova} (atual: v{VERSAO_ATUAL})",
        bg=bg,
        fg=fg,
        font=("Segoe UI", 11, "bold"),
    ).pack(padx=20, pady=(20, 8))

    tk.Label(
        win,
        text="Deseja baixar e aplicar a atualização agora?\nOs dados locais e configurações serão preservados.",
        bg=bg,
        fg="#B5BAC1",
        justify="center",
        font=("Segoe UI", 9),
    ).pack(padx=20, pady=(0, 16))

    resultado = {"atualizar": False}

    def atualizar_agora():
        resultado["atualizar"] = True
        win.destroy()

    def agora_nao():
        postergar_ota_hoje(config)
        win.destroy()

    btn_frame = tk.Frame(win, bg=bg)
    btn_frame.pack(pady=(0, 18))

    tk.Button(
        btn_frame,
        text="Atualizar agora",
        command=atualizar_agora,
        bd=0,
        highlightthickness=0,
        bg="#2e5b88",
        fg="#ffffff",
        padx=18,
        pady=7,
        font=("Segoe UI", 10, "bold"),
        cursor="hand2",
    ).pack(side="left", padx=6)

    tk.Button(
        btn_frame,
        text="Agora não",
        command=agora_nao,
        bd=0,
        highlightthickness=0,
        bg=field,
        fg=fg,
        padx=18,
        pady=7,
        font=("Segoe UI", 10),
        cursor="hand2",
    ).pack(side="left", padx=6)

    win.wait_window()
    if resultado["atualizar"]:
        if on_confirm_update:
            on_confirm_update()
        else:
            executar_fluxo_ota_ui(top_root, info_ota, config)
    return resultado["atualizar"]

def gerar_csv(dados: list[tuple]) -> str:
    """Gera CSV com cabeçalho e dados na ordem exigida."""
    linhas = ["Data,Horário Entrada,Horário Saída,Nome,Matrícula,Máquina (Nº),Nome do bolsista presente"]
    for data, entrada, saida, nome, mat, maquina, bolsista in dados:
        mat_fmt = "" if not mat or mat == "SERVIDOR" else mat
        maq_exib = "ML" if str(maquina).startswith("ML-") else maquina
        linhas.append(f"{data},{entrada},{saida or ''},{nome},{mat_fmt},{maq_exib or ''},{bolsista or ''}")
    return "\n".join(linhas)

def copiar_periodo(parent, periodo: str, mes_ativo: str):
    if periodo == "Hoje":
        dados = buscar_export_dia(agora().strftime("%d/%m/%Y"))
    elif periodo == "Ontem":
        dados, _ = buscar_export_ontem()
    elif periodo == "Semana":
        dados = buscar_export_semana(datas_semana_atual())
    elif periodo == "Mês":
        dados = buscar_export_mes(mes_ativo)
    else:
        return
    if dados:
        # Copiar dados na mesma ordem do CSV (sem cabeçalho)
        linhas = []
        for data, entrada, saida, nome, matricula, maquina, bolsista in dados:
            mat_fmt = "" if not matricula or matricula == "SERVIDOR" else matricula
            maq_exib = "ML" if str(maquina).startswith("ML-") else maquina
            linhas.append(f"{data}\t{entrada}\t{saida or ''}\t{nome}\t{mat_fmt}\t{maq_exib or ''}\t{bolsista or ''}")
        texto = "\n".join(linhas)
        parent.clipboard_clear()
        parent.clipboard_append(texto)
        mostrar_toast(parent, "Copiado para a área de transferência!")



# ── Janelas auxiliares ────────────────────



def visualizar_db(parent):
    t = TEMAS["default"]
    bg, fg, field, select = t["bg"], t["fg"], t["field"], t["select"]
    win = tk.Toplevel(parent)
    win.title("Banco de Dados")
    win.configure(bg=bg)
    setup_dialog(win, parent, min_width=700, min_height=500, resizable=(True, True), escape_close=True)

    # ── Apply clam styles once ───────────────────────────────────
    style_db = ttk.Style()
    style_db.theme_use("clam")
    style_db.configure("Treeview", background=field, foreground=fg,
                       fieldbackground=field, bordercolor=bg,
                       lightcolor=bg, darkcolor=bg,
                       borderwidth=0, relief="flat", highlightthickness=0)
    style_db.map("Treeview",
                background=[("selected", select)],
                foreground=[("selected", fg)])
    style_db.configure("Treeview.Heading", background=bg, foreground=fg,
                       bordercolor=bg, lightcolor=bg, darkcolor=bg,
                       borderwidth=0, highlightthickness=0, relief="flat")
    style_db.map("Treeview.Heading", background=[("active", bg)])
    style_db.configure("Vertical.TScrollbar",
                       background=field, troughcolor=bg, arrowcolor=fg,
                       bordercolor=bg, lightcolor=bg, darkcolor=bg,
                       borderwidth=0, relief="flat", highlightthickness=0)
    style_db.configure("TCombobox",
                       fieldbackground=field, background=field, foreground=fg,
                       bordercolor=bg, lightcolor=bg, darkcolor=bg, arrowcolor=fg,
                       borderwidth=0, relief="flat", highlightthickness=0)
    style_db.map("TCombobox",
                fieldbackground=[("readonly", field)],
                background=[("readonly", field)],
                foreground=[("readonly", fg)])

    # ── TOP: Dashboard cards ─────────────────────────────────────
    dash_frame = tk.Frame(win, bg=bg)
    dash_frame.pack(fill="x", padx=10, pady=(10, 10))

    var_visitas = tk.StringVar(value="-")
    var_pessoas = tk.StringVar(value="-")
    var_tempo   = tk.StringVar(value="-")
    var_media   = tk.StringVar(value="-")

    muted = "#888888"
    for titulo, var in [
        ("Total de Visitas",   var_visitas),
        ("Pessoas Únicas",     var_pessoas),
        ("Média de Visitas/Dia", var_tempo),
        ("Permanência Média",  var_media),
    ]:
        card = tk.Frame(dash_frame, bg=bg)
        card.pack(side="left", expand=True)
        tk.Label(card, text=titulo, font=("Arial", 9), fg=muted, bg=bg).pack()
        tk.Label(card, textvariable=var, font=("Arial", 14, "bold"), fg=fg, bg=bg).pack()

    # ── MIDDLE: Controls (Year + Month Comboboxes + Search) ────────
    control_frame = tk.Frame(win, bg=bg)
    control_frame.pack(fill="x", padx=10, pady=(0, 8))

    meses_raw = buscar_meses()  # ["09/2026", "08/2026", ...]

    # Group months by year: {"2026": ["09", "08", ...], ...}
    from collections import OrderedDict
    anos_map = OrderedDict()
    for m in meses_raw:
        mm, yyyy = m.split("/")
        anos_map.setdefault(yyyy, []).append(mm)
    anos = list(anos_map.keys())

    # Year combobox
    tk.Label(control_frame, text="Ano:", bg=bg, fg=fg, font=("Segoe UI", 9)).pack(side="left", padx=(0, 4))
    var_ano = tk.StringVar(value=anos[0] if anos else "")
    combo_ano = ttk.Combobox(control_frame, textvariable=var_ano,
                              values=anos, width=6, state="readonly")
    combo_ano.pack(side="left")

    # Month combobox (dependent on year)
    tk.Label(control_frame, text="Mês:", bg=bg, fg=fg, font=("Segoe UI", 9)).pack(side="left", padx=(10, 4))
    var_mes_nome = tk.StringVar()
    combo_mes_nome = ttk.Combobox(control_frame, textvariable=var_mes_nome,
                                   width=12, state="readonly")
    combo_mes_nome.pack(side="left")

    def _repopular_meses(*_):
        """Repopulate month combobox when year changes, then refresh."""
        y = var_ano.get()
        month_nums = anos_map.get(y, [])
        month_names = [NOMES_MESES[n] for n in month_nums]
        combo_mes_nome["values"] = month_names
        if month_names:
            combo_mes_nome.set(month_names[0])
        atualizar_tela()

    combo_ano.bind("<<ComboboxSelected>>", _repopular_meses)

    var_busca = tk.StringVar()
    tk.Entry(control_frame, textvariable=var_busca, width=28, bd=0, highlightthickness=0,
             bg=field, fg=fg, insertbackground=fg).pack(side="right", padx=(0, 4), ipady=2)
    tk.Label(control_frame, text="Buscar:", bg=bg, fg=fg, font=("Segoe UI", 9)).pack(side="right", padx=(8, 4))

    # ── BOTTOM: Single Treeview ──────────────────────────────────
    tree_frame = tk.Frame(win, bg=bg)
    tree_frame.pack(fill="both", expand=True, padx=6, pady=(0, 6))

    cols = ("Nome", "Matrícula", "Data", "Entrada", "Saída", "Máquina", "Bolsista")
    tree = ttk.Treeview(tree_frame, columns=cols, show="headings")
    col_widths = {"Nome": 160, "Matrícula": 90, "Data": 90, "Entrada": 70,
                  "Saída": 70, "Máquina": 70, "Bolsista": 120}

    sort_state: dict[str, tuple[str, bool] | None] = {"current": None}

    def _minutos_entrada(val: str) -> int:
        s = str(val or "").strip()
        if ":" in s:
            partes = s.split(":")
            if len(partes) >= 2:
                try:
                    return int(partes[0]) * 60 + int(partes[1])
                except ValueError:
                    pass
        return -1

    def _data_int(val: str) -> int:
        s = str(val or "").strip()
        if "/" in s:
            partes = s.split("/")
            if len(partes) == 3:
                try:
                    d, m, y = int(partes[0]), int(partes[1]), int(partes[2])
                    return y * 10000 + m * 100 + d
                except ValueError:
                    pass
        return 0

    def _sort_key_for_item(col_name: str, reverse: bool, vals: list | tuple):
        idx = cols.index(col_name)
        if col_name == "Data":
            prim = _data_int(vals[2])
        elif col_name in ("Entrada", "Saída"):
            prim = _minutos_entrada(vals[idx])
        else:
            prim = str(vals[idx] or "").strip().lower()

        ent = _minutos_entrada(vals[3])
        dt = _data_int(vals[2])

        if col_name == "Data":
            # Mesma data: ordenação secundária pela hora de entrada decrescente
            sec = ent if reverse else -ent
            return (prim, sec)
        elif col_name == "Entrada":
            # Mesma hora de entrada: ordenação secundária por data decrescente
            sec = dt if reverse else -dt
            return (prim, sec)
        else:
            # Demais colunas: ordenação secundária por data decrescente e entrada decrescente
            sec1 = dt if reverse else -dt
            sec2 = ent if reverse else -ent
            return (prim, sec1, sec2)

    def _aplicar_ordenacao(col_name: str, reverse: bool):
        items = [(tree.item(i)["values"], i) for i in tree.get_children()]
        items.sort(
            key=lambda x: _sort_key_for_item(col_name, reverse, x[0]),
            reverse=reverse,
        )
        for order, (_, item) in enumerate(items):
            tree.move(item, "", order)
        for c in cols:
            arrow = (" ↓" if reverse else " ↑") if c == col_name else ""
            tree.heading(c, text=c + arrow, command=lambda cc=c: _ordenar(cc))

    def _ordenar(col_name: str):
        reverse = False
        estado = sort_state.get("current")
        if estado and estado[0] == col_name:
            reverse = not estado[1]
        sort_state["current"] = (col_name, reverse)
        _aplicar_ordenacao(col_name, reverse)

    for col in cols:
        tree.heading(col, text=col, command=lambda c=col: _ordenar(c))
        tree.column(col, width=col_widths.get(col, 80), anchor="center")
    tree.column("Nome", anchor="w")

    vsb = ttk.Scrollbar(tree_frame, orient="vertical", command=tree.yview)
    tree.configure(yscrollcommand=vsb.set)
    vsb.pack(side="right", fill="y")
    tree.pack(fill="both", expand=True)

    # ── Lazy Load month data on demand with cache ────────────────
    todos: dict[str, list[tuple]] = {}

    def _carregar_mes(mes: str) -> list[tuple]:
        if mes not in todos:
            dados = buscar_registros_por_mes(mes)
            linhas = []
            for r in dados:
                _, nome, matricula, data, entrada, saida, maquina, bolsista, _ = r
                if not matricula:
                    mat_exib = ""
                elif matricula == "SERVIDOR" or matricula.startswith("SRV-"):
                    mat_exib = "Servidor"
                else:
                    mat_exib = matricula
                maq_exib = "ML" if str(maquina).startswith("ML-") else maquina
                row = (nome, mat_exib, data, entrada, saida or "", maq_exib or "-", bolsista or "")
                linhas.append(row)
            linhas.sort(
                key=lambda r: (_data_int(r[2]), _minutos_entrada(r[3])),
                reverse=True,
            )
            todos[mes] = linhas
        return todos[mes]

    # ── Helpers ──────────────────────────────────────────────────
    def _fmt_mins(total_mins: int) -> str:
        return f"{total_mins // 60}h {total_mins % 60:02d}m"

    # ── Unified update function ──────────────────────────────────
    def atualizar_tela(*_):
        ano = var_ano.get()
        mes_nome = var_mes_nome.get()
        mes_num = NOMES_MESES_REV.get(mes_nome, "")
        mes_atual = f"{mes_num}/{ano}" if mes_num and ano else ""
        if not mes_atual or mes_atual not in meses_raw:
            return
        rows = _carregar_mes(mes_atual)
        termo = var_busca.get().lower()

        # Populate treeview (filtered)
        tree.delete(*tree.get_children())
        for row in rows:
            if not termo or termo in row[0].lower() or termo in str(row[1]).lower():
                tree.insert("", "end", values=row)

        if sort_state["current"] is not None:
            _aplicar_ordenacao(*sort_state["current"])

        # Calculate stats from full (unfiltered) month data
        visitas = len(rows)
        pessoas = len({row[1] if row[1] else row[0] for row in rows})

        total_mins = 0
        valid_exits = 0
        for row in rows:
            entrada_str = row[3]
            saida_str   = row[4]
            if not saida_str or not entrada_str:
                continue
            try:
                ent = datetime.strptime(entrada_str.strip(), "%H:%M")
                sai = datetime.strptime(saida_str.strip(),   "%H:%M")
                delta = int((sai - ent).total_seconds() // 60)
                if delta > 0:
                    total_mins  += delta
                    valid_exits += 1
            except ValueError:
                pass

        media_mins = (total_mins // valid_exits) if valid_exits else 0

        var_visitas.set(str(visitas))
        var_pessoas.set(str(pessoas))
        
        dias_distintos = len({row[2] for row in rows if row[2]})
        if dias_distintos > 0:
            media = visitas / dias_distintos
            var_tempo.set(f"{media:.1f}".replace(".", ","))
        else:
            var_tempo.set("-")
            
        var_media.set(_fmt_mins(media_mins) if valid_exits else "-")

    combo_mes_nome.bind("<<ComboboxSelected>>", atualizar_tela)
    var_busca.trace_add("write", atualizar_tela)
    _repopular_meses()  # Initial population + first render




def abrir_bolsistas(parent, on_success_callback=None, config=None):
    t = TEMAS["default"]
    bg, fg, field = t["bg"], t["fg"], t["field"]
    select_btn = "#35383e"
    win = tk.Toplevel(parent)
    win.title("Bolsistas")
    win.configure(bg=bg)
    setup_dialog(win, parent, min_width=450, min_height=350, resizable=(True, True), escape_close=True)

    # ── Treeview ────────────────────────────────────────────────
    tree_frame = tk.Frame(win, bg=bg)
    tree_frame.pack(fill="both", expand=True, padx=10, pady=(10, 5))

    style_bolsistas = ttk.Style()
    style_bolsistas.theme_use("clam")
    style_bolsistas.configure("Treeview", background=field, foreground=fg,
                              fieldbackground=field, bordercolor=bg,
                              lightcolor=bg, darkcolor=bg,
                              borderwidth=0, relief="flat", highlightthickness=0)
    style_bolsistas.map("Treeview",
                        background=[("selected", select_btn)],
                        foreground=[("selected", fg)])
    style_bolsistas.configure("Treeview.Heading", background=bg, foreground=fg,
                              bordercolor=bg, lightcolor=bg, darkcolor=bg,
                              borderwidth=0, highlightthickness=0, relief="flat")
    style_bolsistas.map("Treeview.Heading", background=[("active", bg)])
    style_bolsistas.configure("Vertical.TScrollbar",
                              background=field, troughcolor=bg, arrowcolor=fg,
                              bordercolor=bg, lightcolor=bg, darkcolor=bg,
                              borderwidth=0, relief="flat", highlightthickness=0)

    tree = ttk.Treeview(tree_frame, columns=("Nome",), show="headings", selectmode="browse")
    tree.heading("Nome", text="Nome do Bolsista")
    tree.column("Nome", anchor="w")

    vsb = ttk.Scrollbar(tree_frame, orient="vertical", command=tree.yview)
    tree.configure(yscrollcommand=vsb.set)
    vsb.pack(side="right", fill="y")
    tree.pack(fill="both", expand=True)

    # btn_importar is defined below; recarregar references it via closure
    _btn_importar_ref = []

    def recarregar():
        tree.delete(*tree.get_children())
        lista = buscar_bolsistas()
        for b in lista:
            tree.insert("", "end", values=(b,), tags=(b,))
        # Show Import button only when list is empty
        if _btn_importar_ref:
            if len(lista) == 0:
                _btn_importar_ref[0].pack(side="left", padx=5)
            else:
                _btn_importar_ref[0].pack_forget()

    recarregar()

    # ── Actions ──────────────────────────────────────────────────
    def adicionar():
        nome = pedir_input(win, "Adicionar", "Nome:")
        if nome:
            inserir_bolsista(nome)
            recarregar()
            if on_success_callback:
                on_success_callback()

    def editar():
        sel = tree.selection()
        if not sel:
            messagebox.showinfo("Editar", "Selecione um bolsista primeiro.", parent=win)
            return
        nome_atual = str(tree.item(sel[0])["values"][0])
        novo_nome = pedir_input(win, "Editar", "Nome:", valor_inicial=nome_atual)
        if not novo_nome or novo_nome == nome_atual:
            return
        try:
            res = renomear_bolsista(nome_atual, novo_nome, config=config)
        except BolsistaConflitoError as e:
            messagebox.showwarning("Editar", str(e), parent=win)
            return
        except Exception as e:
            messagebox.showerror("Erro", f"Falha ao renomear bolsista: {e}", parent=win)
            return
        recarregar()
        if on_success_callback:
            on_success_callback()
        if res.get("config_persist_error"):
            messagebox.showwarning(
                "Editar",
                f"Bolsista renomeado para '{res['novo_nome']}', mas não foi possível atualizar o turno ativo em config.json: {res['config_persist_error']}",
                parent=win,
            )

    def remover():
        sel = tree.selection()
        if not sel:
            messagebox.showinfo("Remover", "Selecione um bolsista primeiro.", parent=win)
            return
        nome = tree.item(sel[0])["values"][0]
        if messagebox.askyesno("Remover", f"Remover '{nome}'?", parent=win):
            deletar_bolsista(nome)
            recarregar()
            if on_success_callback:
                on_success_callback()

    def importar_csv():
        path = filedialog.askopenfilename(
            parent=win,
            title="Importar lista de bolsistas",
            filetypes=[("CSV files", "*.csv"), ("Text files", "*.txt"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            res = importar_bolsistas_csv(path)
        except Exception as e:
            messagebox.showerror("Erro", f"Falha ao importar: {e}", parent=win)
            return
        recarregar()
        if on_success_callback:
            on_success_callback()
        inseridos = res["inseridos"]
        ignorados = res["ignorados"]
        msg = f"{inseridos} bolsista(s) importado(s)."
        if ignorados > 0:
            msg += f" ({ignorados} duplicado(s) ignorado(s).)"
        messagebox.showinfo("Importar", msg, parent=win)

    # ── Buttons ───────────────────────────────────────────────────
    btn_frame = tk.Frame(win, bg=bg)
    btn_frame.pack(pady=(5, 10))
    for label, cmd in [("Adicionar", adicionar), ("Editar", editar), ("Remover", remover)]:
        tk.Button(btn_frame, text=label, command=cmd, bd=0, highlightthickness=0,
                  bg=select_btn, fg=fg, padx=10, pady=4).pack(side="left", padx=5)

    btn_importar = tk.Button(btn_frame, text="Importar CSV", command=importar_csv,
                             bd=0, highlightthickness=0, bg=select_btn, fg=fg, padx=10, pady=4)
    _btn_importar_ref.append(btn_importar)
    # Trigger visibility check now that btn_importar is registered
    recarregar()

    tree.bind("<Double-1>", lambda _: editar())


def abrir_alunos(parent, on_success_callback=None):
    t = TEMAS["default"]
    bg, fg, field = t["bg"], t["fg"], t["field"]
    select_btn = "#35383e"
    win = tk.Toplevel(parent)
    win.title("Alunos e Servidores")
    win.configure(bg=bg)
    setup_dialog(win, parent, min_width=500, min_height=350, resizable=(True, True), escape_close=True)

    # Search frame
    search_frame = tk.Frame(win, bg=bg)
    search_frame.pack(fill="x", padx=5, pady=(5, 0))
    tk.Label(search_frame, text="Filtrar (nome ou matrícula):", bg=bg, fg=fg).pack(side="left")
    filtro_var = tk.StringVar()
    filtro_var.trace_add("write", lambda *_: recarregar())
    filtro_entry = tk.Entry(search_frame, textvariable=filtro_var, bd=0, highlightthickness=0,
                            bg=field, fg=fg)
    filtro_entry.pack(side="left", fill="x", expand=True, padx=(5, 0))
    filtro_entry.focus()

    cols = ("Matrícula / ID", "Nome", "Tipo")
    tree = ttk.Treeview(win, columns=cols, show="headings", selectmode="browse")
    style_alunos = ttk.Style()
    style_alunos.theme_use("clam")
    style_alunos.configure("Treeview", background=field, foreground=fg,
                           fieldbackground=field, bordercolor=bg,
                           lightcolor=bg, darkcolor=bg,
                           borderwidth=0, relief="flat", highlightthickness=0)
    style_alunos.map("Treeview",
                    background=[("selected", select_btn)],
                    foreground=[("selected", fg)])
    style_alunos.configure("Treeview.Heading", background=bg, foreground=fg,
                           bordercolor=bg, lightcolor=bg, darkcolor=bg,
                           borderwidth=0, highlightthickness=0, relief="flat")
    style_alunos.map("Treeview.Heading", background=[("active", bg)])
    style_alunos.configure("Vertical.TScrollbar",
                           background=field, troughcolor=bg, arrowcolor=fg,
                           bordercolor=bg, lightcolor=bg, darkcolor=bg,
                           borderwidth=0, relief="flat", highlightthickness=0)
    for col in cols:
        tree.heading(col, text=col)
    tree.column("Matrícula / ID", width=160)
    tree.column("Nome",           width=260)
    tree.column("Tipo",           width=80)
    tree.pack(fill="both", expand=True, padx=5, pady=5)

    def recarregar():
        tree.delete(*tree.get_children())
        filtro = filtro_var.get().lower()
        for mat, nome, tipo in buscar_todos_alunos():
            if filtro in mat.lower() or filtro in nome.lower():
                tree.insert("", "end", values=(mat, nome, tipo), tags=(mat,))

    recarregar()

    def editar():
        sel = tree.selection()
        if not sel:
            return
        matricula = tree.item(sel)["tags"][0]
        novo_nome = pedir_input(win, f"Editar — {matricula}", "Novo nome:")
        if novo_nome:
            atualizar_aluno(matricula, novo_nome)
            recarregar()
            if on_success_callback: on_success_callback()

    def remover():
        sel = tree.selection()
        if not sel:
            return
        matricula, nome, _ = tree.item(sel)["values"]
        if messagebox.askyesno("Confirmar",
                f"Remover {nome}?\n(registros associados não serão apagados)",
                parent=win):
            deletar_aluno(matricula)
            recarregar()
            if on_success_callback: on_success_callback()

    btn_frame = tk.Frame(win, bg=bg)
    btn_frame.pack(pady=(0, 8))
    tk.Button(btn_frame, text="Editar nome", command=editar, bd=0, highlightthickness=0,
              bg=select_btn, fg=fg).pack(side="left", padx=5)
    tk.Button(btn_frame, text="Remover",     command=remover, bd=0, highlightthickness=0,
              bg=select_btn, fg=fg).pack(side="left", padx=5)


def abrir_form_edicao(parent, rid: int, on_success_callback=None):
    reg = buscar_registro_por_id(rid)
    if not reg:
        return
    _, nome, _, data, entrada, saida, maquina, _, _ = reg

    t = TEMAS["default"]
    bg, fg, field = t["bg"], t["fg"], t["field"]
    win = tk.Toplevel(parent)
    win.title(f"Editar — {nome}")
    win.configure(bg=bg)
    setup_dialog(win, parent, min_width=350, min_height=180, resizable=(False, False), escape_close=True)

    campos = {}
    ordem_campos = []  # Track field order for keyboard navigation

    defs   = [
        ("Nome",                  nome),
        ("Data (DD/MM/AAAA)",   data),
        ("Entrada (HH:MM)",     entrada),
        ("Saída (HH:MM)",       saida or ""),
        ("Máquina",             "ML" if str(maquina).startswith("ML-") else (maquina or "")),
    ]
    from core.services import formatar_maquina_edicao, validar_entrada_nome, validar_nome_completo
    vcmd_nome = (win.register(validar_entrada_nome), "%P")
    lbl_nome_err = None
    row_idx = 0
    for label, valor in defs:
        tk.Label(win, text=label, bg=bg, fg=fg).grid(row=row_idx, column=0, sticky="w", padx=10, pady=4)
        e = tk.Entry(win, width=20, bd=0, highlightthickness=0, bg=field, fg=fg)
        e.insert(0, valor)
        if label == "Nome":
            e.configure(validate="key", validatecommand=vcmd_nome)
        e.grid(row=row_idx, column=1, padx=10, pady=4)
        campos[label] = e
        ordem_campos.append(e)
        row_idx += 1
        if label == "Nome":
            # Linha dedicada sem Entry para preservar compatibilidade com busca por row no grid.
            lbl_nome_err = tk.Label(win, text="", bg=bg, fg="#E05A47",
                                    font=("Segoe UI", 9, "bold"), anchor="w")
            lbl_nome_err.grid(row=row_idx, column=1, sticky="w", padx=10, pady=(0, 2))
            row_idx += 1

    def _limpar_erro_nome(*_):
        if lbl_nome_err is not None and lbl_nome_err.winfo_exists() and lbl_nome_err.cget("text"):
            lbl_nome_err.configure(text="")

    campos["Nome"].bind("<KeyRelease>", _limpar_erro_nome, add="+")

    def format_hora_on_save(valor):
        """Format hora on save/focus-out: accepts 1-4 digits or HH:MM."""
        if not valor:
            return valor
        nums = "".join(c for c in valor if c.isdigit())
        if len(nums) == 4:
            return f"{nums[:2]}:{nums[2:]}"
        elif len(nums) == 3:
            return f"0{nums[:1]}:{nums[1:]}"
        elif len(nums) == 2:
            return f"{nums}:00"  # 99 -> 99:00
        elif len(nums) == 1:
            return f"0{nums}:00"  # 9 -> 09:00
        return valor

    def format_maquina_on_save(valor):
        """Format machine identifier preserving ML and ML-X slots."""
        return formatar_maquina_edicao(valor)

    def focus_proximo(event):
        atual = ordem_campos.index(event.widget)
        proximo = (atual + 1) % len(ordem_campos)
        ordem_campos[proximo].focus()
        return "break"

    def focus_anterior(event):
        atual = ordem_campos.index(event.widget)
        anterior = (atual - 1) % len(ordem_campos)
        ordem_campos[anterior].focus()
        return "break"

    selection_on_focus = {}

    def on_focus_in(event):
        """Select all on focus for hora fields, remember for backspace."""
        widget = event.widget
        if label := next((l for l, c in campos.items() if c == widget), None):
            if label in ("Entrada (HH:MM)", "Saída (HH:MM)"):
                widget.select_from(0)
                widget.select_to(tk.END)
                selection_on_focus[widget] = True

    def on_click_move(event):
        """User clicked/moved - next backspace should delete char, not all."""
        widget = event.widget
        if label := next((l for l, c in campos.items() if c == widget), None):
            if label in ("Entrada (HH:MM)", "Saída (HH:MM)"):
                selection_on_focus.pop(widget, None)

    def clear_hora_on_backspace(event):
        """Clear hour field: if selection exists (from focus), clear all; else normal delete."""
        widget = event.widget
        if label := next((l for l, c in campos.items() if c == widget), None):
            if label in ("Entrada (HH:MM)", "Saída (HH:MM)"):
                if selection_on_focus.get(widget):
                    # Selection from focus - clear all
                    widget.delete(0, tk.END)
                    selection_on_focus.pop(widget)
                    return "break"
                # Normal backspace behavior

    for campo in ordem_campos:
        campo.bind("<Tab>", focus_proximo)
        campo.bind("<Shift-Tab>", focus_anterior)
        campo.bind("<Down>", focus_proximo)
        campo.bind("<Up>", focus_anterior)
        if campo in (campos.get("Entrada (HH:MM)"), campos.get("Saída (HH:MM)")):
            campo.bind("<FocusIn>", on_focus_in)
            campo.bind("<Button-1>", on_click_move)
            campo.bind("<ButtonRelease-1>", on_click_move)
            campo.bind("<KeyRelease>", on_click_move)
            campo.bind("<BackSpace>", clear_hora_on_backspace)

    format_jobs: list[str] = []

    def _cancel_format_jobs(event=None):
        if event is not None and event.widget is not win:
            return
        for jid in list(format_jobs):
            try:
                win.after_cancel(jid)
            except (tk.TclError, ValueError):
                pass
        format_jobs.clear()

    win.bind("<Destroy>", _cancel_format_jobs, add="+")

    def format_fields_on_focus_out(event):
        """Format hora and maquina fields when they lose focus."""
        widget = event.widget
        valor = widget.get().strip()
        if not valor:
            return
        # Use after to ensure the widget has lost focus
        def aplicar_formatacao():
            try:
                if not win.winfo_exists() or not widget.winfo_exists() or not widget.winfo_ismapped():
                    return
                if widget == campos["Entrada (HH:MM)"]:
                    widget.delete(0, tk.END)
                    widget.insert(0, format_hora_on_save(valor))
                elif widget == campos["Saída (HH:MM)"]:
                    widget.delete(0, tk.END)
                    widget.insert(0, format_hora_on_save(valor))
                elif widget == campos["Máquina"]:
                    widget.delete(0, tk.END)
                    widget.insert(0, format_maquina_on_save(valor))
            except tk.TclError:
                return
        if win.winfo_exists():
            format_jobs.append(win.after(10, aplicar_formatacao))

    # Bind focus-out formatting
    for label in ["Entrada (HH:MM)", "Saída (HH:MM)", "Máquina"]:
        campos[label].bind("<FocusOut>", format_fields_on_focus_out)

    def salvar():
        if not win.winfo_exists():
            return
        from core.services import normalizar_data_br

        # Get values and apply formatting
        raw_data     = campos["Data (DD/MM/AAAA)"].get().strip()
        nova_entrada = format_hora_on_save(campos["Entrada (HH:MM)"].get().strip())
        nova_saida   = format_hora_on_save(campos["Saída (HH:MM)"].get().strip()) if campos["Saída (HH:MM)"].get().strip() else ""
        nova_maquina = format_maquina_on_save(campos["Máquina"].get().strip())
        
        # Preserve original ML-X if the user left it as "ML"
        if nova_maquina == "ML" and str(maquina).startswith("ML-"):
            nova_maquina = maquina

        # Update fields with formatted values
        campos["Entrada (HH:MM)"].delete(0, tk.END)
        campos["Entrada (HH:MM)"].insert(0, nova_entrada)
        if nova_saida:
            campos["Saída (HH:MM)"].delete(0, tk.END)
            campos["Saída (HH:MM)"].insert(0, nova_saida)
        if nova_maquina:
            campos["Máquina"].delete(0, tk.END)
            campos["Máquina"].insert(0, nova_maquina)

        try:
            nova_data = normalizar_data_br(raw_data)
            dt_entrada = datetime.strptime(nova_entrada, "%H:%M")
            if nova_saida:
                dt_saida = datetime.strptime(nova_saida, "%H:%M")
                if dt_saida <= dt_entrada:
                    messagebox.showerror("Horário inválido",
                        "A saída deve ser posterior à entrada.", parent=win)
                    return
        except ValueError:
            messagebox.showerror("Formato inválido",
                "Use DD/MM/AAAA para data e HH:MM para horários.", parent=win)
            return

        campos["Data (DD/MM/AAAA)"].delete(0, tk.END)
        campos["Data (DD/MM/AAAA)"].insert(0, nova_data)
        novo_nome = campos["Nome"].get().strip()
        valido_nome, erro_nome = validar_nome_completo(novo_nome)
        if not valido_nome:
            if lbl_nome_err is not None and lbl_nome_err.winfo_exists():
                lbl_nome_err.configure(text=erro_nome)
            campos["Nome"].focus_set()
            return
        _limpar_erro_nome()
        from core import services as _services
        try:
            undo_payload = {
                "tipo": "edicao",
                "nome": nome,
                "antes": {
                    "id": rid, "data": data, "entrada": entrada,
                    "saida": saida, "maquina": maquina, "nome": nome,
                    "matricula": reg[2], "status": reg[8],
                },
            }
            _services.atualizar_registro_servico(rid, novo_nome, nova_data, nova_entrada, nova_saida, nova_maquina)
            if reg[2] and novo_nome != nome:
                atualizar_aluno(reg[2], novo_nome)  # reg[2] is matricula
            status_msg = f"Registro de {novo_nome} atualizado."
        except _services.ReaberturaBloqueadaError as e:
            messagebox.showerror("Reabertura bloqueada", str(e), parent=win)
            return
        except Exception as e:
            log.error("Falha ao atualizar: %s", e)
            if on_success_callback: on_success_callback(None, "Erro ao salvar alterações.", True)
            return
        win.destroy()
        if on_success_callback: on_success_callback(undo_payload, status_msg, False)

    select_btn = "#35383e"  # Slightly darker than select
    btn_salvar = tk.Button(win, text="Salvar", command=salvar, bd=0, highlightthickness=0,
              bg=select_btn, fg=t["fg"])
    btn_salvar.grid(row=row_idx, column=0, columnspan=2, pady=10)
    focus_first_field(campos["Nome"])
    for campo in ordem_campos:
        bind_enter_to_button(campo, btn_salvar)
    win.bind("<Return>", lambda _: salvar())
    win.bind("<KP_Enter>", lambda _: salvar())

# ── Nova Janela Unificada Exportar / Copiar ──────────────

def abrir_janela_exportar(parent, mes_ativo_default: str, callback_acao):
    """Abre janela unificada para Exportar (Local CSV / Nuvem Sheets) ou Copiar Dados."""
    t = TEMAS["default"]
    bg, fg, field = t["bg"], t["fg"], t["field"]
    titulo = "Exportar / Copiar Dados"
    
    win = tk.Toplevel(parent)
    win.title(titulo)
    win.configure(bg=bg)
    setup_dialog(win, parent, min_width=540, min_height=260,
                 resizable=(False, False), escape_close=True)

    tk.Label(win, text="Selecione o período desejado:",
             bg=bg, fg=fg, font=("Segoe UI", 11, "bold")).pack(pady=(16, 10))

    var_periodo = tk.StringVar(value="Hoje")
    frame_radios = tk.Frame(win, bg=bg)
    frame_radios.pack(pady=5)

    # Reusing months logic
    meses_raw = buscar_meses()
    
    from collections import OrderedDict
    anos_map = OrderedDict()
    for m in meses_raw:
        mm, yyyy = m.split("/")
        anos_map.setdefault(yyyy, []).append(mm)
    anos = list(anos_map.keys())

    frame_mes = tk.Frame(win, bg=bg)
    
    # Year combobox
    tk.Label(frame_mes, text="Ano:", bg=bg, fg=fg, font=("Segoe UI", 9)).pack(side="left", padx=(0, 4))
    var_ano = tk.StringVar()
    combo_ano = ttk.Combobox(frame_mes, textvariable=var_ano, values=anos, width=6, state="readonly")
    combo_ano.pack(side="left")

    # Month combobox
    tk.Label(frame_mes, text="Mês:", bg=bg, fg=fg, font=("Segoe UI", 9)).pack(side="left", padx=(10, 4))
    var_mes_nome = tk.StringVar()
    combo_mes_nome = ttk.Combobox(frame_mes, textvariable=var_mes_nome, width=12, state="readonly")
    combo_mes_nome.pack(side="left")

    def _repopular_meses(*_):
        y = var_ano.get()
        month_nums = anos_map.get(y, [])
        month_names = [NOMES_MESES[n] for n in month_nums]
        combo_mes_nome["values"] = month_names
        if month_names:
            combo_mes_nome.set(month_names[0])
            
    combo_ano.bind("<<ComboboxSelected>>", _repopular_meses)

    # Initialize combos to mes_ativo_default if possible
    if mes_ativo_default:
        mm_def, yyyy_def = mes_ativo_default.split("/")
        if yyyy_def in anos_map:
            var_ano.set(yyyy_def)
            _repopular_meses()
            nome_def = NOMES_MESES.get(mm_def)
            if nome_def in combo_mes_nome["values"]:
                var_mes_nome.set(nome_def)
    elif anos:
        var_ano.set(anos[0])
        _repopular_meses()

    def _executar(modo: str):
        periodo = var_periodo.get()
        mes_str = None
        if periodo == "Mês":
            ano = var_ano.get()
            mes_nome = var_mes_nome.get()
            mes_num = NOMES_MESES_REV.get(mes_nome, "")
            mes_str = f"{mes_num}/{ano}" if mes_num and ano else ""
        
        callback_acao(modo, periodo, mes_str)
        win.destroy()

    btn_frame = tk.Frame(win, bg=bg)
    btn_frame.pack(side="bottom", pady=(15, 16))
    
    btn_csv = tk.Button(
        btn_frame, text="Exportar Local (CSV)", command=lambda: _executar("exportar"),
        bd=0, highlightthickness=0, bg="#35383e", fg=fg,
        padx=14, pady=6, font=("Segoe UI", 9, "bold"), cursor="hand2"
    )
    btn_csv.pack(side="left", padx=5)

    btn_sheets = tk.Button(
        btn_frame, text="Exportar Nuvem (Sheets)", command=lambda: _executar("sheets"),
        bd=0, highlightthickness=0, bg="#1E4D8C", fg="#FFFFFF",
        activebackground="#2A62AB", activeforeground="#FFFFFF",
        disabledforeground="#6D7178",
        padx=14, pady=6, font=("Segoe UI", 9, "bold"), cursor="hand2",
        state="disabled",
    )
    btn_sheets.pack(side="left", padx=5)
              
    btn_copy = tk.Button(
        btn_frame, text="Copiar p. área de transf.", command=lambda: _executar("copiar"),
        bd=0, highlightthickness=0, bg="#35383e", fg=fg,
        padx=14, pady=6, font=("Segoe UI", 9, "bold"), cursor="hand2"
    )
    btn_copy.pack(side="left", padx=5)

    def _update_ui(*_):
        if var_periodo.get() == "Mês":
            frame_mes.pack(pady=10)
            btn_sheets.configure(state="normal", bg="#1E4D8C")
        else:
            frame_mes.pack_forget()
            btn_sheets.configure(state="disabled", bg="#2a2d32")

    for p in ["Hoje", "Ontem", "Semana", "Mês"]:
        tk.Radiobutton(frame_radios, text=p, variable=var_periodo, value=p,
                       bg=bg, fg=fg, selectcolor=field, activebackground=bg, bd=0, highlightthickness=0,
                       activeforeground=fg, command=_update_ui).pack(side="left", padx=5)
                       
    _update_ui()


def popup_instrucoes_sheets(parent: tk.Tk | tk.Toplevel):
    """Exibe janela modal com as instruções de implantação do Apps Script."""
    t = TEMAS["default"]
    bg, fg, field, select = t["bg"], t["fg"], t["field"], t["select"]

    win = tk.Toplevel(parent)
    win.title("Instruções — Google Sheets")
    win.configure(bg=bg)
    setup_dialog(win, parent, min_width=520, min_height=360, resizable=(False, False), escape_close=True)

    body = tk.Frame(win, bg=bg)
    body.pack(fill="both", expand=True, padx=20, pady=16)

    tk.Label(
        body, text="Como configurar a integração no Google Drive:",
        bg=bg, fg=fg, font=("Segoe UI", 10, "bold"), anchor="w",
    ).pack(fill="x", pady=(0, 10))

    passos = [
        "1. Abra a planilha no Google Drive e acesse: Extensões > Apps Script.",
        "2. Apague o código padrão e cole o script do webhook (botão 'Copiar Script').",
        "3. No menu lateral (engrenagem), acesse Propriedades do script e adicione:\n   - Propriedade: TOKEN\n   - Valor: (defina um token de sua preferência).",
        "4. Clique em Implantar > Nova implantação > App da Web:\n   - Executar como: Eu (seu e-mail)\n   - Quem pode acessar: Qualquer pessoa",
        "5. Copie a URL gerada (/exec) e cole-a junto com o Token na janela do LabCTRL.",
        "Nota: Se atualizar o código do script no futuro, acesse Implantar > Gerenciar implantações > Editar (lápis) > Versão: Nova versão > Salvar.",
    ]

    for p in passos:
        tk.Label(
            body, text=p, bg=bg, fg=fg, font=("Segoe UI", 9),
            justify="left", anchor="w", wraplength=480,
        ).pack(fill="x", pady=(0, 8))

    btn_ok = tk.Button(
        win, text="Entendi", command=win.destroy,
        bd=0, highlightthickness=0, bg="#1E4D8C", fg="#FFFFFF",
        activebackground="#2A62AB", activeforeground="#FFFFFF",
        padx=20, pady=6, font=("Segoe UI", 9, "bold"), cursor="hand2",
    )
    btn_ok.pack(pady=(0, 16))
    win.wait_window()


def abrir_configuracao_sheets(
    parent: tk.Tk | tk.Toplevel,
    config: dict,
    on_save_callback=None,
    opener=None,
) -> bool:
    """Abre janela modal dedicada para configurar URL e Token do Google Sheets."""
    import queue
    from core.services import salvar_credenciais_sheets
    from core.sheets import (
        iniciar_ping_sheets_async,
        sanitizar_erro_sheets,
        validar_url_webhook_sheets,
    )

    t = TEMAS["default"]
    bg, fg, field, select = t["bg"], t["fg"], t["field"], t["select"]

    win = tk.Toplevel(parent)
    win.title("Configurar Google Sheets")
    win.configure(bg=bg)
    setup_dialog(
        win, parent, min_width=520, min_height=320,
        resizable=(False, False), escape_close=True,
    )

    placeholder_url = "https://script.google.com/macros/s/.../exec"
    url_inicial = str(config.get("sheets_webhook_url") or "").strip()
    token_inicial = str(config.get("sheets_webhook_token") or "").strip()

    body = tk.Frame(win, bg=bg)
    body.pack(fill="both", expand=True, padx=20, pady=(16, 8))

    # Barra superior de ajuda e cópia de script
    top_bar = tk.Frame(body, bg=bg)
    top_bar.pack(fill="x", pady=(0, 12))

    def _copiar_script():
        from core.config import BASE_DIR
        gs_path = os.path.join(BASE_DIR, "scripts", "sheets_webhook.gs")
        try:
            with open(gs_path, "r", encoding="utf-8") as f:
                codigo = f.read()
            win.clipboard_clear()
            win.clipboard_append(codigo)
            mostrar_toast(win, "Script copiado para a área de transferência!")
        except Exception as e:
            mostrar_toast(win, f"Erro ao ler script: {e}")

    btn_copiar = tk.Button(
        top_bar, text="Copiar Script", command=_copiar_script,
        bd=0, highlightthickness=0, bg=field, fg=fg,
        activebackground=select, activeforeground=fg,
        padx=12, pady=4, font=("Segoe UI", 9), cursor="hand2",
    )
    btn_copiar.pack(side="left")

    btn_ajuda = tk.Button(
        top_bar, text="?", command=lambda: popup_instrucoes_sheets(win),
        bd=0, highlightthickness=0, bg=field, fg=fg,
        activebackground=select, activeforeground=fg,
        padx=9, pady=4, font=("Segoe UI", 9, "bold"), cursor="hand2",
    )
    btn_ajuda.pack(side="left", padx=(8, 0))

    # Campo 1: URL do Webhook
    tk.Label(
        body, text="URL do Webhook (Apps Script):",
        bg=bg, fg=fg, font=("Segoe UI", 10, "bold"), anchor="w",
    ).pack(fill="x", pady=(0, 4))

    entry_url = tk.Entry(
        body, bd=0, highlightthickness=0, bg=field, fg=fg,
        insertbackground=fg, font=("Segoe UI", 10),
    )
    entry_url.pack(fill="x", ipady=5, pady=(0, 12))

    has_placeholder = [False]

    def _set_url_placeholder():
        if not entry_url.get().strip():
            has_placeholder[0] = True
            entry_url.delete(0, tk.END)
            entry_url.insert(0, placeholder_url)
            entry_url.configure(fg="#888888")

    def _clear_url_placeholder(event=None):
        if has_placeholder[0]:
            has_placeholder[0] = False
            entry_url.delete(0, tk.END)
            entry_url.configure(fg=fg)

    def _get_url_value() -> str:
        val = entry_url.get().strip()
        if has_placeholder[0] or val == placeholder_url:
            return ""
        return val

    if url_inicial:
        entry_url.insert(0, url_inicial)
    else:
        _set_url_placeholder()

    entry_url.bind("<FocusIn>", _clear_url_placeholder)
    entry_url.bind("<FocusOut>", lambda e: _set_url_placeholder())

    # Campo 2: Token com estado protegido e botão Alterar
    tk.Label(
        body, text="Token:",
        bg=bg, fg=fg, font=("Segoe UI", 10, "bold"), anchor="w",
    ).pack(fill="x", pady=(0, 4))

    token_row = tk.Frame(body, bg=bg)
    token_row.pack(fill="x", pady=(0, 10))

    modo_edicao = [not bool(token_inicial)]
    token_visivel = [False]

    # Estado A: Token já configurado (protegido visualmente)
    frame_token_salvo = tk.Frame(token_row, bg=bg)
    lbl_token_salvo = tk.Label(
        frame_token_salvo, text="Configurado  ••••••••",
        bg=field, fg="#888888", font=("Segoe UI", 10),
        anchor="w", padx=10,
    )
    lbl_token_salvo.pack(side="left", fill="x", expand=True, ipady=5)

    def _ativar_edicao_token():
        modo_edicao[0] = True
        frame_token_salvo.pack_forget()
        frame_token_edit.pack(fill="x")
        entry_token.delete(0, tk.END)
        entry_token.focus_set()

    def _cancelar_edicao_token():
        modo_edicao[0] = False
        frame_token_edit.pack_forget()
        frame_token_salvo.pack(fill="x")
        entry_token.delete(0, tk.END)

    btn_alterar_token = tk.Button(
        frame_token_salvo, text="Alterar", command=_ativar_edicao_token,
        bd=0, highlightthickness=0, bg=field, fg=fg,
        activebackground=select, activeforeground=fg,
        padx=12, pady=5, font=("Segoe UI", 9), cursor="hand2",
    )
    btn_alterar_token.pack(side="right", padx=(8, 0))

    # Estado B: Campo para digitar novo token
    frame_token_edit = tk.Frame(token_row, bg=bg)
    entry_token = tk.Entry(
        frame_token_edit, bd=0, highlightthickness=0, bg=field, fg=fg,
        insertbackground=fg, font=("Segoe UI", 10), show="•",
    )
    entry_token.pack(side="left", fill="x", expand=True, ipady=5)

    def _toggle_token_visibilidade():
        token_visivel[0] = not token_visivel[0]
        if token_visivel[0]:
            btn_toggle.configure(text="Ocultar")
            entry_token.configure(show="")
        else:
            btn_toggle.configure(text="Mostrar")
            entry_token.configure(show="•")

    btn_toggle = tk.Button(
        frame_token_edit, text="Mostrar", command=_toggle_token_visibilidade,
        bd=0, highlightthickness=0, bg=field, fg=fg,
        activebackground=select, activeforeground=fg,
        padx=10, pady=5, font=("Segoe UI", 9), cursor="hand2",
    )
    btn_toggle.pack(side="right", padx=(8, 0))

    if token_inicial:
        btn_cancelar_edicao = tk.Button(
            frame_token_edit, text="Cancelar", command=_cancelar_edicao_token,
            bd=0, highlightthickness=0, bg="#2a2d32", fg="#aaaaaa",
            activebackground=select, activeforeground=fg,
            padx=10, pady=5, font=("Segoe UI", 9), cursor="hand2",
        )
        btn_cancelar_edicao.pack(side="right", padx=(8, 0))
        frame_token_salvo.pack(fill="x")
    else:
        frame_token_edit.pack(fill="x")

    def _get_token_value() -> str:
        if not modo_edicao[0]:
            return ""
        return entry_token.get().strip()

    # Label de Feedback
    lbl_feedback = tk.Label(
        body, text="", bg=bg, fg="#B5BAC1",
        font=("Segoe UI", 9, "bold"), anchor="w",
        wraplength=470, justify="left",
    )
    lbl_feedback.pack(fill="x", pady=(2, 4))

    poll_state = {"job": None, "queue": None}
    resultado = {"salvo": False}

    def _cancel_poll():
        if poll_state["job"] is not None:
            try:
                win.after_cancel(poll_state["job"])
            except Exception:
                pass
            poll_state["job"] = None
        poll_state["queue"] = None

    def _resolver_token_para_url(url_val: str) -> str:
        """Retorna o token aplicável à URL informada.

        - Se estiver em modo de edição do token, exige o valor digitado no formulário.
        - Se o token estiver mascarado (modo_edicao=False), o token salvo só pode ser
          reutilizado quando url_val corresponder exatamente à url_inicial salva.
        """
        if modo_edicao[0]:
            return entry_token.get().strip()
        if url_val and url_inicial and url_val == url_inicial:
            return token_inicial
        return ""

    def _testar_conexao():
        _cancel_poll()
        url_val = _get_url_value()
        token_val = _resolver_token_para_url(url_val)
        url_ok, url_err = validar_url_webhook_sheets(url_val)
        if not url_ok or not token_val:
            msg_erro = url_err if not url_ok else "Token não informado para esta URL."
            lbl_feedback.configure(
                text=f"Falha: {msg_erro}",
                fg="#E05A47",
            )
            return

        lbl_feedback.configure(text="Testando...", fg="#F0A500")
        btn_testar.configure(state="disabled")
        par_testado = (url_val, token_val)

        try:
            q = iniciar_ping_sheets_async(url_val, token_val, timeout=6, opener=opener)
        except Exception as e:
            poll_state["queue"] = None
            btn_testar.configure(state="normal")
            err = sanitizar_erro_sheets(e, token_val)
            lbl_feedback.configure(
                text=f"Falha: {err or 'erro ao iniciar teste de conexão'}",
                fg="#E05A47",
            )
            return

        poll_state["queue"] = q

        def _poll():
            try:
                existe = bool(win.winfo_exists())
            except tk.TclError:
                return
            if not existe or poll_state["queue"] is not q:
                return
            try:
                res = q.get_nowait()
            except queue.Empty:
                poll_state["job"] = win.after(150, _poll)
                return
            poll_state["job"] = None
            poll_state["queue"] = None
            btn_testar.configure(state="normal")
            par_atual = (_get_url_value(), _resolver_token_para_url(_get_url_value()))
            if par_atual != par_testado:
                if lbl_feedback.cget("text") == "Testando...":
                    lbl_feedback.configure(text="")
                return
            if isinstance(res, dict) and res.get("ok") is True and res.get("ping") is True:
                lbl_feedback.configure(
                    text="Conexão estabelecida com sucesso!",
                    fg="#4EC97B",
                )
            else:
                err_raw = (
                    res.get("error")
                    if isinstance(res, dict)
                    else "URL inacessível ou token incorreto"
                )
                err_msg = sanitizar_erro_sheets(
                    err_raw or "URL inacessível ou token incorreto",
                    token_val,
                )
                lbl_feedback.configure(
                    text=f"Falha: {err_msg}",
                    fg="#E05A47",
                )

        poll_state["job"] = win.after(150, _poll)

    def _salvar(event=None):
        url_val = _get_url_value()
        token_val = _resolver_token_para_url(url_val)

        # Permite limpar ambos os campos para desativar, ou exige URL oficial + token válido
        if url_val or token_val:
            url_ok, url_err = validar_url_webhook_sheets(url_val)
            if not url_ok or not token_val:
                msg_erro = url_err if not url_ok else "Informe o Token correspondente à URL."
                lbl_feedback.configure(
                    text=msg_erro,
                    fg="#E05A47",
                )
                return

        _cancel_poll()
        try:
            salvar_credenciais_sheets(config, url_val, token_val)
        except ValueError as e:
            err = sanitizar_erro_sheets(e, token_val)
            lbl_feedback.configure(
                text=err or "Configuração inválida.",
                fg="#E05A47",
            )
            return
        except Exception as e:
            err = sanitizar_erro_sheets(e, token_val)
            log.error("Falha ao salvar configuração do Google Sheets: %s", err)
            lbl_feedback.configure(
                text="Erro ao salvar configuração.",
                fg="#E05A47",
            )
            return

        resultado["salvo"] = True
        if on_save_callback:
            try:
                on_save_callback()
            except Exception:
                pass
        top_root = parent.winfo_toplevel()
        win.destroy()
        mostrar_toast(top_root, "Configuração do Google Sheets salva.")

    def _fechar():
        _cancel_poll()
        win.destroy()

    win.protocol("WM_DELETE_WINDOW", _fechar)
    win.bind("<Destroy>", lambda e: _cancel_poll() if e.widget is win else None, add="+")

    # Barra inferior de botões
    bottom = tk.Frame(win, bg=bg)
    bottom.pack(side="bottom", fill="x", padx=20, pady=(4, 16))

    btn_testar = tk.Button(
        bottom, text="Testar Conexão", command=_testar_conexao,
        bd=0, highlightthickness=0, bg=field, fg=fg,
        activebackground=select, activeforeground=fg,
        padx=14, pady=6, font=("Segoe UI", 9, "bold"), cursor="hand2",
    )
    btn_testar.pack(side="left")

    btn_cancelar = tk.Button(
        bottom, text="Cancelar", command=_fechar,
        bd=0, highlightthickness=0, bg="#2a2d32", fg="#aaaaaa",
        activebackground=select, activeforeground=fg,
        padx=16, pady=6, font=("Segoe UI", 9), cursor="hand2",
    )
    btn_cancelar.pack(side="right", padx=(8, 0))

    btn_salvar = tk.Button(
        bottom, text="Salvar", command=_salvar,
        bd=0, highlightthickness=0, bg="#1E4D8C", fg="#FFFFFF",
        activebackground="#2A62AB", activeforeground="#FFFFFF",
        padx=20, pady=6, font=("Segoe UI", 9, "bold"), cursor="hand2",
    )
    btn_salvar.pack(side="right")

    if url_inicial:
        entry_url.focus_set()
    win.wait_window()
    return resultado["salvo"]


def popup_confirmar_token_sheets(parent: tk.Tk | tk.Toplevel, config: dict) -> bool:
    """Solicita confirmação do Token salvo antes de disparar uma exportação manual para o Google Sheets."""
    t = TEMAS["default"]
    bg, fg, field, select = t["bg"], t["fg"], t["field"], t["select"]

    win = tk.Toplevel(parent)
    win.title("Confirmar Token — Google Sheets")
    win.configure(bg=bg)
    setup_dialog(
        win, parent, min_width=380, min_height=200,
        resizable=(False, False), escape_close=True,
    )

    body = tk.Frame(win, bg=bg)
    body.pack(fill="both", expand=True, padx=20, pady=(16, 6))

    tk.Label(
        body, text="Digite o Token para autorizar a exportação manual:",
        bg=bg, fg=fg, font=("Segoe UI", 10, "bold"), anchor="w",
    ).pack(fill="x", pady=(0, 8))

    entry_token = tk.Entry(
        body, bd=0, highlightthickness=0, bg=field, fg=fg,
        insertbackground=fg, font=("Segoe UI", 10), show="•",
    )
    entry_token.pack(fill="x", ipady=5, pady=(0, 8))

    lbl_feedback = tk.Label(
        body, text="", bg=bg, fg="#E05A47",
        font=("Segoe UI", 9, "bold"), anchor="w",
    )
    lbl_feedback.pack(fill="x", pady=(2, 0))

    def _limpar_feedback(*_):
        if lbl_feedback.winfo_exists() and lbl_feedback.cget("text"):
            lbl_feedback.configure(text="")

    entry_token.bind("<KeyRelease>", _limpar_feedback, add="+")

    resultado = {"autorizado": False}

    def confirmar(event=None):
        digitado = entry_token.get().strip()
        esperado = str(config.get("sheets_webhook_token") or "").strip()
        if not digitado:
            lbl_feedback.configure(text="Informe o token para continuar.", fg="#E05A47")
            entry_token.focus_set()
            return "break"
        if digitado != esperado:
            lbl_feedback.configure(text="Token incorreto.", fg="#E05A47")
            entry_token.focus_set()
            entry_token.select_range(0, tk.END)
            return "break"
        resultado["autorizado"] = True
        win.destroy()
        return "break"

    entry_token.bind("<Return>", confirmar)
    win.bind("<Return>", confirmar)
    win.bind("<KP_Enter>", confirmar)

    btn_frame = tk.Frame(win, bg=bg)
    btn_frame.pack(side="bottom", pady=(8, 16))

    btn_cancelar = tk.Button(
        btn_frame, text="Cancelar", command=win.destroy,
        bd=0, highlightthickness=0, bg="#35383e", fg=fg,
        activebackground=select, activeforeground=fg,
        padx=18, pady=6, font=("Segoe UI", 9, "bold"), cursor="hand2",
    )
    btn_cancelar.pack(side="left", padx=6)

    btn_confirmar = tk.Button(
        btn_frame, text="Confirmar", command=confirmar,
        bd=0, highlightthickness=0, bg="#1E4D8C", fg="#FFFFFF",
        activebackground="#2A62AB", activeforeground="#FFFFFF",
        padx=18, pady=6, font=("Segoe UI", 9, "bold"), cursor="hand2",
    )
    btn_confirmar.pack(side="left", padx=6)

    focus_first_field(entry_token)
    win.wait_window()
    return resultado["autorizado"]





