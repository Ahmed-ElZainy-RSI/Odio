"""Direct image-to-text and text-to-WAV service. No job store or scratch files."""

import argparse
import asyncio
import io
import os
import shutil
import struct
import subprocess
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response
from PIL import Image, ImageOps
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ai_engine.domain.signature import signature_error

MAX_IMAGE = 10 * 1024 * 1024
MAX_PIXELS = 16_000_000
MAX_TEXT = 3000


def command(args, data):
    try:
        return subprocess.run(
            args,
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=90,
            check=True,
        ).stdout
    except subprocess.TimeoutExpired:
        raise HTTPException(504, "Local processing timed out.") from None
    except (OSError, subprocess.CalledProcessError):
        raise HTTPException(
            503, "Local provider unavailable. Check executable and language models."
        ) from None


class Local:
    label = "Local · Tesseract + eSpeak NG"

    def __init__(self):
        self.tesseract = shutil.which("tesseract")
        self.speaker = shutil.which("espeak-ng")
        if not self.tesseract or not self.speaker:
            raise RuntimeError("Install Tesseract and eSpeak NG on PATH.")
        langs = command([self.tesseract, "--list-langs"], b"").decode().splitlines()
        if not {"ara", "eng"}.issubset(langs):
            raise RuntimeError("Install ara and eng models or configure TESSDATA_PREFIX.")

    def read(self, data):
        return (
            command([self.tesseract, "stdin", "stdout", "-l", "ara+eng", "--psm", "6"], data)
            .decode()
            .strip()
        )

    def speak(self, text):
        voice = "ar" if any("\u0600" <= c <= "\u06ff" for c in text) else "en"
        wav = bytearray(
            command([self.speaker, "--stdin", "--stdout", "-b", "1", "-v", voice], text.encode())
        )
        # A non-seekable eSpeak output stream uses provisional RIFF sizes.
        if len(wav) <= 44 or wav[:4] != b"RIFF" or wav[36:40] != b"data":
            raise HTTPException(502, "Speech provider returned invalid WAV.")
        struct.pack_into("<I", wav, 4, len(wav) - 8)
        struct.pack_into("<I", wav, 40, len(wav) - 44)
        return bytes(wav)


class Gemini:
    label = "Gemini · Sends image and text to Google · Paid calls"

    def __init__(self):
        from ai_engine.adapters.ai.ocr_providers import GeminiVisionOcr
        from ai_engine.adapters.ai.tts import GeminiTts

        key = os.getenv("GEMINI_API_KEY")
        if not key:
            raise RuntimeError("Set GEMINI_API_KEY for Gemini mode.")
        root = Path(os.getenv("LEGACY_REPO_ROOT", Path(__file__).resolve().parents[2]))
        self.ocr = GeminiVisionOcr(
            api_key=key,
            image_contract=True,
            legacy_repo_root=root,
            model_id=os.getenv("OCR_GEMINI_MODEL", "gemini-3.8-flash"),
        )
        self.tts = GeminiTts(
            api_key=key,
            model_id=os.getenv("TTS_GEMINI_MODEL", "gemini-3.1-flash-tts-preview"),
            voice=os.getenv("TTS_GEMINI_VOICE", "Kore"),
        )

    def read(self, data):
        tokens, _ = self.ocr.extract_page(page_image=data, pdf_path=None, page_number=1)
        return " ".join(t.text for t in tokens)

    def speak(self, text):
        return self.tts.synthesize(text)[0]


def normalize(data, mime):
    try:
        with Image.open(io.BytesIO(data), formats=("JPEG", "PNG")) as image:
            if image.width * image.height > MAX_PIXELS:
                raise HTTPException(413, "Image exceeds 16 million pixels.")
            if image.get_format_mimetype() != mime:
                raise HTTPException(415, "File format does not match Content-Type.")
            if getattr(image, "is_animated", False):
                raise HTTPException(422, "Choose a single page.")
            oriented = ImageOps.exif_transpose(image)
            if "A" in oriented.getbands() or "transparency" in oriented.info:
                rgba = oriented.convert("RGBA")
                oriented = Image.new("RGB", rgba.size, "white")
                oriented.paste(rgba, mask=rgba.getchannel("A"))
            clean = oriented.convert("RGB")
            clean.info.clear()
            buf = io.BytesIO()
            clean.save(buf, format="PNG")
            return buf.getvalue()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise HTTPException(422, "Cannot decode this JPEG or PNG.") from None


def process(provider, stage, body, mime):
    if stage == "ocr":
        image = normalize(body, mime)
    else:
        try:
            text = body.decode("utf-8").strip()
        except UnicodeDecodeError:
            raise HTTPException(422, "Send UTF-8 text.") from None
        if not text or "\x00" in text or len(text) > MAX_TEXT:
            raise HTTPException(422, "Send 1 to 3000 characters of text.")
    try:
        if stage == "ocr":
            result = provider.read(image)
            return {"text": result, "reason": "Text extracted." if result else "No text detected."}
        audio = provider.speak(text)
        return Response(audio, media_type="audio/wav", headers={"X-AI-Reason": "Speech generated."})
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(
            502, "Provider failed during " + stage + ". Check provider configuration."
        ) from None


def create_direct_app(provider, *, secret=None, demo=False):
    if not demo and not secret:
        raise RuntimeError("Set BACKEND_TO_AI_SECRET for signed requests.")
    app = FastAPI(openapi_url=None)
    busy = asyncio.Lock()
    if demo:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])
        page = (
            Path(__file__)
            .with_name("stateless.html")
            .read_text(encoding="utf-8")
            .replace("PROVIDER_LABEL", provider.label)
        )

        @app.get("/")
        async def index():
            return Response(
                page,
                media_type="text/html",
                headers={
                    "Content-Security-Policy": (
                        "default-src 'self'; script-src 'unsafe-inline'; "
                        "style-src 'unsafe-inline'; img-src blob:; media-src blob:; "
                        "frame-ancestors 'none'; base-uri 'none'"
                    )
                },
            )

    @app.exception_handler(HTTPException)
    async def error(request, exc):
        from fastapi.responses import JSONResponse

        return JSONResponse({"reason": exc.detail}, status_code=exc.status_code)

    @app.middleware("http")
    async def no_cache(request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/health")
    async def health():
        return {"status": "ok", "reason": "Direct service running."}

    @app.post("/api/{stage}")
    async def direct(stage: str, request: Request):
        if stage not in ("ocr", "audio"):
            raise HTTPException(404, "Unknown operation.")
        if demo and request.headers.get("x-demo") != "1":
            raise HTTPException(403, "Use the local demo page.")
        mime = request.headers.get("content-type", "").partition(";")[0].strip()
        if mime not in (("image/jpeg", "image/png") if stage == "ocr" else ("text/plain",)):
            raise HTTPException(
                415, "Expected JPEG or PNG." if stage == "ocr" else "Expected text/plain."
            )
        if busy.locked():
            raise HTTPException(429, "Engine busy. Retry shortly.")
        async with busy:
            limit = MAX_IMAGE if stage == "ocr" else MAX_TEXT * 4
            data = bytearray()
            try:
                async with asyncio.timeout(30):
                    async for chunk in request.stream():
                        if len(data) + len(chunk) > limit:
                            raise HTTPException(413, "Request exceeds the size limit.")
                        data.extend(chunk)
            except TimeoutError:
                raise HTTPException(408, "Upload timed out.") from None
            body = bytes(data)
            if not demo:
                target = request.scope["raw_path"]
                if request.scope["query_string"]:
                    target += b"?" + request.scope["query_string"]
                issue = signature_error(
                    secret,
                    "POST",
                    target,
                    request.headers.get("x-timestamp", ""),
                    body,
                    request.headers.get("x-signature", ""),
                )
                if issue:
                    raise HTTPException(401, issue)
            return await run_in_threadpool(process, provider, stage, body, mime)

    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--provider", choices=["local", "gemini"], default="local")
    parser.add_argument("--port", type=int, default=9120)
    args = parser.parse_args()
    provider = Local() if args.provider == "local" else Gemini()
    app = create_direct_app(provider, secret=os.getenv("BACKEND_TO_AI_SECRET"), demo=args.demo)
    uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False, ws="none")


if __name__ == "__main__":
    main()
