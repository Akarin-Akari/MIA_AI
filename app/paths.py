"""Three-tier path architecture decoupling installation assets, user home (~/.mia), and active workspace.

Paths:
1. APP_ROOT  — Read-only package/source directory (built-in prompts, static UI, seed rules/styles).
2. MIA_HOME  — User persistent config & data directory (`~/.mia` by default, or `$MIA_HOME`).
               Stores `settings.json`, `mcp_servers.json`, `.env`, `memory/`, `rules/`, `styles/`, `skills/`.
3. WORKSPACE — Active working directory for shell/file tools (`cwd`, defaulting to `~` when
               launched from MIA's own source directory without explicit `--cwd`).
"""

from __future__ import annotations

import json
import logging
import os
import shutil
from pathlib import Path

logger = logging.getLogger(__name__)

APP_ROOT: Path = Path(__file__).resolve().parent.parent


def get_mia_home() -> Path:
    """Return user-level persistent MIA home directory (`$MIA_HOME` or `~/.mia`)."""
    raw = os.environ.get("MIA_HOME", "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return (Path.home() / ".mia").resolve()


def default_settings_path() -> str:
    return str(get_mia_home() / "settings.json")


def default_mcp_config_path() -> str:
    return str(get_mia_home() / "mcp_servers.json")


def default_memory_dir() -> str:
    return str(get_mia_home() / "memory")


def default_db_path() -> str:
    return str(get_mia_home() / "memory" / "agent.db")


def default_notes_dir() -> str:
    return str(get_mia_home() / "memory" / "notes")


def default_rules_dir() -> str:
    return str(get_mia_home() / "rules")


def default_styles_dir() -> str:
    return str(get_mia_home() / "styles")


def default_skills_dir() -> str:
    return str(get_mia_home() / "skills")


def default_bin_dir() -> str:
    return str(get_mia_home() / "bin")


def resolve_dotenv_files() -> tuple[str, ...]:
    """Return ordered dotenv search paths (APP_ROOT/.env as base, ~/.mia/.env overrides)."""
    candidates: list[str] = []
    app_env = APP_ROOT / ".env"
    if app_env.is_file():
        candidates.append(str(app_env))
    home_env = get_mia_home() / ".env"
    if home_env.is_file() and str(home_env) != str(app_env):
        candidates.append(str(home_env))
    # Also support cwd/.env if launched inside another project with its own env
    cwd_env = Path.cwd() / ".env"
    if cwd_env.is_file() and str(cwd_env.resolve()) not in {str(Path(c).resolve()) for c in candidates}:
        candidates.append(str(cwd_env))
    return tuple(candidates) if candidates else (str(home_env),)


def resolve_prompt_file(filename: str, memory_dir: str | Path | None = None) -> Path | None:
    """Locate a prompt template: user override (~/.mia/prompts or memory_dir/../prompts) -> APP_ROOT/prompts."""
    candidates: list[Path] = []
    if memory_dir is not None:
        candidates.append(Path(memory_dir).expanduser().resolve().parent / "prompts" / filename)
    candidates.append(get_mia_home() / "prompts" / filename)
    candidates.append(APP_ROOT / "prompts" / filename)

    for path in candidates:
        if path.is_file():
            return path
    return None


def resolve_workspace_dir(
    *,
    explicit_cwd: str = "",
    configured_dir: str = "",
    current_cwd: Path | None = None,
) -> Path:
    """Determine the active workspace directory for tools and agent context.

    Precedence:
    1. Explicit CLI `--cwd` / `-C` flag
    2. Explicit non-default `configured_dir` (not empty, not '.', and not APP_ROOT)
    3. Current shell working directory (`Path.cwd()`), EXCEPT when launched from MIA's
       own source root (`APP_ROOT`) without `--cwd`, in which case default to user's
       home directory (`Path.home()`) so MIA operates on the user folder rather than its own source.
    """
    if explicit_cwd and explicit_cwd.strip():
        return Path(explicit_cwd).expanduser().resolve()

    cfg = (configured_dir or "").strip()
    if cfg and cfg not in (".", "./"):
        return Path(cfg).expanduser().resolve()

    cwd = (current_cwd or Path.cwd()).resolve()
    if cwd == APP_ROOT:
        return Path.home().resolve()
    return cwd


def display_short_path(path: Path | str) -> str:
    """Format a path with `~` shorthand when inside user's home directory."""
    p = Path(path).expanduser().resolve()
    home = Path.home().resolve()
    if p == home:
        return "~"
    try:
        rel = p.relative_to(home)
        return f"~/{rel.as_posix()}"
    except ValueError:
        return str(p)


def bootstrap_mia_home(mia_home: Path | None = None) -> Path:
    """Idempotently initialize `~/.mia` and migrate legacy repo-local config/assets once.

    Never overwrites existing user files in `~/.mia`.
    """
    home = (mia_home or get_mia_home()).resolve()
    home.mkdir(parents=True, exist_ok=True)
    for sub in ("bin", "memory", "memory/notes", "rules", "styles", "skills"):
        (home / sub).mkdir(parents=True, exist_ok=True)

    # 1. Seed default rules/*.md and styles/*.md if user dirs have no markdown files yet
    for folder in ("rules", "styles"):
        src_dir = APP_ROOT / folder
        dst_dir = home / folder
        if src_dir.is_dir() and not any(dst_dir.glob("*.md")):
            for md_file in sorted(src_dir.glob("*.md")):
                if not md_file.name.startswith("."):
                    shutil.copy2(md_file, dst_dir / md_file.name)

    # 2. Migrate legacy repo-local `.env` (with restrictive 0600 permissions)
    dst_env = home / ".env"
    src_env = APP_ROOT / ".env"
    if not dst_env.exists() and src_env.is_file():
        shutil.copy2(src_env, dst_env)
        try:
            os.chmod(dst_env, 0o600)
        except OSError:
            pass

    # 3. Migrate legacy repo-local `config/mcp_servers.json`
    dst_mcp = home / "mcp_servers.json"
    src_mcp = APP_ROOT / "config" / "mcp_servers.json"
    if not dst_mcp.exists() and src_mcp.is_file():
        shutil.copy2(src_mcp, dst_mcp)

    # 4. Migrate legacy repo-local `config/settings.json`, rebasing relative paths to `~/.mia`
    dst_settings = home / "settings.json"
    src_settings = APP_ROOT / "config" / "settings.json"
    if not dst_settings.exists() and src_settings.is_file():
        try:
            data = json.loads(src_settings.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                perms = data.setdefault("permissions", {})
                if isinstance(perms, dict):
                    if perms.get("bashWorkspaceDir") in (".", "./", str(APP_ROOT)):
                        perms["bashWorkspaceDir"] = ""
                    perms.setdefault("trustedDirectories", [])
                if isinstance(data.get("outputStyle"), dict):
                    data["outputStyle"]["stylesDir"] = str(home / "styles")
                if isinstance(data.get("rules"), dict):
                    data["rules"]["dir"] = str(home / "rules")
                if isinstance(data.get("skills"), dict):
                    data["skills"]["dir"] = str(home / "skills")
                if isinstance(data.get("mcp"), dict):
                    data["mcp"]["configPath"] = str(home / "mcp_servers.json")
                if isinstance(data.get("memory"), dict):
                    data["memory"]["dir"] = str(home / "memory")
                    data["memory"]["dbPath"] = str(home / "memory" / "agent.db")
                    data["memory"]["notesDir"] = str(home / "memory" / "notes")
                tmp = dst_settings.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                os.replace(tmp, dst_settings)
        except (OSError, json.JSONDecodeError) as e:
            logger.warning("Failed to migrate legacy settings.json into %s: %s", home, e)

    # 5. Migrate legacy repo-local SQLite history & facts on first run so user loses zero sessions
    dst_db = home / "memory" / "agent.db"
    src_db = APP_ROOT / "memory" / "agent.db"
    if not dst_db.exists() and src_db.is_file():
        shutil.copy2(src_db, dst_db)

    for mem_file in ("learned_facts.md", "profile.json"):
        src_f = APP_ROOT / "memory" / mem_file
        dst_f = home / "memory" / mem_file
        if not dst_f.exists() and src_f.is_file():
            shutil.copy2(src_f, dst_f)

    return home
