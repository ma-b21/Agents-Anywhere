"""Child of the opt-in loopback Server bridge, using the Connector interpreter."""

from __future__ import annotations

import asyncio
import contextlib
import json
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

from test_opencode_native import isolated_service

from connector.core.config import ConnectorConfig
from connector.logging import logger
from connector.runtimes.opencode.discovery import read_registration
from connector.runtimes.opencode.provider import OpenCodeProvider
from connector.server.client import BackendRpcClient


def write(value):
    print(json.dumps(value), flush=True)


async def command(native, request):
    model = native.model
    match request["action"]:
        case "pause":
            model.pause()
        case "release":
            model.release.set()
        case "entered":
            return await asyncio.to_thread(model.entered.wait, 10)
        case "question":
            model.tool = (
                "question",
                {
                    "questions": [
                        {
                            "header": "Choice",
                            "question": "Select a color",
                            "options": [
                                {"label": "Blue", "description": "First"},
                                {"label": "Red", "description": "Second"},
                            ],
                        }
                    ]
                },
            )
        case "permission":
            path = native.project / "fixture.txt"
            path.write_text("synthetic", encoding="utf-8")
            model.tool = ("read", {"path": str(path)})
        case "writes":
            return native.writes
        case "calls":
            return model.calls
        case "cli":
            # The child can only see the disposable registration and local model.
            assert read_registration(native.path).pid == native.child.pid
            result = await asyncio.to_thread(
                subprocess.run,
                [
                    str(native.cli),
                    "run",
                    "--session",
                    request["session"],
                    "native turn",
                ],
                env=native.env,
                cwd=native.project,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                timeout=20,
            )
            assert read_registration(native.path).pid == native.child.pid
            return result.returncode
        case "history":
            async with native.client(read_registration(native.path).endpoint) as client:
                rows = (await client.message_page(request["session"], limit=100))[
                    "data"
                ]
                return [[r["id"], r.get("text")] for r in rows if r["type"] == "user"]
        case _:
            raise AssertionError("Unexpected bridge request")
    return True


async def main():
    logger.remove()
    config = json.loads(sys.stdin.readline())
    endpoint = urlsplit(config["url"])
    assert endpoint.scheme == "http" and endpoint.netloc == f"127.0.0.1:{endpoint.port}"
    root = Path.cwd().resolve()
    async with isolated_service(root, attach=False) as native:
        provider = OpenCodeProvider(
            environment=native.env,
            client_factory=native.client,
            service_launcher=native.launcher,
        )
        connector = BackendRpcClient(
            ConnectorConfig(
                config["url"],
                config["id"],
                config["token"],
                reconnect_seconds=0.3,
                state_path=str(root / "state.json"),
            ),
            agent_runtime_providers=(provider,),
            preferences_reader=dict,
        )
        task = asyncio.create_task(connector.run_forever())
        try:
            write({"project": str(native.project), "cli": str(native.cli)})
            while line := await asyncio.to_thread(sys.stdin.readline):
                if task.done():
                    await task
                    raise AssertionError("Connector stopped")
                request = json.loads(line)
                if request["action"] == "stop":
                    break
                write(await command(native, request))
        finally:
            native.model.release.set()
            supervisor = connector.agent_runtime_supervisor
            for runtime_id in tuple(supervisor.runtimes):
                await supervisor.stop(runtime_id)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


if __name__ == "__main__":
    asyncio.run(main())
