"""Optional tool rounds for files inside the configured workspace."""

import asyncio
import fnmatch
import json
import os
import tempfile
import threading
from contextlib import aclosing
from pathlib import Path
from uuid import uuid4

from .api_prompt import parse_tool_calls, tools_instruction
from .bridge import normalize_conversation_id
from .errors import UpstreamError
from .exact_model import verified_turn

_EDIT_LOCK = threading.Lock()
_MAX_BYTES = 1024 * 1024
_MAX_RESULT = 32000
_FIELDS = {
    "Read": {"file_path": "string", "offset": "integer", "limit": "integer"},
    "Write": {"file_path": "string", "content": "string"},
    "Edit": {"file_path": "string", "old_string": "string", "new_string": "string"},
    "LS": {"path": "string"},
    "Glob": {"pattern": "string", "path": "string"},
    "Grep": {"pattern": "string", "path": "string", "glob": "string"},
}
_DESCRIPTIONS = {
    "Read": "Read a UTF-8 file. Optional offset is the 1-based first line.",
    "Write": "Create or replace a UTF-8 file.",
    "Edit": "Replace the first exact occurrence of old_string in a UTF-8 file.",
    "LS": "List a workspace directory.",
    "Glob": "Find files by shell wildcard pattern, for example *.py.",
    "Grep": "Search UTF-8 files for literal text, optionally filtering file names with glob.",
}
_SCHEMAS = [
    {
        "name": name,
        "description": _DESCRIPTIONS[name],
        "input_schema": {
            "type": "object",
            "properties": {key: {"type": t} for key, t in fields.items()},
        },
    }
    for name, fields in _FIELDS.items()
]


def _read(path: Path) -> str:
    if not path.is_file():
        raise ValueError("expected a regular file")
    with path.open("rb") as source:
        raw = source.read(_MAX_BYTES + 1)
    if len(raw) > _MAX_BYTES:
        raise ValueError("file exceeds 1 MiB")
    return raw.decode("utf-8")


def _write(path: Path, content: str):
    raw = content.encode("utf-8")
    if len(raw) > _MAX_BYTES:
        raise ValueError("file exceeds 1 MiB")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and not path.is_file():
        raise ValueError("expected a regular file")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        name = Path(tmp.name)
        try:
            tmp.write(raw)
            tmp.close()
            if path.exists():
                name.chmod(path.stat().st_mode & 0o777)
            name.replace(path)
        finally:
            name.unlink(missing_ok=True)
    return f"wrote {len(raw)} bytes"


def _files(base: Path):
    for directory, _, names in os.walk(base, followlinks=False):
        for name in sorted(names):
            item = Path(directory) / name
            if not item.is_symlink() and item.is_file():
                yield item


def execute(root: Path, name: str, args: dict) -> str:
    root = root.resolve(strict=True)
    directory_tool = name in {"LS", "Glob", "Grep"}
    raw = args.get("file_path") or args.get("path") or ("." if directory_tool else "")
    if not isinstance(raw, str) or not raw:
        raise ValueError("path is required")
    path = (root / raw).resolve()
    if not path.is_relative_to(root):
        raise ValueError("path is outside the configured workspace")
    for field, kind in _FIELDS[name].items():
        if field in args and type(args[field]) is not (str if kind == "string" else int):
            raise ValueError(f"invalid value for {field}")
    if name == "Read":
        lines = _read(path).splitlines(keepends=True)
        start = max(0, args.get("offset", 1) - 1)
        limit = args.get("limit", 0)
        return "".join(lines[start : start + limit if limit > 0 else None])[:_MAX_RESULT]
    if name == "Write":
        with _EDIT_LOCK:
            return _write(path, args["content"])
    if name == "Edit":
        old = args["old_string"]
        with _EDIT_LOCK:
            original = _read(path)
            if not old or old not in original:
                raise ValueError("old_string is empty or was not found")
            return _write(path, original.replace(old, args["new_string"], 1))
    if not path.is_dir():
        raise ValueError("expected a directory")
    if name == "LS":
        return "\n".join(sorted(entry.name for entry in path.iterdir()))[:_MAX_RESULT]
    pattern = args["pattern"]
    if not pattern:
        raise ValueError("pattern is required")
    matches = []
    for item in _files(path):
        relative = item.relative_to(root).as_posix()
        if name == "Glob":
            if item.relative_to(path).match(pattern) or fnmatch.fnmatch(relative, pattern):
                matches.append(relative)
        elif fnmatch.fnmatch(item.name, args.get("glob", "*")):
            try:
                lines = _read(item).splitlines()
            except (OSError, ValueError):
                continue
            for number, line in enumerate(lines, 1):
                if pattern in line:
                    matches.append(f"{relative}:{number}:{line[:500]}")
                    if len(matches) >= 200:
                        break
        if len(matches) >= 200:
            break
    return "\n".join(matches)[:_MAX_RESULT] or "no matches"


def _bridge_turn(bridge, kwargs, expected_model, prior_usage=None):
    events = bridge.turn(**kwargs)
    if expected_model:
        return verified_turn(events, expected_model, prior_usage=prior_usage)
    return events


async def serve_turn(bridge, settings, *, client_tools: bool, expected_model=None, **kwargs):
    files = settings.get("files") or {}
    mode = settings.get("mode") or "auto"
    enabled = (
        files.get("enabled") and mode != "passthrough" and (mode == "server" or not client_tools)
    )
    if not enabled:
        async with aclosing(_bridge_turn(bridge, kwargs, expected_model)) as events:
            async for event in events:
                yield event
        return

    key = normalize_conversation_id(kwargs.get("conversation_id"))
    kwargs["conversation_id"] = key or str(uuid4())
    try:
        async with aclosing(
            _file_rounds(bridge, files, settings, kwargs, expected_model)
        ) as events:
            async for event in events:
                yield event
    finally:
        if key is None:
            await bridge.discard_conversation(kwargs["conversation_id"])


async def _file_rounds(bridge, files, settings, kwargs, expected_model):
    kwargs["prompt"] = tools_instruction(_SCHEMAS) + kwargs["prompt"]
    limit = settings.get("max_tool_rounds", 4) or 4
    root = Path(files.get("root") or ".")
    totals = {}
    for round_index in range(limit + 1):
        text = []
        completed = False
        usage = {}
        async with aclosing(_bridge_turn(bridge, kwargs, expected_model, totals)) as events:
            async for kind, value in events:
                if kind == "text":
                    text.append(value)
                elif kind == "usage":
                    if expected_model:
                        # A turn may report cumulative counters across several sparse snapshots.
                        usage.update(value)
                    else:
                        usage = value
                elif kind == "thinking" and not expected_model:
                    yield kind, value
                elif kind == "done":
                    completed = True
        if not completed:
            raise UpstreamError("Quick closed the file tool round before completion")
        for name in (
            "input_tokens",
            "output_tokens",
            "cache_read_input_tokens",
            "cache_write_input_tokens",
            "cost_usd",
        ):
            if isinstance(usage.get(name), (int, float)):
                totals[name] = totals.get(name, 0) + usage[name]
        reply = "".join(text)
        calls = parse_tool_calls(reply, set(_FIELDS))
        if not calls:
            yield "text", reply
            if usage or totals:
                yield "usage", {**usage, **totals}
            yield "done", None
            return
        if round_index == limit:
            raise UpstreamError(
                "file tool round limit reached", status=502, code="tool_round_limit"
            )
        results = []
        for call in calls:
            try:
                output = await asyncio.to_thread(execute, root, call["name"], call["input"])
                is_error = False
            except (KeyError, ValueError, TypeError, OSError, RuntimeError) as exc:
                output = f"file operation failed ({type(exc).__name__})"
                if isinstance(exc, (ValueError, KeyError)) and not isinstance(exc, UnicodeError):
                    output = str(exc)
                is_error = True
            results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": call["id"],
                    "is_error": is_error,
                    "content": output,
                }
            )
        followup = "Tool results:\n" + json.dumps(results, ensure_ascii=False)
        kwargs.update(prompt=followup, tail="", final="", attachments=[])
