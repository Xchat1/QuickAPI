"""Load and validate the shared YAML configuration."""

import os
import sys
from copy import deepcopy
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from .model_ids import US_ANTHROPIC_PREFIX, public_model_id


class ConfigError(ValueError):
    pass


_ACCOUNT = {
    "name": "",
    "outpost_url": "",
    "outpost_token": "",
    "session_file": "",
    "cooldown_seconds": 0,
}


def configured_modes(mapping: dict) -> dict:
    # An explicit alias list keeps the original "quick" fallback, including
    # when an administrator removes one of the optional presets in the UI.
    modes = {"quick": "smart"}
    for name, mode in mapping.items():
        model_id = public_model_id(name)
        if not model_id:
            raise ConfigError("model ID requires a name after the provider prefix")
        # A deliberately configured short ID wins over its legacy spelling.
        modes[model_id] = mapping.get(model_id, mode)
    return modes


_DEFAULTS = {
    "server": {"listen": "127.0.0.1:8377", "max_concurrency": 16, "turn_timeout_seconds": 600},
    "api": {"api_key": ""},
    "quick": {
        "agent_path": "",
        "manifest": "desktop",
        "build_stage": "prod",
        "outpost_port": 0,
        "outpost_url": "",
        "outpost_token": "",
        "session_file": "",
        "surface_type": "QUICK_WORK_DESKTOP_WINDOWS",
        "channel": "prod",
        "origin": "https://quick.aws.com",
        "user_timezone": "Asia/Shanghai",
        "user_locale": "zh-CN",
        "default_agent_mode": "smart",
        "thinking_effort": "",
        "agent_modes": {
            "quick": "smart",
            "quick-fast": "fast",
            "quick-balanced": "balanced",
            "quick-smart": "smart",
        },
        "models": [],
        "strict_handshake": False,
        "handshake_timeout_seconds": 10,
        "session_ttl_seconds": 600,
        "proxy": "",
        "accounts": [],
        "cooldown_seconds": 60,
        "health_probe_seconds": 300,
        "conn_idle_ttl_seconds": 3600,
        "max_pooled_conns": 256,
        "session_affinity_ttl_seconds": 0,
    },
    "debug": {"enabled": False, "retention_days": 14, "log_frames": False},
    "tools": {
        "mode": "auto",
        "max_tool_rounds": 4,
        "files": {"enabled": False, "root": ""},
        "bash": {"enabled": False, "allow": [], "cwd": "", "timeout_seconds": 60},
    },
}


def config_path(explicit: str | None = None) -> Path:
    configured = explicit or os.environ.get("QUICKAPI_CONFIG")
    if configured:
        return Path(configured).expanduser()
    if Path("config.yaml").is_file():
        return Path("config.yaml")
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "quickapi" / "config.yaml"


def state_path(explicit: str | None = None) -> Path:
    configured = explicit or os.environ.get("QUICKAPI_STATE_DIR")
    if configured:
        return Path(configured).expanduser()
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    return base / "quickapi" / "python"


def listen_address(address: str) -> tuple[str, int]:
    try:
        fields = urlsplit("//" + address)
        port = fields.port
    except ValueError:
        raise ConfigError("server.listen requires host:port or [IPv6]:port") from None
    if (
        port is None
        or fields.username is not None
        or fields.path
        or fields.query
        or fields.fragment
    ):
        raise ConfigError("server.listen requires host:port or [IPv6]:port")
    return fields.hostname or "0.0.0.0", port


def _merge(defaults: dict, values: dict, prefix: str = "") -> dict:
    if not isinstance(values, dict):
        raise ConfigError(f"{prefix.rstrip('.') or 'config'} must be a YAML mapping")
    result = deepcopy(defaults)
    for key, value in values.items():
        if key not in defaults:
            raise ConfigError(
                f"unknown configuration field in {prefix.rstrip('.') or 'config'}: {key}"
            )
        name = prefix + key
        default = defaults[key]
        # Empty YAML sections (api:, tools:) use the defaults.
        if value is None and isinstance(default, dict):
            continue
        if type(value) is not type(default):
            raise ConfigError(f"{name} must be {type(default).__name__}")
        if name == "quick.accounts":
            result[key] = [
                _merge(_ACCOUNT, account, f"quick.accounts[{i}].")
                for i, account in enumerate(value)
            ]
        elif name == "quick.agent_modes":
            if not all(
                isinstance(k, str) and k and isinstance(v, str) and v for k, v in value.items()
            ):
                raise ConfigError(
                    "quick.agent_modes requires nonempty model names and mode strings"
                )
            result[key] = configured_modes(value)
        elif isinstance(default, dict):
            result[key] = _merge(default, value, name + ".")
        elif isinstance(default, list) and not all(isinstance(item, str) for item in value):
            raise ConfigError(f"{name} requires a list of strings")
        elif name == "quick.models":
            if US_ANTHROPIC_PREFIX in value:
                raise ConfigError("quick.models requires a name after the provider prefix")
            result[key] = list(dict.fromkeys(public_model_id(item) for item in value))
        else:
            result[key] = value
    return result


def load_config(explicit: str | None = None) -> dict:
    path = config_path(explicit)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        if explicit or os.environ.get("QUICKAPI_CONFIG"):
            raise ConfigError(f"configuration file not found: {path}") from None
        raw = None
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}" if mark else ""
        raise ConfigError(f"invalid YAML in {path}{where}") from None
    cfg = _merge(_DEFAULTS, {} if raw is None else raw)
    listen_address(cfg["server"]["listen"])
    quick = cfg["quick"]
    configured_quick = (raw or {}).get("quick") or {}
    if (
        sys.platform == "darwin"
        and "surface_type" not in configured_quick
        and not any(quick[key] for key in ("outpost_url", "session_file", "accounts"))
    ):
        quick["surface_type"] = "QUICK_WORK_DESKTOP_MAC"
    sources = [("quick", quick)]
    sources.extend((f"quick.accounts[{i}]", a) for i, a in enumerate(quick["accounts"]))
    for name, source in sources:
        if bool(source["outpost_url"]) != bool(source["outpost_token"]):
            raise ConfigError(f"{name}: outpost_url and outpost_token must be configured together")
        if source["outpost_url"] and source["session_file"]:
            raise ConfigError(f"{name}: choose one session source")
        if source["outpost_url"]:
            try:
                url = urlsplit(source["outpost_url"])
                _ = url.port
            except ValueError:
                raise ConfigError(f"{name}.outpost_url is invalid") from None
            if (
                url.scheme not in {"http", "https"}
                or not url.hostname
                or url.username is not None
                or url.query
                or url.fragment
            ):
                raise ConfigError(f"{name}.outpost_url requires an HTTP(S) base URL")
    if not 0 <= quick["outpost_port"] <= 65535 or quick["outpost_port"] == 8780:
        raise ConfigError(
            "quick.outpost_port must be 0 or an available port other than the desktop port 8780"
        )
    if cfg["server"]["max_concurrency"] < 0:
        raise ConfigError("server.max_concurrency must be nonnegative")
    tools = cfg["tools"]
    if tools["max_tool_rounds"] < 0:
        raise ConfigError("tools.max_tool_rounds must be nonnegative")
    if tools["mode"] not in {"", "auto", "passthrough", "server"}:
        raise ConfigError("tools.mode must be auto, passthrough or server")
    if tools["bash"]["enabled"]:
        raise ConfigError(
            "this Python adapter serves Bash through client-declared tools; set tools.bash.enabled to false"
        )
    if tools["files"]["enabled"] and not Path(tools["files"]["root"] or ".").is_dir():
        raise ConfigError("tools.files.root must point to an existing directory")
    return cfg
