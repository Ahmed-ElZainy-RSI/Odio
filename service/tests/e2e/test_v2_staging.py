import json
from uuid import uuid4

import httpx
import pytest

from ai_engine.domain.signature import valid
from devtools.v2_lab.runner import run
from devtools.v2_staging.audit import audit, configure, validate


def environment():
    return {
        "V2_STAGE_" + k: v
        for k, v in dict(
            AI="https://ai.test",
            BACKEND="https://backend.test",
            STORAGE="https://storage.test",
            IN_KEY="private-in",
            OUT_KEY="private-out",
            OCR_JOB=str(uuid4()),
            AUDIO_JOB=str(uuid4()),
            IMAGE="image",
            TEXT="text",
            AUDIO="audio",
            TIMING="timing",
        ).items()
    }


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("AI", "http://ai.test"),
        ("BACKEND", "https://user@backend.test"),
        ("OUT_KEY", "private-in"),
        ("TEXT", "../secret"),
        ("STORAGE", "https://ai.test"),
    ],
)
def test_reject_misconfiguration(field, value):
    env = environment()
    env["V2_STAGE_" + field] = value
    with pytest.raises(ValueError):
        configure(env)


async def test_read_only_staging():
    cfg = configure(environment())
    result = {}
    files = await run("HAPPY", result)
    calls = []

    def handle(request):
        calls.append(request)
        url = request.url
        if url.host == "storage.test":
            return httpx.Response(200, content=files[url.path[1:]])
        if url.host == "backend.test":
            return httpx.Response(
                200,
                json={"url": "https://storage.test/" + url.path.split("/")[3] + "?private-ticket"},
            )
        job = url.path.split("/")[3]
        events = result["jobs"][int(job == cfg["AUDIO_JOB"])]["history"]
        events[0]["reason"] = "private-data"
        first = url.params["after"] == "0"
        return httpx.Response(
            200,
            json=dict(
                jobId=job,
                events=events[:2] if first else events[2:],
                nextAfter=events[1]["id"] if first else None,
            ),
        )

    report = await audit(cfg, httpx.MockTransport(handle))
    assert len(calls) == 12 and all(report["checks"].values())
    assert "private" not in json.dumps(report) and cfg["OCR_JOB"] not in json.dumps(report)
    for req in calls:
        assert req.method == "GET"
        if req.url.host == "storage.test":
            assert "x-signature" not in req.headers and "x-timestamp" not in req.headers
        else:
            key = cfg["IN_KEY" if req.url.host == "ai.test" else "OUT_KEY"]
            assert valid(
                key,
                "GET",
                req.url.raw_path,
                req.headers["x-timestamp"],
                b"",
                req.headers["x-signature"],
            )
    files["text"] = b"wrong"
    with pytest.raises(ValueError):
        validate(files)
    events = result["jobs"][1]["history"]
    events[-1]["httpStatus"] = 409
    report = await audit(cfg, httpx.MockTransport(handle))
    assert report["missing"] == {"AUDIO": "completed"}
    assert not report["checks"]["Artifact consistency"]


async def test_no_redirect_or_foreign_ticket():
    calls = []

    def handle(req):
        calls.append(req.url.host)
        if req.url.host == "ai.test":
            return httpx.Response(302, headers={"Location": "https://other.test"})
        return httpx.Response(200, json={"url": "https://storage.test.other.test/?private"})

    report = await audit(configure(environment()), httpx.MockTransport(handle))
    assert calls == ["ai.test"] * 2 + ["backend.test"] * 4
    assert not any(report["checks"].values())
