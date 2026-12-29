"""Harness mínimo (Python stdlib) para testes com perfil temporário isolado.

Garante que nenhum teste toque em ``config.json``, ``lab.db`` ou ``lab.log``
reais da raiz do repositório, verificando metadados e SHA-256 antes e depois.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
REAL_PROTECTED_FILES = ("config.json", "lab.db", "lab.log")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def snapshot_real_files() -> dict[str, dict]:
    """Registra existência, tamanho, mtime_ns, modo e SHA-256 dos arquivos reais protegidos."""
    snap: dict[str, dict] = {}
    for rel in REAL_PROTECTED_FILES:
        p = REPO_ROOT / rel
        if not p.exists():
            snap[rel] = {"exists": False}
            continue
        st = p.stat()
        snap[rel] = {
            "exists": True,
            "size": st.st_size,
            "mtime_ns": st.st_mtime_ns,
            "mode": stat.S_IMODE(st.st_mode),
            "sha256": _sha256_file(p),
        }
    return snap


def assert_real_files_unchanged(before: dict[str, dict]) -> None:
    """Falha com AssertionError se qualquer arquivo real protegido tiver sido alterado."""
    after = snapshot_real_files()
    diffs: list[str] = []
    for rel in REAL_PROTECTED_FILES:
        b = before.get(rel)
        a = after.get(rel)
        if b != a:
            diffs.append(f"{rel}: antes={b!r} depois={a!r}")
    if diffs:
        raise AssertionError(
            "Arquivos reais do repositório foram modificados durante o teste:\n"
            + "\n".join(diffs)
        )


class FakeClock:
    """Relógio simulado simples compatível com ``core.services.agora()``."""

    def __init__(self, current: datetime | None = None) -> None:
        self.current = current or datetime(2026, 12, 28, 10, 0, 0)

    def __call__(self) -> datetime:
        return self.current

    def set(self, dt: datetime) -> None:
        self.current = dt

    def advance(self, **kwargs) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current


def _restore_tree_permissions(root: Path) -> None:
    """Restaura permissões mínimas para permitir remoção limpa após testes com chmod 0o000."""
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    for dirpath, dirnames, filenames in os.walk(root):
        for d in dirnames:
            try:
                os.chmod(os.path.join(dirpath, d), 0o700)
            except OSError:
                pass
        for fname in filenames:
            try:
                os.chmod(os.path.join(dirpath, fname), 0o600)
            except OSError:
                pass


class IsolatedProfile:
    """Context manager que cria um perfil temporário descartável e redireciona módulos core."""

    def __init__(
        self,
        *,
        initial_config: dict | str | bytes | None = None,
        init_db: bool = False,
        copy_layouts: bool = True,
        fake_now: datetime | FakeClock | None = None,
    ) -> None:
        self.initial_config = initial_config
        self.init_db_flag = init_db
        self.copy_layouts = copy_layouts
        self.fake_now = fake_now

        self.root: Path | None = None
        self.config_file: Path | None = None
        self.db_file: Path | None = None
        self.log_file: Path | None = None
        self.export_dir: Path | None = None
        self.backups_dir: Path | None = None
        self.layouts_dir: Path | None = None
        self.clock: FakeClock | None = None

        self._real_snapshot: dict[str, dict] | None = None
        self._stack: contextlib.ExitStack | None = None

    def __enter__(self) -> IsolatedProfile:
        self._real_snapshot = snapshot_real_files()
        self.root = Path(tempfile.mkdtemp(prefix="labctrl_profile_"))
        self.config_file = self.root / "config.json"
        self.db_file = self.root / "lab.db"
        self.log_file = self.root / "lab.log"
        self.export_dir = self.root / "exports"
        self.backups_dir = self.root / "backups"
        self.layouts_dir = self.root / "layouts"

        self.export_dir.mkdir(parents=True, exist_ok=True)
        self.backups_dir.mkdir(parents=True, exist_ok=True)

        if self.copy_layouts:
            src_layouts = REPO_ROOT / "layouts"
            if src_layouts.is_dir():
                self.layouts_dir.mkdir(parents=True, exist_ok=True)
                for src in src_layouts.glob("*.json"):
                    shutil.copy2(src, self.layouts_dir / src.name)

        if self.initial_config is not None:
            if isinstance(self.initial_config, dict):
                self.config_file.write_text(
                    json.dumps(self.initial_config, indent=2, ensure_ascii=False),
                    encoding="utf-8",
                )
            elif isinstance(self.initial_config, str):
                self.config_file.write_text(self.initial_config, encoding="utf-8")
            elif isinstance(self.initial_config, bytes):
                self.config_file.write_bytes(self.initial_config)
            else:
                raise TypeError(
                    f"initial_config inválido: {type(self.initial_config).__name__}"
                )

        from core import config as core_config
        from core import database as core_database
        from core import services as core_services

        self._stack = contextlib.ExitStack()
        str_root = str(self.root)
        str_cfg = str(self.config_file)
        str_db = str(self.db_file)
        str_log = str(self.log_file)
        str_exp = str(self.export_dir)

        for mod in (core_config, core_services):
            self._stack.enter_context(mock.patch.object(mod, "BASE_DIR", str_root))
            self._stack.enter_context(mock.patch.object(mod, "CONFIG_FILE", str_cfg))
            self._stack.enter_context(mock.patch.object(mod, "DB_FILE", str_db))
            self._stack.enter_context(mock.patch.object(mod, "LOG_FILE", str_log))
            self._stack.enter_context(mock.patch.object(mod, "EXPORT_DIR", str_exp))

        self._stack.enter_context(mock.patch.object(core_database, "DB_FILE", str_db))

        ui_app_window = sys.modules.get("ui.app_window")
        if ui_app_window is not None and hasattr(ui_app_window, "CONFIG_FILE"):
            self._stack.enter_context(
                mock.patch.object(ui_app_window, "CONFIG_FILE", str_cfg)
            )

        if self.fake_now is not None:
            self.clock = (
                self.fake_now
                if isinstance(self.fake_now, FakeClock)
                else FakeClock(self.fake_now)
            )
            self._stack.enter_context(
                mock.patch.object(core_services, "agora", self.clock)
            )
            for mod_name in ("ui.kiosk", "ui.app_window", "ui.dialogs"):
                mod = sys.modules.get(mod_name)
                if mod is not None and hasattr(mod, "agora"):
                    self._stack.enter_context(
                        mock.patch.object(mod, "agora", self.clock)
                    )

        core_services.resetar_estado_config_runtime()

        if self.init_db_flag:
            core_database.init_db()

        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        from core import services as core_services

        try:
            core_services.resetar_estado_config_runtime()
        finally:
            if self._stack is not None:
                self._stack.close()
                self._stack = None
            if self.clock is not None:
                for mod_name in ("ui.kiosk", "ui.app_window", "ui.dialogs"):
                    mod = sys.modules.get(mod_name)
                    if mod is not None and getattr(mod, "agora", None) is self.clock:
                        setattr(mod, "agora", core_services.agora)
            if self.root is not None and self.root.exists():
                _restore_tree_permissions(self.root)
                shutil.rmtree(self.root, ignore_errors=True)
            if self._real_snapshot is not None:
                assert_real_files_unchanged(self._real_snapshot)

    def fail_on(self, target: str, side_effect):
        """Context manager conveniente para injetar falhas via ``unittest.mock.patch``."""
        return mock.patch(target, side_effect=side_effect)

    def assert_real_files_untouched(self) -> None:
        """Verifica imediatamente se os arquivos reais continuam intactos."""
        if self._real_snapshot is None:
            raise RuntimeError("IsolatedProfile ainda não foi inicializado.")
        assert_real_files_unchanged(self._real_snapshot)

    def list_corrupt_backups(self) -> list[Path]:
        if self.root is None:
            return []
        return sorted(self.root.glob("config.json.corrupt.*"))

    def list_temp_files(self) -> list[Path]:
        if self.root is None:
            return []
        return sorted(p for p in self.root.iterdir() if p.name.endswith(".tmp"))

    def config_mode(self) -> int:
        if self.config_file is None:
            raise RuntimeError("IsolatedProfile ainda não foi inicializado.")
        return stat.S_IMODE(self.config_file.stat().st_mode)
