"""macOS TCC (Privacy & Security) & Claude-Code-style folder trust diagnostics.

On macOS, terminal CLI tools inherit TCC file permissions from their parent
terminal emulator (Terminal.app, iTerm2, Ghostty, Warp, VS Code, Cursor, etc.).
This module:
1. Identifies the host terminal app cleanly without triggering unsolicited TCC popups.
2. Performs a single-level non-recursive read check on the target workspace ONLY.
3. Detects protected macOS TCC folders (Desktop, Documents, Downloads, Library/Messages...)
   and produces actionable authorization guidance when macOS blocks access (`EPERM`/`EACCES`).
4. Flags home-root / Downloads write-mode cautions modeled after Claude Code's folder trust policy.
"""

from __future__ import annotations

import errno
import os
import platform
from dataclasses import dataclass
from pathlib import Path

_TERM_PROGRAM_LABELS: dict[str, str] = {
    "Apple_Terminal": "终端 (Terminal.app)",
    "iTerm.app": "iTerm2",
    "WarpTerminal": "Warp",
    "ghostty": "Ghostty",
    "vscode": "Visual Studio Code",
    "Cursor": "Cursor",
    "WezTerm": "WezTerm",
    "Alacritty": "Alacritty",
    "kitty": "kitty",
    "Hyper": "Hyper",
}

_PROTECTED_HOME_SUBDIRS: tuple[tuple[str, str], ...] = (
    ("Desktop", "桌面 (Desktop)"),
    ("Documents", "文稿 (Documents)"),
    ("Downloads", "下载 (Downloads)"),
    ("Library/Mobile Documents", "iCloud 云盘 (iCloud Drive)"),
    ("Library/Messages", "信息 (Messages)"),
    ("Library/Mail", "邮件 (Mail)"),
    ("Library/Safari", "Safari 数据"),
)

# macOS `sys/stat.h` flag for iCloud FileProvider cloud-only (evicted/dataless) files
SF_DATALESS = 0x40000000

MACOS_PRIVACY_FDA_URL = "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles"
MACOS_PRIVACY_FILES_URL = "x-apple.systempreferences:com.apple.preference.security?Privacy_FilesAndFolders"


def is_macos() -> bool:
    return platform.system() == "Darwin"


def is_icloud_dataless_stat(st: os.stat_result) -> bool:
    """True if a stat_result carries macOS `SF_DATALESS` (cloud-only iCloud file)."""
    return bool(getattr(st, "st_flags", 0) & SF_DATALESS)


def is_icloud_dataless(path: Path) -> bool:
    """Metadata-only check (never opens file) for macOS iCloud cloud-only / `.icloud` stub files."""
    if path.name.endswith(".icloud"):
        return True
    if not is_macos():
        return False
    try:
        return is_icloud_dataless_stat(path.lstat())
    except OSError:
        return False


def dir_contains_icloud_dataless(root: Path, *, max_probe: int = 80, max_depth: int = 2) -> bool:
    """Fast metadata-only shallow probe (<2ms) checking if `root` contains iCloud dataless files."""
    if not is_macos() or not root.is_dir():
        return False
    probed = 0
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack and probed < max_probe:
        cur, depth = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    if probed >= max_probe:
                        break
                    name = entry.name
                    if name.endswith(".icloud"):
                        return True
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if depth < max_depth and name not in {".git", ".venv", "node_modules", "__pycache__"}:
                            stack.append((Path(entry.path), depth + 1))
                    else:
                        probed += 1
                        if is_icloud_dataless_stat(st):
                            return True
        except OSError:
            continue
    return False


def format_icloud_dataless_hint(target: Path | str) -> str:
    """Actionable hint when an iCloud Drive cloud-only file cannot be materialized in time."""
    return (
        f"文件 `{target}` 当前是 iCloud 云盘的云端占位文件（dataless，尚未下载到本地磁盘）。\n"
        f"请在访达 (Finder) 中点击该文件/文件夹旁的云朵下载图标，或在终端执行：\n"
        f'  brctl download "{target}"'
    )


def detect_host_terminal() -> str:
    """Best-effort identification of the parent terminal app holding macOS TCC grants."""
    term_prog = os.environ.get("TERM_PROGRAM", "").strip()
    if term_prog in _TERM_PROGRAM_LABELS:
        return _TERM_PROGRAM_LABELS[term_prog]
    if term_prog:
        return term_prog
    if os.environ.get("GHOSTTY_RESOURCES_DIR"):
        return "Ghostty"
    if os.environ.get("ITERM_SESSION_ID"):
        return "iTerm2"
    if os.environ.get("KITTY_WINDOW_ID"):
        return "kitty"
    if os.environ.get("WEZTERM_PANE"):
        return "WezTerm"
    return "当前终端应用 (Terminal / iTerm2 / IDE 终端)"


def classify_protected_macos_path(path: Path) -> str | None:
    """Return human label if `path` is inside a macOS TCC-protected user folder."""
    resolved = path.expanduser().resolve()
    home = Path.home().resolve()
    for rel, label in _PROTECTED_HOME_SUBDIRS:
        target = (home / rel).resolve()
        if resolved == target or target in resolved.parents:
            return label
    return None


def is_broad_home_or_downloads(path: Path) -> bool:
    """True if workspace is the entire home directory (~) or ~/Downloads (Claude Code caution zone)."""
    resolved = path.expanduser().resolve()
    home = Path.home().resolve()
    return resolved == home or resolved == (home / "Downloads").resolve()


@dataclass
class WorkspacePermissionCheck:
    workspace: Path
    readable: bool
    macos: bool
    host_terminal: str
    protected_label: str | None = None
    broad_caution: bool = False
    error_detail: str = ""
    guidance: str = ""


def format_macos_tcc_guidance(target: Path | str, terminal_name: str = "") -> str:
    """Produce concise, actionable macOS TCC authorization instructions."""
    term = terminal_name or detect_host_terminal()
    return (
        f"macOS 隐私保护 (TCC) 阻止了对 `{target}` 的访问。\n"
        f"因为命令行工具继承宿主终端权限，请打开：\n"
        f"  系统设置 → 隐私与安全性 → 文件与文件夹（或「完全磁盘访问权限」）→ 勾选「{term}」并重启终端。\n"
        f"快捷打开设置命令: open \"{MACOS_PRIVACY_FILES_URL}\""
    )


def check_workspace_access(workspace: Path) -> WorkspacePermissionCheck:
    """Safely check read access on `workspace` ONLY (never probes sibling Desktop/Documents)."""
    resolved = workspace.expanduser().resolve()
    mac = is_macos()
    term = detect_host_terminal()
    protected = classify_protected_macos_path(resolved) if mac else None
    broad = is_broad_home_or_downloads(resolved)

    if not resolved.exists():
        return WorkspacePermissionCheck(
            workspace=resolved,
            readable=False,
            macos=mac,
            host_terminal=term,
            protected_label=protected,
            broad_caution=broad,
            error_detail=f"Directory does not exist: {resolved}",
            guidance=f"目录 `{resolved}` 不存在，请先创建目录或通过 `mia --cwd <有效目录>` 启动。",
        )

    try:
        with os.scandir(resolved) as it:
            next(it, None)
        return WorkspacePermissionCheck(
            workspace=resolved,
            readable=True,
            macos=mac,
            host_terminal=term,
            protected_label=protected,
            broad_caution=broad,
        )
    except PermissionError as e:
        is_tcc = mac and e.errno in (errno.EPERM, errno.EACCES)
        guide = (
            format_macos_tcc_guidance(resolved, term)
            if is_tcc
            else f"无权访问目录 `{resolved}` ({e})，请检查文件权限或更换 `--cwd`。"
        )
        return WorkspacePermissionCheck(
            workspace=resolved,
            readable=False,
            macos=mac,
            host_terminal=term,
            protected_label=protected,
            broad_caution=broad,
            error_detail=str(e),
            guidance=guide,
        )
    except OSError as e:
        return WorkspacePermissionCheck(
            workspace=resolved,
            readable=False,
            macos=mac,
            host_terminal=term,
            protected_label=protected,
            broad_caution=broad,
            error_detail=str(e),
            guidance=f"无法读取目录 `{resolved}`: {e}",
        )
