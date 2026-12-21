"""Cross-platform binary resolution & on-demand managed tool installer (`rg`, `rtk`, `grep`).

Resolution order (highest -> lowest):
1. `<APP_ROOT>/vendor/bin/<platform_tag>/<exe>` (optional offline/release bundle; gitignored)
2. `~/.mia/bin/<exe>`                           (MIA user-managed tool dir; respects `$MIA_HOME`)
3. System `PATH` via `shutil.which`             (zero-copy reuse of Homebrew/Scoop/apt installs)
4. None -> caller gracefully degrades (never crashes)

Managed installs (`mia doctor --install-tools`) download official GitHub Releases
for the current OS/arch and atomically install only the target executable into `~/.mia/bin`.
"""

from __future__ import annotations

import io
import json
import logging
import os
import platform
import shutil
import stat
import subprocess
import sys
import tarfile
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

from app.paths import APP_ROOT, get_mia_home

logger = logging.getLogger(__name__)

_MANAGED_TOOL_REPOS: dict[str, str] = {
    "rg": "BurntSushi/ripgrep",
    "rtk": "rtk-ai/rtk",
}

_ARCHIVE_EXTENSIONS = (".tar.gz", ".tgz", ".zip")


def get_platform_tag() -> str:
    """Return normalized `<os>-<arch>` tag (e.g. `darwin-arm64`, `linux-x64`, `win32-x64`)."""
    plat = sys.platform
    if plat == "darwin":
        os_name = "darwin"
    elif plat.startswith("win"):
        os_name = "win32"
    else:
        os_name = "linux"

    raw_arch = platform.machine().lower()
    if raw_arch in ("arm64", "aarch64"):
        arch = "arm64"
    elif raw_arch in ("x86_64", "amd64", "x64"):
        arch = "x64"
    else:
        arch = raw_arch or "unknown"
    return f"{os_name}-{arch}"


def exe_filename(name: str) -> str:
    """Append `.exe` on Windows when not already present."""
    clean = name.strip()
    if sys.platform.startswith("win") and not clean.lower().endswith(".exe"):
        return f"{clean}.exe"
    return clean


def _is_executable_file(path: Path) -> bool:
    if not path.is_file():
        return False
    if sys.platform.startswith("win"):
        return True
    return os.access(path, os.X_OK)


def get_mia_bin_dir(mia_home: Path | None = None) -> Path:
    """Return `~/.mia/bin` (or `$MIA_HOME/bin`)."""
    return (mia_home or get_mia_home()).resolve() / "bin"


def resolve_binary(
    name: str,
    *,
    mia_home: Path | None = None,
    app_root: Path | None = None,
) -> tuple[str | None, str]:
    """Locate an external CLI accelerator binary and return `(path, source)`.

    `source` is one of: `"vendor"`, `"mia_bin"`, `"system"`, `"missing"`.
    """
    exe = exe_filename(name)
    root = (app_root or APP_ROOT).resolve()
    plat_tag = get_platform_tag()

    # Tier 0: Optional packaged release bundle (<APP_ROOT>/vendor/bin)
    for cand in (
        root / "vendor" / "bin" / plat_tag / exe,
        root / "vendor" / "bin" / exe,
    ):
        if _is_executable_file(cand):
            return str(cand), "vendor"

    # Tier 1: User-managed MIA bin (~/.mia/bin)
    managed = get_mia_bin_dir(mia_home) / exe
    if _is_executable_file(managed):
        return str(managed), "mia_bin"

    # Tier 2: System PATH (Homebrew / system package manager)
    sys_path = shutil.which(name)
    if sys_path:
        return sys_path, "system"

    return None, "missing"


def find_binary(
    name: str,
    *,
    mia_home: Path | None = None,
    app_root: Path | None = None,
) -> str | None:
    """Drop-in replacement for `shutil.which` checking vendor/bin -> ~/.mia/bin -> PATH."""
    path, _ = resolve_binary(name, mia_home=mia_home, app_root=app_root)
    return path


def _probe_version_line(binary_path: str) -> str:
    try:
        proc = subprocess.run(
            [binary_path, "--version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
            check=False,
        )
        out = proc.stdout.decode("utf-8", errors="replace").strip()
        return out.splitlines()[0] if out else ""
    except Exception:
        return ""


def probe_cli_accelerators(
    *,
    mia_home: Path | None = None,
    app_root: Path | None = None,
) -> dict[str, dict[str, str]]:
    """Inspect `rg`, `rtk`, and `grep` availability for diagnostics (`mia doctor`)."""
    info: dict[str, dict[str, str]] = {}
    for tool in ("rg", "rtk", "grep"):
        path, source = resolve_binary(tool, mia_home=mia_home, app_root=app_root)
        version = _probe_version_line(path) if path else ""
        info[tool] = {
            "path": path or "",
            "source": source,
            "version": version,
        }
    return info


def _select_release_asset(tool_name: str, assets: list[dict[str, Any]], plat_tag: str) -> dict[str, Any] | None:
    """Select the best matching GitHub release archive asset for the current OS & architecture."""
    os_part, _, arch_part = plat_tag.partition("-")

    os_tokens: dict[str, tuple[str, ...]] = {
        "darwin": ("apple-darwin", "darwin", "macos"),
        "linux": ("unknown-linux-musl", "unknown-linux-gnu", "linux"),
        "win32": ("pc-windows-msvc", "windows", "win64"),
    }
    arch_tokens: dict[str, tuple[str, ...]] = {
        "arm64": ("aarch64", "arm64"),
        "x64": ("x86_64", "amd64", "x64"),
    }
    want_os = os_tokens.get(os_part, (os_part,))
    want_arch = arch_tokens.get(arch_part, (arch_part,))

    scored: list[tuple[int, dict[str, Any]]] = []
    for asset in assets:
        name = str(asset.get("name") or "")
        low = name.lower()
        if not low.endswith(_ARCHIVE_EXTENSIONS):
            continue
        if any(skip in low for skip in (".sha256", ".asc", ".sig", ".deb", ".rpm", ".msi")):
            continue
        if not any(tok in low for tok in want_os):
            continue
        if not any(tok in low for tok in want_arch):
            continue
        score = 0
        if tool_name in low or (tool_name == "rg" and "ripgrep" in low):
            score += 10
        if os_part == "linux" and "musl" in low:
            score += 5  # Static musl binaries are most portable on Linux
        if low.endswith(".tar.gz") or low.endswith(".tgz"):
            score += 2
        scored.append((score, asset))

    if not scored:
        return None
    scored.sort(key=lambda item: item[0], reverse=True)
    return scored[0][1]


def _extract_binary_bytes(archive_bytes: bytes, archive_name: str, target_exe: str) -> bytes | None:
    """Safely extract ONLY the target executable bytes from a tar.gz or zip archive (no path traversal)."""
    low = archive_name.lower()
    target_low = target_exe.lower()

    if low.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(archive_bytes)) as zf:
            for member in zf.infolist():
                if member.is_dir():
                    continue
                if Path(member.filename).name.lower() == target_low:
                    return zf.read(member)
        return None

    if low.endswith(".tar.gz") or low.endswith(".tgz"):
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tf:
            for member in tf.getmembers():
                if not member.isfile():
                    continue
                if Path(member.name).name.lower() == target_low:
                    extracted = tf.extractfile(member)
                    return extracted.read() if extracted is not None else None
        return None

    return None


def install_managed_tool(
    name: str,
    *,
    mia_home: Path | None = None,
    force: bool = False,
    timeout: int = 45,
) -> tuple[bool, str]:
    """Download and atomically install `rg` or `rtk` into `~/.mia/bin` from official GitHub Releases."""
    clean = name.strip().lower()
    repo = _MANAGED_TOOL_REPOS.get(clean)
    if not repo:
        return False, f"Unsupported managed tool '{name}'. Supported: {sorted(_MANAGED_TOOL_REPOS)}."

    if not force:
        existing, source = resolve_binary(clean, mia_home=mia_home)
        if existing:
            return True, f"Already available via {source}: {existing}"

    plat_tag = get_platform_tag()
    target_exe = exe_filename(clean)
    api_url = f"https://api.github.com/repos/{repo}/releases/latest"

    try:
        req = urllib.request.Request(
            api_url,
            headers={"User-Agent": "mia-agent-installer/1.0", "Accept": "application/vnd.github+json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            release = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        return False, f"Failed to query GitHub release for {clean} ({repo}): {e}"

    assets = release.get("assets") or []
    asset = _select_release_asset(clean, assets, plat_tag)
    if not asset or not asset.get("browser_download_url"):
        return False, f"No matching prebuilt binary asset found for '{clean}' on platform '{plat_tag}'."

    dl_url = str(asset["browser_download_url"])
    asset_name = str(asset.get("name") or "")
    if not dl_url.startswith("https://"):
        return False, f"Refusing non-HTTPS download URL for '{clean}': {dl_url}"

    try:
        dl_req = urllib.request.Request(dl_url, headers={"User-Agent": "mia-agent-installer/1.0"})
        with urllib.request.urlopen(dl_req, timeout=timeout) as resp:
            archive_bytes = resp.read()
    except Exception as e:
        return False, f"Failed to download {asset_name}: {e}"

    exe_bytes = _extract_binary_bytes(archive_bytes, asset_name, target_exe)
    if not exe_bytes:
        return False, f"Could not locate '{target_exe}' inside archive '{asset_name}'."

    bin_dir = get_mia_bin_dir(mia_home)
    bin_dir.mkdir(parents=True, exist_ok=True)
    dst = bin_dir / target_exe
    tmp = bin_dir / f".{target_exe}.tmp"
    try:
        tmp.write_bytes(exe_bytes)
        if not sys.platform.startswith("win"):
            tmp.chmod(tmp.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        os.replace(tmp, dst)
    except OSError as e:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        return False, f"Failed to write binary to {dst}: {e}"

    tag = str(release.get("tag_name") or "latest")
    return True, f"Installed {clean} ({tag}) -> {dst}"
