"""Exercise real V2 OCR parsing, usage collection and outbox with a scripted Gemini client."""

import io
import json
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from ai_engine.adapters.ai.ocr_providers import GeminiVisionOcr
from ai_engine.adapters.persistence.sql import SqliteJobStore
from ai_engine.adapters.persistence.usage_store import InMemoryUsageSink
from ai_engine.application.blank_page import recognize_image
from ai_engine.config.settings import Settings
from ai_engine.domain.errors import AiInferenceError
from ai_engine.observability.metrics import Metrics
from ai_engine.worker import build_worker
from tests.e2e.test_job_a_end_to_end import BACKEND, make_job, make_settings

LINE = {"text": "إِلَى الْبَيْتِ", "box_2d": [20, 10, 70, 90]}


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("disabled", "OCR_FALSE_BLANK_SUSPECTED"),
        ("white", "EMPTY_PAGE"),
        ("illustration", "EMPTY_PAGE"),
        ("recovered", "OCR_RECOVERED"),
        ("uncertain", "OCR_FALSE_BLANK_SUSPECTED"),
        ("malformed", "OCR_VERIFICATION_FAILED"),
        ("timeout", "OCR_VERIFICATION_FAILED"),
        ("lost", "OCR_TEXT_LOST"),
        ("repeat", "OCR_COMPLETED"),
        ("truncated", "AI_INFERENCE_ERROR"),
    ],
)
async def test_secondary_read(tmp_path, case, expected):
    config = make_settings(tmp_path).model_dump()
    config.update(
        backend_contract_v2=True,
        backend_v2_diagnostics=True,
        backend_to_ai_secret="in",
        ai_to_backend_secret="out",
        ocr_engine="auto",
        job_store_path=tmp_path / "jobs.db",
    )
    if case != "disabled":
        config["backend_v2_blank_verification"] = True
    settings = Settings(**config)
    replies = {
        "illustration": {"decision": "NO_TEXT", "lines": []},
        "uncertain": {"decision": "UNCERTAIN", "lines": []},
        "recovered": {"decision": "TEXT", "lines": [LINE]},
        "malformed": [],
    }
    calls = []
    charges = []

    class Budget:
        async def acquire(self, provider):
            charges.append(provider)

    def generate(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            data = {"lost": [dict(LINE, text="،")], "repeat": [LINE, LINE]}.get(case, [])
        elif case == "timeout":
            raise httpx.ReadTimeout("sensitive")
        else:
            data = replies[case]
        if case == "truncated":
            return SimpleNamespace(
                parsed=[], candidates=[SimpleNamespace(finish_reason="MAX_TOKENS")]
            )
        return SimpleNamespace(parsed=data)

    engine = GeminiVisionOcr(
        image_contract=True,
        client=SimpleNamespace(models=SimpleNamespace(generate_content=generate)),
        legacy_repo_root=settings.legacy_repo_root,
    )
    image = Image.new("RGB", (160, 160), "white")
    if case != "white":
        image.putpixel((1, 1), (254, 254, 254))
    buf = io.BytesIO()
    image.save(buf, "PNG")
    reports = []
    puts = []

    def backend(request):
        if request.method == "GET":
            return httpx.Response(200, content=buf.getvalue())
        if request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "files": [
                        {
                            "fileId": "id",
                            "clientRef": "text",
                            "upload": {"url": BACKEND + "/put", "requiredHeaders": {}},
                        }
                    ]
                },
            )
        if request.method == "PUT":
            puts.append(request.content.decode())
        if request.method == "PATCH":
            reports.append((request.url.path.split("/")[-1], json.loads(request.content)))
        return httpx.Response(200)

    usage = InMemoryUsageSink()
    async with (
        SqliteJobStore(settings.job_store_path) as db,
        httpx.AsyncClient(transport=httpx.MockTransport(backend)) as client,
    ):
        job = make_job()
        await db.accept(job)
        worker = build_worker(
            settings=settings,
            store=db,
            http_client=client,
            metrics=Metrics(),
            ocr=engine,
            budget=Budget(),
            usage_sink=usage,
        )
        await worker.run_job(await db.claim_job("worker"))
        events = await db.history(job.job_id, after=0, limit=100)
    assert len(reports) == 1
    kind, body = reports[0]
    info = body["diagnostics"]
    assert info.get("causeCode", info["code"]) == expected
    assert "sensitive" not in str(body)
    assert len(calls) == len(charges) == (2 if case in replies or case == "timeout" else 1)
    if len(calls) == 2:
        assert calls[0]["contents"][1] != calls[1]["contents"][1]
        assert calls[1]["config"].http_options.retry_options.attempts == 1
        assert any(e.stage == "blank_verification" for e in events)
        if case != "timeout":
            assert [r.operation for r in await usage.records()] == ["ocr", "blank_verification"]
    if case in ("illustration", "white"):
        assert kind == "completed" and body["artifacts"] == [] and not puts
    elif case in ("repeat", "recovered"):
        assert kind == "completed" and len(puts) == 1
        assert puts[0].split() == LINE["text"].split() * (2 if case == "repeat" else 1)
        if case == "repeat":
            assert info["recommendedAction"] == "REVIEW_PAGE"
            assert "REPEATED_LINES" in info["ocrChecks"]["ocrWarnings"]
    else:
        assert kind == "failed" and not puts and "artifacts" not in body
        if case in ("disabled", "lost", "uncertain"):
            assert info["recommendedAction"] == "REVIEW_PAGE" and not info["retryable"]


async def test_restart_cannot_spend_another_verification(tmp_path):
    attempts = []

    def verify(**kwargs):
        attempts.append(1)
        return [], None

    for _ in range(2):
        engine = SimpleNamespace(extract_page=lambda **kwargs: ([], None), verify_empty=verify)
        with pytest.raises(AiInferenceError):
            await recognize_image(
                engine=engine,
                image=b"image",
                page=1,
                quality={},
                scratch=tmp_path,
                enabled=True,
                budget=None,
            )
    assert attempts == [1]


def test_v2_cleanup_preserves_printed_hamza_and_diacritics(tmp_path):
    original = "الَْطْفَال إِلَى"

    def generate(**kwargs):
        return SimpleNamespace(parsed=[dict(LINE, text=original)])

    engine = GeminiVisionOcr(
        image_contract=True,
        client=SimpleNamespace(models=SimpleNamespace(generate_content=generate)),
        legacy_repo_root=make_settings(tmp_path).legacy_repo_root,
    )
    tokens, source = engine.extract_page(page_image=b"image", pdf_path=None, page_number=1)
    assert [t.text for t in tokens] == original.split()
    assert source.extra["cleanup_changed"] == "yes"
