"""Text on a picture, read by Tesseract on this machine, for duplicate detection."""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable

from loguru import logger

LANGUAGES = ("rus", "eng")
TIMEOUT_S = 30.0

TextReader = Callable[[bytes], str]


def tesseract() -> TextReader | None:
    """A reader backed by the ``tesseract`` binary; None without it or its languages."""
    binary = shutil.which("tesseract")
    if binary is None:
        return None
    try:
        listed = subprocess.run(
            [binary, "--list-langs"], capture_output=True, timeout=TIMEOUT_S, check=True
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("tesseract is unusable: {}", exc)
        return None
    # the first line says where the languages are, then one name per line
    installed = set(listed.stdout.decode(errors="replace").splitlines()[1:])
    languages = "+".join(lang for lang in LANGUAGES if lang in installed)
    if not languages:
        logger.warning("tesseract has none of the languages {}", ", ".join(LANGUAGES))
        return None

    def read(picture: bytes) -> str:
        """Every word Tesseract finds; an empty string when it fails."""
        try:
            done = subprocess.run(
                [binary, "stdin", "stdout", "-l", languages],
                input=picture,
                capture_output=True,
                timeout=TIMEOUT_S,
                check=True,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("tesseract failed: {}", exc)
            return ""
        return done.stdout.decode(errors="replace")

    return read
