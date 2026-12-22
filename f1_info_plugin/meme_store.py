"""Meme 图片、每群投递进度与任务执行记录的持久化。"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from threading import RLock
from typing import Any, Iterator

import hashlib
import os
import sqlite3
import tempfile
import time

from .meme_client import MemePost


MemeItemKey = tuple[str, str, str]
SEND_FAILURE_DETAIL = "SDK 明确返回发送失败"


class MemeStorageFull(RuntimeError):
    pass


class MemeStore:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.images = root / "images"
        self.tmp = root / "tmp"
        self.database = root / "queue.sqlite3"
        self._lock = RLock()

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        # 每次操作在线程内创建连接。事务与文件变更共用锁，绝不跨网络等待。
        with self._lock:
            connection = sqlite3.connect(self.database, timeout=5)
            connection.row_factory = sqlite3.Row
            try:
                connection.execute("PRAGMA foreign_keys=ON")
                connection.create_function("digest_bytes", 1, bytes.fromhex, deterministic=True)
                connection.execute("BEGIN IMMEDIATE")
                with connection:
                    yield connection
            finally:
                connection.close()

    def initialize(self) -> None:
        self.images.mkdir(parents=True, exist_ok=True)
        self.tmp.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in {0, 1, 2, 3, 4, 5}:
                raise RuntimeError(f"不支持的 Meme 数据库版本：{version}")
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS sources (
                    source TEXT PRIMARY KEY, last_run_at REAL, added INTEGER NOT NULL DEFAULT 0,
                    pages INTEGER NOT NULL DEFAULT 0, reason TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS posts (
                    source TEXT NOT NULL, post_id TEXT NOT NULL, author_id TEXT NOT NULL,
                    author_handle TEXT NOT NULL,
                    published_at REAL NOT NULL, post_url TEXT NOT NULL, text TEXT NOT NULL,
                    PRIMARY KEY (source, post_id)
                );
                CREATE TABLE IF NOT EXISTS assets (
                    digest TEXT PRIMARY KEY, path TEXT NOT NULL, size INTEGER NOT NULL,
                    mime TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'available', created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS items (
                    id INTEGER PRIMARY KEY, source TEXT NOT NULL, post_id TEXT NOT NULL,
                    media_id TEXT NOT NULL, media_index INTEGER NOT NULL, url TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'pending', digest TEXT,
                    attempts INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '',
                    UNIQUE (source, post_id, media_id),
                    FOREIGN KEY (source, post_id) REFERENCES posts(source, post_id),
                    FOREIGN KEY (digest) REFERENCES assets(digest)
                );
                CREATE INDEX IF NOT EXISTS items_digest ON items(digest);
                CREATE INDEX IF NOT EXISTS items_pending ON items(source,state);
                CREATE INDEX IF NOT EXISTS assets_state ON assets(state);
                CREATE TABLE IF NOT EXISTS deliveries (
                    target TEXT NOT NULL, digest TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'pending', published_at REAL NOT NULL,
                    media_index INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                    message_id TEXT, error TEXT NOT NULL DEFAULT '', run_key TEXT,
                    PRIMARY KEY (target, digest), FOREIGN KEY (digest) REFERENCES assets(digest)
                );
                CREATE INDEX IF NOT EXISTS deliveries_queue ON deliveries(target, state, published_at);
                CREATE INDEX IF NOT EXISTS deliveries_asset ON deliveries(digest,state);
                CREATE TABLE IF NOT EXISTS runs (
                    key TEXT PRIMARY KEY, kind TEXT NOT NULL, owner TEXT NOT NULL,
                    scheduled_at REAL NOT NULL, started_at REAL NOT NULL,
                    finished_at REAL, state TEXT NOT NULL DEFAULT 'running',
                    digest TEXT, added INTEGER NOT NULL DEFAULT 0, detail TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS runs_owner ON runs(kind,owner,scheduled_at DESC);
                CREATE TABLE IF NOT EXISTS fetch_posts (
                    run_key TEXT NOT NULL REFERENCES runs(key) ON DELETE CASCADE,
                    post_id TEXT NOT NULL, discovered INTEGER NOT NULL DEFAULT 0,
                    accepted INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (run_key,post_id)
                ) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS send_continuations (
                    target TEXT PRIMARY KEY, source TEXT NOT NULL, post_id TEXT NOT NULL,
                    FOREIGN KEY (source, post_id) REFERENCES posts(source, post_id) ON DELETE CASCADE
                );
            """)
            db.execute("BEGIN IMMEDIATE")
            run_columns = {row["name"] for row in db.execute("PRAGMA table_info(runs)")}
            if "round_at" not in run_columns:
                db.execute("ALTER TABLE runs ADD COLUMN round_at REAL")
            if "retry_at" not in run_columns:
                db.execute("ALTER TABLE runs ADD COLUMN retry_at REAL NOT NULL DEFAULT 0")
            db.execute("CREATE INDEX IF NOT EXISTS fetch_round ON runs(owner,round_at) WHERE kind='fetch'")
            if "author_handle" not in {row["name"] for row in db.execute("PRAGMA table_info(posts)")}:
                # 旧版只采集来源账号本人的图片，因此可用已保存的来源补齐历史署名。
                db.execute("ALTER TABLE posts ADD COLUMN author_handle TEXT NOT NULL DEFAULT ''")
                db.execute("UPDATE posts SET author_handle=source")
            if "run_key" not in {row["name"] for row in db.execute("PRAGMA table_info(deliveries)")}:
                db.execute("ALTER TABLE deliveries ADD COLUMN run_key TEXT")
            db.execute("CREATE INDEX IF NOT EXISTS deliveries_run ON deliveries(run_key) WHERE run_key IS NOT NULL")
            # 与队列明细分开保存，图片和帖子清理后仍能按群去重发送尝试。
            db.execute("""CREATE TABLE IF NOT EXISTS sent_history (
                target TEXT NOT NULL, digest BLOB NOT NULL,
                PRIMARY KEY (target, digest)
            ) WITHOUT ROWID""")
            # 仅领取的图片可放回队列。已开始发送的图片可能已送达。
            db.execute("""UPDATE runs SET state=CASE WHEN kind='send' AND EXISTS(
                SELECT 1 FROM deliveries d WHERE d.state='sending'
                    AND (d.run_key=runs.key OR (d.run_key IS NULL AND (d.target,d.digest)=(runs.owner,runs.digest)))
            ) THEN 'uncertain' ELSE 'interrupted' END, finished_at=? WHERE state='running'""", (time.time(),))
            db.execute("UPDATE deliveries SET state='pending',run_key=NULL WHERE state='preparing'")
            db.execute("""UPDATE deliveries SET state='uncertain',run_key=NULL,
                error='发送期间插件退出，结果不明' WHERE state='sending'""")
            if version < 3:
                # 旧库曾按单条投递的发布时间跳过图片。保留仍有有效帖子关联的投递。
                db.execute("UPDATE deliveries SET state='pending',error='' WHERE state='skipped' AND error='图片过期'")
                db.execute("UPDATE items SET state='pending' WHERE state='expired'")
            # 旧版领取时就加次数。只用 SDK 的失败记录判定已发起，任务明细还能补回后来被覆盖的错误。
            db.execute("""INSERT OR IGNORE INTO sent_history(target,digest)
                SELECT target,digest_bytes(digest) FROM deliveries WHERE state IN ('sent','uncertain') OR error=?
                UNION ALL
                SELECT owner,digest_bytes(digest) FROM runs
                WHERE kind='send' AND state='failed' AND detail=? AND digest IS NOT NULL""",
                (SEND_FAILURE_DETAIL, SEND_FAILURE_DETAIL))
            db.execute("""UPDATE deliveries SET state='failed',error=? WHERE state='pending' AND EXISTS(
                SELECT 1 FROM sent_history h WHERE h.target=deliveries.target AND h.digest=digest_bytes(deliveries.digest)
            )""", (SEND_FAILURE_DETAIL,))
            db.execute("""UPDATE deliveries SET state='pending',attempts=0
                WHERE state IN ('pending','failed') AND attempts>0 AND NOT EXISTS(
                    SELECT 1 FROM sent_history h WHERE h.target=deliveries.target AND h.digest=digest_bytes(deliveries.digest)
                )""")
            db.execute("PRAGMA user_version=5")
            for row in db.execute("SELECT digest,path FROM assets WHERE state='available'").fetchall():
                if not self._asset_path(row["path"]).is_file():
                    db.execute("UPDATE assets SET state='missing',path='' WHERE digest=?", (row["digest"],))
                    db.execute("UPDATE items SET state='pending',attempts=0,error='本地图片缺失' WHERE digest=?", (row["digest"],))
            referenced = {row[0] for row in db.execute("SELECT path FROM assets WHERE path<>''")}
            for path in self.images.iterdir():
                if path.is_file() and f"images/{path.name}" not in referenced:
                    path.unlink()
            for path in self.tmp.iterdir():
                if path.is_file():
                    path.unlink()

    def _asset_path(self, relative: str) -> Path:
        path = (self.root / relative).resolve()
        if path.parent != self.images.resolve():
            raise RuntimeError("Meme 数据库中的图片路径超出图片目录")
        return path

    def known_posts(self, source: str) -> set[str]:
        with self._db() as db:
            return {row[0] for row in db.execute("SELECT post_id FROM posts WHERE source=?", (source,))}

    def has_empty_queue(self, targets: list[str], sources: list[str], cutoff: float) -> bool:
        if not targets or not sources:
            return False
        with self._db() as db:
            # 正在准备或发送的图仍算库存，避免保存时额外补采。
            nonempty = {row[0] for row in db.execute(f"""SELECT DISTINCT d.target
                FROM deliveries d JOIN assets a USING(digest)
                WHERE d.target IN ({self._placeholders(targets)}) AND d.state IN ('pending','preparing','sending')
                AND a.state='available' AND EXISTS(
                    SELECT 1 FROM items i JOIN posts p USING(source,post_id)
                    WHERE i.digest=d.digest AND i.source IN ({self._placeholders(sources)}) AND p.published_at>=?)""",
                [*targets, *sources, cutoff])}
            return any(target not in nonempty for target in targets)

    def record_post(self, source: str, post: MemePost, run_key: str | None = None) -> None:
        with self._db() as db:
            inserted = db.execute("INSERT OR IGNORE INTO posts(source,post_id,author_id,author_handle,published_at,post_url,text) VALUES (?,?,?,?,?,?,?)", (source, post.post_id, post.author_id, post.author_handle, post.published_at, post.url, post.text))
            if inserted.rowcount and run_key is not None:
                db.execute("INSERT INTO fetch_posts(run_key,post_id,discovered) VALUES (?,?,1)", (run_key, post.post_id))
            for photo in post.photos:
                db.execute("INSERT OR IGNORE INTO items(source,post_id,media_id,media_index,url) VALUES (?,?,?,?,?)", (source, post.post_id, photo.media_id, photo.index, photo.url))

    def pending_items(self, source: str, cutoff: float, post_id: str | None = None) -> list[dict[str, Any]]:
        sql = """SELECT i.*,p.published_at FROM items i JOIN posts p USING(source,post_id)
                 WHERE i.source=? AND i.state='pending' AND i.attempts<3 AND p.published_at>=?"""
        params: list[Any] = [source, cutoff]
        if post_id is not None:
            sql += " AND i.post_id=?"
            params.append(post_id)
        sql += " ORDER BY p.published_at DESC,i.post_id DESC,i.media_index"
        with self._db() as db:
            return [dict(row) for row in db.execute(sql, params)]

    def download_failed(self, item_key: MemeItemKey, error: str) -> None:
        with self._db() as db:
            db.execute("""UPDATE items SET attempts=attempts+1,error=?,
                state=CASE WHEN attempts+1>=3 THEN 'failed' ELSE state END
                WHERE (source,post_id,media_id)=(?,?,?) AND state='pending'""", (error[:500], *item_key))

    def start_run(self, key: str, kind: str, owner: str, scheduled_at: float) -> bool:
        # 以计划时点持久化去重，插件重载后仍沿用原有执行记录。
        with self._db() as db:
            return db.execute("INSERT OR IGNORE INTO runs(key,kind,owner,scheduled_at,started_at) VALUES (?,?,?,?,?)", (key, kind, owner, scheduled_at, time.time())).rowcount == 1

    def start_fetch(self, key: str, source: str, scheduled_at: float, round_at: float) -> tuple[set[str], set[str]] | None:
        """原子领取一次机会，恢复同轮已发现、已计入额度的帖子。"""
        with self._db() as db:
            # 保存配置的空队列补采只用于错过全部定时机会的情况，避免额外的第五次请求。
            if scheduled_at > round_at and db.execute("""SELECT 1 FROM runs WHERE kind='fetch' AND owner=?
                    AND round_at>=? AND scheduled_at<round_at LIMIT 1""", (source, round_at)).fetchone():
                return None
            if db.execute("""SELECT 1 FROM runs WHERE kind='fetch' AND owner=? AND
                    (retry_at>? OR (round_at=? AND state IN ('done','stopped','running'))) LIMIT 1""",
                    (source, scheduled_at, round_at)).fetchone():
                return None
            if not db.execute("""INSERT OR IGNORE INTO runs(key,kind,owner,scheduled_at,started_at,round_at)
                    VALUES (?,'fetch',?,?,?,?)""", (key, source, scheduled_at, time.time(), round_at)).rowcount:
                return None
            posts = db.execute("""SELECT post_id,discovered,accepted FROM fetch_posts f JOIN runs r ON r.key=f.run_key
                WHERE r.kind='fetch' AND r.owner=? AND r.round_at=?""", (source, round_at)).fetchall()
            return ({row["post_id"] for row in posts if row["discovered"]},
                    {row["post_id"] for row in posts if row["accepted"]})

    def interrupt_fetch(self, key: str) -> None:
        with self._db() as db:
            db.execute("""UPDATE runs SET state='interrupted',finished_at=?
                WHERE key=? AND kind='fetch' AND state='running'""", (time.time(), key))

    def finish_send_run(self, key: str, state: str, detail: str = "", rpc_started: bool = False) -> None:
        with self._db() as db:
            if rpc_started:
                updated = db.execute("""UPDATE deliveries SET state='uncertain',error=?,run_key=NULL
                    WHERE run_key=? AND state='sending'""", (detail[:500], key)).rowcount
                if updated:
                    state = "uncertain"
            else:
                # SDK 尚未调用，撤销这一批的发送占位，保留此前已经结算的批次。
                db.execute("""DELETE FROM sent_history WHERE (target,digest) IN (
                    SELECT target,digest_bytes(digest) FROM deliveries WHERE run_key=? AND state='sending')""", (key,))
                db.execute("""UPDATE deliveries SET state='pending',attempts=attempts-1,run_key=NULL
                    WHERE run_key=? AND state='sending'""", (key,))
            db.execute("UPDATE deliveries SET state='pending',run_key=NULL WHERE run_key=? AND state='preparing'", (key,))
            if state == "sent":
                db.execute("""DELETE FROM send_continuations WHERE target=(
                    SELECT owner FROM runs WHERE key=? AND kind='send' AND state='running')""", (key,))
            db.execute("""UPDATE runs SET state=?,detail=?,finished_at=?
                WHERE key=? AND kind='send' AND state='running'""", (state, detail[:500], time.time(), key))

    def finish_fetch(self, key: str, source: str, pages: int, reason: str, error: str = "", retry_at: float = 0) -> int:
        with self._db() as db:
            run = db.execute("SELECT added FROM runs WHERE key=?", (key,)).fetchone()
            added = run[0] if run else 0
            db.execute("INSERT INTO sources VALUES (?,?,?,?,?,?) ON CONFLICT(source) DO UPDATE SET last_run_at=excluded.last_run_at,added=excluded.added,pages=excluded.pages,reason=excluded.reason,error=excluded.error", (source, time.time(), added, pages, reason, error[:500]))
            state = "done" if reason in {"end", "expired", "history", "limit"} else "failed"
            if reason in {"storage", "rejected"}:
                state = "stopped"
            db.execute("UPDATE runs SET state=?,detail=?,finished_at=?,retry_at=? WHERE key=?",
                       (state, f"{reason}: {error}"[:500], time.time(), retry_at, key))
            return added

    @staticmethod
    def _placeholders(values: list[str]) -> str:
        return ",".join("?" for _ in values)

    def _sync_targets(self, db: sqlite3.Connection, targets: list[str], sources: list[str], cutoff: float, cap: int) -> None:
        # 文件全局共用，投递按群和哈希独立去重；新群只补当前有效来源的库存。
        if not sources:
            return
        source_sql = self._placeholders(sources)
        for target in targets:
            db.execute(f"""INSERT OR IGNORE INTO deliveries(target,digest,published_at,media_index)
                SELECT ?,a.digest,MIN(p.published_at),MIN(i.media_index)
                FROM assets a JOIN items i ON i.digest=a.digest JOIN posts p USING(source,post_id)
                WHERE a.state='available' AND i.source IN ({source_sql}) AND p.published_at>=?
                AND NOT EXISTS(SELECT 1 FROM sent_history h WHERE h.target=? AND h.digest=digest_bytes(a.digest))
                GROUP BY a.digest""", [target, *sources, cutoff, target])
            # 续发帖优先留在队列中，其余图片仍按原有的时间和容量规则淘汰。
            overflow = db.execute(f"""SELECT d.digest FROM deliveries d
                JOIN items i USING(digest) JOIN posts p USING(source,post_id)
                LEFT JOIN send_continuations c ON c.target=d.target
                WHERE d.target=? AND d.state='pending'
                AND i.source IN ({source_sql}) AND p.published_at>=?
                GROUP BY d.digest
                ORDER BY MAX(CASE WHEN i.source=c.source AND i.post_id=c.post_id THEN 1 ELSE 0 END) DESC,
                    d.published_at DESC,d.media_index DESC,d.digest DESC LIMIT -1 OFFSET ?""",
                                  [target, *sources, cutoff, cap]).fetchall()
            db.executemany("UPDATE deliveries SET state='skipped',error='队列容量上限' WHERE target=? AND digest=?", [(target, row[0]) for row in overflow])

    def sync_targets(self, targets: list[str], sources: list[str], cutoff: float, cap: int) -> None:
        with self._db() as db:
            self._sync_targets(db, targets, sources, cutoff, cap)

    def _retire_asset(self, db: sqlite3.Connection, row: sqlite3.Row) -> None:
        if row["path"]:
            self._asset_path(row["path"]).unlink(missing_ok=True)
        db.execute("UPDATE assets SET path='',state='purged' WHERE digest=?", (row["digest"],))

    def cleanup(self, cutoff: float) -> None:
        # 先提交明细清理和库存变更，文件删除失败时保留路径供下次重试。
        orphaned = """NOT EXISTS(SELECT 1 FROM items i WHERE i.digest=assets.digest)
            AND NOT EXISTS(SELECT 1 FROM deliveries d WHERE d.digest=assets.digest)"""
        with self._db() as db:
            db.execute("DELETE FROM runs WHERE state<>'running' AND finished_at<? AND retry_at<=?", (cutoff, time.time()))
            db.execute("DELETE FROM sources WHERE last_run_at<?", (cutoff,))
            # 一张图可能被新旧帖子共同引用。已领取的图片及其引用留到任务收尾。
            db.execute("""DELETE FROM items
                WHERE (source,post_id) IN (SELECT source,post_id FROM posts WHERE published_at<?)
                AND NOT EXISTS(SELECT 1 FROM deliveries d WHERE d.digest=items.digest AND d.state IN ('preparing','sending'))""", (cutoff,))
            db.execute("""DELETE FROM posts WHERE published_at<?
                AND NOT EXISTS(SELECT 1 FROM items i WHERE (i.source,i.post_id)=(posts.source,posts.post_id))""", (cutoff,))
            db.execute("""DELETE FROM deliveries WHERE state NOT IN ('preparing','sending')
                AND NOT EXISTS(SELECT 1 FROM items i WHERE i.digest=deliveries.digest)""")
            db.execute("""UPDATE deliveries SET (published_at,media_index)=(
                SELECT MIN(p.published_at),MIN(i.media_index) FROM items i JOIN posts p USING(source,post_id)
                WHERE i.digest=deliveries.digest
            ) WHERE state='pending' AND published_at<?""", (cutoff,))
            has_orphans = db.execute(f"UPDATE assets SET state='missing' WHERE {orphaned}").rowcount > 0
        if has_orphans:
            with self._db() as db:
                for row in db.execute(f"SELECT path FROM assets WHERE {orphaned}").fetchall():
                    if row["path"]:
                        self._asset_path(row["path"]).unlink(missing_ok=True)
                db.execute(f"DELETE FROM assets WHERE {orphaned}")

    def ensure_space(self, required: int, limit: int, digest: str | None = None) -> None:
        # 空间回收单独提交，后续下载入库失败不会回滚已删除文件的索引。
        with self._db() as db:
            if digest is not None:
                existing = db.execute("SELECT state FROM assets WHERE digest=?", (digest,)).fetchone()
                if existing is not None and existing[0] != "missing":
                    return
            used = db.execute("SELECT COALESCE(SUM(size),0) FROM assets WHERE state='available'").fetchone()[0]
            if used + required <= limit:
                return
            reclaimable = db.execute("""SELECT a.* FROM assets a WHERE a.state='available'
                AND NOT EXISTS(SELECT 1 FROM deliveries d WHERE d.digest=a.digest AND d.state IN ('pending','preparing','sending'))
                ORDER BY a.created_at""").fetchall()
            if used + required - sum(row["size"] for row in reclaimable) > limit:
                raise MemeStorageFull("本地 Meme 图片存储已达上限，保留待下载记录")
            for row in reclaimable:
                self._retire_asset(db, row)
                used -= row["size"]
                if used + required <= limit:
                    break

    def accept_image(self, item_key: MemeItemKey, raw: bytes, extension: str, mime: str, run_key: str,
                     targets: list[str], sources: list[str], cutoff: float, queue_cap: int, storage_limit: int) -> bool:
        digest = hashlib.sha256(raw).hexdigest()
        with self._db() as db:
            # 下载时事务未持锁，清理可能已删除旧行并让 SQLite 复用它的 ID。
            item = db.execute("""SELECT i.id FROM items i JOIN posts p USING(source,post_id)
                WHERE (i.source,i.post_id,i.media_id)=(?,?,?) AND i.state='pending' AND p.published_at>=?""",
                (*item_key, cutoff)).fetchone()
            if item is None:
                return False
            item_id = item["id"]
            asset = db.execute("SELECT * FROM assets WHERE digest=?", (digest,)).fetchone()
            if asset is not None and asset["state"] != "missing":
                db.execute("UPDATE items SET state='duplicate',digest=?,error='' WHERE id=?", (digest, item_id))
                self._sync_targets(db, targets, sources, cutoff, queue_cap)
                return False
            used = db.execute("SELECT COALESCE(SUM(size),0) FROM assets WHERE state='available'").fetchone()[0]
            if used + len(raw) > storage_limit:
                raise MemeStorageFull("本地 Meme 图片存储已达上限，保留待下载记录")
            relative = f"images/{digest}.{extension}"
            temporary: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(dir=self.tmp, suffix=".part", delete=False) as output:
                    temporary = Path(output.name)
                    output.write(raw)
                    output.flush()
                    os.fsync(output.fileno())
                # 正式文件就绪后才登记为可发送图片，残留临时文件不会进入队列。
                temporary.replace(self._asset_path(relative))
                db.execute("""INSERT INTO assets VALUES (?,?,?,?,?,?) ON CONFLICT(digest)
                    DO UPDATE SET path=excluded.path,size=excluded.size,mime=excluded.mime,state='available'""", (digest, relative, len(raw), mime, "available", time.time()))
                db.execute("UPDATE items SET state='ready',digest=?,error='' WHERE id=?", (digest, item_id))
                # 按帖记录额度，避免重启、分页重试或同帖多图重复计数。
                db.execute("""INSERT INTO fetch_posts(run_key,post_id,accepted) VALUES (?,?,1)
                    ON CONFLICT(run_key,post_id) DO UPDATE SET accepted=1""", (run_key, item_key[1]))
                db.execute("UPDATE runs SET added=added+1 WHERE key=?", (run_key,))
                self._sync_targets(db, targets, sources, cutoff, queue_cap)
                return True
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)

    def claim(self, target: str, run_key: str, sources: list[str], cutoff: float,
              newest_first: bool = False) -> list[dict[str, Any]]:
        if not sources:
            return []
        direction = "DESC" if newest_first else "ASC"
        with self._db() as db:
            if not db.execute("""SELECT 1 FROM runs
                WHERE key=? AND kind='send' AND owner=? AND state='running' AND digest IS NULL
                AND NOT EXISTS(SELECT 1 FROM deliveries WHERE target=runs.owner AND run_key IS NOT NULL)""",
                              (run_key, target)).fetchone():
                return []
            # 优先续发中断的帖子，否则按配置选帖。一个文件在该帖出现多次时取首次位置。
            rows = db.execute(f"""WITH ready AS (
                SELECT d.digest,a.path,a.size,p.source,p.post_id,p.author_handle,p.text AS post_text,
                    p.published_at,i.media_index
                FROM deliveries d JOIN assets a USING(digest)
                JOIN items i USING(digest) JOIN posts p USING(source,post_id)
                WHERE d.target=? AND d.state='pending' AND a.state='available'
                AND i.source IN ({self._placeholders(sources)}) AND p.published_at>=?
                AND NOT EXISTS(SELECT 1 FROM sent_history h WHERE h.target=d.target AND h.digest=digest_bytes(d.digest))
            ), selected_post AS (
                SELECT ready.source,ready.post_id FROM ready
                LEFT JOIN send_continuations c ON c.target=?
                ORDER BY (ready.source=c.source AND ready.post_id=c.post_id) DESC,
                    ready.published_at {direction},ready.source,ready.post_id LIMIT 1
            )
            SELECT ready.digest,ready.path,ready.size,ready.source,ready.post_id,ready.author_handle,ready.post_text
            FROM ready JOIN selected_post USING(source,post_id)
            GROUP BY ready.digest ORDER BY MIN(ready.media_index),ready.digest""", [target, *sources, cutoff, target]).fetchall()
            if not rows:
                return []
            db.execute("UPDATE runs SET digest=? WHERE key=?", (rows[0]["digest"], run_key))
            db.executemany("UPDATE deliveries SET state='preparing',run_key=? WHERE target=? AND digest=?",
                           [(run_key, target, row["digest"]) for row in rows])
            db.execute("""INSERT INTO send_continuations(target,source,post_id) VALUES (?,?,?)
                ON CONFLICT(target) DO UPDATE SET source=excluded.source,post_id=excluded.post_id""",
                       (target, rows[0]["source"], rows[0]["post_id"]))
            return [dict(row) for row in rows]

    def read_image(self, delivery: dict[str, Any]) -> bytes:
        with self._lock:
            raw = self._asset_path(delivery["path"]).read_bytes()
            if len(raw) != delivery["size"] or hashlib.sha256(raw).hexdigest() != delivery["digest"]:
                raise RuntimeError("本地 Meme 图片校验失败")
            return raw

    def mark_missing(self, digest: str) -> None:
        with self._db() as db:
            row = db.execute("SELECT path FROM assets WHERE digest=?", (digest,)).fetchone()
            if row and row[0]:
                self._asset_path(row[0]).unlink(missing_ok=True)
            db.execute("UPDATE assets SET state='missing',path='' WHERE digest=?", (digest,))
            db.execute("UPDATE items SET state='pending',attempts=0,error='本地图片缺失或损坏' WHERE digest=?", (digest,))

    def begin_delivery(self, run_key: str, digests: list[str]) -> bool:
        # 同一条消息里的图片一起登记发送尝试，已领取的后续批次仍处于准备状态。
        if not digests:
            return False
        with self._db() as db:
            statuses = db.execute(f"""SELECT state,digest FROM deliveries WHERE run_key=?
                AND (state='sending' OR digest IN ({self._placeholders(digests)}))""",
                                  [run_key, *digests]).fetchall()
            if len(statuses) != len(digests) or any(row["state"] != "preparing" for row in statuses):
                return False
            db.executemany("""UPDATE deliveries SET state='sending',attempts=attempts+1
                WHERE run_key=? AND digest=?""", [(run_key, digest) for digest in digests])
            db.execute("""INSERT INTO sent_history(target,digest)
                SELECT target,digest_bytes(digest) FROM deliveries WHERE run_key=? AND state='sending'""", (run_key,))
            return True

    def finish_delivery(self, run_key: str, state: str, message_id: str | None = None, error: str = "") -> None:
        if state not in {"sent", "failed", "uncertain"}:
            raise ValueError("不合法的 Meme 发送结果")
        with self._db() as db:
            db.execute("""UPDATE deliveries SET state=?,message_id=?,error=?,run_key=NULL
                WHERE run_key=? AND state='sending'""", (state, message_id, error[:500], run_key))

    def stats(self, target: str, sources: list[str], cutoff: float) -> dict[str, Any]:
        with self._db() as db:
            counts: dict[str, int] = {}
            pending_posts = 0
            if sources:
                rows = db.execute(f"""SELECT d.state,COUNT(DISTINCT d.digest),COUNT(DISTINCT i.post_id)
                    FROM deliveries d JOIN items i USING(digest) JOIN posts p USING(source,post_id)
                    WHERE d.target=? AND i.source IN ({self._placeholders(sources)}) AND p.published_at>=?
                    GROUP BY d.state""", [target, *sources, cutoff])
                for state, images, posts in rows:
                    counts[state] = images
                    if state == "pending":
                        pending_posts = posts
            progress = {}
            for source in sources:
                row = db.execute("""SELECT round_at,state,
                    (SELECT COUNT(*) FROM runs WHERE kind='fetch' AND owner=r.owner AND round_at=r.round_at) AS attempts,
                    (SELECT MAX(finished_at) FROM runs WHERE kind='fetch' AND owner=r.owner AND state='done') AS last_success,
                    (SELECT MAX(retry_at) FROM runs WHERE kind='fetch' AND owner=r.owner) AS retry_at
                    FROM runs r WHERE kind='fetch' AND owner=? ORDER BY scheduled_at DESC LIMIT 1""", (source,)).fetchone()
                if row:
                    progress[source] = dict(row)
            return {
                "counts": counts,
                "pending_posts": pending_posts,
                "progress": progress,
                "storage": db.execute("SELECT COALESCE(SUM(size),0) FROM assets WHERE state='available'").fetchone()[0],
                "sources": [dict(row) for row in db.execute("SELECT * FROM sources ORDER BY source") if row["source"] in sources],
                "last_send": dict(row) if (row := db.execute("SELECT state,finished_at,detail FROM runs WHERE kind='send' AND owner=? ORDER BY scheduled_at DESC LIMIT 1", (target,)).fetchone()) else None,
            }
