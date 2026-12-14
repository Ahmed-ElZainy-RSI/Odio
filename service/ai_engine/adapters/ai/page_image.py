"""Decode a backend page and produce the JPEG expected by the visual models."""

from io import BytesIO
from pathlib import Path

from ai_engine.domain.errors import SourceInvalidError


def read_page_image(path: str) -> bytes:
    from PIL import Image, ImageOps

    try:
        with Image.open(path, formats=("JPEG", "PNG")) as image:
            if image.width * image.height > 40_000_000 or getattr(image, "n_frames", 1) != 1:
                raise SourceInvalidError("expected one page up to 40 megapixels")
            image.load()
            if image.format == "JPEG" and image.getexif().get(274, 1) == 1:
                return Path(path).read_bytes()
            rgba = ImageOps.exif_transpose(image).convert("RGBA")
            page = Image.new("RGB", rgba.size, "white")
            page.paste(rgba, mask=rgba.getchannel("A"))
            data = BytesIO()
            page.save(data, format="JPEG", quality=95)
            return data.getvalue()
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise SourceInvalidError("expected a valid JPEG or PNG page") from exc
