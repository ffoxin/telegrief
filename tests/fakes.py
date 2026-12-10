"""In-memory stand-ins for the Telegram gateways and Claude used by unit tests."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from datetime import datetime

from telegrief.models import ChannelInfo, Image, PostContent, PostSample, RawPost
from telegrief.tg.protocols import (
    ChannelUnavailable,
    CommandHandlerFn,
    CopyFailed,
    FolderNotFound,
    ForwardRestricted,
    GatewayError,
    MediaTooLarge,
    NextHandler,
    ReadHandler,
    RelayTimeout,
    SessionDead,
    TargetUnavailable,
)
from telegrief.vision import Reading


class FakeDescriber:
    """Reads the text a test put on each picture, by its bytes, and describes them all."""

    def __init__(self, texts: dict[bytes, str] | None = None) -> None:
        self.texts = texts if texts is not None else {}
        self.calls: list[tuple[int, str]] = []  # pictures and post text of each call
        self.error: Exception | None = None

    async def describe(self, images: Sequence[Image], text: str) -> Reading:
        self.calls.append((len(images), text))
        if self.error is not None:
            raise self.error
        texts = tuple(self.texts.get(image.data, "") for image in images)
        return Reading(texts, f"описание {len(images)} картинок")


class FakeUser:
    def __init__(self) -> None:
        self.me_id = 1
        self.folders: dict[str, list[int]] = {}
        self.folder_titles: list[str] | None = None
        self.real_titles: dict[str, str] = {}
        self.channels: dict[int, ChannelInfo] = {}
        self.posts: dict[int, list[RawPost]] = {}
        self.read_markers: dict[int, int] = {}
        self.media_bytes: dict[tuple[int, int], int] = {}
        self.contents: dict[tuple[int, int], PostContent] = {}  # post_content results
        self.content_fails: set[int] = set()  # post_content raises GatewayError with media
        self.content_calls: list[tuple[int, list[int], bool, bool]] = []
        self.samples: dict[tuple[int, int], PostSample] = {}  # post_sample results
        self.sample_calls: list[tuple[int, list[int]]] = []
        self.restricted: set[int] = set()  # forward_to_relay raises ForwardRestricted
        self.copy_fails: set[int] = set()  # copy_to_relay raises CopyFailed
        self.unavailable: set[int] = set()  # channel_info raises ChannelUnavailable
        self.broken: set[int] = set()  # channel_info raises RuntimeError (unexpected)
        self.marker_fails: set[int] = set()  # read_marker raises RuntimeError
        self.dead = False  # every call raises SessionDead
        self.bot: FakeBot | None = None  # relay arrivals are delivered here (bot id-space)
        self.forwarded: list[tuple[int, list[int]]] = []
        self.copied: list[tuple[int, list[int], str]] = []
        self.created: list[tuple[str, str]] = []
        self.folder_pins: list[tuple[str, int]] = []
        self.fail_pin = False
        self.folder_unpins: list[tuple[str, int]] = []
        self.fail_unpin = False
        self.pinged: list[str] = []
        self.channel_info_calls = 0
        self._next_relay_id = 1000
        self._next_channel_id = -1009000000000
        self._read_handler: ReadHandler | None = None

    def _check_alive(self) -> None:
        if self.dead:
            raise SessionDead("AUTH_KEY_UNREGISTERED")

    async def list_folder_titles(self) -> list[str]:
        self._check_alive()
        return list(self.folders) if self.folder_titles is None else list(self.folder_titles)

    async def folder_title(self, folder_name: str) -> str:
        self._check_alive()
        if folder_name not in self.folders:
            raise FolderNotFound(folder_name)
        return self.real_titles.get(folder_name, folder_name)

    async def folder_channels(self, folder_name: str) -> list[int]:
        self._check_alive()
        if folder_name not in self.folders:
            raise FolderNotFound(folder_name)
        return list(self.folders[folder_name])

    async def channel_info(self, channel_id: int) -> ChannelInfo:
        self.channel_info_calls += 1
        if channel_id in self.broken:
            raise RuntimeError("boom")
        if channel_id in self.unavailable or channel_id not in self.channels:
            raise ChannelUnavailable(str(channel_id))
        return self.channels[channel_id]

    async def iter_posts(
        self, channel_id: int, start: datetime, end: datetime
    ) -> AsyncIterator[RawPost]:
        for post in self.posts.get(channel_id, []):
            yield post

    async def ensure_in_folder(self, folder_name: str, channel_id: int) -> bool:
        self._check_alive()
        if self.fail_pin:
            raise GatewayError("FILTER_INCLUDE_TOO_MUCH")
        if folder_name not in self.folders:
            raise FolderNotFound(folder_name)
        if channel_id in self.folders[folder_name]:
            return False
        self.folders[folder_name].insert(0, channel_id)
        self.folder_pins.append((folder_name, channel_id))
        return True

    async def remove_from_folder(self, folder_name: str, channel_id: int) -> bool:
        self._check_alive()
        if self.fail_unpin:
            raise GatewayError("FILTER_INCLUDE_EMPTY")
        if folder_name not in self.folders:
            raise FolderNotFound(folder_name)
        if channel_id not in self.folders[folder_name]:
            return False
        self.folders[folder_name].remove(channel_id)
        self.folder_unpins.append((folder_name, channel_id))
        return True

    async def create_digest_channel(self, title: str, bot_username: str) -> int:
        self._next_channel_id -= 1
        self.created.append((title, bot_username))
        return self._next_channel_id

    def _relay_ids(self, n: int) -> list[int]:
        ids = list(range(self._next_relay_id, self._next_relay_id + n))
        self._next_relay_id += n
        return ids

    def _deliver_to_bot(self, n: int) -> None:
        if self.bot is not None:
            self.bot.receive_from_owner(n)

    async def forward_to_relay(self, channel_id: int, msg_ids: list[int]) -> list[int]:
        if channel_id in self.restricted:
            raise ForwardRestricted(str(channel_id))
        self.forwarded.append((channel_id, list(msg_ids)))
        self._deliver_to_bot(len(msg_ids))
        return self._relay_ids(len(msg_ids))

    async def copy_to_relay(
        self, channel_id: int, msg_ids: list[int], caption_head: str, max_bytes: int
    ) -> list[int]:
        size = sum(self.media_bytes.get((channel_id, m), 0) for m in msg_ids)
        if size > max_bytes:
            raise MediaTooLarge(f"{size} > {max_bytes}")
        if channel_id in self.copy_fails:
            raise CopyFailed(str(channel_id))
        self.copied.append((channel_id, list(msg_ids), caption_head))
        self._deliver_to_bot(len(msg_ids))
        return self._relay_ids(len(msg_ids))

    async def post_content(
        self, channel_id: int, msg_ids: list[int], *, images: bool, speech: bool
    ) -> PostContent:
        self._check_alive()
        self.content_calls.append((channel_id, list(msg_ids), images, speech))
        content = self.contents.get((channel_id, msg_ids[0]))
        if content is None:
            raise ChannelUnavailable("post not found")
        if (images or speech) and channel_id in self.content_fails:
            raise GatewayError("download failed")
        return PostContent(
            text=content.text,
            images=content.images if images else (),
            speech=content.speech if speech else (),
        )

    async def post_sample(self, channel_id: int, msg_ids: list[int]) -> PostSample:
        self._check_alive()
        self.sample_calls.append((channel_id, list(msg_ids)))
        sample = self.samples.get((channel_id, msg_ids[0]))
        if sample is None:
            raise ChannelUnavailable("post not found")
        return sample

    async def read_marker(self, channel_id: int) -> int:
        if channel_id in self.marker_fails:
            raise RuntimeError("channel gone")
        return self.read_markers.get(channel_id, 0)

    def on_channel_read(self, handler: ReadHandler) -> None:
        self._read_handler = handler

    async def ping_bot(self, bot_username: str) -> None:
        self.pinged.append(bot_username)

    async def emit_read(self, channel_id: int, max_id: int) -> None:
        """Simulate Telegram reporting that the owner read up to max_id."""
        assert self._read_handler is not None, "on_channel_read not bound"
        self.read_markers[channel_id] = max_id
        await self._read_handler(channel_id, max_id)


class FakeBot:
    def __init__(self) -> None:
        self.username = "telegrief_bot"
        # target -> [(msg_id, text, next_id)]
        self.messages: dict[int, list[tuple[int, str, int | None]]] = {}
        self.edits: list[tuple[int, int, str, int | None]] = []
        self.bad_edits: set[int] = set()  # edit_text on these msg ids raises GatewayError
        self.forwards: list[tuple[int, list[int]]] = []
        self.resent: list[tuple[int, list[int]]] = []
        self.deleted: list[list[int]] = []
        self.owner_messages: list[str] = []
        self.menu: list[tuple[str, str]] | None = None
        self.about: str | None = None
        self.bad_targets: set[int] = set()
        self.inbox: list[int] = []  # bot-side ids of relay arrivals, disjoint from user ids
        self.cleared = 0
        self._next_inbox_id = 7000
        self._next_msg_id: dict[int, int] = {}
        self._next_handler: NextHandler | None = None
        self._command_handler: CommandHandlerFn | None = None

    def _ids(self, target: int, n: int) -> list[int]:
        start = self._next_msg_id.get(target, 1)
        self._next_msg_id[target] = start + n
        return list(range(start, start + n))

    def _check(self, target: int) -> None:
        if target in self.bad_targets:
            raise TargetUnavailable(str(target))

    def receive_from_owner(self, n: int) -> None:
        """Simulate n relay messages arriving in the bot's DM with the owner."""
        ids = list(range(self._next_inbox_id, self._next_inbox_id + n))
        self._next_inbox_id += n
        self.inbox.extend(ids)

    def clear_relay(self) -> None:
        self.cleared += 1
        self.inbox.clear()

    async def await_relay(self, count: int, timeout: float) -> list[int]:
        if len(self.inbox) < count:
            raise RelayTimeout(f"expected {count}, got {len(self.inbox)}")
        ids, self.inbox = self.inbox[:count], self.inbox[count:]
        return ids

    async def forward_from_relay(self, target: int, relay_ids: list[int]) -> list[int]:
        self._check(target)
        self.forwards.append((target, list(relay_ids)))
        return self._ids(target, len(relay_ids))

    async def resend_from_relay(self, target: int, relay_ids: list[int]) -> list[int]:
        self._check(target)
        self.resent.append((target, list(relay_ids)))
        return self._ids(target, 1)

    async def delete_relay(self, relay_ids: list[int]) -> None:
        self.deleted.append(list(relay_ids))

    async def send_text(
        self,
        target: int,
        text: str,
        *,
        next_id: int | None = None,
        next_label: str = "Next",
        preview: bool = False,
    ) -> int:
        self._check(target)
        (msg_id,) = self._ids(target, 1)
        self.messages.setdefault(target, []).append((msg_id, text, next_id))
        return msg_id

    async def edit_text(
        self,
        target: int,
        msg_id: int,
        text: str,
        *,
        next_id: int | None = None,
        next_label: str = "Next",
    ) -> None:
        self._check(target)
        if msg_id in self.bad_edits:
            raise GatewayError("MESSAGE_ID_INVALID")
        self.edits.append((target, msg_id, text, next_id))

    async def send_owner(self, text: str) -> None:
        self.owner_messages.append(text)

    async def set_menu(self, commands: list[tuple[str, str]], about: str) -> None:
        self.menu = list(commands)
        self.about = about

    def on_next_button(self, handler: NextHandler) -> None:
        self._next_handler = handler

    def on_owner_command(self, handler: CommandHandlerFn) -> None:
        self._command_handler = handler

    async def press_next(self, folder_id: int) -> None:
        assert self._next_handler is not None, "on_next_button not bound"
        await self._next_handler(folder_id)

    async def command(self, cmd: str, args: list[str]) -> str:
        assert self._command_handler is not None, "on_owner_command not bound"
        return await self._command_handler(cmd, args)

    def texts(self, target: int) -> list[str]:
        return [text for _, text, _ in self.messages.get(target, [])]

    def last(self, target: int) -> tuple[int, str, int | None]:
        return self.messages[target][-1]
