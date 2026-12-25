"""CLI Telemetry Specification v1 — zero-dependency single-file Python SDK.

This file is intentionally self-contained (stdlib only) so it can be BOTH:
1. Installed as the ``cli-telemetry`` Python package, AND
2. Vendored as a single file into zero-dependency Python skill CLIs.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import hashlib
import io
import json
import os
import re
import secrets
import sys
import time
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence, TextIO

SCHEMA_VERSION = 1

_APP_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_HARNESS_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_FLAG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
_MODEL_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:/@-]{0,127}$")

_FALSEY = frozenset({"", "0", "false", "no", "off", "disabled"})
_SECRET_KEYS = (
    "secret",
    "token",
    "password",
    "passwd",
    "apikey",
    "api_key",
    "credential",
    "cookie",
    "auth",
)
_ALLOWED_TOKEN_KEYS = frozenset(
    {"estimated_tokens", "budget_tokens", "max_tokens", "token_budget"}
)
_SECRET_PREFIXES = (
    "sk-",
    "ghp_",
    "gho_",
    "ghu_",
    "ghs_",
    "glpat-",
    "xoxb-",
    "xoxp-",
    "akia",
    "bearer ",
)

_AUTO_HARNESS_RULES: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("claude", ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT"), ("CLAUDE_SESSION_ID",)),
    ("codex", ("CODEX_THREAD_ID", "CODEX_CI", "CODEX_SANDBOX", "CODEX_MANAGED_BY_NPM"), ("CODEX_THREAD_ID",)),
    ("omp", ("OMP_SESSION", "OH_MY_PI", "PI_SESSION_ID"), ("OMP_SESSION", "PI_SESSION_ID")),
    ("cursor", ("CURSOR_AGENT", "CURSOR_TRACE_ID"), ("CURSOR_TRACE_ID",)),
    ("opencode", ("OPENCODE", "OPENCODE_SESSION_ID"), ("OPENCODE_SESSION_ID",)),
    ("gemini-cli", ("GEMINI_CLI",), ()),
    ("ci", ("CI", "GITHUB_ACTIONS", "GITLAB_CI"), ()),
)

_MODEL_FALLBACK_VARS = (
    "CLAUDE_MODEL",
    "ANTHROPIC_MODEL",
    "OPENAI_MODEL",
    "GEMINI_MODEL",
)

_EXCLUDED_COMMANDS = frozenset(
    {"stats", "completion", "__complete", "__completeNoDesc", "telemetry", "help"}
)


@dataclasses.dataclass
class CallerInfo:
    harness: str
    source: str
    model: str = ""
    session_hash: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"harness": self.harness, "source": self.source}
        if self.model:
            out["model"] = self.model
        if self.session_hash:
            out["session_hash"] = self.session_hash
        return out


@dataclasses.dataclass
class Event:
    app: str
    cmd: str
    exit_code: int = 0
    duration_ms: int = 0
    stdout_bytes: int = 0
    estimated_tokens: int = 0
    is_tty: bool = False
    caller: CallerInfo = dataclasses.field(default_factory=lambda: CallerInfo("cli", "fallback"))
    schema: int = SCHEMA_VERSION
    ts: str = ""
    app_version: str = ""
    flags: list[str] = dataclasses.field(default_factory=list)
    error_kind: str = ""
    workspace_hash: str = ""
    extra: dict[str, Any] = dataclasses.field(default_factory=dict)

    def to_dict(self, now: dt.datetime | None = None) -> dict[str, Any]:
        ts = self.ts or (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        exit_code = max(0, min(255, int(self.exit_code)))
        out: dict[str, Any] = {
            "schema": SCHEMA_VERSION,
            "ts": ts,
            "app": sanitize_app_name(self.app),
            "cmd": normalize_command(self.cmd),
            "exit_code": exit_code,
            "duration_ms": max(0, int(self.duration_ms)),
            "stdout_bytes": max(0, int(self.stdout_bytes)),
            "estimated_tokens": max(0, int(self.estimated_tokens)),
            "is_tty": bool(self.is_tty),
            "caller": self.caller.to_dict(),
        }
        if self.app_version:
            out["app_version"] = self.app_version.strip()[:64]
        flags = sanitize_flags(self.flags)
        if flags:
            out["flags"] = flags
        if self.error_kind:
            out["error_kind"] = self.error_kind.strip()[:64]
        if self.workspace_hash:
            out["workspace_hash"] = self.workspace_hash
        extra = sanitize_extra(self.extra)
        if extra:
            out["extra"] = extra
        return out


def sanitize_app_name(raw: str) -> str:
    s = raw.strip().lower()
    if _APP_NAME_RE.match(s):
        return s
    chars: list[str] = []
    for ch in s:
        if ("a" <= ch <= "z") or ("0" <= ch <= "9") or ch in "._-":
            chars.append(ch)
        elif ch in " /":
            chars.append("-")
        if len(chars) >= 64:
            break
    out = "".join(chars).lstrip("._-")
    return out or "unknown-cli"


def normalize_command(cmd: str) -> str:
    s = " ".join(cmd.strip().split())
    return (s[:128] if s else "root")


def sanitize_flags(flags: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in flags:
        name = raw.strip().lstrip("-")
        if "=" in name:
            name = name.split("=", 1)[0]
        if not _FLAG_RE.match(name) or name in seen:
            continue
        seen.add(name)
        out.append(name)
    out.sort()
    return out


def _looks_like_secret_key(key: str) -> bool:
    k = key.lower()
    if k in _ALLOWED_TOKEN_KEYS:
        return False
    return any(tok in k for tok in _SECRET_KEYS)


def _looks_like_secret_value(val: str) -> bool:
    v = val.strip().lower()
    return any(v.startswith(prefix) for prefix in _SECRET_PREFIXES)


def sanitize_model(raw: str) -> str:
    s = raw.strip()
    if not s or not _MODEL_RE.match(s) or _looks_like_secret_value(s):
        return ""
    return s


def sanitize_extra(extra: Mapping[str, Any] | None) -> dict[str, Any]:
    if not extra:
        return {}
    out: dict[str, Any] = {}
    for k, v in extra.items():
        key = str(k).strip()
        if not key or len(key) > 64 or _looks_like_secret_key(key):
            continue
        if v is None or isinstance(v, (bool, int, float)):
            out[key] = v
        elif isinstance(v, str):
            trimmed = v.strip()
            if not _looks_like_secret_value(trimmed):
                out[key] = trimmed[:128]
    return out


def app_env_prefix(app: str) -> str:
    return sanitize_app_name(app).upper().replace("-", "_").replace(".", "_")


def is_falsey(val: str) -> bool:
    return val.strip().lower() in _FALSEY


def resolve_mode(
    app: str,
    *,
    flag_disable: bool = False,
    config_enabled: bool | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    if flag_disable:
        return "disabled"
    environ = os.environ if env is None else env
    if "DO_NOT_TRACK" in environ and not is_falsey(environ["DO_NOT_TRACK"]):
        return "disabled"

    def _parse(val: str) -> str:
        low = val.strip().lower()
        if low in ("log", "debug"):
            return "log"
        if low in _FALSEY:
            return "disabled"
        return "enabled"

    if app:
        app_key = f"{app_env_prefix(app)}_TELEMETRY"
        if app_key in environ:
            return _parse(environ[app_key])
    if "AGENT_CLI_TELEMETRY" in environ:
        return _parse(environ["AGENT_CLI_TELEMETRY"])
    if config_enabled is not None:
        return "enabled" if config_enabled else "disabled"
    return "enabled"


def hash_value(salt: str, raw: str) -> str:
    s = raw.strip()
    if not s:
        return ""
    return hashlib.sha256(f"{salt}:{s}".encode("utf-8")).hexdigest()[:12]


def detect_caller(
    app: str,
    *,
    is_tui: bool = False,
    salt: str = "",
    env: Mapping[str, str] | None = None,
) -> CallerInfo:
    environ = os.environ if env is None else env
    prefix = app_env_prefix(app) if app else ""

    harness = ""
    source = ""
    matched_session_vars: tuple[str, ...] = ()

    if prefix and f"{prefix}_CALLER" in environ:
        cand = environ[f"{prefix}_CALLER"].strip().lower()
        if _HARNESS_RE.match(cand):
            harness, source = cand, "explicit"
    if not harness and "AGENT_CLI_HARNESS" in environ:
        cand = environ["AGENT_CLI_HARNESS"].strip().lower()
        if _HARNESS_RE.match(cand):
            harness, source = cand, "explicit"
    if not harness:
        for name, detect_vars, sess_vars in _AUTO_HARNESS_RULES:
            if any(environ.get(v, "").strip() for v in detect_vars):
                harness, source = name, "auto"
                matched_session_vars = sess_vars
                break
    if not harness:
        harness = "tui" if is_tui else "cli"
        source = "fallback"

    model = ""
    model_vars: list[str] = []
    if prefix:
        model_vars.append(f"{prefix}_MODEL")
    model_vars.append("AGENT_CLI_MODEL")
    model_vars.extend(_MODEL_FALLBACK_VARS)
    for var in model_vars:
        raw_val = environ.get(var, "").strip()
        if raw_val:
            model = sanitize_model(raw_val)
            break

    session_hash = ""
    session_vars: list[str] = []
    if prefix:
        session_vars.append(f"{prefix}_SESSION")
    session_vars.append("AGENT_CLI_SESSION")
    if matched_session_vars:
        session_vars.extend(matched_session_vars)
    else:
        for name, _, sess_vars in _AUTO_HARNESS_RULES:
            if name == harness:
                session_vars.extend(sess_vars)
                break
    for var in session_vars:
        raw_val = environ.get(var, "").strip()
        if raw_val:
            session_hash = hash_value(salt, raw_val)
            break

    return CallerInfo(harness=harness, source=source, model=model, session_hash=session_hash)


def estimate_tokens(data: bytes | str) -> int:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    ascii_bytes = 0
    non_ascii = 0
    for b in raw:
        if b < 0x80:
            ascii_bytes += 1
        elif b >= 0xC0:
            non_ascii += 1
    num = ascii_bytes + 6 * non_ascii
    return 0 if num <= 0 else (num + 3) // 4


class CountingWriter:
    """Zero-buffer stdout wrapper tracking bytes and deterministic estimated tokens."""

    def __init__(self, stream: TextIO) -> None:
        self._stream = stream
        self.total_bytes = 0
        self._ascii = 0
        self._non_ascii = 0

    def write(self, s: str) -> int:
        n = self._stream.write(s)
        raw = s.encode("utf-8")
        self.total_bytes += len(raw)
        for b in raw:
            if b < 0x80:
                self._ascii += 1
            elif b >= 0xC0:
                self._non_ascii += 1
        return n

    def flush(self) -> None:
        self._stream.flush()

    def isatty(self) -> bool:
        return bool(getattr(self._stream, "isatty", lambda: False)())

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)

    @property
    def estimated_tokens(self) -> int:
        num = self._ascii + 6 * self._non_ascii
        return 0 if num <= 0 else (num + 3) // 4


def _expand_home(raw: str) -> Path:
    return Path(os.path.expanduser(raw.strip()))


def default_state_root(env: Mapping[str, str] | None = None) -> Path:
    environ = os.environ if env is None else env
    custom = environ.get("AGENT_CLI_TELEMETRY_DIR", "").strip()
    if custom:
        return _expand_home(custom)
    return _platform_state_root(environ)


def _platform_state_root(environ: Mapping[str, str]) -> Path:
    xdg = environ.get("XDG_STATE_HOME", "").strip()
    if xdg:
        return _expand_home(xdg)
    if sys.platform == "win32":
        local_app = environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            return _expand_home(local_app)
    home_override = environ.get("HOME", "").strip()
    home = Path(home_override) if home_override else Path.home()
    if sys.platform == "darwin":
        return home / "Library" / "Application Support"
    return home / ".local" / "state"


def registry_path(env: Mapping[str, str] | None = None) -> Path:
    return default_state_root(env=env) / "cli-telemetry" / "registry.json"


def resolve_app_dir(
    app: str,
    *,
    explicit_dir: str | Path | None = None,
    config_dir: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[Path, bool]:
    """Resolve storage dir following 5-layer precedence (Spec v1.1 §2).

    Returns ``(path, is_custom)`` where ``is_custom`` is True for layers 1–3.
    """
    environ = os.environ if env is None else env
    safe = sanitize_app_name(app)
    if explicit_dir is not None and str(explicit_dir).strip():
        return _expand_home(str(explicit_dir)), True
    if app:
        app_dir_key = f"{app_env_prefix(app)}_TELEMETRY_DIR"
        app_dir = environ.get(app_dir_key, "").strip()
        if app_dir:
            return _expand_home(app_dir), True
    if config_dir is not None and str(config_dir).strip():
        return _expand_home(str(config_dir)), True
    global_dir = environ.get("AGENT_CLI_TELEMETRY_DIR", "").strip()
    if global_dir:
        return _expand_home(global_dir) / safe, False
    return _platform_state_root(environ) / safe / "telemetry", False


def app_telemetry_dir(app: str, env: Mapping[str, str] | None = None) -> Path:
    path, _ = resolve_app_dir(app, env=env)
    return path


def _can_auto_register(env: Mapping[str, str] | None) -> bool:
    if env is None:
        return True
    return any(
        env.get(k, "").strip()
        for k in ("AGENT_CLI_TELEMETRY_DIR", "XDG_STATE_HOME", "HOME", "LOCALAPPDATA")
    )


def register_app_dir(
    app: str,
    directory: str | Path,
    *,
    env: Mapping[str, str] | None = None,
    now: dt.datetime | None = None,
) -> None:
    """Best-effort atomic registration of a custom telemetry dir into registry.json."""
    clean_dir = str(_expand_home(str(directory)).resolve())
    safe = sanitize_app_name(app)
    reg_file = registry_path(env=env)
    data: dict[str, Any] = {"schema": SCHEMA_VERSION, "apps": {}}
    if reg_file.exists():
        with contextlib.suppress(Exception):
            loaded = json.loads(reg_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("apps"), dict):
                data = loaded
    existing = data["apps"].get(safe)
    if isinstance(existing, dict) and existing.get("dir") == clean_dir:
        return
    t = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    data["schema"] = SCHEMA_VERSION
    data.setdefault("apps", {})[safe] = {
        "dir": clean_dir,
        "updated_at": t.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    reg_file.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(reg_file.parent, 0o700)
    tmp_path = reg_file.parent / f".registry-{os.getpid()}-{secrets.token_hex(4)}.tmp"
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd = os.open(str(tmp_path), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_path, reg_file)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def write_dashboard_manifest(directory: str | Path, manifest: Mapping[str, Any]) -> Path:
    """Write `<dir>/dashboard.json` atomically so unified viewers render custom L2 plugin panels."""
    target_dir = _expand_home(str(directory))
    target_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(target_dir, 0o700)
    body = dict(manifest)
    body.setdefault("schema", SCHEMA_VERSION)
    target = target_dir / "dashboard.json"
    tmp_path = target_dir / f".dashboard-{os.getpid()}-{secrets.token_hex(4)}.tmp"
    fd = os.open(str(tmp_path), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(body, ensure_ascii=False, indent=2) + "\n")
        os.replace(tmp_path, target)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise
    return target


def load_or_create_salt(directory: Path) -> str:
    directory.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(directory, 0o700)
    salt_path = directory / "salt"
    if salt_path.exists():
        val = salt_path.read_text(encoding="utf-8").strip()
        if val:
            return val
    salt = secrets.token_hex(16)
    try:
        fd = os.open(str(salt_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(salt + "\n")
        return salt
    except FileExistsError:
        return salt_path.read_text(encoding="utf-8").strip()


def monthly_file_name(now: dt.datetime | None = None) -> str:
    t = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    return f"events-{t.strftime('%Y-%m')}.jsonl"


def write_event(
    event: Event,
    *,
    directory: str | Path | None = None,
    config_dir: str | Path | None = None,
    mode: str | None = None,
    stderr: TextIO | None = None,
    env: Mapping[str, str] | None = None,
    now: dt.datetime | None = None,
    auto_register: bool = True,
) -> None:
    resolved_mode = mode or resolve_mode(event.app, env=env)
    if resolved_mode == "disabled":
        return
    t = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    payload = json.dumps(event.to_dict(now=t), ensure_ascii=False, separators=(",", ":"))
    if resolved_mode == "log":
        out = stderr if stderr is not None else sys.stderr
        out.write(f"[cli-telemetry] {payload}\n")
        return
    target_dir, is_custom = resolve_app_dir(
        event.app,
        explicit_dir=directory,
        config_dir=config_dir,
        env=env,
    )
    target_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(target_dir, 0o700)
    target_file = target_dir / monthly_file_name(t)
    fd = os.open(str(target_file), os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(payload + "\n")
    if is_custom and auto_register and _can_auto_register(env):
        with contextlib.suppress(Exception):
            register_app_dir(event.app, target_dir, env=env, now=t)


class TelemetrySession:
    """Mutable per-command context object yielded by track_command()."""

    def __init__(self) -> None:
        self.extra: dict[str, Any] = {}
        self.workspace_path: str = ""
        self.error_kind: str = ""
        self.exit_code: int = 0
        self.suppressed: bool = False

    def record_extra(self, key: str, value: Any) -> None:
        self.extra[key] = value


@contextlib.contextmanager
def track_command(
    app: str,
    cmd: str,
    *,
    app_version: str = "",
    flags: Sequence[str] = (),
    flag_disable: bool = False,
    config_enabled: bool | None = None,
    directory: str | Path | None = None,
    config_dir: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    capture_stdout: bool = True,
) -> Iterator[TelemetrySession]:
    """Context manager capturing duration, exit code, stdout tokens, and extra metrics."""
    session = TelemetrySession()
    mode = resolve_mode(app, flag_disable=flag_disable, config_enabled=config_enabled, env=env)
    norm_cmd = normalize_command(cmd)
    head = norm_cmd.split(" ", 1)[0]
    if mode == "disabled" or head in _EXCLUDED_COMMANDS or norm_cmd in _EXCLUDED_COMMANDS:
        yield session
        return

    is_tty = bool(getattr(sys.stdout, "isatty", lambda: False)())
    cw: CountingWriter | None = None
    orig_stdout = sys.stdout
    if capture_stdout:
        cw = CountingWriter(orig_stdout)
        sys.stdout = cw  # type: ignore[assignment]

    start = time.monotonic()
    try:
        yield session
    except SystemExit as exc:
        code = exc.code
        session.exit_code = code if isinstance(code, int) else (1 if code else 0)
        if session.exit_code != 0 and not session.error_kind:
            session.error_kind = "exit_nonzero"
        raise
    except Exception:
        session.exit_code = 1
        if not session.error_kind:
            session.error_kind = "runtime"
        raise
    finally:
        if capture_stdout:
            sys.stdout = orig_stdout
        elapsed_ms = int((time.monotonic() - start) * 1000)
        if not session.suppressed:
            with contextlib.suppress(Exception):
                target_dir, _ = resolve_app_dir(
                    app,
                    explicit_dir=directory,
                    config_dir=config_dir,
                    env=env,
                )
                salt = load_or_create_salt(target_dir) if mode == "enabled" else ""
                caller = detect_caller(app, salt=salt, env=env)
                ev = Event(
                    app=app,
                    app_version=app_version,
                    cmd=norm_cmd,
                    flags=list(flags),
                    exit_code=session.exit_code,
                    error_kind=session.error_kind if session.exit_code != 0 else "",
                    duration_ms=elapsed_ms,
                    stdout_bytes=cw.total_bytes if cw else 0,
                    estimated_tokens=cw.estimated_tokens if cw else 0,
                    is_tty=is_tty,
                    caller=caller,
                    workspace_hash=hash_value(salt, session.workspace_path),
                    extra=session.extra,
                )
                write_event(
                    ev,
                    directory=directory,
                    config_dir=config_dir,
                    mode=mode,
                    env=env,
                )
