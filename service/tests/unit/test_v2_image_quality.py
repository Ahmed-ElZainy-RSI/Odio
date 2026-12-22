"""V2 image safety, lossless transport and non-blocking quality warnings."""

import io

import httpx
import pytest
from PIL import Image, ImageDraw, ImageFilter

from ai_engine.adapters.ai.page_image import PNG_SIGNATURE, prepare_page_image
from ai_engine.adapters.storage.source_fetcher import PresignedSourceFetcher, SourcePolicy
from ai_engine.domain.errors import SourceInvalidError


@pytest.mark.parametrize("format_name", ["PNG", "JPEG"])
def test_preserve_original_bytes(tmp_path, format_name):
    path = tmp_path / "image"
    Image.new("RGB", (30, 20), "white").save(path, format_name)
    payload, info = prepare_page_image(str(path))
    assert payload == path.read_bytes()
    assert info["format"] == info["ocrFormat"] == format_name
    assert info["sizeInBytes"] == len(payload)
    assert info["corrections"] == []
    assert info["warnings"] == ["LOW_RESOLUTION", "LOW_CONTRAST"]
    assert info["sharpness"] is None


def test_correct_orientation_and_transparency(tmp_path):
    path = tmp_path / "image"
    page = Image.new("RGBA", (3, 2), (0, 0, 0, 0))
    page.putpixel((0, 0), (11, 23, 42, 255))
    orientation = Image.Exif()
    orientation[274] = 6
    page.save(path, "PNG", exif=orientation)
    payload, info = prepare_page_image(str(path))
    assert payload.startswith(PNG_SIGNATURE)
    with Image.open(io.BytesIO(payload)) as result:
        assert result.size == (2, 3)
        assert result.getpixel((1, 0)) == (11, 23, 42)
        assert result.getpixel((0, 0)) == (255, 255, 255)
        assert result.getexif().get(274, 1) == 1
    assert info["corrections"] == ["ORIENTATION_CORRECTED", "TRANSPARENCY_FLATTENED"]


def test_blur_warning_preserves_page(tmp_path):
    page = Image.new("L", (900, 1000), 255)
    draw = ImageDraw.Draw(page)
    for y in range(40, 940, 40):
        draw.rectangle((100, y, 800, y + 12), fill=0)
    path = tmp_path / "source"
    page.save(path, "PNG")
    _, sharp = prepare_page_image(str(path))
    page.filter(ImageFilter.GaussianBlur(5)).save(path, "PNG")
    payload, blurry = prepare_page_image(str(path))
    assert sharp["quality"] == "OK"
    assert blurry["sharpness"] < sharp["sharpness"]
    assert blurry["warnings"] == ["IMAGE_BLURRY"]
    assert payload == path.read_bytes()


def test_decoder_limits(tmp_path):
    path = tmp_path / "image"
    Image.new("RGB", (10, 10)).save(path, "PNG")
    size = path.stat().st_size
    prepare_page_image(str(path), max_bytes=size, max_pixels=100)
    for limits in [{"max_bytes": size - 1}, {"max_pixels": 99}]:
        with pytest.raises(SourceInvalidError) as error:
            prepare_page_image(str(path), **limits)
        assert error.value.reason.context.cause == "IMAGE_TOO_LARGE"


async def test_image_download_stops_at_limit(tmp_path):
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"123"
            yield b"456"
            pytest.fail("read past the configured image limit")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=Stream()))
    ) as client:
        fetcher = PresignedSourceFetcher(
            client=client,
            files=object(),
            policy=SourcePolicy(resolve_and_check=False, image_max_bytes=5),
        )
        with pytest.raises(SourceInvalidError) as error:
            await fetcher.fetch(
                source_download_url="https://storage.test/image",
                file_id="file",
                destination_dir=str(tmp_path),
            )
    assert error.value.reason.context.cause == "IMAGE_TOO_LARGE"
    assert not list(tmp_path.iterdir())


def test_unavailable_quality_measurements_still_allow_ocr(tmp_path, monkeypatch):
    def unavailable(page):
        raise ValueError("sample unavailable")

    monkeypatch.setattr("ai_engine.adapters.ai.page_image._measure", unavailable)
    path = tmp_path / "page.png"
    Image.new("RGB", (40, 60)).save(path)
    payload, info = prepare_page_image(str(path))
    assert payload == path.read_bytes()
    assert info["quality"] == "UNKNOWN"
    assert info["warnings"] == ["MEASUREMENT_UNAVAILABLE"]
