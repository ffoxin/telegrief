from collections.abc import Sequence

import pytest

from telegrief.alerts import AlertingDescriber, Alerts
from telegrief.errors import Busy
from telegrief.models import Image
from telegrief.vision import Reading, Refused, Undescribable
from tests.fakes import FakeBot, FakeDescriber

OWNER = 42
PICTURE = [Image(b"one", "image/jpeg")]


class Harness:
    def __init__(self, token: str | None = "123:infra", *, delivered: bool = True) -> None:
        self.bot = FakeBot()
        self.posted: list[tuple[str, int, str]] = []
        self.delivered = delivered
        self.now = 0.0
        self.alerts = Alerts(
            self.bot, OWNER, token, post=self.post, monotonic=lambda: self.now, repeat_s=3600
        )

    async def post(self, token: str, chat_id: int, text: str) -> bool:
        self.posted.append((token, chat_id, text))
        return self.delivered


async def test_an_alert_goes_through_the_infrastructure_bot_once_per_kind() -> None:
    h = Harness()
    await h.alerts.report("api", "first")
    await h.alerts.report("api", "again")  # the same kind, too soon
    await h.alerts.report("format", "other kind")
    h.now = 3600
    await h.alerts.report("api", "an hour later")
    assert h.posted == [
        ("123:infra", OWNER, "first"),
        ("123:infra", OWNER, "other kind"),
        ("123:infra", OWNER, "an hour later"),
    ]
    assert h.bot.owner_messages == []


async def test_without_the_infrastructure_bot_telegriefs_own_bot_tells_the_owner() -> None:
    no_token = Harness(None)
    await no_token.alerts.report("api", "down")
    assert no_token.posted == [] and no_token.bot.owner_messages == ["down"]

    undelivered = Harness(delivered=False)  # say, the owner never started a chat with it
    await undelivered.alerts.report("api", "down")
    assert len(undelivered.posted) == 1 and undelivered.bot.owner_messages == ["down"]


class Failing:
    def __init__(self, error: Exception) -> None:
        self.error = error

    async def describe(self, images: Sequence[Image], text: str) -> Reading:
        raise self.error


@pytest.mark.parametrize(
    "error",
    [Undescribable("output_config.format: unsupported"), RuntimeError("overloaded")],
)
async def test_a_failure_to_read_pictures_is_reported_and_raised_on(error: Exception) -> None:
    h = Harness()
    describer = AlertingDescriber(Failing(error), h.alerts)
    with pytest.raises(type(error)):
        await describer.describe(PICTURE, "")
    ((_, _, text),) = h.posted
    assert text.startswith("⚠️ telegrief: Claude did not read the pictures")
    assert str(error) in text


@pytest.mark.parametrize("error", [Busy("slow down"), Refused("refused")])
async def test_a_rate_limit_or_a_refusal_is_not_a_failure(error: Exception) -> None:
    h = Harness()
    with pytest.raises(type(error)):
        await AlertingDescriber(Failing(error), h.alerts).describe(PICTURE, "")
    assert h.posted == [] and h.bot.owner_messages == []


async def test_a_reading_passes_through() -> None:
    h = Harness()
    reading = await AlertingDescriber(FakeDescriber({b"one": "текст"}), h.alerts).describe(
        PICTURE, ""
    )
    assert reading.texts == ("текст",) and h.posted == []
