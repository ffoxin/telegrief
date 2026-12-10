"""Alerts: failures the owner should look at, sent through the infrastructure bot."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable, Sequence

import aiohttp
from loguru import logger

from .errors import Busy
from .models import Image
from .tg.protocols import BotGateway
from .vision import Describer, Reading, Refused

REPEAT_S = 6 * 3600  # one kind of failure is reported at most this often
MAX_CHARS = 1000
TIMEOUT_S = 20.0

Poster = Callable[[str, int, str], Awaitable[bool]]


async def bot_api_post(token: str, chat_id: int, text: str) -> bool:
    """sendMessage through the Telegram Bot API; False when it did not go through."""
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        async with (
            aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=TIMEOUT_S)) as session,
            session.post(url, json={"chat_id": chat_id, "text": text}) as response,
        ):
            if response.status == 200:
                return True
            body = await response.text()
            logger.warning("alert bot answered {}: {}", response.status, body[:200])
    except Exception as exc:  # its message may hold the URL, and the URL the token
        logger.warning("alert bot unreachable: {}", type(exc).__name__)
    return False


class Alerts:
    """Tells the owner about a failure, each kind at most once per ``repeat_s``.

    Through the infrastructure bot when its token is set (into the owner's chat with
    it), else, or when that fails, through telegrief's own bot. Never raises.
    """

    def __init__(
        self,
        bot: BotGateway,
        owner_id: int,
        token: str | None,
        *,
        post: Poster = bot_api_post,
        monotonic: Callable[[], float] = time.monotonic,
        repeat_s: float = REPEAT_S,
    ) -> None:
        self._bot = bot
        self._owner_id = owner_id
        self._token = token
        self._post = post
        self._monotonic = monotonic
        self._repeat_s = repeat_s
        self._sent_at: dict[str, float] = {}

    async def report(self, kind: str, text: str) -> None:
        now = self._monotonic()
        last = self._sent_at.get(kind)
        if last is not None and now - last < self._repeat_s:
            return
        self._sent_at[kind] = now
        text = text[:MAX_CHARS]
        if self._token and await self._post(self._token, self._owner_id, text):
            return
        try:
            await self._bot.send_owner(text)
        except Exception:
            logger.exception("alert not sent: {}", text)


class AlertingDescriber:
    """A describer that reports Claude's failures to read pictures to the owner.

    A rate limit or a refusal of one post's pictures is not a failure; anything else
    (a rejected request, an answer that is not a reading, the API down) is. The error is
    raised on as before.
    """

    def __init__(self, describer: Describer, alerts: Alerts) -> None:
        self._describer = describer
        self._alerts = alerts

    async def describe(self, images: Sequence[Image], text: str) -> Reading:
        try:
            return await self._describer.describe(images, text)
        except (Busy, Refused):
            raise
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            await self._alerts.report(
                f"pictures {error[:80]}",
                f"⚠️ telegrief: Claude did not read the pictures of a post.\n{error}\n"
                f"Search keeps such posts without their pictures' text, and duplicates are "
                f"compared by looks only. The same error is reported again in "
                f"{REPEAT_S // 3600} h at the soonest.",
            )
            raise
