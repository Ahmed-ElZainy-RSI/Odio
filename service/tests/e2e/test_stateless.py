import io
import time
import wave

import httpx
import pytest
from PIL import Image

from ai_engine.domain.signature import signature
from ai_engine.stateless import create_direct_app


class Provider:
    label = "Test"

    def read(self, data):
        assert data.startswith(b"\x89PNG")
        return "مرحبا"

    def speak(self, text):
        assert text == "مرحبا"
        buf = io.BytesIO()
        with wave.open(buf, "wb") as stream:
            stream.setparams((1, 2, 22050, 0, "NONE", "NONE"))
            stream.writeframes(bytes(1000))
        return buf.getvalue()


def client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")


def headers(path, body, mime):
    stamp = str(int(time.time()))
    return {
        "X-Timestamp": stamp,
        "X-Signature": signature("test", "POST", path.encode(), stamp, body),
        "Content-Type": mime,
    }


async def test_direct_requests_are_independent(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    image = io.BytesIO()
    Image.new("RGB", (20, 20), "white").save(image, "JPEG")
    data = image.getvalue()
    async with client(create_direct_app(Provider(), secret="test")) as api:
        assert (await api.get("/")).status_code == 404
        assert (await api.post("/api/jobs")).status_code == 404
        path = "/api/ocr"
        h = headers(path, data, "image/jpeg")
        assert (await api.post(path, headers=h, content=data + b"x")).status_code == 401
        r = await api.post(path, headers=h, content=data)
        assert (
            r.status_code == 200 and r.json()["reason"] and r.headers["cache-control"] == "no-store"
        )
        text = r.json()["text"].encode()
    async with client(create_direct_app(Provider(), secret="test")) as api:
        path = "/api/audio"
        r = await api.post(path, content=text, headers=headers(path, text, "text/plain"))
        assert r.status_code == 200 and r.content[:4] == b"RIFF"
        assert r.headers["content-type"] == "audio/wav" and r.headers["x-ai-reason"]
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("stage", "mime", "body", "status"),
    [
        ("ocr", "image/png", b"bad", 422),
        ("ocr", "image/gif", b"gif", 415),
        ("audio", "text/plain", b"  ", 422),
        ("audio", "text/plain", b"\xff", 422),
        ("audio", "text/plain", b"x" * 3001, 422),
        ("audio", "text/plain", b"x" * 12001, 413),
    ],
)
async def test_demo_validation(stage, mime, body, status):
    async with client(create_direct_app(Provider(), demo=True)) as api:
        assert (await api.get("/")).status_code == 200
        path = "/api/" + stage
        assert (await api.post(path, content=body)).status_code == 403
        r = await api.post(path, content=body, headers={"Content-Type": mime, "X-Demo": "1"})
        assert r.status_code == status and r.json()["reason"]


def test_signed_mode_requires_key():
    with pytest.raises(RuntimeError):
        create_direct_app(Provider())
