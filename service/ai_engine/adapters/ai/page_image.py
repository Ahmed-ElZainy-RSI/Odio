"""Decode a backend page and produce the JPEG expected by the visual models."""

from io import BytesIO
from pathlib import Path

from ai_engine.domain.errors import FailureContext, SourceInvalidError


def read_page_image(path: str) -> bytes:
    from PIL import Image, ImageOps

    try:
        with Path(path).open("rb") as stream:
            header = stream.read(8)
        if not header.startswith((b"\xff\xd8", b"\x89PNG\r\n\x1a\n")):
            raise SourceInvalidError(
                "expected a JPEG or PNG page", context=FailureContext("INVALID_IMAGE_FORMAT")
            )
        with Image.open(path, formats=("JPEG", "PNG")) as image:
            if image.width * image.height > 40_000_000:
                raise SourceInvalidError(
                    "page exceeds 40 megapixels", context=FailureContext("IMAGE_TOO_LARGE")
                )
            if getattr(image, "n_frames", 1) != 1:
                raise SourceInvalidError(
                    "expected a single image frame", context=FailureContext("INVALID_IMAGE_FORMAT")
                )
            image.load()
            if image.format == "JPEG" and image.getexif().get(274, 1) == 1:
                return Path(path).read_bytes()
            rgba = ImageOps.exif_transpose(image).convert("RGBA")
            page = Image.new("RGB", rgba.size, "white")
            page.paste(rgba, mask=rgba.getchannel("A"))
            data = BytesIO()
            page.save(data, format="JPEG", quality=95)
            return data.getvalue()
    except Image.DecompressionBombError as exc:
        raise SourceInvalidError(
            "page exceeds 40 megapixels", context=FailureContext("IMAGE_TOO_LARGE")
        ) from exc
    except (OSError, ValueError, SyntaxError) as exc:
        raise SourceInvalidError(
            "could not decode JPEG or PNG page", context=FailureContext("IMAGE_CORRUPTED")
        ) from exc
