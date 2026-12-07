# =====================================================================
# src/archive.py —— 异步归档守护线程 (修复版 v2)
# 修复内容:
#   1) append_message 内部 LPUSH 写入 archive:pending:{nickname} —— 数据不丢
#   2) ArchiveDaemon 从 pending 队列取 (LRANGE + LTRIM, Redis 5.0 兼容)
#   3) 归档失败退回 pending, 但加 retry 计数 —— 超过 MAX_RETRY 移到死信队列 DLQ
#   4) 彻底解决"取-失败-塞回-再取-再失败"的无限循环
# =====================================================================
import json
import logging
import threading
import time

from .config import cfg
from .persistent import PersistentService
from .realtime import RealtimeService

logger = logging.getLogger("archive")
logger.setLevel(logging.INFO)

MAX_RETRY = 3  # 同一批连续失败超过 3 次 → 移到死信队列


class ArchiveDaemon:
    """后台归档线程: 从 Redis 待归档队列批量幂等落到 MySQL。

    数据流向:
      send API → ZADD messages:{nick} → ZREMRANGEBYRANK 删溢出
                                          ↓ (LPUSH 同时写入)
                                    archive:pending:{nickname}
                                          ↓ ArchiveDaemon 每 3s 扫
                                    LRANGE 前 N 条 + LTRIM 删掉
                                          ↓ 落 MySQL ON DUPE
                                    成功 → 完成 (数据只在 MySQL)
                                    失败 → LPUSH 回 pending, retry+1
                                          ↓ retry > 3
                                    移到 archive:dlq:{nickname} (死信队列, 人工处理)
    """

    def __init__(self, realtime: RealtimeService, persistent: PersistentService) -> None:
        self.rt = realtime
        self.pm = persistent
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._archive_count = 0

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="ArchiveDaemon", daemon=True)
        self._thread.start()
        logger.info("[ArchiveDaemon] 启动")

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=5)
        logger.info("[ArchiveDaemon] 停止, 累计归档 %d 条", self._archive_count)

    # ------------------------------------------------------------------
    # 核心循环
    # ------------------------------------------------------------------
    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._tick()
            except Exception as exc:
                logger.warning("[ArchiveDaemon] tick 异常: %s", exc)
            self._stop_event.wait(cfg.ARCHIVE_INTERVAL_SEC)

    def _tick(self) -> None:
        """扫所有 archive:pending:* 队列, 取出 → 落 MySQL → 成功删 / 失败退回或 DLQ。

        关键设计: MySQL 失败时 break, 等下一轮 tick 再来 —— MAX_RETRY 跨多个 tick 才累加,
        不会在同一个 tick 里把所有重试次数用光然后全部推进 DLQ。
        """
        pending_keys = self.rt.scan_pending_keys()
        for pending_key in pending_keys:
            nickname = pending_key[len("archive:pending:"):]

            while True:
                # 1. 从 pending 取一批 (LRANGE + LTRIM, Redis 5.0 兼容)
                batch = self.rt.pop_pending_batch(pending_key, cfg.ARCHIVE_BATCH_SIZE)
                if not batch:
                    break

                # 2. 落 MySQL
                try:
                    self.pm.archive_messages_batch(nickname, batch)
                    self._archive_count += len(batch)
                    # 成功: 这批已经从 pending 删掉了 (pop_pending_batch 里 LTRIM 过)
                except Exception as exc:
                    # 3. 失败: 退回 pending, 但带 retry 计数
                    dlq = []
                    keep = []  # retry 未超限, 退回 pending 等下一轮 tick

                    for entry in batch:
                        retry = entry.get("retry", 0) + 1
                        if retry > MAX_RETRY:
                            dlq.append((entry, retry))
                        else:
                            keep.append((entry, retry))

                    # 退回 pending (格式和 pop_pending_batch 解析出来的一致)
                    for entry, retry in keep:
                        member_str = json.dumps(
                            {"k": entry["k"], "c": entry["c"]}, ensure_ascii=False
                        )
                        item = json.dumps({
                            "seq": entry["seq"],
                            "member": member_str,
                            "retry": retry,
                        }, ensure_ascii=False)
                        self.rt.redis.lpush(pending_key, item)

                    # 移到死信队列
                    if dlq:
                        dlq_key = f"archive:dlq:{nickname}"
                        for entry, retry in dlq:
                            member_str = json.dumps(
                                {"k": entry["k"], "c": entry["c"]}, ensure_ascii=False
                            )
                            item = json.dumps({
                                "seq": entry["seq"],
                                "member": member_str,
                                "retry": retry,
                            }, ensure_ascii=False)
                            self.rt.redis.lpush(dlq_key, item)
                        logger.error(
                            "[ArchiveDaemon] MySQL 不可用, %d 条超过 %d 次重试移到 DLQ: %s",
                            len(dlq), MAX_RETRY, exc,
                        )

                    if keep:
                        logger.warning(
                            "[ArchiveDaemon] MySQL 不可用, %d 条退回 pending (retry+1, 等下轮 tick): %s",
                            len(keep), exc,
                        )

                    # ✅ 关键: 本轮 MySQL 失败, break 出 while, 等下一轮 tick (ARCHIVE_INTERVAL_SEC 后)
                    # 这样 retry 才是"跨 tick 累加"的 —— 不会在一个 tick 里把 MAX_RETRY 用完
                    break

    # ------------------------------------------------------------------
    # 手动触发 (供测试脚本用)
    # ------------------------------------------------------------------
    def trigger_once(self) -> int:
        self._tick()
        return self._archive_count
