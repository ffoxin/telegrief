import asyncio
import io
import random
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from PIL import Image, ImageDraw, ImageFont

from telegrief.dedup import (
    FINE_SIDE,
    Checked,
    Deduper,
    MediaPrint,
    Signature,
    fine_difference,
    match,
    picture_print,
    picture_sketch,
    picture_type,
    same_media,
    same_picture_text,
    same_text,
    sign,
    similarity,
    stills,
    text_sketch,
    with_texts,
)
from telegrief.errors import Busy
from telegrief.models import FolderConfig, MediaSample, PostSample, QueueItem
from telegrief.storage import Storage
from telegrief.vision import Reading
from tests.fakes import FakeDescriber, FakeUser

NOW = datetime(2026, 10, 15, 2, 0, tzinfo=UTC)
CH = -1001

# ---- pictures ------------------------------------------------------------------


def picture(seed: int, caption: str = "", size: tuple[int, int] = (800, 640)) -> Image.Image:
    """A busy picture, the same for one seed; ``caption`` goes on a white band above it."""
    rng = random.Random(seed)
    width, height = size
    band = 120 if caption else 0
    image = Image.new("RGB", (width, height + band), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, band, width, height + band), fill=tuple(rng.randrange(256) for _ in "rgb"))
    for _ in range(25):
        x, y = rng.randrange(width), band + rng.randrange(height)
        box = (x, y, x + rng.randrange(40, 300), y + rng.randrange(40, 300))
        draw.ellipse(box, fill=tuple(rng.randrange(256) for _ in "rgb"))
    if caption:
        draw.text((20, 30), caption, fill="black", font=ImageFont.load_default(size=44))
    return image


def jpeg(image: Image.Image, quality: int = 80, side: int | None = None) -> bytes:
    if side is not None:
        scale = side / max(image.size)
        image = image.resize((round(image.width * scale), round(image.height * scale)))
    out = io.BytesIO()
    image.save(out, "JPEG", quality=quality)
    return out.getvalue()


def printed(data: bytes, media_id: str = "x", duration: int | None = None) -> MediaPrint:
    result = picture_print(data)
    assert result is not None
    return MediaPrint(media_id, duration, *result)


def test_recompressed_and_resized_copies_are_the_same_picture() -> None:
    original = picture(1)
    a = printed(jpeg(original, 85, side=320), "a")
    for copy in (jpeg(original, 40, side=320), jpeg(original, 70, side=800), jpeg(original, 95)):
        assert same_media(a, printed(copy, "b"))


def test_different_pictures_differ() -> None:
    assert not same_media(printed(jpeg(picture(1)), "a"), printed(jpeg(picture(2)), "b"))


def test_one_template_with_two_captions_is_two_pictures() -> None:
    a = printed(jpeg(picture(1, "когда пришёл домой, а там кот"), side=320), "a")
    b = printed(jpeg(picture(1, "понедельник, утро, дедлайн"), side=320), "b")
    assert same_media(a, b, confirm=False)  # the coarse hash cannot tell them apart
    assert not same_media(a, b)  # the fine grid can


def test_fine_difference_is_the_worst_block() -> None:
    a = bytes(FINE_SIDE * FINE_SIDE)
    b = bytearray(a)
    assert fine_difference(a, bytes(b)) == 0
    b[0] = 160  # one cell of the first 4×4 block
    assert fine_difference(a, bytes(b)) == 10


def test_flat_or_broken_pictures_have_no_print() -> None:
    assert picture_print(jpeg(Image.new("RGB", (320, 240), "black"))) is None
    assert picture_print(b"not an image") is None
    assert picture_print(b"") is None


def test_same_file_id_needs_no_picture() -> None:
    assert same_media(MediaPrint("document:7"), MediaPrint("document:7"))
    assert not same_media(MediaPrint("document:7"), MediaPrint("document:8"))


def test_video_covers_match_only_for_the_same_length() -> None:
    cover = jpeg(picture(3), side=320)
    video = printed(cover, "a", duration=14)
    assert same_media(video, printed(cover, "b", duration=15))
    assert not same_media(video, printed(cover, "b", duration=40))
    assert not same_media(video, printed(cover, "b"))  # a photo is not a video


# ---- text ----------------------------------------------------------------------

NEWS = (
    "Сегодня в городе открылся новый мост через реку, движение по нему запустили утром, "
    "а старую переправу закроют на ремонт до конца следующего года"
)
OTHER = (
    "Вчера вечером на стадионе прошёл финальный матч сезона, хозяева поля выиграли со счётом "
    "три один и впервые за десять лет стали чемпионами"
)


def text_sig(text: str, msg_id: int = 1, media: tuple[MediaPrint, ...] = ()) -> Signature:
    words, sketch = text_sketch(text)
    return Signature(CH, msg_id, words, sketch, media)


def test_text_sketch_folds_case_punctuation_and_yo() -> None:
    assert text_sketch("Ёлка, ёлка!  ЗЕЛЁНАЯ") == text_sketch("елка зеленая")
    assert text_sketch("😂 — !") == (0, frozenset())


def test_same_text_allows_a_signature_under_a_long_text() -> None:
    assert same_text(text_sig(NEWS), text_sig(NEWS.upper() + "\n\nПодписаться на канал"))
    assert not same_text(text_sig(NEWS), text_sig(OTHER))
    assert similarity(text_sig(NEWS), text_sig(OTHER)) < 0.2


def test_short_texts_must_match_word_for_word() -> None:
    assert same_text(text_sig("Доброе утро!"), text_sig("доброе   утро"))
    assert not same_text(text_sig("Доброе утро!"), text_sig("Доброе утро, страна"))
    assert not same_text(text_sig("😂"), text_sig("😂"))  # no words: nothing to compare


def test_similarity_of_long_texts_is_estimated_from_the_sketch() -> None:
    words = [f"слово{i}" for i in range(400)]
    a, b = text_sig(" ".join(words)), text_sig(" ".join(words[:380]))
    assert len(a.sketch) == 64
    assert similarity(a, b) == pytest.approx(0.95, abs=0.08)
    assert similarity(a, text_sig(" ".join(f"другое{i}" for i in range(400)))) == 0


# ---- text on pictures ------------------------------------------------------------

SCREENSHOT = (
    "annkei_web А я продолжу пропаганду хороших новостей и человечных поступков. "
    "Доктор химических наук Людмила Кочева и её команда обнаружили, что целлюлоза из "
    "стеблей борщевика способна связывать радиоактивный уран-238. Что это значит? "
    "Растение, с которым годами борются по всей стране, может стать доступным сырьём "
    "для очистки загрязнённой воды, одновременно сокращая распространение самого "
    "растения. ♡ O38k 128 443 125"
)


def with_text(media: MediaPrint, text: str) -> MediaPrint:
    words, sketch = picture_sketch(text)
    return replace(media, words=words, sketch=sketch)


def test_picture_sketch_keeps_only_words_of_letters() -> None:
    # OCR reads an icon by a counter as junk like "O38k"; nicknames vary between copies
    assert picture_sketch("Уран-238 ♡ O38k 128 eina_grally БОРЩЕВИК") == text_sketch(
        "уран борщевик"
    )


def test_one_screenshot_cropped_another_way_is_the_same_picture() -> None:
    framed = with_text(printed(jpeg(picture(11)), "a"), "fish alexfish001 " + SCREENSHOT)
    cropped = with_text(printed(jpeg(picture(12)), "b"), SCREENSHOT.replace("O38k", "Q38kk"))
    assert not same_media(replace(framed, words=0), replace(cropped, words=0))  # looks differ
    assert same_picture_text(framed, cropped)
    assert same_media(framed, cropped, confirm=False)
    assert same_media(framed, cropped)


def test_pictures_with_short_or_different_texts_differ() -> None:
    a, b = printed(jpeg(picture(11)), "a"), printed(jpeg(picture(12)), "b")
    caption = "когда пришёл домой, а там кот"  # one meme caption over two pictures
    assert not same_media(with_text(a, caption), with_text(b, caption))
    assert not same_media(with_text(a, SCREENSHOT), with_text(b, NEWS + " " + OTHER))
    assert not same_media(with_text(a, SCREENSHOT), b)  # nothing read off one of them


# ---- posts ---------------------------------------------------------------------

A = printed(jpeg(picture(11), side=320), "photo:1")
A_COPY = printed(jpeg(picture(11), 50, side=320), "photo:2")
B = printed(jpeg(picture(12), side=320), "photo:3")


def post(*media: MediaPrint, text: str = "", msg_id: int = 1) -> Signature:
    return text_sig(text, msg_id, media)


def test_media_post_repeats_when_every_attachment_was_in_one_post() -> None:
    assert match(post(A_COPY), post(A)) == "media"
    assert match(post(A_COPY), post(A, B)) == "media"  # one picture of a delivered album
    assert match(post(A_COPY, B), post(A)) is None  # the album brings something new
    assert match(post(A_COPY), post(B)) is None
    assert match(post(A_COPY), post()) is None
    assert match(post(with_text(A, SCREENSHOT)), post(with_text(B, SCREENSHOT))) == "media"


def test_captions_do_not_matter_unless_both_are_long_and_different() -> None:
    assert match(post(A_COPY, text="жиза"), post(A, text="Подписаться | Прислать мем")) == "media"
    assert match(post(A_COPY, text=NEWS + " @a"), post(A, text=NEWS)) == "media"
    assert match(post(A_COPY, text=NEWS), post(A, text=OTHER)) is None  # a cover over two stories


def test_text_decides_only_without_media() -> None:
    assert match(post(text=NEWS), post(text=NEWS)) == "text"
    assert match(post(text=NEWS), post(text=OTHER)) is None
    assert match(post(B, text=NEWS), post(A, text=NEWS)) is None  # media differs
    assert match(post(text=NEWS), post(A, text=NEWS)) == "text"  # the long text was the post
    assert match(post(text="жиза"), post(A, text="жиза")) is None  # there the picture was


def test_sign_prints_pictures_and_keeps_unreadable_media_by_id() -> None:
    sample = PostSample(
        "Привет, мир",
        (
            MediaSample("photo:1", jpeg(picture(11), side=320)),
            MediaSample("document:2", None, 30),
            MediaSample("photo:3", b"broken"),
        ),
    )
    signature = sign(CH, 5, sample)
    assert (signature.channel_id, signature.msg_id, signature.words) == (CH, 5, 2)
    first, second, third = signature.media
    assert first.coarse is not None and first.fine is not None and len(first.fine) == 1024
    assert second == MediaPrint("document:2", 30)
    assert third == MediaPrint("photo:3")
    assert first.words == 0  # nothing to read the text with


def png(image: Image.Image) -> bytes:
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def test_text_read_off_the_pictures_goes_to_their_positions() -> None:
    photo, cover, drawing = jpeg(picture(11)), jpeg(picture(12), side=320), png(picture(13))
    sample = PostSample(
        "",
        (
            MediaSample("photo:1", photo),
            MediaSample("document:2", cover, 30),  # a video goes by its cover and length
            MediaSample("photo:3", b"broken"),
            MediaSample("document:4", drawing),
        ),
    )
    signature = sign(CH, 5, sample)
    assert stills(signature) == [0, 3]
    read = with_texts(signature, {0: SCREENSHOT, 3: ""})
    assert (read.media[0].words, read.media[0].sketch) == picture_sketch(SCREENSHOT)
    assert read.media[1:] == signature.media[1:]
    assert [picture_type(d) for d in (photo, drawing, b"broken")] == [
        "image/jpeg",
        "image/png",
        None,
    ]


# ---- Deduper over the database ---------------------------------------------------


@pytest.fixture
async def storage(tmp_path: Path) -> AsyncIterator[Storage]:
    s = await Storage.open(tmp_path / "t.db")
    yield s
    await s.close()


def item(folder_id: int, msg_id: int) -> QueueItem:
    return QueueItem(
        folder_id=folder_id,
        channel_id=CH,
        msg_ids=(msg_id,),
        date=NOW - timedelta(hours=30),
        engagement=1,
        views=1,
        score=1.0,
        noforwards=False,
        preview="",
        queued_at=NOW,
    )


async def test_signatures_round_trip_without_fine_grids(storage: Storage) -> None:
    folder = await storage.create_folder("Memes", FolderConfig(), NOW)
    screenshot = with_text(B, SCREENSHOT)
    signature = post(A, MediaPrint("document:9", 12), screenshot, text=NEWS, msg_id=7)
    await storage.save_signature(folder.id, signature, NOW)
    await storage.save_signature(folder.id, signature, NOW)  # saving twice replaces
    (loaded,) = await storage.signatures(folder.id)
    assert loaded.media[0] == MediaPrint("photo:1", None, A.coarse)
    assert loaded.media[1] == MediaPrint("document:9", 12)
    assert loaded.media[2] == replace(screenshot, fine=None)
    assert (loaded.words, loaded.sketch) == (signature.words, signature.sketch)
    assert await storage.fine_prints(folder.id, CH, 7) == {0: A.fine, 2: B.fine}
    await storage.delete_folder(folder.id)
    assert await storage.signatures(folder.id) == []


async def test_deduper_finds_a_copy_delivered_earlier(storage: Storage) -> None:
    folder = await storage.create_folder("Memes", FolderConfig(), NOW)
    user = FakeUser()
    deduper = Deduper(user, storage, lambda: NOW)
    user.samples[(CH, 1)] = PostSample("", (MediaSample("photo:1", jpeg(picture(11), side=320)),))
    user.samples[(CH, 2)] = PostSample(
        "", (MediaSample("photo:2", jpeg(picture(11), 50, side=320)),)
    )
    user.samples[(CH, 3)] = PostSample(
        "", (MediaSample("photo:3", jpeg(picture(11, "другая подпись"), side=320)),)
    )

    known = await deduper.known(folder.id)
    first = await deduper.check(folder.id, item(folder.id, 1), known)
    assert first.signature is not None and first.duplicate is None
    await deduper.remember(folder.id, first.signature, known)

    # a later batch: the grids come from the database
    known = await deduper.known(folder.id)
    assert known[0].media[0].fine is None
    duplicate = (await deduper.check(folder.id, item(folder.id, 2), known)).duplicate
    assert duplicate is not None
    assert (duplicate.of.msg_id, duplicate.by) == (1, "media")
    recaptioned = await deduper.check(folder.id, item(folder.id, 3), known)
    assert recaptioned.signature is not None and recaptioned.duplicate is None


class Screenshots:
    """Three posts of one picture each: one screenshot framed, the same cropped, another."""

    def __init__(self) -> None:
        self.framed, self.cropped, self.other = (jpeg(picture(seed)) for seed in (11, 12, 13))
        self.user = FakeUser()
        self.describer = FakeDescriber(
            {
                self.framed: "fish @alexfish001 " + SCREENSHOT,
                self.cropped: SCREENSHOT.replace("O38k", "3.9K"),
                self.other: NEWS,
            }
        )
        for msg_id, data in enumerate((self.framed, self.cropped, self.other), start=1):
            self.user.samples[(CH, msg_id)] = PostSample(
                "", (MediaSample(f"photo:{msg_id}", data),)
            )


async def test_deduper_finds_a_screenshot_cropped_another_way(storage: Storage) -> None:
    folder = await storage.create_folder("Memes", FolderConfig(), NOW)
    s = Screenshots()
    deduper = Deduper(s.user, storage, lambda: NOW, describer=s.describer)

    first = await deduper.check(folder.id, item(folder.id, 1), [])
    assert first.signature is not None and first.signature.media[0].words >= 20
    assert first.reading is not None and first.reading.texts[0].startswith("fish")
    await deduper.remember(folder.id, first.signature, [])

    known = await deduper.known(folder.id)  # the text comes from the database
    cropped = await deduper.check(folder.id, item(folder.id, 2), known)
    assert cropped.duplicate is not None and cropped.duplicate.of.msg_id == 1
    other = await deduper.check(folder.id, item(folder.id, 3), known)
    assert other.duplicate is None
    assert s.describer.calls == [(1, ""), (1, ""), (1, "")]


async def test_a_copy_by_its_looks_is_not_read(storage: Storage) -> None:
    folder = await storage.create_folder("Memes", FolderConfig(), NOW)
    user, describer = FakeUser(), FakeDescriber()
    deduper = Deduper(user, storage, lambda: NOW, describer=describer)
    user.samples[(CH, 1)] = PostSample("", (MediaSample("photo:1", jpeg(picture(11))),))
    user.samples[(CH, 2)] = PostSample("", (MediaSample("photo:2", jpeg(picture(11), 50)),))
    known: list[Signature] = []
    first = await deduper.check(folder.id, item(folder.id, 1), known)
    assert first.signature is not None
    await deduper.remember(folder.id, first.signature, known)

    copy = await deduper.check(folder.id, item(folder.id, 2), known)

    assert copy.duplicate is not None and copy.reading is None
    assert len(describer.calls) == 1  # only the first one


async def test_a_post_is_signed_once_however_often_it_is_checked(storage: Storage) -> None:
    folder = await storage.create_folder("Memes", FolderConfig(), NOW)
    s = Screenshots()
    deduper = Deduper(s.user, storage, lambda: NOW, describer=s.describer)
    queued = item(folder.id, 1)

    first, second = await asyncio.gather(
        deduper.check(folder.id, queued, []), deduper.check(folder.id, queued, [])
    )
    third = await deduper.check(folder.id, queued, [])

    assert first == second == third
    assert s.user.sample_calls == [(CH, [1])] and len(s.describer.calls) == 1


async def test_without_a_reading_the_looks_still_count(storage: Storage) -> None:
    folder = await storage.create_folder("Memes", FolderConfig(), NOW)
    s = Screenshots()
    s.describer.error = Busy("slow down")
    deduper = Deduper(s.user, storage, lambda: NOW, describer=s.describer)
    busy = await deduper.check(folder.id, item(folder.id, 1), [])
    assert busy.signature is not None and busy.signature.media[0].coarse is not None
    assert busy.signature.media[0].words == 0 and busy.reading is None


async def test_pieces_of_text_belong_to_the_only_picture(storage: Storage) -> None:
    folder = await storage.create_folder("Memes", FolderConfig(), NOW)
    s = Screenshots()
    album = tuple(MediaSample(f"photo:{i}", jpeg(picture(i))) for i in (14, 15))
    s.user.samples[(CH, 4)] = PostSample("", album)
    deduper = Deduper(s.user, storage, lambda: NOW, describer=s.describer)
    half = SCREENSHOT.index(" ", len(SCREENSHOT) // 2)
    pieces = Reading((SCREENSHOT[:half], SCREENSHOT[half:], "кот"), "три текста")

    async def describe(images: object, text: str) -> Reading:
        return pieces

    s.describer.describe = describe  # type: ignore[method-assign]
    one = await deduper.check(folder.id, item(folder.id, 2), [])
    assert one.signature is not None and one.reading == pieces
    assert one.signature.media[0].words == picture_sketch(SCREENSHOT + " кот")[0]

    # of several pictures it is not known which has which: the index only gets the reading
    several = await deduper.check(folder.id, item(folder.id, 4), [])
    assert several.signature is not None and several.reading == pieces
    assert [m.words for m in several.signature.media] == [0, 0]


async def test_deduper_lets_an_unreadable_post_through_and_tries_it_again(
    storage: Storage,
) -> None:
    folder = await storage.create_folder("Memes", FolderConfig(), NOW)
    user = FakeUser()
    deduper = Deduper(user, storage, lambda: NOW)
    assert await deduper.check(folder.id, item(folder.id, 1), []) == Checked(None)
    assert await deduper.check(folder.id, item(folder.id, 1), []) == Checked(None)
    assert len(user.sample_calls) == 2
