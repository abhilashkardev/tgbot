"""SQLite storage for archived Telegram messages, media, edits, reminders, and notes."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path


class ArchiverDB:
    def __init__(self, path: str = "archive.db"):
        self.path = path
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self._init_tables()

    def _existing_columns(self, table: str) -> set[str]:
        rows = self.conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {r["name"] for r in rows}

    def _ensure_column(self, table: str, col: str, col_def: str) -> None:
        if col not in self._existing_columns(table):
            self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_def}")

    def _init_tables(self):
        fts_existed = (
            self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='messages_fts'"
            ).fetchone()
            is not None
        )

        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id              INTEGER PRIMARY KEY,
                msg_id          INTEGER,
                peer_id         INTEGER,
                out             INTEGER DEFAULT 0,
                date            INTEGER,
                text            TEXT,
                media_type      TEXT,
                media_path      TEXT,
                media_deleted   INTEGER DEFAULT 0,
                is_deleted      INTEGER DEFAULT 0,
                is_view_once    INTEGER DEFAULT 0,
                extra           TEXT,
                edited_at       INTEGER,
                edit_count      INTEGER DEFAULT 0,
                deleted_at      INTEGER,
                reply_to_msg_id INTEGER,
                grouped_id      INTEGER,
                media_size      INTEGER,
                UNIQUE(peer_id, msg_id)
            );
            CREATE TABLE IF NOT EXISTS peer_meta (
                id          INTEGER PRIMARY KEY,
                name        TEXT,
                username    TEXT,
                phone       TEXT,
                updated_at  INTEGER,
                is_ignored  INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS message_edits (
                id         INTEGER PRIMARY KEY,
                peer_id    INTEGER NOT NULL,
                msg_id     INTEGER NOT NULL,
                old_text   TEXT,
                new_text   TEXT,
                edited_at  INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS reminders (
                id         INTEGER PRIMARY KEY,
                text       TEXT NOT NULL,
                fire_at    INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                done       INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS notes (
                key        TEXT PRIMARY KEY,
                content    TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS forum_topics (
                peer_id      INTEGER NOT NULL,
                topic_id     INTEGER NOT NULL,
                title        TEXT NOT NULL,
                icon_color   INTEGER,
                top_msg_id   INTEGER,
                unread_count INTEGER DEFAULT 0,
                pinned       INTEGER DEFAULT 0,
                closed       INTEGER DEFAULT 0,
                last_date    INTEGER,
                last_text    TEXT,
                PRIMARY KEY (peer_id, topic_id)
            );
            """
        )

        # Safe migrations for pre-existing databases
        for col, col_def in (
            ("edited_at", "INTEGER"),
            ("edit_count", "INTEGER DEFAULT 0"),
            ("deleted_at", "INTEGER"),
            ("reply_to_msg_id", "INTEGER"),
            ("grouped_id", "INTEGER"),
            ("media_size", "INTEGER"),
            ("sender_id", "INTEGER"),
            ("sender_name", "TEXT"),
            ("topic_id", "INTEGER"),
            ("media_expires_at", "INTEGER"),
            ("media_persistent", "INTEGER DEFAULT 1"),
        ):
            self._ensure_column("messages", col, col_def)

        for col, col_def in (
            ("phone", "TEXT"),
            ("updated_at", "INTEGER"),
            ("is_ignored", "INTEGER DEFAULT 0"),
            ("chat_type", "TEXT"),
            ("is_forum", "INTEGER DEFAULT 0"),
        ):
            self._ensure_column("peer_meta", col, col_def)

        self.conn.executescript(
            """
            DELETE FROM messages
            WHERE id NOT IN (
                SELECT MAX(id) FROM messages GROUP BY peer_id, msg_id
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_peer_msg ON messages(peer_id, msg_id);
            CREATE INDEX IF NOT EXISTS idx_peer ON messages(peer_id);
            CREATE INDEX IF NOT EXISTS idx_del  ON messages(is_deleted);
            CREATE INDEX IF NOT EXISTS idx_vo   ON messages(is_view_once);
            CREATE INDEX IF NOT EXISTS idx_date ON messages(date);
            CREATE INDEX IF NOT EXISTS idx_edits_pm ON message_edits(peer_id, msg_id);
            CREATE INDEX IF NOT EXISTS idx_edits_at ON message_edits(edited_at);
            CREATE INDEX IF NOT EXISTS idx_rem_due ON reminders(done, fire_at);

            CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
                text,
                content='messages',
                content_rowid='id',
                tokenize='unicode61'
            );

            CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
                INSERT INTO messages_fts(rowid, text)
                VALUES (new.id, COALESCE(new.text, ''));
            END;
            CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
                INSERT INTO messages_fts(messages_fts, rowid, text)
                VALUES ('delete', old.id, COALESCE(old.text, ''));
            END;
            CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE OF text ON messages BEGIN
                INSERT INTO messages_fts(messages_fts, rowid, text)
                VALUES ('delete', old.id, COALESCE(old.text, ''));
                INSERT INTO messages_fts(rowid, text)
                VALUES (new.id, COALESCE(new.text, ''));
            END;
            """
        )

        if not fts_existed:
            self.conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
        self.conn.commit()

    # ---- peers ----
    def upsert_peer(
        self,
        peer_id: int,
        name: str | None,
        username: str | None,
        phone: str | None = None,
        chat_type: str | None = None,
        is_forum: bool | None = None,
    ):
        now = int(time.time())
        forum_val = (1 if is_forum else 0) if is_forum is not None else None
        self.conn.execute(
            """INSERT INTO peer_meta(id, name, username, phone, chat_type, is_forum, updated_at) VALUES(?,?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET
                 name=COALESCE(excluded.name, peer_meta.name),
                 username=COALESCE(excluded.username, peer_meta.username),
                 phone=COALESCE(excluded.phone, peer_meta.phone),
                 chat_type=COALESCE(excluded.chat_type, peer_meta.chat_type),
                 is_forum=COALESCE(excluded.is_forum, peer_meta.is_forum),
                 updated_at=excluded.updated_at""",
            (peer_id, name, username, phone, chat_type, forum_val, now),
        )
        self.conn.commit()

    def upsert_topics(self, peer_id: int, topics: list[dict]) -> None:
        for t in topics:
            self.conn.execute(
                """INSERT INTO forum_topics
                   (peer_id, topic_id, title, icon_color, top_msg_id, unread_count, pinned, closed, last_date, last_text)
                   VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(peer_id, topic_id) DO UPDATE SET
                     title=excluded.title,
                     icon_color=COALESCE(excluded.icon_color, forum_topics.icon_color),
                     top_msg_id=COALESCE(excluded.top_msg_id, forum_topics.top_msg_id),
                     unread_count=excluded.unread_count,
                     pinned=excluded.pinned,
                     closed=excluded.closed,
                     last_date=COALESCE(excluded.last_date, forum_topics.last_date),
                     last_text=COALESCE(excluded.last_text, forum_topics.last_text)""",
                (
                    peer_id,
                    t["topic_id"],
                    t["title"],
                    t.get("icon_color"),
                    t.get("top_msg_id"),
                    int(t.get("unread_count") or 0),
                    1 if t.get("pinned") else 0,
                    1 if t.get("closed") else 0,
                    t.get("last_date"),
                    t.get("last_text"),
                ),
            )
        self.conn.commit()

    def list_topics(self, peer_id: int) -> list[dict]:
        rows = self.conn.execute(
            """SELECT * FROM forum_topics
               WHERE peer_id=?
               ORDER BY pinned DESC, last_date DESC NULLS LAST, topic_id ASC""",
            (peer_id,),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["pinned"] = bool(d["pinned"])
            d["closed"] = bool(d["closed"])
            out.append(d)
        return out

    def peer_name(self, peer_id: int) -> str:
        row = self.conn.execute(
            "SELECT name, username FROM peer_meta WHERE id=?", (peer_id,)
        ).fetchone()
        if not row:
            return str(peer_id)
        return row["name"] or (f"@{row['username']}" if row["username"] else None) or str(peer_id)

    def get_peer(self, peer_id: int) -> dict | None:
        row = self.conn.execute("SELECT * FROM peer_meta WHERE id=?", (peer_id,)).fetchone()
        return dict(row) if row else None

    def set_peer_ignored(self, peer_id: int, ignored: bool) -> None:
        now = int(time.time())
        self.conn.execute(
            """INSERT INTO peer_meta(id, updated_at, is_ignored) VALUES(?,?,?)
               ON CONFLICT(id) DO UPDATE SET is_ignored=excluded.is_ignored, updated_at=excluded.updated_at""",
            (peer_id, now, 1 if ignored else 0),
        )
        self.conn.commit()

    def is_peer_ignored(self, peer_id: int) -> bool:
        row = self.conn.execute(
            "SELECT is_ignored FROM peer_meta WHERE id=?", (peer_id,)
        ).fetchone()
        return bool(row and row["is_ignored"])

    def resolve_peer_query(self, query: str) -> list[dict]:
        """Resolve a numeric peer_id, @username, or name substring against peer_meta."""
        q = query.strip()
        if not q:
            return []
        try:
            pid = int(q)
            row = self.conn.execute("SELECT * FROM peer_meta WHERE id=?", (pid,)).fetchone()
            if row:
                return [dict(row)]
            exists = self.conn.execute(
                "SELECT 1 FROM messages WHERE peer_id=? LIMIT 1", (pid,)
            ).fetchone()
            if exists:
                return [{"id": pid, "name": None, "username": None}]
            return []
        except ValueError:
            pass

        clean = q.lstrip("@").lower()
        exact = self.conn.execute(
            "SELECT * FROM peer_meta WHERE LOWER(username)=?", (clean,)
        ).fetchall()
        if exact:
            return [dict(r) for r in exact]

        like = f"%{clean}%"
        rows = self.conn.execute(
            """SELECT * FROM peer_meta
               WHERE LOWER(COALESCE(name, '')) LIKE ? OR LOWER(COALESCE(username, '')) LIKE ?
               ORDER BY updated_at DESC NULLS LAST""",
            (like, like),
        ).fetchall()
        return [dict(r) for r in rows]

    def list_peers(self, limit: int = 30) -> list[dict]:
        rows = self.conn.execute(
            """SELECT m.peer_id,
                      COALESCE(p.name, p.username, CAST(m.peer_id AS TEXT)) AS label,
                      p.username,
                      p.chat_type,
                      COALESCE(p.is_forum, 0) AS is_forum,
                      COALESCE(p.is_ignored, 0) AS is_ignored,
                      COUNT(*) AS total,
                      SUM(CASE WHEN m.media_path IS NOT NULL THEN 1 ELSE 0 END) AS media_count,
                      SUM(CASE WHEN m.is_deleted=1 THEN 1 ELSE 0 END) AS deleted_count,
                      SUM(CASE WHEN m.is_view_once=1 THEN 1 ELSE 0 END) AS vo_count,
                      MAX(m.date) AS last_date,
                      lm.text AS last_text,
                      lm.media_type AS last_media_type,
                      lm.out AS last_out,
                      lm.msg_id AS last_msg_id,
                      lm.is_deleted AS last_deleted,
                      lm.sender_name AS last_sender_name
               FROM messages m
               LEFT JOIN peer_meta p ON p.id = m.peer_id
               LEFT JOIN messages lm ON lm.id = (
                   SELECT m2.id FROM messages m2
                   WHERE m2.peer_id = m.peer_id
                   ORDER BY m2.date DESC, m2.msg_id DESC
                   LIMIT 1
               )
               GROUP BY m.peer_id
               ORDER BY last_date DESC
               LIMIT ?""",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    # ---- messages ----
    def save_message(self, msg: dict):
        """Insert or update an archived message row."""
        text = msg.get("text")
        if text is not None:
            text = text[:7000]
        extra = msg.get("extra")
        extra_json = json.dumps(extra, ensure_ascii=False) if extra else None
        self.conn.execute(
            """INSERT INTO messages
               (msg_id, peer_id, out, date, text, media_type, media_path,
                media_deleted, is_deleted, is_view_once, extra,
                reply_to_msg_id, grouped_id, media_size, sender_id, sender_name, topic_id,
                media_expires_at, media_persistent)
               VALUES (:msg_id, :peer_id, :out, :date, :text, :media_type,
                :media_path, :media_deleted, :is_deleted, :is_view_once, :extra,
                :reply_to_msg_id, :grouped_id, :media_size, :sender_id, :sender_name, :topic_id,
                :media_expires_at, :media_persistent)
               ON CONFLICT(peer_id, msg_id) DO UPDATE SET
                 out=excluded.out,
                 date=excluded.date,
                 text=COALESCE(excluded.text, messages.text),
                 media_type=COALESCE(excluded.media_type, messages.media_type),
                 media_path=COALESCE(excluded.media_path, messages.media_path),
                 media_deleted=MAX(messages.media_deleted, excluded.media_deleted),
                 is_deleted=MAX(messages.is_deleted, excluded.is_deleted),
                 is_view_once=MAX(messages.is_view_once, excluded.is_view_once),
                 extra=COALESCE(excluded.extra, messages.extra),
                 reply_to_msg_id=COALESCE(excluded.reply_to_msg_id, messages.reply_to_msg_id),
                 grouped_id=COALESCE(excluded.grouped_id, messages.grouped_id),
                 media_size=COALESCE(excluded.media_size, messages.media_size),
                 sender_id=COALESCE(excluded.sender_id, messages.sender_id),
                 sender_name=COALESCE(excluded.sender_name, messages.sender_name),
                 topic_id=COALESCE(excluded.topic_id, messages.topic_id),
                 media_persistent=MAX(COALESCE(messages.media_persistent, 0), excluded.media_persistent),
                 media_expires_at=CASE
                   WHEN MAX(COALESCE(messages.media_persistent, 0), excluded.media_persistent) = 1 THEN NULL
                   ELSE COALESCE(messages.media_expires_at, excluded.media_expires_at)
                 END""",
            {
                "msg_id": msg.get("msg_id"),
                "peer_id": msg.get("peer_id"),
                "out": 1 if msg.get("out") else 0,
                "date": msg.get("date", int(time.time())),
                "text": text,
                "media_type": msg.get("media_type"),
                "media_path": msg.get("media_path"),
                "media_deleted": 1 if msg.get("media_deleted") else 0,
                "is_deleted": 1 if msg.get("is_deleted") else 0,
                "is_view_once": 1 if msg.get("is_view_once") else 0,
                "extra": extra_json,
                "reply_to_msg_id": msg.get("reply_to_msg_id"),
                "grouped_id": msg.get("grouped_id"),
                "media_size": msg.get("media_size"),
                "sender_id": msg.get("sender_id"),
                "sender_name": msg.get("sender_name"),
                "topic_id": msg.get("topic_id"),
                "media_expires_at": msg.get("media_expires_at"),
                "media_persistent": 1 if msg.get("media_persistent", True) else 0,
            },
        )
        self.conn.commit()

    def update_text(self, peer_id: int, msg_id: int, text: str | None) -> int:
        _, count = self.record_edit(peer_id, msg_id, text)
        return count

    def record_edit(
        self,
        peer_id: int,
        msg_id: int,
        new_text: str | None,
        edited_at: int | None = None,
    ) -> tuple[str | None, int]:
        """Record an edit in message_edits while updating messages.text.

        Returns ``(old_text, updated_rowcount)``.
        """
        if new_text is not None:
            new_text = new_text[:7000]
        row = self.get_message(peer_id, msg_id)
        if not row:
            return None, 0
        old_text = row["text"]
        if old_text == new_text:
            return old_text, 0
        now = int(edited_at if edited_at is not None else time.time())
        self.conn.execute(
            """INSERT INTO message_edits(peer_id, msg_id, old_text, new_text, edited_at)
               VALUES(?,?,?,?,?)""",
            (peer_id, msg_id, old_text, new_text, now),
        )
        cur = self.conn.execute(
            """UPDATE messages
               SET text=?, edited_at=?, edit_count=COALESCE(edit_count, 0) + 1
               WHERE peer_id=? AND msg_id=?""",
            (new_text, now, peer_id, msg_id),
        )
        self.conn.commit()
        return old_text, cur.rowcount

    def get_message(self, peer_id: int, msg_id: int):
        return self.conn.execute(
            "SELECT * FROM messages WHERE peer_id=? AND msg_id=?",
            (peer_id, msg_id),
        ).fetchone()

    def get_messages_by_msg_id(self, msg_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM messages WHERE msg_id=? ORDER BY id DESC",
            (msg_id,),
        ).fetchall()

    def get_message_dict(self, peer_id: int, msg_id: int) -> dict | None:
        row = self.get_message(peer_id, msg_id)
        if not row:
            return None
        d = self._row_to_dict(row)
        d["edits"] = self.get_edit_history(peer_id, msg_id) if d["edit_count"] else []
        if d["reply_to_msg_id"]:
            rep = self.get_message(peer_id, d["reply_to_msg_id"])
            if rep:
                d["reply_preview"] = {
                    "msg_id": rep["msg_id"],
                    "text": (rep["text"] or "")[:120],
                    "media_type": rep["media_type"],
                    "out": bool(rep["out"]),
                    "peer": rep["sender_name"] or self.peer_name(peer_id),
                }
        return d

    def get_chat_messages(
        self,
        peer_id: int,
        limit: int = 60,
        before_msg_id: int | None = None,
        topic_id: int | None = None,
    ) -> list[dict]:
        clauses = ["peer_id=?"]
        params: list = [peer_id]
        if before_msg_id is not None:
            clauses.append("msg_id < ?")
            params.append(before_msg_id)
        if topic_id is not None:
            if topic_id == 1:
                clauses.append("(topic_id=1 OR topic_id IS NULL)")
            else:
                clauses.append("topic_id=?")
                params.append(topic_id)
        params.append(limit)
        rows = self.conn.execute(
            f"""SELECT * FROM messages
                WHERE {' AND '.join(clauses)}
                ORDER BY date DESC, msg_id DESC
                LIMIT ?""",
            params,
        ).fetchall()
        rows.reverse()

        reply_ids = {r["reply_to_msg_id"] for r in rows if r["reply_to_msg_id"]}
        reply_map: dict[int, dict] = {}
        if reply_ids:
            placeholders = ",".join("?" for _ in reply_ids)
            peer_label = self.peer_name(peer_id)
            rep_rows = self.conn.execute(
                f"SELECT msg_id, text, media_type, out, sender_name FROM messages WHERE peer_id=? AND msg_id IN ({placeholders})",
                [peer_id, *reply_ids],
            ).fetchall()
            for rr in rep_rows:
                reply_map[rr["msg_id"]] = {
                    "msg_id": rr["msg_id"],
                    "text": (rr["text"] or "")[:120],
                    "media_type": rr["media_type"],
                    "out": bool(rr["out"]),
                    "peer": rr["sender_name"] or peer_label,
                }

        out = []
        for r in rows:
            d = self._row_to_dict(r)
            d["edits"] = self.get_edit_history(peer_id, d["msg_id"]) if d["edit_count"] else []
            if d["reply_to_msg_id"] and d["reply_to_msg_id"] in reply_map:
                d["reply_preview"] = reply_map[d["reply_to_msg_id"]]
            out.append(d)
        return out

    def get_edit_history(self, peer_id: int, msg_id: int) -> list[dict]:
        rows = self.conn.execute(
            """SELECT old_text, new_text, edited_at
               FROM message_edits
               WHERE peer_id=? AND msg_id=?
               ORDER BY id ASC""",
            (peer_id, msg_id),
        ).fetchall()
        return [dict(r) for r in rows]

    def mark_deleted_rows(
        self,
        peer_id: int | None,
        msg_id: int,
        deleted_at: int | None = None,
    ) -> list[dict]:
        """Flag matching archived message(s) as deleted and return their rows."""
        now = int(deleted_at if deleted_at is not None else time.time())
        if peer_id is not None:
            rows = self.conn.execute(
                "SELECT * FROM messages WHERE peer_id=? AND msg_id=? AND is_deleted=0",
                (peer_id, msg_id),
            ).fetchall()
            if rows:
                self.conn.execute(
                    "UPDATE messages SET is_deleted=1, deleted_at=? WHERE peer_id=? AND msg_id=?",
                    (now, peer_id, msg_id),
                )
        else:
            rows = self.conn.execute(
                "SELECT * FROM messages WHERE msg_id=? AND peer_id > 0 AND is_deleted=0",
                (msg_id,),
            ).fetchall()
            if rows:
                self.conn.execute(
                    "UPDATE messages SET is_deleted=1, deleted_at=? WHERE msg_id=? AND peer_id > 0",
                    (now, msg_id),
                )
        if rows:
            self.conn.commit()
        return [self._row_to_dict(r) for r in rows]

    def mark_deleted(self, peer_id: int | None, msg_id: int) -> int:
        """Flag archived message(s) as deleted.

        When peer_id is None (Telethon UpdateDeleteMessages for DMs / Saved Messages),
        match non-channel rows (peer_id > 0) by msg_id.
        """
        now = int(time.time())
        if peer_id is not None:
            cur = self.conn.execute(
                "UPDATE messages SET is_deleted=1, deleted_at=COALESCE(deleted_at, ?) WHERE peer_id=? AND msg_id=?",
                (now, peer_id, msg_id),
            )
        else:
            cur = self.conn.execute(
                "UPDATE messages SET is_deleted=1, deleted_at=COALESCE(deleted_at, ?) WHERE msg_id=? AND peer_id > 0",
                (now, msg_id),
            )
        self.conn.commit()
        return cur.rowcount

    # ---- query helpers ----
    def _row_to_dict(self, r: sqlite3.Row) -> dict:
        return {
            "id": r["id"],
            "peer_id": r["peer_id"],
            "peer": self.peer_name(r["peer_id"]),
            "msg_id": r["msg_id"],
            "out": bool(r["out"]),
            "date": r["date"],
            "text": r["text"],
            "media_type": r["media_type"],
            "media_path": r["media_path"],
            "media_size": r["media_size"],
            "is_deleted": bool(r["is_deleted"]),
            "deleted_at": r["deleted_at"],
            "is_view_once": bool(r["is_view_once"]),
            "edit_count": r["edit_count"] or 0,
            "edited_at": r["edited_at"],
            "reply_to_msg_id": r["reply_to_msg_id"],
            "grouped_id": r["grouped_id"],
            "sender_id": r["sender_id"],
            "sender_name": r["sender_name"],
            "topic_id": r["topic_id"],
            "media_expires_at": r["media_expires_at"],
            "media_persistent": bool(r["media_persistent"]) if r["media_persistent"] is not None else True,
        }

    def mark_media_persistent(
        self,
        peer_id: int,
        msg_id: int,
        media_path: str | None = None,
        media_size: int | None = None,
    ) -> int:
        cur = self.conn.execute(
            """UPDATE messages
               SET media_persistent=1,
                   media_expires_at=NULL,
                   media_path=COALESCE(?, media_path),
                   media_size=COALESCE(?, media_size)
               WHERE peer_id=? AND msg_id=?""",
            (media_path, media_size, peer_id, msg_id),
        )
        self.conn.commit()
        return cur.rowcount

    def purge_expired_media(self, now: int | None = None) -> list[dict]:
        ts = int(now if now is not None else time.time())
        rows = self.conn.execute(
            """SELECT id, peer_id, msg_id, media_path
               FROM messages
               WHERE media_path IS NOT NULL
                 AND COALESCE(media_persistent, 1) = 0
                 AND media_expires_at IS NOT NULL
                 AND media_expires_at <= ?""",
            (ts,),
        ).fetchall()
        purged: list[dict] = []
        for r in rows:
            mpath = r["media_path"]
            if mpath:
                try:
                    p = Path(mpath)
                    if p.exists() and p.is_file():
                        p.unlink()
                except OSError:
                    pass
            self.conn.execute(
                "UPDATE messages SET media_path=NULL, media_expires_at=NULL WHERE id=?",
                (r["id"],),
            )
            purged.append({"peer_id": r["peer_id"], "msg_id": r["msg_id"], "media_path": mpath})
        if purged:
            self.conn.commit()
        return purged

    def stats(self) -> dict:
        row = self.conn.execute(
            """SELECT
                 COUNT(*) AS total,
                 SUM(CASE WHEN is_deleted=1 THEN 1 ELSE 0 END) AS deleted,
                 SUM(CASE WHEN is_view_once=1 THEN 1 ELSE 0 END) AS view_once,
                 SUM(CASE WHEN media_path IS NOT NULL THEN 1 ELSE 0 END) AS media,
                 SUM(CASE WHEN COALESCE(edit_count, 0) > 0 THEN 1 ELSE 0 END) AS edited,
                 COUNT(DISTINCT peer_id) AS peers
               FROM messages"""
        ).fetchone()
        edits_total = self.conn.execute("SELECT COUNT(*) c FROM message_edits").fetchone()["c"]
        rem_pending = self.conn.execute(
            "SELECT COUNT(*) c FROM reminders WHERE done=0"
        ).fetchone()["c"]
        notes_count = self.conn.execute("SELECT COUNT(*) c FROM notes").fetchone()["c"]
        return {
            "total": row["total"] or 0,
            "deleted": row["deleted"] or 0,
            "view_once": row["view_once"] or 0,
            "media": row["media"] or 0,
            "edited": row["edited"] or 0,
            "edits_total": edits_total,
            "peers": row["peers"] or 0,
            "reminders": rem_pending,
            "notes": notes_count,
        }

    def recent(
        self,
        limit: int = 20,
        peer_id: int | None = None,
        only_deleted: bool = False,
        only_vo: bool = False,
    ) -> list[dict]:
        clauses = []
        params: list = []
        if peer_id is not None:
            clauses.append("peer_id=?")
            params.append(peer_id)
        if only_deleted:
            clauses.append("is_deleted=1")
        if only_vo:
            clauses.append("is_view_once=1")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        order = "deleted_at DESC, id DESC" if only_deleted else "id DESC"
        params.append(limit)
        rows = self.conn.execute(
            f"SELECT * FROM messages {where} ORDER BY {order} LIMIT ?",
            params,
        ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def recent_edits(self, limit: int = 20) -> list[dict]:
        rows = self.conn.execute(
            """SELECT peer_id, msg_id, old_text, new_text, edited_at
               FROM message_edits
               ORDER BY id DESC
               LIMIT ?""",
            (limit,),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["peer"] = self.peer_name(r["peer_id"])
            out.append(d)
        return out

    def search_messages(
        self,
        query: str,
        peer_id: int | None = None,
        only_deleted: bool = False,
        limit: int = 20,
    ) -> list[dict]:
        q = (query or "").strip()
        if not q:
            return []

        extra_clauses = []
        extra_params: list = []
        if peer_id is not None:
            extra_clauses.append("m.peer_id=?")
            extra_params.append(peer_id)
        if only_deleted:
            extra_clauses.append("m.is_deleted=1")
        extra_sql = (" AND " + " AND ".join(extra_clauses)) if extra_clauses else ""

        # Try FTS5 first (safe prefix-token query), then fallback to LIKE
        tokens = [t.replace('"', "") for t in q.split() if t.replace('"', "")]
        if tokens:
            fts_expr = " ".join(f'"{t}"*' for t in tokens)
            try:
                rows = self.conn.execute(
                    f"""SELECT m.*
                        FROM messages_fts f
                        JOIN messages m ON m.id = f.rowid
                        WHERE messages_fts MATCH ?{extra_sql}
                        ORDER BY m.date DESC, m.id DESC
                        LIMIT ?""",
                    [fts_expr, *extra_params, limit],
                ).fetchall()
                if rows:
                    return [self._row_to_dict(r) for r in rows]
            except sqlite3.OperationalError:
                pass

        # Substring fallback (handles punctuation, mid-word matches, CJK, etc.)
        like_clauses = ["m.text LIKE ?"]
        like_params: list = [f"%{q}%"]
        if peer_id is not None:
            like_clauses.append("m.peer_id=?")
            like_params.append(peer_id)
        if only_deleted:
            like_clauses.append("m.is_deleted=1")
        rows = self.conn.execute(
            f"""SELECT m.* FROM messages m
                WHERE {' AND '.join(like_clauses)}
                ORDER BY m.date DESC, m.id DESC
                LIMIT ?""",
            [*like_params, limit],
        ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def export_messages(self, peer_id: int | None = None, limit: int | None = None) -> list[dict]:
        clauses = []
        params: list = []
        if peer_id is not None:
            clauses.append("peer_id=?")
            params.append(peer_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        limit_sql = ""
        if limit is not None:
            limit_sql = "LIMIT ?"
            params.append(limit)
        rows = self.conn.execute(
            f"SELECT * FROM messages {where} ORDER BY date ASC, msg_id ASC {limit_sql}",
            params,
        ).fetchall()
        out = []
        for r in rows:
            d = self._row_to_dict(r)
            if d["edit_count"]:
                d["edits"] = self.get_edit_history(d["peer_id"], d["msg_id"])
            else:
                d["edits"] = []
            out.append(d)
        return out

    # ---- reminders ----
    def add_reminder(self, text: str, fire_at: int) -> int:
        now = int(time.time())
        cur = self.conn.execute(
            "INSERT INTO reminders(text, fire_at, created_at, done) VALUES(?,?,?,0)",
            (text, int(fire_at), now),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def due_reminders(self, now: int | None = None) -> list[dict]:
        ts = int(now if now is not None else time.time())
        rows = self.conn.execute(
            "SELECT * FROM reminders WHERE done=0 AND fire_at <= ? ORDER BY fire_at ASC",
            (ts,),
        ).fetchall()
        return [dict(r) for r in rows]

    def list_reminders(self, include_done: bool = False) -> list[dict]:
        sql = "SELECT * FROM reminders" + ("" if include_done else " WHERE done=0") + " ORDER BY fire_at ASC"
        return [dict(r) for r in self.conn.execute(sql).fetchall()]

    def mark_reminder_done(self, reminder_id: int) -> int:
        cur = self.conn.execute("UPDATE reminders SET done=1 WHERE id=?", (reminder_id,))
        self.conn.commit()
        return cur.rowcount

    def delete_reminder(self, reminder_id: int) -> int:
        cur = self.conn.execute("DELETE FROM reminders WHERE id=?", (reminder_id,))
        self.conn.commit()
        return cur.rowcount

    # ---- notes ----
    def set_note(self, key: str, content: str) -> None:
        now = int(time.time())
        self.conn.execute(
            """INSERT INTO notes(key, content, updated_at) VALUES(?,?,?)
               ON CONFLICT(key) DO UPDATE SET content=excluded.content, updated_at=excluded.updated_at""",
            (key.strip().lower(), content, now),
        )
        self.conn.commit()

    def get_note(self, key: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM notes WHERE key=?", (key.strip().lower(),)
        ).fetchone()
        return dict(row) if row else None

    def list_notes(self, prefix: str | None = None) -> list[dict]:
        if prefix:
            rows = self.conn.execute(
                "SELECT * FROM notes WHERE key LIKE ? ORDER BY updated_at DESC",
                (f"{prefix.strip().lower()}%",),
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM notes ORDER BY updated_at DESC").fetchall()
        return [dict(r) for r in rows]

    def delete_note(self, key: str) -> int:
        cur = self.conn.execute("DELETE FROM notes WHERE key=?", (key.strip().lower(),))
        self.conn.commit()
        return cur.rowcount

    # ---- maintenance ----
    def backup_to(self, dest_path: str | Path) -> Path:
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dst_conn = sqlite3.connect(str(dest))
        try:
            self.conn.backup(dst_conn)
        finally:
            dst_conn.close()
        return dest

    def integrity_check(self) -> str:
        row = self.conn.execute("PRAGMA integrity_check").fetchone()
        return str(row[0]) if row else "unknown"

    def close(self):
        self.conn.close()
