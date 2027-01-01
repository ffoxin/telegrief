"""What Claude reads off a post's pictures: the text on each, and what they show."""

from __future__ import annotations

import base64
import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

import anthropic
from anthropic.types import ImageBlockParam, TextBlockParam

from .errors import Busy
from .models import Image

MAX_TOKENS = 16000
TIMEOUT_S = 120.0
SYSTEM = (
    "You read the pictures of one Telegram channel post. What you write goes into the "
    "owner's search index, so that a post can be found later by typing a few words, and "
    "is compared with other posts to spot one picture reposted. You get the pictures, "
    "numbered, and the post's own text, if it has any.\n"
    "texts: exactly one string per picture, in order: all the text visible in it, however "
    "many pieces there are, transcribed verbatim in its original language; an empty string "
    "for a picture without text.\n"
    "description: one or two sentences saying what the pictures show: the people, objects "
    "and scene, and the joke or the point if there is one. Prefer the plain words someone "
    "would search for. Write it in the language of the post's text or of the text in the "
    "pictures; use Russian when there is neither. Nothing about the task itself."
)
SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "texts": {"type": "array", "items": {"type": "string"}},
        "description": {"type": "string"},
    },
    "required": ["texts", "description"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class Reading:
    """The text on each picture of a post, in order, and what the pictures show."""

    texts: tuple[str, ...]
    description: str

    @property
    def media_text(self) -> str:
        """The pictures' part of the search index."""
        return "\n".join(part for part in (*self.texts, self.description) if part.strip())


class Undescribable(Exception):
    """The pictures will never be described (rejected or refused); retrying is pointless."""


class Refused(Undescribable):
    """Claude declined these pictures: about the post, not a failure of the service."""


class Describer(Protocol):
    async def describe(self, images: Sequence[Image], text: str) -> Reading: ...


class ClaudeDescriber:
    def __init__(self, api_key: str, model: str) -> None:
        self._client = anthropic.AsyncAnthropic(api_key=api_key, timeout=TIMEOUT_S)
        self._model = model

    async def describe(self, images: Sequence[Image], text: str) -> Reading:
        content: list[ImageBlockParam | TextBlockParam] = []
        for number, image in enumerate(images, start=1):
            content.append({"type": "text", "text": f"Picture {number}:"})
            content.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": image.media_type,
                        "data": base64.standard_b64encode(image.data).decode("ascii"),
                    },
                }
            )
        content.append(
            {"type": "text", "text": f"Post text:\n{text}" if text else "The post has no text."}
        )
        try:
            response = await self._client.messages.create(
                model=self._model,
                max_tokens=MAX_TOKENS,
                output_config={
                    "effort": "low",
                    "format": {"type": "json_schema", "schema": SCHEMA},
                },
                system=SYSTEM,
                messages=[{"role": "user", "content": content}],
            )
        except anthropic.RateLimitError as exc:
            raise Busy(f"Anthropic: {exc.message}") from exc
        except anthropic.BadRequestError as exc:
            raise Undescribable(exc.message) from exc
        if response.stop_reason == "refusal":
            raise Refused("refused")
        if response.stop_reason == "max_tokens":
            raise Undescribable("the answer was cut at max_tokens")
        answer = "".join(b.text for b in response.content if b.type == "text")
        return parse(answer)


def parse(answer: str) -> Reading:
    """The reading in Claude's JSON answer; Undescribable when it is not one."""
    try:
        data = json.loads(answer)
        texts, description = data["texts"], data["description"]
    except (ValueError, TypeError, KeyError) as exc:
        raise Undescribable(f"unreadable answer: {exc}") from exc
    if not (
        isinstance(description, str)
        and isinstance(texts, list)
        and all(isinstance(t, str) for t in texts)
    ):
        raise Undescribable("unreadable answer: wrong types")
    return Reading(tuple(t.strip() for t in texts), description.strip())
