"""Command-line entry point for serving and probing a Quick account."""

import argparse
import asyncio
import json
import logging
import sys
from contextlib import aclosing

from aiohttp import web

from . import __version__
from .app import create_app
from .bridge import Bridge
from .client_keys import ClientKeyError
from .config import ConfigError, config_path, listen_address, load_config, state_path
from .errors import UpstreamError
from .model_ids import public_model_id


async def probe(config: dict, prompt: str):
    bridge = Bridge(config)
    usage = {}
    try:
        await bridge.start()
        events = bridge.turn(
            prompt=prompt,
            agent_mode=config["quick"]["default_agent_mode"],
            thinking_effort=config["quick"]["thinking_effort"],
            attachments=[],
            conversation_id=None,
        )
        async with aclosing(events):
            async for kind, data in events:
                if kind == "text":
                    print(data, end="", flush=True)
                elif kind == "usage":
                    usage = dict(data)
                    if "resolved_model_id" in usage:
                        usage["resolved_model_id"] = public_model_id(usage["resolved_model_id"])
        print()
        if usage:
            print(json.dumps(usage, ensure_ascii=False))
    finally:
        await bridge.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="quickapi", description="Serve an Amazon Quick session through /v1."
    )
    parser.add_argument("-config", "--config", metavar="PATH", help="YAML configuration file")
    parser.add_argument(
        "-state-dir",
        "--state-dir",
        metavar="DIR",
        help="directory for API keys, usage and debug records",
    )
    parser.add_argument(
        "-probe", "--probe", action="store_true", help="send one upstream turn and exit"
    )
    parser.add_argument("-probe-text", "--probe-text", default="Reply with exactly: PONG")
    parser.add_argument("-version", "--version", action="version", version=__version__)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    try:
        config = load_config(args.config)
        if args.probe:
            asyncio.run(probe(config, args.probe_text))
        else:
            host, port = listen_address(config["server"]["listen"])
            web.run_app(
                create_app(
                    config, state_path(args.state_dir), settings_path=config_path(args.config)
                ),
                host=host,
                port=port,
                access_log=None,
                handler_cancellation=True,
                shutdown_timeout=10,
            )
    except (ConfigError, ClientKeyError, OSError, UpstreamError) as exc:
        print(f"quickapi: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0
