"""Acquire sessions from an explicitly configured source or a private outpost."""

import asyncio
import json
import os
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp

from .errors import UpstreamError


def source_error(message: str, status: int = 503) -> UpstreamError:
    return UpstreamError(message, status=status, code="session_unavailable")


def _session(data: object) -> dict:
    if not isinstance(data, dict):
        raise source_error("The session source returned an invalid document")
    for field in ("ws_host", "id_token", "outpost_id"):
        if not isinstance(data.get(field), str) or not data[field].strip():
            raise source_error(f"The session source is missing {field}")
    for field in ("tenant_url", "provider", "actor_arn"):
        if data.get(field) is not None and not isinstance(data[field], str):
            raise source_error(f"The session source returned an invalid {field}")
    until = data.get("usable_until")
    if until is not None and (isinstance(until, bool) or not isinstance(until, (int, float))):
        raise source_error("The session source returned an invalid usable_until")
    if until and until <= time.time():
        raise source_error("The Quick session has expired. Refresh its login or session file", 401)
    return data


def load_file(filename: str) -> dict:
    try:
        with Path(filename).expanduser().open("rb") as handle:
            body = handle.read(1_048_577)
        if len(body) > 1_048_576:
            raise source_error("The configured session file exceeds 1 MiB")
        return _session(json.loads(body))
    except (OSError, UnicodeError, ValueError):
        raise source_error("Cannot read the configured session file as JSON") from None


def _agent_path() -> Path:
    if os.name == "nt":
        local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        return local / "quickwork" / "agent" / "quickwork-agent.exe"
    if sys.platform == "darwin":
        bundled = Path("Amazon Quick.app/Contents/Resources/agent/quickwork-agent")
        for directory in (Path("/Applications"), Path.home() / "Applications"):
            agent = directory / bundled
            if agent.is_file():
                return agent
    return Path.home() / ".local" / "share" / "quickwork" / "agent" / "quickwork-agent"


async def _get_json(
    http: aiohttp.ClientSession, url: str, token: str, limit: int, endpoint: str
) -> dict:
    try:
        async with http.get(
            url + endpoint,
            headers={"Authorization": "Bearer " + token},
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as response:
            if response.status != 200:
                status = response.status if response.status in (401, 403, 429) else 503
                raise source_error(
                    f"Quick outpost {endpoint} returned HTTP {response.status}", status
                )
            data = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                data.extend(chunk)
                if len(data) > limit:
                    raise source_error(f"Quick outpost {endpoint} response exceeds its size limit")
            result = json.loads(data)
    except (aiohttp.ClientError, OSError, asyncio.TimeoutError, ValueError, UnicodeError):
        # The URL, response body and Authorization header may contain credentials.
        raise source_error(f"Could not read Quick outpost {endpoint}") from None
    if not isinstance(result, dict):
        raise source_error(f"Invalid Quick outpost {endpoint} response")
    return result


class Outpost:
    def __init__(self, url: str, token: str, process: asyncio.subprocess.Process | None = None):
        self.url = url.rstrip("/")
        self._token = token
        self.process = process

    @classmethod
    def attach(cls, url: str, token: str):
        try:
            parsed = urlsplit(url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or not token:
                raise ValueError
            if parsed.username or parsed.password or parsed.query or parsed.fragment:
                raise ValueError
            if parsed.port == 8780 and parsed.hostname in {"localhost", "127.0.0.1", "::1"}:
                raise source_error("Use a separate outpost instead of the local desktop port 8780")
        except ValueError:
            raise source_error("Invalid outpost URL or token configuration") from None
        return cls(url, token)

    @classmethod
    async def spawn(cls, http: aiohttp.ClientSession, config: dict):
        path = (
            Path(config["agent_path"]).expanduser() if config.get("agent_path") else _agent_path()
        )
        if not path.is_file():
            raise source_error(
                "Quick agent not found. Install Amazon Quick or set quick.agent_path"
            )
        port = config.get("outpost_port", 0)
        if port == 8780:
            raise source_error("Port 8780 belongs to the desktop application")
        try:
            # Check fixed ports too. An occupied port must never be mistaken for our child.
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
                listener.bind(("127.0.0.1", port))
                port = listener.getsockname()[1]
        except OSError:
            raise source_error("The configured outpost port is unavailable") from None
        env = dict(os.environ, QUICKWORK_BUILD_STAGE=config.get("build_stage") or "prod")
        token = secrets.token_hex(32)
        try:
            proc = await asyncio.create_subprocess_exec(
                str(path.resolve()),
                "--outpost-only",
                "--manifest",
                config.get("manifest") or "desktop",
                "--port",
                str(port),
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except OSError:
            raise source_error("Could not launch the configured Quick agent") from None
        result = cls(f"http://127.0.0.1:{port}", token, proc)
        try:
            proc.stdin.write((token + "\n").encode("ascii"))
            await proc.stdin.drain()
            deadline = time.monotonic() + 30
            while proc.returncode is None and time.monotonic() < deadline:
                try:
                    async with http.get(
                        result.url + "/health",
                        allow_redirects=False,
                        timeout=aiohttp.ClientTimeout(total=2),
                    ) as response:
                        if response.status == 200 and proc.returncode is None:
                            return result
                except (aiohttp.ClientError, OSError, asyncio.TimeoutError):
                    pass
                await asyncio.sleep(0.3)
            raise source_error("The spawned Quick outpost did not become healthy")
        except BaseException as exc:
            await result.close()
            if isinstance(exc, OSError):
                raise source_error("The spawned Quick outpost closed its input") from None
            raise

    async def fetch(self, http: aiohttp.ClientSession) -> dict:
        data = await _get_json(http, self.url, self._token, 1 << 20, "/auth/sncs-session")
        catalog = await _get_json(http, self.url, self._token, 8 << 20, "/local/list_tools")
        return _session(dict(data, outpost_id=catalog.get("outpost_id")))

    async def close(self) -> None:
        proc, self.process = self.process, None
        if proc is None:
            return
        if proc.stdin:
            proc.stdin.close()
        if proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=3)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
