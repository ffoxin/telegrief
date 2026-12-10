import base64
import json
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx2
import pytest

from telegrief.errors import Busy
from telegrief.models import Image
from telegrief.vision import ClaudeDescriber, Reading, Refused, Undescribable, parse


class FakeMessages:
    def __init__(self, result: Any) -> None:
        self.result = result
        self.requests: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.requests.append(kwargs)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def describer(result: Any) -> tuple[ClaudeDescriber, FakeMessages]:
    d = ClaudeDescriber("key", "claude-haiku-5-5")
    messages = FakeMessages(result)
    d._client = SimpleNamespace(messages=messages)  # type: ignore[assignment]
    return d, messages


def reply(*texts: str, stop_reason: str = "end_turn") -> Any:
    blocks = [SimpleNamespace(type="thinking", thinking="")]
    blocks += [SimpleNamespace(type="text", text=t) for t in texts]
    return SimpleNamespace(content=blocks, stop_reason=stop_reason)


def answer(texts: list[str], description: str) -> Any:
    return reply(json.dumps({"texts": texts, "description": description}, ensure_ascii=False))


async def test_describe_reads_every_picture_in_order() -> None:
    d, messages = describer(answer(["НАДПИСЬ ", ""], "Кот на диване. "))
    images = [Image(b"one", "image/jpeg"), Image(b"two", "image/png")]

    reading = await d.describe(images, "Подпись")

    assert reading == Reading(("НАДПИСЬ", ""), "Кот на диване.")
    assert reading.media_text == "НАДПИСЬ\nКот на диване."
    (request,) = messages.requests
    assert request["model"] == "claude-haiku-5-5"
    assert request["output_config"]["format"]["type"] == "json_schema"
    content = request["messages"][0]["content"]
    assert [b["type"] for b in content] == ["text", "image", "text", "image", "text"]
    assert [content[0]["text"], content[2]["text"]] == ["Picture 1:", "Picture 2:"]
    assert content[3]["source"] == {
        "type": "base64",
        "media_type": "image/png",
        "data": base64.standard_b64encode(b"two").decode(),
    }
    assert content[4]["text"] == "Post text:\nПодпись"


def test_an_answer_that_is_not_a_reading_is_permanent() -> None:
    for bad in ("not json", '{"texts": "x", "description": ""}', '{"texts": [1]}', "[]"):
        with pytest.raises(Undescribable):
            parse(bad)


async def test_describe_without_post_text() -> None:
    d, messages = describer(answer([""], "ok"))
    await d.describe([Image(b"one", "image/jpeg")], "")
    assert messages.requests[0]["messages"][0]["content"][-1]["text"] == "The post has no text."


async def test_refusal_and_rejected_request_are_permanent() -> None:
    for stop_reason, error in (("refusal", Refused), ("max_tokens", Undescribable)):
        d, _ = describer(reply('{"texts": ["cut', stop_reason=stop_reason))
        with pytest.raises(error):
            await d.describe([Image(b"one", "image/jpeg")], "")

    response = httpx2.Response(400, request=httpx2.Request("POST", "https://api.anthropic.com"))
    d, _ = describer(anthropic.BadRequestError("bad image", response=response, body=None))
    with pytest.raises(Undescribable):
        await d.describe([Image(b"one", "image/jpeg")], "")


async def test_other_api_errors_propagate_for_a_retry() -> None:
    response = httpx2.Response(529, request=httpx2.Request("POST", "https://api.anthropic.com"))
    d, _ = describer(anthropic.InternalServerError("overloaded", response=response, body=None))
    with pytest.raises(anthropic.InternalServerError):
        await d.describe([Image(b"one", "image/jpeg")], "")


async def test_rate_limit_is_busy() -> None:
    response = httpx2.Response(429, request=httpx2.Request("POST", "https://api.anthropic.com"))
    d, _ = describer(anthropic.RateLimitError("slow down", response=response, body=None))
    with pytest.raises(Busy):
        await d.describe([Image(b"one", "image/jpeg")], "")
