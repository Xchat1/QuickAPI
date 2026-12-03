"""Persist the dashboard's editable settings and publish them to running requests."""

import asyncio
import codecs
import hashlib
import io
import os
import secrets
import tempfile
from contextlib import contextmanager
from pathlib import Path

import yaml as pyyaml
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap
from ruamel.yaml.error import YAMLError
from ruamel.yaml.scalarstring import DoubleQuotedScalarString

from .config import _DEFAULTS, ConfigError, configured_modes


class SettingsError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


_SECTIONS = {
    "api_key": "api",
    "agent_modes": "quick",
    "max_concurrency": "server",
    "turn_timeout_seconds": "server",
}


def _validated(body: dict) -> dict:
    if not isinstance(body, dict) or body.keys() - _SECTIONS.keys() - {"revision"}:
        raise SettingsError("请求包含不支持的设置字段")
    if not isinstance(body.get("revision"), str) or not body["revision"]:
        raise SettingsError("保存设置需要 revision")
    changes = {key: value for key, value in body.items() if key != "revision"}
    for key, value in changes.items():
        if key == "agent_modes":
            if not isinstance(value, dict) or not all(
                isinstance(s, str) and s.strip() and s.isprintable()
                for pair in value.items()
                for s in pair
            ):
                raise SettingsError("模型别名和模式必须为非空文本")
            try:
                changes[key] = configured_modes(value)
            except ConfigError as exc:
                raise SettingsError("模型 ID 必须包含具体名称") from exc
        elif key == "api_key":
            # Leave room for the Bearer scheme in aiohttp's default 8190-byte header field.
            if isinstance(value, str) and len(value) > 8000:
                raise SettingsError("API 密钥最多支持 8000 个字符")
            if not isinstance(value, str) or any(not "!" <= char <= "~" for char in value):
                raise SettingsError("API 密钥仅支持可见 ASCII 字符（不含空格），清除时请传空字符串")
        elif type(value) is not int or not 1 <= value <= 2**63 - 1:
            raise SettingsError("并发数和超时时间必须是正整数")
    return changes


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _fingerprint(data: bytes | None) -> bytes | None:
    return hashlib.sha256(data).digest() if data is not None else None


def _conflict() -> SettingsError:
    return SettingsError("配置文件已在后台以外修改，请重启服务以载入最新配置", 409)


@contextmanager
def _exclusive(path: Path):
    # The sibling lock has a stable inode across atomic replacements, including
    # the first save when no YAML file exists yet. The lock contains no settings.
    lock_path = path.with_name(f".{path.name}.lock")
    with os.fdopen(os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600), "rb+") as handle:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX)
        yield  # Closing the descriptor releases the OS lock on either platform.


def _split_footer(text: str) -> tuple[str, str]:
    # A YAML round-trip parser attaches a final standalone comment to the last
    # key. Removing that alias would also remove the document footer. Only
    # detach column-zero comments, never text belonging to a block scalar.
    lines = text.splitlines(keepends=True)
    start = len(lines)
    for index in range(len(lines) - 1, -1, -1):
        if lines[index].startswith("#"):
            start = index
        elif lines[index].strip():
            break
    if start == 0:
        return text, ""
    return "".join(lines[:start]), "".join(lines[start:])


def _render(original: bytes | None, changes: dict) -> bytes:
    text = (original or b"").decode("utf-8-sig")
    writer = YAML(typ="rt")
    writer.preserve_quotes = True
    writer.indent(mapping=2, sequence=4, offset=2)
    if "\r\n" in text and "\n" not in text.replace("\r\n", ""):
        writer.line_break = "\r\n"
    content, footer = _split_footer(text)
    document = writer.load(content)
    if document is None:
        document = CommentedMap()
    expected = pyyaml.safe_load(text) or {}
    if not isinstance(document, CommentedMap) or not isinstance(expected, dict):
        raise SettingsError("配置文件必须是 YAML 映射", 500)

    for key, value in changes.items():
        group = _SECTIONS[key]
        section = document.get(group)
        if section is None:
            section = CommentedMap()
            document.insert(0, group, section)
        if not isinstance(section, CommentedMap):
            raise SettingsError("配置段格式无效", 500)
        if key == "agent_modes":
            # Preserve comments attached to retained aliases. Quote new strings
            # so model IDs such as 'on' survive the runtime's YAML 1.1 loader.
            models = section.get(key)
            if not isinstance(models, CommentedMap):
                models = CommentedMap()
                section.insert(0, key, models)
            for name in list(models):
                if name not in value:
                    del models[name]
            for name, mode in value.items():
                if models.get(name) != mode:
                    models[DoubleQuotedScalarString(name)] = DoubleQuotedScalarString(mode)
        else:
            item = DoubleQuotedScalarString(value) if isinstance(value, str) else value
            if key in section:
                section[key] = item
            else:
                section.insert(0, key, item)
        expected[group] = {**(expected.get(group) or {}), key: value}

    output = io.StringIO()
    if content.strip() and all(
        not line.strip() or line.lstrip().startswith("#") for line in content.splitlines()
    ):
        output.write(content if content.endswith("\n") else content + "\n")
    writer.dump(document, output)
    result = output.getvalue() + footer
    # Round-trip and runtime YAML parsers differ on implicit scalar types and
    # aliases. A save must never alter unrelated credentials or source options.
    if pyyaml.safe_load(result) != expected:
        raise SettingsError("保存会改变其他配置字段的含义，请手动检查 YAML", 409)
    prefix = codecs.BOM_UTF8 if original and original.startswith(codecs.BOM_UTF8) else b""
    return prefix + result.encode("utf-8")


class AdminSettings:
    def __init__(self, config: dict, path: Path):
        self._config = config
        self._path = Path(path).expanduser().absolute()
        self._lock = asyncio.Lock()
        self._revision = secrets.token_hex(16)
        try:
            self._target = self._path.resolve()
            self._known = _fingerprint(_read(self._target))
        except (OSError, RuntimeError):
            raise SettingsError("无法读取后台设置文件", 500) from None

    def view(self) -> dict:
        server = self._config["server"]
        return {
            "revision": self._revision,
            "api_key_set": bool(self._config["api"]["api_key"]),
            "agent_modes": dict(self._config["quick"]["agent_modes"]),
            "max_concurrency": server["max_concurrency"] or _DEFAULTS["server"]["max_concurrency"],
            "turn_timeout_seconds": (
                server["turn_timeout_seconds"]
                if server["turn_timeout_seconds"] > 0
                else _DEFAULTS["server"]["turn_timeout_seconds"]
            ),
        }

    def _save(self, changes: dict) -> bytes | None:
        try:
            if self._path.resolve() != self._target:
                raise _conflict()
            if not changes:
                if _fingerprint(_read(self._target)) != self._known:
                    raise _conflict()
                return self._known
            self._target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with _exclusive(self._target):
                original = _read(self._target)
                if _fingerprint(original) != self._known:
                    raise _conflict()
                updated = _render(original, changes)
                temporary = None
                try:
                    with tempfile.NamedTemporaryFile(
                        dir=self._target.parent, prefix=f".{self._target.name}.", delete=False
                    ) as handle:
                        temporary = Path(handle.name)
                        handle.write(updated)
                        handle.flush()
                        os.fsync(handle.fileno())
                    if self._path.resolve() != self._target or _read(self._target) != original:
                        raise _conflict()
                    os.replace(temporary, self._target)
                    temporary = None
                finally:
                    if temporary is not None:
                        temporary.unlink(missing_ok=True)
                return _fingerprint(updated)
        except (OSError, RuntimeError, UnicodeError, ValueError, YAMLError, pyyaml.YAMLError):
            raise SettingsError("无法保存配置文件，请检查文件格式及写入权限", 500) from None

    async def _commit(self, revision: str, requested: dict) -> dict:
        async with self._lock:
            if revision != self._revision:
                raise SettingsError("设置已更新，请刷新后重试", 409)
            changes = {
                key: value
                for key, value in requested.items()
                if self._config[_SECTIONS[key]][key] != value
            }
            known = await asyncio.to_thread(self._save, changes)
            if changes:
                for key, value in changes.items():
                    self._config[_SECTIONS[key]][key] = value
                self._known = known
                self._revision = secrets.token_hex(16)
            return self.view()

    async def update(self, body: dict) -> dict:
        changes = _validated(body)
        # A disconnected HTTP client must not interrupt publication to the live
        # config after its file was replaced by the worker thread.
        task = asyncio.create_task(self._commit(body["revision"], changes))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
            raise
