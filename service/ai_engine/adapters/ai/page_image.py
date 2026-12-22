"""Prepare a single V2 image and collect advisory measurements without altering text."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING

from ai_engine.domain.errors import FailureContext, SourceInvalidError

if TYPE_CHECKING:
    from PIL.Image import Image as PillowImage

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _measure(page: PillowImage) -> dict:
    """Provisional heuristics on a bounded sample. Never used for blank detection."""
    from PIL import Image, ImageFilter, ImageStat

    width, height = page.size
    # Do this at full resolution. A thumbnail can erase a tiny word.
    rgb = page if page.mode == "RGB" else page.convert("RGB")
    uniform = all(lo == hi and lo >= 240 for lo, hi in rgb.getextrema())
    del rgb
    sample = page.convert("L")
    sample.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
    contrast = ImageStat.Stat(sample).stddev[0]
    warnings = []
    if min(width, height) < 800:
        warnings.append("LOW_RESOLUTION")
    if contrast < 15:
        warnings.append("LOW_CONTRAST")
    sharpness = None
    # Normalize edge energy for contrast. Exclude borders and skip nearly flat samples.
    if min(sample.size) >= 16 and contrast >= 5:
        edges = sample.filter(
            ImageFilter.Kernel((3, 3), (0, 1, 0, 1, -4, 1, 0, 1, 0), scale=1, offset=128)
        )
        interior = edges.crop((1, 1, sample.width - 1, sample.height - 1))
        sharpness = round(ImageStat.Stat(interior).stddev[0] / contrast, 4)
        if sharpness < 0.08:
            warnings.append("IMAGE_BLURRY")
    return {
        "width": width,
        "height": height,
        "uniformLight": uniform,
        "contrastStdDev": round(contrast, 2),
        "sharpness": sharpness,
        "quality": "WARNING" if warnings else "OK",
        "warnings": warnings,
    }


def prepare_page_image(
    path: str, *, max_pixels: int = 40_000_000, max_bytes: int = 209_715_200
) -> tuple[bytes, dict]:
    """Preserve original encodings. Emit lossless PNG when pixels must change."""
    from PIL import Image, ImageOps

    source = Path(path)
    size = source.stat().st_size
    if size > max_bytes:
        raise SourceInvalidError(
            f"image exceeds {max_bytes} bytes", context=FailureContext("IMAGE_TOO_LARGE")
        )
    try:
        with source.open("rb") as stream:
            header = stream.read(8)
        if not header.startswith((b"\xff\xd8", PNG_SIGNATURE)):
            raise SourceInvalidError(
                "expected a JPEG or PNG page", context=FailureContext("INVALID_IMAGE_FORMAT")
            )
        with Image.open(path, formats=("JPEG", "PNG")) as image:
            if image.width * image.height > max_pixels:
                raise SourceInvalidError(
                    f"page exceeds {max_pixels} pixels", context=FailureContext("IMAGE_TOO_LARGE")
                )
            if getattr(image, "n_frames", 1) != 1:
                raise SourceInvalidError(
                    "expected a single image frame", context=FailureContext("INVALID_IMAGE_FORMAT")
                )
            image.load()
            corrections = []
            page = image
            if image.getexif().get(274, 1) in range(2, 9):
                page = ImageOps.exif_transpose(image)
                corrections.append("ORIENTATION_CORRECTED")
            if "A" in page.getbands() or "transparency" in page.info:
                rgba = page.convert("RGBA")
                page = Image.new("RGB", rgba.size, "white")
                page.paste(rgba, mask=rgba.getchannel("A"))
                corrections.append("TRANSPARENCY_FLATTENED")
            if corrections:
                data = BytesIO()
                if page.mode == "CMYK":
                    page = page.convert("RGB")
                page.save(data, format="PNG")
                payload = data.getvalue()
            else:
                payload = source.read_bytes()
            try:
                measurements = _measure(page)
            except (ValueError, OSError, ArithmeticError):
                # Advisory sampling must not invalidate a successfully decoded page.
                measurements = {
                    "width": page.width,
                    "height": page.height,
                    "quality": "UNKNOWN",
                    "warnings": ["MEASUREMENT_UNAVAILABLE"],
                }
            quality = {
                "format": image.format,
                "sizeInBytes": size,
                "ocrFormat": "PNG" if corrections else image.format,
                "corrections": corrections,
                **measurements,
            }
            return payload, quality
    except Image.DecompressionBombError as exc:
        raise SourceInvalidError(
            "page exceeds decoder safety limit", context=FailureContext("IMAGE_TOO_LARGE")
        ) from exc
    except (OSError, ValueError, SyntaxError) as exc:
        raise SourceInvalidError(
            "could not decode JPEG or PNG page", context=FailureContext("IMAGE_CORRUPTED")
        ) from exc


def read_page_image(path: str) -> bytes:
    """Read a page with default safety limits."""
    return prepare_page_image(path)[0]
