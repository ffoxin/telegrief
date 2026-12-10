"""SQLite persistence (aiosqlite, WAL) with plain-SQL migrations."""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite

from .config import normalize_title
from .dedup import MediaPrint, Signature
from .models import (
    ChannelInfo,
    Delivery,
    DroppedDuplicate,
    Folder,
    FolderConfig,
    IndexEntry,
    IndexState,
    ItemState,
    QueueItem,
    RawPost,
    ScoredPost,
)

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
PENDING_ORDER = "ORDER BY score DESC, engagement DESC, date ASC"
# Admin page filters: name -> SQL condition on post_index
INDEX_FILTERS = {
    "all": "1",
    "speech": "speech_text != ''",
    "pictures": "media_text != ''",
    "nothing": "state = 'done' AND search = ''",
    "pending": "state = 'pending'",
    "failed": "state = 'failed'",
}


def _pack_sketch(sketch: frozenset[int]) -> bytes:
    return b"".join(h.to_bytes(4, "big") for h in sorted(sketch))


def _unpack_sketch(blob: bytes | None) -> frozenset[int]:
    blob = blob or b""
    return frozenset(int.from_bytes(blob[i : i + 4], "big") for i in range(0, len(blob), 4))


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt is not None else None


def _dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _req_dt(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _channel_from_row(row: aiosqlite.Row) -> ChannelInfo:
    return ChannelInfo(
        id=row["id"],
        username=row["username"],
        title=row["title"],
        subscribers=row["subscribers"],
        reactions_enabled=bool(row["reactions_enabled"]),
        noforwards=bool(row["noforwards"]),
    )


def _folder_from_row(row: aiosqlite.Row) -> Folder:
    return Folder(
        id=row["id"],
        name=row["name"],
        config=FolderConfig(
            min_age_h=row["min_age_h"],
            period_h=row["period_h"],
            batch_size=row["batch_size"],
            scoring=row["scoring"],
            min_denominator=row["min_denominator"],
            max_items=row["max_items"],
            max_age_d=row["max_age_d"],
            dedup=bool(row["dedup"]),
        ),
        next_run_at=_req_dt(row["next_run_at"]),
        created_at=_req_dt(row["created_at"]),
        last_fetch_at=_dt(row["last_fetch_at"]),
        last_batch_at=_dt(row["last_batch_at"]),
        last_error=row["last_error"],
        fetch_msg_id=row["fetch_msg_id"],
        fetch_added=row["fetch_added"],
        button_msg_id=row["button_msg_id"],
        button_text=row["button_text"],
    )


def _queue_item_from_row(row: aiosqlite.Row) -> QueueItem:
    return QueueItem(
        folder_id=row["folder_id"],
        channel_id=row["channel_id"],
        msg_ids=tuple(json.loads(row["msg_ids"])),
        date=_req_dt(row["date"]),
        engagement=row["engagement"],
        views=row["views"],
        score=row["score"],
        noforwards=bool(row["noforwards"]),
        preview=row["preview"],
        queued_at=_req_dt(row["queued_at"]),
        state=ItemState(row["state"]),
        delivery=Delivery(row["delivery"]) if row["delivery"] else None,
        sent_msg_id=row["sent_msg_id"],
        sent_at=_dt(row["sent_at"]),
    )


def _index_entry_from_row(row: aiosqlite.Row) -> IndexEntry:
    return IndexEntry(
        id=row["id"],
        folder=row["folder"],
        channel_id=row["channel_id"],
        msg_ids=tuple(json.loads(row["msg_ids"])),
        date=_req_dt(row["date"]),
        target=row["target"],
        sent_msg_id=row["sent_msg_id"],
        text=row["text"],
        media_text=row["media_text"],
        speech_text=row["speech_text"],
        state=IndexState(row["state"]),
        attempts=row["attempts"],
        error=row["error"],
        pictures_read=bool(row["pictures_read"]),
    )


class Storage:
    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn

    @classmethod
    async def open(cls, path: Path | str) -> Storage:
        conn = await aiosqlite.connect(str(path))
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA foreign_keys=ON")
        storage = cls(conn)
        await storage.migrate()
        return storage

    async def close(self) -> None:
        await self._conn.close()

    async def migrate(self) -> int:
        await self._conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)"
        )
        row = await self._fetchone("SELECT COALESCE(MAX(version), 0) AS v FROM schema_version")
        current = int(row["v"]) if row is not None else 0
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            number = int(path.name.split("_", 1)[0])
            if number <= current:
                continue
            await self._conn.executescript(path.read_text(encoding="utf-8"))
            await self._conn.execute("INSERT INTO schema_version (version) VALUES (?)", (number,))
            await self._conn.commit()
            current = number
        return current

    async def _fetchone(self, sql: str, params: tuple[Any, ...] = ()) -> aiosqlite.Row | None:
        cur = await self._conn.execute(sql, params)
        row = await cur.fetchone()
        await cur.close()
        return row

    async def _fetchall(self, sql: str, params: tuple[Any, ...] = ()) -> list[aiosqlite.Row]:
        cur = await self._conn.execute(sql, params)
        rows = await cur.fetchall()
        await cur.close()
        return list(rows)

    # ---- channels ----------------------------------------------------------

    async def upsert_channel(self, info: ChannelInfo, now: datetime) -> None:
        await self._conn.execute(
            """
            INSERT INTO channels
                (id, username, title, subscribers, reactions_enabled, noforwards, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                username = excluded.username,
                title = excluded.title,
                subscribers = excluded.subscribers,
                reactions_enabled = excluded.reactions_enabled,
                noforwards = excluded.noforwards,
                updated_at = excluded.updated_at
            """,
            (
                info.id,
                info.username,
                info.title,
                info.subscribers,
                int(info.reactions_enabled),
                int(info.noforwards),
                now.isoformat(),
            ),
        )
        await self._conn.commit()

    async def get_channel(self, channel_id: int) -> tuple[ChannelInfo, datetime] | None:
        row = await self._fetchone("SELECT * FROM channels WHERE id = ?", (channel_id,))
        if row is None:
            return None
        return _channel_from_row(row), _req_dt(row["updated_at"])

    # ---- posts ---------------------------------------------------------------

    async def upsert_posts(self, posts: Iterable[RawPost], now: datetime) -> None:
        await self._conn.executemany(
            """
            INSERT INTO posts
                (channel_id, msg_id, grouped_id, date, views, forwards, reactions, replies,
                 preview, noforwards, fetched_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(channel_id, msg_id) DO UPDATE SET
                views = excluded.views,
                forwards = excluded.forwards,
                reactions = excluded.reactions,
                replies = excluded.replies,
                preview = excluded.preview,
                noforwards = excluded.noforwards,
                fetched_at = excluded.fetched_at
            """,
            [
                (
                    p.channel_id,
                    p.msg_id,
                    p.grouped_id,
                    p.date.isoformat(),
                    p.views,
                    p.forwards,
                    p.reactions,
                    p.replies,
                    p.preview,
                    int(p.noforwards),
                    now.isoformat(),
                )
                for p in posts
            ],
        )
        await self._conn.commit()

    async def count_posts(self, channel_id: int) -> int:
        row = await self._fetchone(
            "SELECT COUNT(*) AS n FROM posts WHERE channel_id = ?", (channel_id,)
        )
        return int(row["n"]) if row is not None else 0

    # ---- targets -------------------------------------------------------------

    async def get_target(self, folder: str) -> int | None:
        row = await self._fetchone("SELECT channel_id FROM targets WHERE folder = ?", (folder,))
        return int(row["channel_id"]) if row is not None else None

    async def set_target(self, folder: str, channel_id: int, now: datetime) -> None:
        await self._conn.execute(
            "INSERT OR REPLACE INTO targets (folder, channel_id, created_at) VALUES (?, ?, ?)",
            (folder, channel_id, now.isoformat()),
        )
        await self._conn.commit()

    async def all_target_ids(self) -> list[int]:
        rows = await self._fetchall("SELECT channel_id FROM targets")
        return [int(r["channel_id"]) for r in rows]

    async def target_owner(self, channel_id: int) -> str | None:
        """Name under which ``channel_id`` is mapped, whether or not that folder still exists."""
        row = await self._fetchone(
            "SELECT folder FROM targets WHERE channel_id = ? ORDER BY folder LIMIT 1", (channel_id,)
        )
        return str(row["folder"]) if row is not None else None

    async def delete_target(self, folder: str) -> bool:
        cur = await self._conn.execute("DELETE FROM targets WHERE folder = ?", (folder,))
        await self._conn.commit()
        return cur.rowcount > 0

    # ---- skip phrases ----------------------------------------------------------

    async def add_skip(self, phrase: str) -> bool:
        """Remember ``phrase`` (casefolded, trimmed); False if it was already there."""
        cur = await self._conn.execute(
            "INSERT OR IGNORE INTO skip_phrases (phrase) VALUES (?)", (phrase.strip().casefold(),)
        )
        await self._conn.commit()
        return cur.rowcount > 0

    async def remove_skip(self, phrase: str) -> bool:
        cur = await self._conn.execute(
            "DELETE FROM skip_phrases WHERE phrase = ?", (phrase.strip().casefold(),)
        )
        await self._conn.commit()
        return cur.rowcount > 0

    async def skip_phrases(self) -> list[str]:
        rows = await self._fetchall("SELECT phrase FROM skip_phrases ORDER BY phrase")
        return [str(r["phrase"]) for r in rows]

    # ---- folders -------------------------------------------------------------

    async def create_folder(self, name: str, cfg: FolderConfig, now: datetime) -> Folder:
        cur = await self._conn.execute(
            """
            INSERT INTO folders
                (name, min_age_h, period_h, batch_size, scoring, min_denominator, max_items,
                 max_age_d, dedup, next_run_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                name,
                cfg.min_age_h,
                cfg.period_h,
                cfg.batch_size,
                cfg.scoring,
                cfg.min_denominator,
                cfg.max_items,
                cfg.max_age_d,
                int(cfg.dedup),
                now.isoformat(),
                now.isoformat(),
            ),
        )
        await self._conn.commit()
        folder_id = cur.lastrowid
        assert folder_id is not None
        return Folder(id=folder_id, name=name, config=cfg, next_run_at=now, created_at=now)

    async def update_folder_config(self, folder_id: int, cfg: FolderConfig) -> None:
        await self._conn.execute(
            """
            UPDATE folders SET min_age_h = ?, period_h = ?, batch_size = ?, scoring = ?,
                min_denominator = ?, max_items = ?, max_age_d = ?, dedup = ?
            WHERE id = ?
            """,
            (
                cfg.min_age_h,
                cfg.period_h,
                cfg.batch_size,
                cfg.scoring,
                cfg.min_denominator,
                cfg.max_items,
                cfg.max_age_d,
                int(cfg.dedup),
                folder_id,
            ),
        )
        await self._conn.commit()

    async def update_folder_state(self, folder: Folder) -> None:
        """Persist the runtime fields only; config and schedule have their own writers."""
        await self._conn.execute(
            """
            UPDATE folders SET last_fetch_at = ?, last_batch_at = ?, last_error = ?,
                fetch_msg_id = ?, fetch_added = ?, button_msg_id = ?, button_text = ?
            WHERE id = ?
            """,
            (
                _iso(folder.last_fetch_at),
                _iso(folder.last_batch_at),
                folder.last_error,
                folder.fetch_msg_id,
                folder.fetch_added,
                folder.button_msg_id,
                folder.button_text,
                folder.id,
            ),
        )
        await self._conn.commit()

    async def set_next_run(self, folder_id: int, when: datetime) -> None:
        await self._conn.execute(
            "UPDATE folders SET next_run_at = ? WHERE id = ?", (when.isoformat(), folder_id)
        )
        await self._conn.commit()

    async def delete_folder(self, folder_id: int) -> None:
        await self._conn.execute("DELETE FROM folders WHERE id = ?", (folder_id,))
        await self._conn.commit()

    async def get_folder(self, folder_id: int) -> Folder | None:
        row = await self._fetchone("SELECT * FROM folders WHERE id = ?", (folder_id,))
        return _folder_from_row(row) if row is not None else None

    async def find_folder(self, name: str) -> Folder | None:
        """Folder by name: exact match first, then ignoring emoji, case and spacing."""
        folders = await self.list_folders()
        exact = next((f for f in folders if f.name == name), None)
        if exact is not None:
            return exact
        wanted = normalize_title(name)
        return next((f for f in folders if normalize_title(f.name) == wanted), None)

    async def list_folders(self) -> list[Folder]:
        rows = await self._fetchall("SELECT * FROM folders ORDER BY id")
        return [_folder_from_row(r) for r in rows]

    async def due_folders(self, now: datetime) -> list[Folder]:
        rows = await self._fetchall(
            "SELECT * FROM folders WHERE next_run_at <= ? ORDER BY next_run_at, id",
            (now.isoformat(),),
        )
        return [_folder_from_row(r) for r in rows]

    async def folder_for_target(self, channel_id: int) -> Folder | None:
        row = await self._fetchone(
            """
            SELECT f.* FROM folders f JOIN targets t ON t.folder = f.name
            WHERE t.channel_id = ? ORDER BY f.id LIMIT 1
            """,
            (channel_id,),
        )
        return _folder_from_row(row) if row is not None else None

    # ---- queue ---------------------------------------------------------------

    async def _count_rows(self, folder_id: int) -> int:
        row = await self._fetchone(
            "SELECT COUNT(*) AS n FROM queue WHERE folder_id = ?", (folder_id,)
        )
        return int(row["n"]) if row is not None else 0

    async def enqueue(self, folder_id: int, scored: Iterable[ScoredPost], now: datetime) -> int:
        """Insert new posts as pending, refresh pending ones, leave sent/failed alone.

        Returns the number of newly inserted rows.
        """
        before = await self._count_rows(folder_id)
        await self._conn.executemany(
            """
            INSERT INTO queue
                (folder_id, channel_id, msg_id, msg_ids, date, engagement, views, score,
                 noforwards, preview, state, queued_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
            ON CONFLICT(folder_id, channel_id, msg_id) DO UPDATE SET
                msg_ids = excluded.msg_ids,
                engagement = excluded.engagement,
                views = excluded.views,
                score = excluded.score,
                noforwards = excluded.noforwards,
                preview = excluded.preview
            WHERE queue.state = 'pending'
            """,
            [
                (
                    folder_id,
                    s.post.channel_id,
                    s.post.msg_id,
                    json.dumps(list(s.post.msg_ids)),
                    s.post.date.isoformat(),
                    s.engagement,
                    s.post.views,
                    s.score,
                    int(s.post.noforwards),
                    s.post.preview,
                    now.isoformat(),
                )
                for s in scored
            ],
        )
        await self._conn.commit()
        return await self._count_rows(folder_id) - before

    async def prune(self, folder_id: int, cfg: FolderConfig, now: datetime) -> None:
        """Drop undelivered posts older than max_age, then cap pending rows to max_items.

        Delivered posts are never dropped: they keep a post from being delivered twice
        and let /reindex reach it.
        """
        cutoff = (now - timedelta(days=cfg.max_age_d)).isoformat()
        await self._conn.execute(
            "DELETE FROM queue WHERE folder_id = ? AND state != 'sent' AND date < ?",
            (folder_id, cutoff),
        )
        await self._conn.execute(
            f"""
            DELETE FROM queue WHERE folder_id = ? AND state = 'pending' AND rowid NOT IN (
                SELECT rowid FROM queue WHERE folder_id = ? AND state = 'pending'
                {PENDING_ORDER} LIMIT ?
            )
            """,
            (folder_id, folder_id, cfg.max_items),
        )
        await self._conn.commit()

    async def pending_items(self, folder_id: int, limit: int | None = None) -> list[QueueItem]:
        rows = await self._fetchall(
            f"""
            SELECT * FROM queue WHERE folder_id = ? AND state = 'pending'
            {PENDING_ORDER} LIMIT ?
            """,
            (folder_id, -1 if limit is None else limit),
        )
        return [_queue_item_from_row(r) for r in rows]

    async def count_items(self, folder_id: int, state: ItemState) -> int:
        row = await self._fetchone(
            "SELECT COUNT(*) AS n FROM queue WHERE folder_id = ? AND state = ?", (folder_id, state)
        )
        return int(row["n"]) if row is not None else 0

    async def count_pending(self, folder_id: int) -> int:
        return await self.count_items(folder_id, ItemState.PENDING)

    async def batch_items(self, folder_id: int, sent_at: datetime) -> list[QueueItem]:
        """Items sent in one batch: send_batch stamps them all with the batch time."""
        rows = await self._fetchall(
            f"""
            SELECT * FROM queue WHERE folder_id = ? AND state = 'sent' AND sent_at = ?
            {PENDING_ORDER}
            """,
            (folder_id, sent_at.isoformat()),
        )
        return [_queue_item_from_row(r) for r in rows]

    async def update_item(self, item: QueueItem) -> None:
        await self._conn.execute(
            """
            UPDATE queue SET state = ?, delivery = ?, sent_msg_id = ?, sent_at = ?
            WHERE folder_id = ? AND channel_id = ? AND msg_id = ?
            """,
            (
                item.state,
                item.delivery,
                item.sent_msg_id,
                _iso(item.sent_at),
                item.folder_id,
                item.channel_id,
                item.msg_id,
            ),
        )
        await self._conn.commit()

    async def update_scores(self, folder_id: int, scores: Iterable[tuple[int, int, float]]) -> None:
        """Re-score pending rows: (channel_id, msg_id, score) triples."""
        await self._conn.executemany(
            """
            UPDATE queue SET score = ?
            WHERE folder_id = ? AND channel_id = ? AND msg_id = ? AND state = 'pending'
            """,
            [(score, folder_id, channel_id, msg_id) for channel_id, msg_id, score in scores],
        )
        await self._conn.commit()

    async def sent_items(self, folder_id: int) -> list[QueueItem]:
        rows = await self._fetchall(
            "SELECT * FROM queue WHERE folder_id = ? AND state = 'sent' ORDER BY sent_at, rowid",
            (folder_id,),
        )
        return [_queue_item_from_row(r) for r in rows]

    # ---- duplicates ----------------------------------------------------------

    async def save_signature(self, folder_id: int, signature: Signature, now: datetime) -> None:
        key = (folder_id, signature.channel_id, signature.msg_id)
        await self._conn.execute(
            """
            INSERT OR REPLACE INTO signatures
                (folder_id, channel_id, msg_id, words, sketch, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (*key, signature.words, _pack_sketch(signature.sketch), now.isoformat()),
        )
        await self._conn.execute(
            "DELETE FROM signature_media WHERE folder_id = ? AND channel_id = ? AND msg_id = ?",
            key,
        )
        await self._conn.executemany(
            """
            INSERT INTO signature_media
                (folder_id, channel_id, msg_id, position, media_id, duration, coarse, fine,
                 words, sketch)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    *key,
                    position,
                    m.id,
                    m.duration,
                    f"{m.coarse:016x}" if m.coarse is not None else None,
                    m.fine,
                    m.words,
                    _pack_sketch(m.sketch) if m.words else None,
                )
                for position, m in enumerate(signature.media)
            ],
        )
        await self._conn.commit()

    async def signatures(self, folder_id: int) -> list[Signature]:
        """Signatures of the folder's delivered posts, oldest first, without the fine grids."""
        media: dict[tuple[int, int], list[MediaPrint]] = {}
        for row in await self._fetchall(
            """
            SELECT channel_id, msg_id, media_id, duration, coarse, words, sketch
            FROM signature_media
            WHERE folder_id = ? ORDER BY channel_id, msg_id, position
            """,
            (folder_id,),
        ):
            media.setdefault((row["channel_id"], row["msg_id"]), []).append(
                MediaPrint(
                    row["media_id"],
                    row["duration"],
                    int(row["coarse"], 16) if row["coarse"] is not None else None,
                    words=row["words"],
                    sketch=_unpack_sketch(row["sketch"]),
                )
            )
        rows = await self._fetchall(
            "SELECT channel_id, msg_id, words, sketch FROM signatures "
            "WHERE folder_id = ? ORDER BY rowid",
            (folder_id,),
        )
        return [
            Signature(
                channel_id=row["channel_id"],
                msg_id=row["msg_id"],
                words=row["words"],
                sketch=_unpack_sketch(row["sketch"]),
                media=tuple(media.get((row["channel_id"], row["msg_id"]), ())),
            )
            for row in rows
        ]

    async def fine_prints(self, folder_id: int, channel_id: int, msg_id: int) -> dict[int, bytes]:
        """Fine grids of one post's attachments, by position."""
        rows = await self._fetchall(
            """
            SELECT position, fine FROM signature_media
            WHERE folder_id = ? AND channel_id = ? AND msg_id = ? AND fine IS NOT NULL
            """,
            (folder_id, channel_id, msg_id),
        )
        return {int(row["position"]): bytes(row["fine"]) for row in rows}

    async def mark_duplicate(self, item: QueueItem, of: Signature, now: datetime) -> None:
        """Take a pending post out of the queue as a repeat of the delivered ``of``."""
        await self._conn.execute(
            """
            UPDATE queue SET state = 'duplicate', dup_channel_id = ?, dup_msg_id = ?, dup_at = ?
            WHERE folder_id = ? AND channel_id = ? AND msg_id = ?
            """,
            (
                of.channel_id,
                of.msg_id,
                now.isoformat(),
                item.folder_id,
                item.channel_id,
                item.msg_id,
            ),
        )
        await self._conn.commit()

    async def recent_duplicates(
        self, limit: int, folder_id: int | None = None
    ) -> tuple[list[DroppedDuplicate], int]:
        """The latest dropped duplicates, newest first, and how many there are in all."""
        where = "q.state = 'duplicate' AND q.dup_channel_id IS NOT NULL"
        params: tuple[Any, ...] = ()
        if folder_id is not None:
            where += " AND q.folder_id = ?"
            params = (folder_id,)
        total = await self._fetchone(f"SELECT COUNT(*) AS n FROM queue q WHERE {where}", params)
        rows = await self._fetchall(
            f"""
            SELECT f.name AS folder, q.channel_id, q.msg_id, q.preview, q.dup_channel_id,
                   q.dup_msg_id, q.dup_at
            FROM queue q JOIN folders f ON f.id = q.folder_id
            WHERE {where} ORDER BY q.dup_at DESC, q.rowid DESC LIMIT ?
            """,
            (*params, limit),
        )
        return [
            DroppedDuplicate(
                folder=row["folder"],
                channel_id=row["channel_id"],
                msg_id=row["msg_id"],
                preview=row["preview"],
                of_channel_id=row["dup_channel_id"],
                of_msg_id=row["dup_msg_id"],
                at=_req_dt(row["dup_at"]),
            )
            for row in rows
        ], int(total["n"]) if total is not None else 0

    # ---- search index --------------------------------------------------------

    async def index_add(
        self,
        folder: str,
        target: int,
        item: QueueItem,
        now: datetime,
        media_text: str | None = None,
    ) -> bool:
        """Queue a delivered post for indexing; False if it is already in the index.

        ``media_text`` is what was read off its pictures already; None: not read yet.
        """
        cur = await self._conn.execute(
            """
            INSERT OR IGNORE INTO post_index
                (folder, channel_id, msg_id, msg_ids, date, target, sent_msg_id, state,
                 media_text, pictures_read, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
            """,
            (
                folder,
                item.channel_id,
                item.msg_id,
                json.dumps(list(item.msg_ids)),
                item.date.isoformat(),
                target,
                item.sent_msg_id,
                media_text or "",
                int(media_text is not None),
                now.isoformat(),
            ),
        )
        await self._conn.commit()
        return cur.rowcount > 0

    async def index_pending(self) -> list[IndexEntry]:
        rows = await self._fetchall("SELECT * FROM post_index WHERE state = 'pending' ORDER BY id")
        return [_index_entry_from_row(r) for r in rows]

    async def index_done(
        self, entry_id: int, text: str, media_text: str, speech_text: str, search: str
    ) -> None:
        await self._conn.execute(
            """
            UPDATE post_index SET state = 'done', text = ?, media_text = ?, speech_text = ?,
                search = ?, error = NULL
            WHERE id = ?
            """,
            (text, media_text, speech_text, search, entry_id),
        )
        await self._conn.commit()

    async def index_fail(self, entry_id: int, error: str, *, final: bool) -> None:
        """Count a failed attempt; ``final`` takes the entry out of the pending set."""
        await self._conn.execute(
            "UPDATE post_index SET attempts = attempts + 1, error = ?, state = ? WHERE id = ?",
            (error, IndexState.FAILED if final else IndexState.PENDING, entry_id),
        )
        await self._conn.commit()

    async def index_retry_failed(self) -> int:
        cur = await self._conn.execute(
            "UPDATE post_index SET state = 'pending', attempts = 0 WHERE state = 'failed'"
        )
        await self._conn.commit()
        return int(cur.rowcount)

    async def index_counts(self) -> dict[IndexState, int]:
        rows = await self._fetchall("SELECT state, COUNT(*) AS n FROM post_index GROUP BY state")
        counts = dict.fromkeys(IndexState, 0)
        counts.update({IndexState(r["state"]): int(r["n"]) for r in rows})
        return counts

    async def index_search(self, needles: list[str], limit: int) -> tuple[list[IndexEntry], int]:
        """Indexed posts containing every needle (already folded), newest first, and the total."""
        where = "state = 'done'" + " AND instr(search, ?) > 0" * len(needles)
        row = await self._fetchone(
            f"SELECT COUNT(*) AS n FROM post_index WHERE {where}", tuple(needles)
        )
        rows = await self._fetchall(
            f"SELECT * FROM post_index WHERE {where} ORDER BY date DESC, id DESC LIMIT ?",
            (*needles, limit),
        )
        return [_index_entry_from_row(r) for r in rows], int(row["n"]) if row is not None else 0

    # ---- metrics -------------------------------------------------------------

    async def count(self, name: str, by: float = 1, **labels: str) -> None:
        """Add ``by`` to the persistent counter ``name{labels}``."""
        await self._conn.execute(
            """
            INSERT INTO counters (name, labels, value) VALUES (?, ?, ?)
            ON CONFLICT(name, labels) DO UPDATE SET value = value + excluded.value
            """,
            (name, json.dumps(labels, sort_keys=True, ensure_ascii=False), by),
        )
        await self._conn.commit()

    async def counters(self) -> list[tuple[str, dict[str, str], float]]:
        rows = await self._fetchall(
            "SELECT name, labels, value FROM counters ORDER BY name, labels"
        )
        return [(str(r["name"]), json.loads(r["labels"]), float(r["value"])) for r in rows]

    async def mark_read(self, folder_id: int, max_id: int, now: datetime) -> int:
        """Stamp delivered posts the read marker has passed; returns how many are new."""
        cur = await self._conn.execute(
            """
            UPDATE queue SET read_at = ?
            WHERE folder_id = ? AND state = 'sent' AND read_at IS NULL AND sent_msg_id <= ?
            """,
            (now.isoformat(), folder_id, max_id),
        )
        await self._conn.commit()
        return int(cur.rowcount)

    async def queue_counts(self) -> dict[tuple[int, str], int]:
        """Rows per (folder id, state); delivered posts not read yet count as ``unread``."""
        rows = await self._fetchall(
            """
            SELECT folder_id,
                   CASE WHEN state = 'sent' AND read_at IS NULL THEN 'unread' ELSE state END AS s,
                   COUNT(*) AS n
            FROM queue GROUP BY folder_id, s
            """
        )
        return {(int(r["folder_id"]), str(r["s"])): int(r["n"]) for r in rows}

    async def index_coverage(self) -> dict[str, int]:
        """Indexed posts with text, a picture description, a transcript, or nothing at all."""
        row = await self._fetchone(
            """
            SELECT COALESCE(SUM(text != ''), 0) AS text,
                   COALESCE(SUM(media_text != ''), 0) AS pictures,
                   COALESCE(SUM(speech_text != ''), 0) AS speech,
                   COALESCE(SUM(search = ''), 0) AS empty
            FROM post_index WHERE state = 'done'
            """
        )
        assert row is not None
        found = {key: int(row[key]) for key in ("text", "pictures", "speech")}
        return {**found, "nothing": int(row["empty"])}

    # ---- admin ---------------------------------------------------------------

    async def index_list(
        self, needles: list[str], show: str, limit: int, offset: int
    ) -> tuple[list[IndexEntry], int]:
        """Index entries of one kind (``INDEX_FILTERS``) containing every needle, newest first."""
        where = INDEX_FILTERS[show] + " AND instr(search, ?) > 0" * len(needles)
        row = await self._fetchone(
            f"SELECT COUNT(*) AS n FROM post_index WHERE {where}", tuple(needles)
        )
        rows = await self._fetchall(
            f"SELECT * FROM post_index WHERE {where} ORDER BY date DESC, id DESC LIMIT ? OFFSET ?",
            (*needles, limit, offset),
        )
        return [_index_entry_from_row(r) for r in rows], int(row["n"]) if row is not None else 0

    async def index_get(self, entry_id: int) -> IndexEntry | None:
        row = await self._fetchone("SELECT * FROM post_index WHERE id = ?", (entry_id,))
        return _index_entry_from_row(row) if row is not None else None

    async def index_requeue(self, entry_id: int) -> bool:
        """Send one entry through indexing again; its current content stays until then."""
        cur = await self._conn.execute(
            "UPDATE post_index SET state = 'pending', attempts = 0, error = NULL WHERE id = ?",
            (entry_id,),
        )
        await self._conn.commit()
        return cur.rowcount > 0
