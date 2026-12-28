"""A stateless engine to stop with a console control event. Not a test module.

``test_ctrl_break_drains_and_exits_zero`` runs this in its own process group, waits for
``ready``, sends CTRL_BREAK and expects ``drained`` and exit code 0.
"""

from __future__ import annotations

import asyncio
import socket
import sys
import tempfile
from pathlib import Path

# Run as a script from the service folder: make `tests` and `ai_engine` importable.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)  # type: ignore[union-attr]

import httpx  # noqa: E402

from ai_engine.adapters.ai.tts import SyntheticTts  # noqa: E402
from ai_engine.observability.metrics import Metrics  # noqa: E402
from ai_engine.stateless_runtime import StatelessEngine, install_stop_handlers  # noqa: E402
from tests.e2e.test_job_b_end_to_end import ARABIC_TEXT, perfect_transcriber  # noqa: E402
from tests.e2e.test_stateless_runtime import stateless_settings  # noqa: E402
from tests.e2e.v2_fakes import FakeBackend, Ocr  # noqa: E402


async def main(folder: Path) -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(FakeBackend())) as client:
        engine = StatelessEngine(
            stateless_settings(folder),
            http_client=client,
            metrics=Metrics(),
            ocr=Ocr(),
            tts=SyntheticTts(),
            transcriber=perfect_transcriber(ARABIC_TEXT),
        )
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            url = f"http://127.0.0.1:{sock.getsockname()[1]}"
            print("signals", install_stop_handlers(engine.stop))
            run = asyncio.create_task(engine.run(sockets=[sock]))
            async with httpx.AsyncClient(base_url=url, trust_env=False) as api:
                assert (await api.get("/health", timeout=10)).status_code == 200
            print("ready")
            await asyncio.wait_for(run, 60)
    print("drained", engine.drain_report)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        asyncio.run(main(Path(folder)))
