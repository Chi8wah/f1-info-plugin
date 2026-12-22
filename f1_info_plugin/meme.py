"""F1 Meme 采集、发送和生命周期编排。"""

from __future__ import annotations

from datetime import datetime
from itertools import groupby
from operator import itemgetter
from pathlib import Path
from typing import Any

import asyncio
import hashlib
import time

from .constants import BEIJING_TZ, MAISAKA_SELF_HISTORY_OPTIONS
from .meme_client import (
    FETCH_BUDGET_SECONDS, FxEmbedClient, MemeClientError, MemeRequestRejected, MemeRetryAfter,
    MemeTimeline, MemeTimelineUnavailable,
)
from .meme_config import MemeConfig, MemeSendJobConfig
from .meme_images import MAX_BATCH_IMAGES, encode_meme_image, image_send_limits
from .meme_scheduler import MemeSchedulerMixin, fetch_plan, next_fetch_slot
from .meme_store import SEND_FAILURE_DETAIL, MemeItemKey, MemeStorageFull, MemeStore


_STOP_LABELS = {
    "limit": "达到帖子上限", "history": "遇到历史帖子", "end": "来源已结束",
    "timeout": "总耗时已到", "pagination": "分页未推进", "storage": "存储已满",
    "error": "采集失败", "cancelled": "任务已停止", "expired": "已到有效期边界",
    "rejected": "上游拒绝请求", "retry_after": "等待上游允许重试",
}
_SEND_LABELS = {"sent": "成功", "failed": "失败", "uncertain": "结果不明", "empty": "队列为空", "skipped": "已跳过", "running": "发送中", "interrupted": "已中断"}


class MemeMixin(MemeSchedulerMixin):
    def _init_meme_state(self) -> None:
        self._meme_store: MemeStore | None = None
        self._meme_client: FxEmbedClient | None = None
        self._meme_loops: list[asyncio.Task[None]] = []
        self._meme_workers: dict[asyncio.Task[None], str] = {}
        self._meme_stop = asyncio.Event()
        self._meme_fetch_locks: dict[str, asyncio.Lock] = {}
        self._meme_send_locks: dict[str, asyncio.Lock] = {}
        self._meme_send_slots = asyncio.Semaphore(4)
        self._meme_config_lock = asyncio.Lock()
        self._meme_active_config: MemeConfig | None = None

    def _meme_enabled(self) -> bool:
        return bool(self.config.plugin.enabled and self.config.meme.enabled)

    async def _meme_db(self, method: str, *args: Any) -> Any:
        store = self._meme_store
        if store is None:
            raise RuntimeError("Meme 队列尚未初始化")
        operation = asyncio.create_task(asyncio.to_thread(getattr(store, method), *args))
        try:
            return await asyncio.shield(operation)
        except asyncio.CancelledError:
            # SQLite / 原子文件提交结束后再响应取消，防止停机后继续写入。
            await operation
            raise

    async def _reconfigure_meme(self, *, catch_up_empty: bool = False) -> None:
        async with self._meme_config_lock:
            config = self.config.meme.model_copy(deep=True)
            reuse_tasks = (
                self._meme_enabled() and self._meme_active_config == config
                and not self._meme_stop.is_set() and bool(self._meme_loops)
                and all(not task.done() for task in self._meme_loops)
            )
            # 相同配置重复保存时保留正在进行的采集，不因保存取消后重新请求上游。
            if not reuse_tasks:
                await self._stop_meme_tasks()
                self._meme_active_config = None
                if not self._meme_enabled():
                    return
            if self._meme_store is None:
                store = MemeStore(Path(self.ctx.paths.data_dir) / "meme")
                await asyncio.to_thread(store.initialize)
                self._meme_store = store
                self._meme_client = FxEmbedClient()
            await self._meme_maintain(config)
            if not reuse_tasks:
                await self._start_meme_tasks(config)
                self._meme_active_config = config
            if catch_up_empty:
                await self._meme_catch_up_empty_queues(config)

    async def _meme_catch_up_empty_queues(self, config: MemeConfig) -> None:
        if not config.targets:
            return
        now = datetime.now(BEIJING_TZ)
        hour, minute = map(int, max(config.fetch_times).split(":"))
        last_fetch = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if now <= last_fetch:
            return
        if not await self._meme_db("has_empty_queue", config.targets, config.source_names,
                                   time.time() - config.max_age_days * 86400):
            return
        for source in config.source_names:
            lock = self._meme_fetch_locks.get(source)
            if lock is not None and lock.locked():
                continue
            # 补采归属当天最后一轮，已成功的账号不能因为重复保存再采一次。
            self._launch_meme_worker(lambda source=source: self._meme_fetch(source, now, config, last_fetch), "fetch")

    async def _meme_maintain(self, config: MemeConfig) -> None:
        cutoff = time.time() - config.max_age_days * 86400
        await self._meme_db("cleanup", cutoff)
        await self._meme_db("sync_targets", config.targets, config.source_names, cutoff, config.max_pending_per_group)

    async def _meme_collect_post(self, items: list[dict[str, Any]], run_key: str,
                                 config: MemeConfig, deadline: float, attempted: set[MemeItemKey],
                                 collected_posts: set[str]) -> None:
        client = self._meme_client
        if client is None:
            raise RuntimeError("Meme 客户端尚未初始化")
        # 调用方在整帖处理完之后检查帖子上限。
        for item in items:
            if self._meme_stop.is_set():
                break
            item_key = (item["source"], item["post_id"], item["media_id"])
            if item_key in attempted:
                continue
            attempted.add(item_key)
            try:
                raw, extension, mime = await client.image(item["url"], config.max_image_mb * 1024 * 1024, deadline)
            except TimeoutError:
                raise
            except (MemeClientError, OSError, ValueError) as exc:
                await self._meme_db("download_failed", item_key, str(exc))
                self.ctx.logger.warning("F1 Meme 图片下载失败：source=%s post=%s error=%s", item["source"], item["post_id"], exc)
                continue
            if self._meme_stop.is_set() or not self._meme_enabled():
                break
            cutoff = time.time() - config.max_age_days * 86400
            if item["published_at"] < cutoff:
                continue
            await self._meme_db("ensure_space", len(raw), config.max_storage_mb * 1024 * 1024, hashlib.sha256(raw).hexdigest())
            accepted = await self._meme_db("accept_image", item_key, raw, extension, mime, run_key,
                                            config.targets, config.source_names, cutoff,
                                            config.max_pending_per_group, config.max_storage_mb * 1024 * 1024)
            if accepted:
                collected_posts.add(item["post_id"])

    async def _meme_fetch(self, source: str, due: datetime, config: MemeConfig, target: datetime | None = None) -> None:
        lock = self._meme_fetch_locks.setdefault(source, asyncio.Lock())
        if lock.locked() or self._meme_stop.is_set() or not self._meme_enabled():
            return
        async with lock:
            target = target or due
            key = f"fetch:{source}:{target.isoformat()}:{due.isoformat()}"
            try:
                progress = await self._meme_db("start_fetch", key, source, due.timestamp(), target.timestamp())
            except asyncio.CancelledError:
                # _meme_db 会先等待 SQLite 操作提交，热更新不能留下阻塞整轮的 running 记录。
                await self._meme_db("interrupt_fetch", key)
                raise
            if progress is None:
                return
            discovered, collected_posts = progress
            limit = config.fetch_post_limit
            self.ctx.logger.info("F1 Meme 采集开始：@%s 轮次=%s 尝试时间=%s 本轮已采=%s/%s 帖", source,
                                 target.strftime("%Y-%m-%d %H:%M"), due.strftime("%Y-%m-%d %H:%M:%S"), len(collected_posts), limit)
            pages = 0
            retry_at = 0.0
            reason, error = "end", ""
            cutoff = time.time() - config.max_age_days * 86400
            budget = FETCH_BUDGET_SECONDS
            if target > due:
                budget = min(budget, (target - due).total_seconds())
            deadline = time.monotonic() + budget
            attempted: set[MemeItemKey] = set()
            try:
                await self._meme_maintain(config)
                # 上次尝试可能在翻页中途失败，本轮新发现的帖子不能阻断后续翻页。
                known = await self._meme_db("known_posts", source) - discovered
                # 待重试图片已按帖排列，与时间线的新帖共享本轮额度。
                retries = await self._meme_db("pending_items", source, cutoff)
                for post_id, items in groupby(retries, key=itemgetter("post_id")):
                    if len(collected_posts) >= limit and post_id not in collected_posts:
                        continue
                    await self._meme_collect_post(list(items), key, config, deadline, attempted, collected_posts)
                    if self._meme_stop.is_set():
                        break
                cursor: str | None = None
                timeline: MemeTimeline = "media"
                cursors: set[str] = set()
                page_ids: set[str] = set()
                client = self._meme_client
                if client is None:
                    raise RuntimeError("Meme 客户端尚未初始化")
                while len(collected_posts) < limit and not self._meme_stop.is_set():
                    try:
                        page = await client.page(source, cursor, deadline, timeline=timeline)
                    except MemeTimelineUnavailable as exc:
                        if timeline == "statuses":
                            raise
                        self.ctx.logger.warning("F1 Meme 媒体时间线暂不可用，改查普通时间线：@%s %s", source, exc)
                        # 两种时间线各自分页。本轮的历史快照和已尝试图片继续参与去重。
                        timeline, cursor = "statuses", None
                        cursors.clear()
                        page_ids.clear()
                        continue
                    pages += 1
                    ids = {post.post_id for post in page.posts}
                    if not ids:
                        reason = "end"
                        break
                    if ids <= page_ids:
                        reason = "pagination"
                        error = "上游返回了重复页"
                        break
                    page_ids.update(ids)
                    eligible_posts = [post for post in page.posts if post.published_at >= cutoff]
                    if not eligible_posts:
                        reason = "expired"
                        break
                    # 历史帖子触发停止翻页，但仍在剩余额度内处理完当前页其他新图。
                    # 图片哈希重复只影响入库与计数，不触发历史边界。
                    found_history = any(post.post_id in known for post in eligible_posts)
                    for post in eligible_posts:
                        if len(collected_posts) >= limit or self._meme_stop.is_set():
                            break
                        await self._meme_db("record_post", source, post, key)
                        items = await self._meme_db("pending_items", source, cutoff, post.post_id)
                        await self._meme_collect_post(items, key, config, deadline, attempted, collected_posts)
                    if len(collected_posts) >= limit or self._meme_stop.is_set():
                        break
                    if found_history:
                        reason = "history"
                        break
                    if not page.cursor:
                        reason = "end"
                        break
                    if page.cursor == cursor or page.cursor in cursors:
                        reason, error = "pagination", "上游分页游标未推进"
                        break
                    cursors.add(page.cursor)
                    cursor = page.cursor
                if len(collected_posts) >= limit:
                    reason = "limit"
                elif self._meme_stop.is_set():
                    reason = "cancelled"
            except asyncio.CancelledError:
                added = await self._meme_db("finish_fetch", key, source, pages, "cancelled", "配置更新或插件卸载中止采集")
                self.ctx.logger.info("F1 Meme 采集取消：@%s 新增图片=%s 张 页数=%s", source, added, pages)
                raise
            except TimeoutError:
                reason, error = "timeout", "本次采集超过总耗时限制"
            except MemeRetryAfter as exc:
                reason, error, retry_at = "retry_after", str(exc), exc.retry_at
            except MemeRequestRejected as exc:
                reason, error = "rejected", str(exc)
            except MemeStorageFull as exc:
                reason, error = "storage", str(exc)
            except Exception as exc:
                reason, error = "error", str(exc)
                self.ctx.logger.exception("F1 Meme 账号采集失败：%s", source)
            added = await self._meme_db("finish_fetch", key, source, pages, reason, error, retry_at)
            log = self.ctx.logger.warning if error else self.ctx.logger.info
            log("F1 Meme 采集结束：@%s 有图帖子=%s/%s 新增图片=%s 张 页数=%s 原因=%s 错误=%s",
                source, len(collected_posts), limit, added, pages, _STOP_LABELS.get(reason, reason), error or "无")

    async def _meme_resolve_stream(self, job: MemeSendJobConfig) -> str:
        result = await asyncio.wait_for(self.ctx.chat.get_stream_by_group_id(job.group_id, platform=job.platform), timeout=10)
        if not isinstance(result, dict):
            return ""
        stream = result.get("stream", result)
        if not isinstance(stream, dict) or result.get("success") is False:
            return ""
        if "group_id" in stream and str(stream["group_id"]) != job.group_id:
            return ""
        if "platform" in stream and stream["platform"] != job.platform:
            return ""
        return str(stream.get("session_id") or stream.get("stream_id") or "")

    @staticmethod
    def _meme_send_result(result: Any) -> tuple[bool, str | None]:
        if isinstance(result, bool):
            return result, None
        if isinstance(result, dict):
            sent = result.get("sent", result.get("success"))
            if not isinstance(sent, bool):
                raise RuntimeError("发图接口没有返回明确的成功状态")
            message_id = result.get("message_id")
            return sent, str(message_id) if message_id else None
        raise RuntimeError("发图接口返回了无法确认的结果")

    async def _meme_send(self, job: MemeSendJobConfig, due: datetime, config: MemeConfig) -> None:
        # 同一个群的多批消息顺序发送，配置停止时等待已经发起的那一批回执。
        lock = self._meme_send_locks.setdefault(job.target_key, asyncio.Lock())
        async with lock, self._meme_send_slots:
            if self._meme_stop.is_set() or not self._meme_enabled():
                return
            key = f"send:{job.target_key}:{due.isoformat()}"
            if not await self._meme_db("start_run", key, "send", job.target_key, due.timestamp()):
                return
            self.ctx.logger.info("F1 Meme 发送检查：target=%s 计划时间=%s", job.target_key, due.strftime("%Y-%m-%d %H:%M:%S"))
            state, detail = "interrupted", ""
            rpc_started = False
            try:
                if (datetime.now(BEIJING_TZ) - due).total_seconds() > 60:
                    state, detail = "skipped", "时段已错过"
                    self.ctx.logger.warning("F1 Meme 发送跳过：target=%s 原因=%s", job.target_key, detail)
                    return
                stream_id = await self._meme_resolve_stream(job)
                if not stream_id:
                    raise RuntimeError("未找到目标群的现有会话")
                await self._meme_maintain(config)
                if self._meme_stop.is_set() or not self._meme_enabled():
                    state, detail = "skipped", "发送前模块已停止"
                    return
                cutoff = time.time() - config.max_age_days * 86400
                deliveries = await self._meme_db(
                    "claim", job.target_key, key, config.source_names, cutoff, config.send_order == "newest_first",
                )
                if not deliveries:
                    state, detail = "empty", "没有有效待发送图片"
                    self.ctx.logger.info("F1 Meme 发送跳过：target=%s 原因=队列为空，没有有效待发送图片", job.target_key)
                    return
                post = deliveries[0]
                attribution = f"——by @{post['author_handle']}"
                caption = f"{post['post_text'].strip()} {attribution}".strip() + "\n"
                batch_count = (len(deliveries) + MAX_BATCH_IMAGES - 1) // MAX_BATCH_IMAGES
                send_hybrid = self.ctx.send.hybrid
                for batch_index, start in enumerate(range(0, len(deliveries), MAX_BATCH_IMAGES), start=1):
                    if self._meme_stop.is_set() or not self._meme_enabled():
                        state, detail = "skipped", "发送前模块已停止"
                        return
                    batch = deliveries[start:start + MAX_BATCH_IMAGES]
                    text = caption if batch_index == 1 else f"续图（{batch_index}/{batch_count}）\n"
                    segments = await self._meme_prepare_batch(batch, text)
                    if self._meme_stop.is_set() or not self._meme_enabled():
                        state, detail = "skipped", "发送前模块已停止"
                        return
                    ready = await self._meme_db("begin_delivery", key, [item["digest"] for item in batch])
                    if not ready or self._meme_stop.is_set() or not self._meme_enabled():
                        state, detail = "skipped", "发送条件已变化，未发起 RPC"
                        return
                    self.ctx.logger.info(
                        "F1 Meme 发送开始：target=%s post=%s batch=%s/%s images=%s",
                        job.target_key, post["post_id"], batch_index, batch_count, len(batch),
                    )
                    rpc_started = True
                    result = await asyncio.wait_for(
                        send_hybrid(
                            segments,
                            stream_id,
                            return_details=True,
                            timeout_ms=30000,
                            **MAISAKA_SELF_HISTORY_OPTIONS,
                        ),
                        timeout=32,
                    )
                    sent, message_id = self._meme_send_result(result)
                    state, detail = ("sent", "") if sent else ("failed", SEND_FAILURE_DETAIL)
                    await self._meme_db("finish_delivery", key, state, message_id, detail)
                    rpc_started = False
                    if not sent:
                        self.ctx.logger.warning("F1 Meme 发送失败：target=%s %s，已登记本批发送尝试", job.target_key, detail)
                        return
                    self.ctx.logger.info(
                        "F1 Meme 发送成功：target=%s batch=%s/%s message_id=%s",
                        job.target_key, batch_index, batch_count, message_id or "未返回",
                    )
            except BaseException as exc:
                interrupted = not isinstance(exc, Exception)
                state = "interrupted" if interrupted else "failed"
                if rpc_started:
                    detail = f"发送结果不明：{type(exc).__name__}: {exc}"
                else:
                    detail = str(exc) or type(exc).__name__
                self.ctx.logger.warning("F1 Meme 发送中断：target=%s %s", job.target_key, detail)
                if interrupted:
                    raise
            finally:
                # 只有已发起 RPC 且尚未结算的这批可能已送达，其余图片放回队列。
                await self._meme_db("finish_send_run", key, state, detail, rpc_started)

    async def _meme_prepare_batch(self, batch: list[dict[str, Any]], caption: str) -> list[dict[str, str]]:
        limits = image_send_limits(caption, [item["size"] for item in batch])
        # 文字在前，使 Replyer 截断历史时优先保留附文。
        segments = [{"type": "text", "content": caption}]
        for item, limit in zip(batch, limits, strict=True):
            try:
                raw = await self._meme_db("read_image", item)
            except (OSError, RuntimeError):
                await self._meme_db("mark_missing", item["digest"])
                raise
            encoded = await asyncio.to_thread(encode_meme_image, raw, limit)
            segments.append({"type": "image", "content": encoded})
        return segments

    async def _meme_status_text(self, stream_id: str) -> str:
        if not self._meme_enabled():
            return "F1 Meme 未启用。请在插件配置中启用并填写采集时间和目标群。"
        if self._meme_store is None:
            return "F1 Meme 队列尚未初始化，请查看插件日志。"
        config = self.config.meme.model_copy(deep=True)
        jobs = [job for job in config.send_jobs if job.enabled and job.group_id]
        streams = await asyncio.gather(*(self._meme_resolve_stream(job) for job in jobs), return_exceptions=True)
        job = next((job for job, resolved in zip(jobs, streams) if resolved == stream_id), None)
        if job is None:
            return "当前会话不是已配置的 Meme 发送群。"
        data = await self._meme_db("stats", job.target_key, config.source_names, time.time() - config.max_age_days * 86400)
        counts = data["counts"]
        now = datetime.now(BEIJING_TZ)
        plan = fetch_plan(config.fetch_times)
        send_times = job.effective_times
        next_send = min(self._next_scheduled_run(value, now) for value in send_times)
        lines = ["F1 Meme 状态", f"待发送：{data['pending_posts']} 帖，共 {counts.get('pending', 0)} 张；结果不明：{counts.get('uncertain', 0)}；失败：{counts.get('failed', 0)}",
                 f"每账号每轮有图帖子上限：{config.fetch_post_limit} 帖", f"本群下次发送：{next_send:%m-%d %H:%M}（北京时间）",
                 f"本群发送规则：{job.schedule_description}；每天 {len(send_times)} 次，每次一帖",
                 f"图片存储：{data['storage'] / 1024 / 1024:.2f}/{config.max_storage_mb} MiB"]
        statuses = {entry["source"]: entry for entry in data["sources"]}
        for source in config.source_names:
            entry = statuses.get(source)
            if entry is None:
                lines.append(f"@{source}：尚未采集")
            else:
                stamp = datetime.fromtimestamp(entry["last_run_at"], BEIJING_TZ)
                lines.append(f"@{source}：{stamp:%m-%d %H:%M}，新增 {entry['added']} 张，{_STOP_LABELS.get(entry['reason'], entry['reason'])}" + (f"；{entry['error']}" if entry["error"] else ""))
            progress = data["progress"].get(source, {})
            closed_round = None
            if progress.get("round_at"):
                target = datetime.fromtimestamp(progress["round_at"], BEIJING_TZ)
                state = progress["state"]
                label = {"done": "成功", "stopped": "已停止", "running": "采集中", "interrupted": "已中断"}.get(state, "失败")
                leads = plan.get(target.hour * 60 + target.minute)
                total = f"/{len(leads)}" if leads else ""
                lines.append(f"轮次截止：{target:%m-%d %H:%M}，第 {progress['attempts']}{total} 次尝试{label}")
                if state in {"done", "stopped"}:
                    closed_round = progress["round_at"]
            if progress.get("last_success"):
                success = datetime.fromtimestamp(progress["last_success"], BEIJING_TZ)
                lines.append(f"最近成功：{success:%m-%d %H:%M}")
            attempt, target = next_fetch_slot(plan, now, closed_round=closed_round, retry_at=progress.get("retry_at", 0))
            lines.append(f"下次尝试：{attempt:%m-%d %H:%M}（截止 {target:%m-%d %H:%M}）")
        last = data["last_send"]
        if last:
            lines.append(f"本群最近发送：{_SEND_LABELS.get(last['state'], last['state'])}" + (f"；{last['detail']}" if last["detail"] else ""))
        return "\n".join(lines)
