import io
import subprocess
from dataclasses import replace

import pytest
from PIL import Image, ImageDraw, ImageFont

from telegrief import ocr
from telegrief.dedup import MediaPrint, picture_print, picture_sketch, same_media

READER = ocr.tesseract()
needs_tesseract = pytest.mark.skipif(READER is None, reason="tesseract is not installed")

POST = [
    "Scientists found that the cellulose from the stems",
    "of a common weed can bind radioactive uranium.",
    "What does it mean? The plant that the whole",
    "country fights every summer could become a cheap",
    "material for cleaning polluted water, while its",
    "own spread is cut down at the same time.",
]


def card(width: int) -> Image.Image:
    """A post as an app shows it: a name, then the text, on white."""
    font = ImageFont.load_default(size=width // 26)
    step = width // 16
    image = Image.new("RGB", (width, step * (len(POST) + 3)), "white")
    draw = ImageDraw.Draw(image)
    draw.text((step, step // 2), "annkei_web", fill="black", font=font)
    for row, line in enumerate(POST, start=2):
        draw.text((step // 2, row * step), line, fill="black", font=font)
    return image


def png(image: Image.Image) -> bytes:
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def read(media_id: str, data: bytes) -> MediaPrint:
    assert READER is not None
    printed = picture_print(data)
    assert printed is not None
    return MediaPrint(media_id, None, *printed, *picture_sketch(READER(data)))


@needs_tesseract
def test_a_screenshot_reposted_in_a_frame_reads_as_the_cropped_one() -> None:
    inner = card(1000)
    framed = Image.new("RGB", (1100, inner.height + 180), "white")
    ImageDraw.Draw(framed).text(
        (30, 30), "fish @alexfish001", fill="black", font=ImageFont.load_default(size=40)
    )
    framed.paste(inner, (50, 130))
    a, b = read("photo:1", png(framed)), read("photo:2", png(card(800)))

    assert not same_media(replace(a, words=0), replace(b, words=0))  # the pictures differ
    assert min(a.words, b.words) >= 30
    assert same_media(a, b)


@needs_tesseract
def test_an_unreadable_file_reads_as_no_text() -> None:
    assert READER is not None
    assert READER(b"not a picture") == ""


def test_no_reader_without_tesseract(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ocr.shutil, "which", lambda name: None)
    assert ocr.tesseract() is None


def test_no_reader_without_the_languages(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        listed = b'List of available languages in "/tessdata/" (2):\nosd\nfra\n'
        return subprocess.CompletedProcess(args, 0, listed, b"")

    monkeypatch.setattr(ocr.shutil, "which", lambda name: "/usr/bin/tesseract")
    monkeypatch.setattr(ocr.subprocess, "run", run)
    assert ocr.tesseract() is None
