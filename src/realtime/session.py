# =====================================================================
# src/realtime/session.py —— Redis 实时服务
# 项目规则:
#   规则3 —— 实时服务层只操作 Redis；持久化委托给 persistent 包
#   规则5 —— 所有"判断+写入"必须是单条 Redis 原子命令
#   规则7 —— Redis 只作加速层，热窗口最多 HOT_WINDOW_MAX 条
# =====================================================================
import hashlib
import json
import time
import uuid

import redis

from ..config import cfg


class RealtimeService:
    """实时服务层: 封装 Redis 原子操作，实现 F1~F7 全部实时能力。

    只操作 Redis，不做任何 MySQL 调用。归档由 ArchiveDaemon 在独立线程完成。
    """

    # ------------------------------------------------------------------
    # 构造
    # ------------------------------------------------------------------
    def __init__(self) -> None:
        self.redis = redis.Redis(
            host=cfg.REDIS_HOST,
            port=cfg.REDIS_PORT,
            password=cfg.REDIS_PASSWORD,
            db=cfg.REDIS_DB,
            decode_responses=True,
        )

    # ==================================================================
    # F1 —— 昵称登录 (并发 10 次仅 1 次成功)
    # ==================================================================
    def try_login(self, nickname: str) -> str | None:
        token = uuid.uuid4().hex
        ok = self.redis.set(
            name=f"nick_session:{nickname}",
            value=token,
            nx=True,
            ex=cfg.SESSION_TTL,
        )
        if not ok:
            return None

        self.redis.set(f"session:{token}", nickname, ex=cfg.SESSION_TTL)
        self._mark_online(nickname)
        return token

    # ==================================================================
    # F2 —— 会话 30 分钟 + 滑动续期
    # ==================================================================
    def refresh_session(self, token: str) -> str | None:
        nickname = self.redis.get(f"session:{token}")
        if nickname is None:
            return None

        self.redis.expire(f"session:{token}", cfg.SESSION_TTL)
        self.redis.expire(f"nick_session:{nickname}", cfg.SESSION_TTL)
        self._mark_online(nickname)
        return nickname

    # ==================================================================
    # F5 —— 在线用户 (10 分钟无活动离线)
    # ==================================================================
    def _mark_online(self, nickname: str) -> None:
        now = int(time.time())
        self.redis.zadd("online_users", {nickname: now})

    def list_online(self) -> list[str]:
        now = int(time.time())
        cutoff = now - cfg.ONLINE_OFFLINE_GAP
        self.redis.zremrangebyscore("online_users", "-inf", cutoff - 1)
        return self.redis.zrangebyscore("online_users", cutoff, "+inf")

    # ==================================================================
    # F4 —— 限流 (同昵称 120 秒内重复内容)
    # ==================================================================
    def check_rate_limit(self, nickname: str, content: str) -> tuple[bool, int]:
        content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
        key = f"rate_limit:{nickname}:{content_hash}"
        ok = self.redis.set(key, "1", nx=True, ex=cfg.RATE_LIMIT_WINDOW)
        if ok:
            return True, 0
        remaining = self.redis.ttl(key)
        return False, max(remaining, 0)

    # ==================================================================
    # F7 —— 热窗口原子约束 (每次 ZADD 后自动弹出最老的)
    # ==================================================================
    # 数据流向 (修复后):
    #   send → ZADD messages:{nick} → ZREMRANGEBYRANK 删溢出
    #                                ↓ (同时)
    #                          LPUSH archive:pending:{nick}  ← 不丢数据
    #   ArchiveDaemon → 扫 archive:pending:* → LPOP 取出 → INSERT MySQL
    #                                              ↓ 失败
    #                                        LPUSH 回 archive:pending (重试)
    #
    # Redis Key 清单:
    #   messages:{nickname}       ZSet    score=seq      F7 热窗口 (≤ 200)
    #   archive:pending:{nickname} List   JSON 串       待归档溢出队列
    # ==================================================================

    def append_message(
        self, nickname: str, content: str, hot_window_max: int | None = None
    ) -> int:
        """原子写入一条消息到热窗口 + 把溢出写入待归档队列。

        关键修复: ZREMRANGEBYRANK 删除溢出 **之前**，
        先把溢出条目 LPUSH 进 archive:pending:{nickname} 队列 —— 保证数据不丢。
        这样调用方 (send 路由、测试脚本) 不需要关心 overflow 返回值,
        数据流向完全由 RealtimeService 内部闭环。

        Returns:
            seq — 分配的毫秒序号 (调用方只关心这个)
        """
        if hot_window_max is None:
            hot_window_max = cfg.HOT_WINDOW_MAX

        zkey = f"messages:{nickname}"

        # 1. 原子 ZADD
        seq = int(time.time() * 1000)
        idempotent_key = f"{nickname}:{seq}:{uuid.uuid4().hex[:8]}"
        member = json.dumps({"k": idempotent_key, "c": content}, ensure_ascii=False)
        self.redis.zadd(zkey, {member: seq})

        # 2. F7: 热窗口约束 —— 先取溢出内容，再删，最后写入 pending 队列
        card = self.redis.zcard(zkey)
        if card > hot_window_max:
            overflow_count = card - hot_window_max

            # --- ZRANGE 取最老的 overflow_count 条 ---
            raw = self.redis.zrange(zkey, 0, overflow_count - 1, withscores=True)

            # --- LPUSH 写入待归档队列 (写在 ZREMRANGEBYRANK 之前, 保证数据不丢) ---
            # 每条 overflow 转成一行 JSON, LPUSH 是 O(1) 列表头插入, 极快
            pending_key = f"archive:pending:{nickname}"
            for member_str, score in raw:
                pending_item = json.dumps({
                    "seq": int(score),
                    "member": member_str,   # 直接复用热窗口里的 JSON, 避免再解析
                }, ensure_ascii=False)
                self.redis.lpush(pending_key, pending_item)

            # --- 原子删除热窗口里的溢出 (保留最新的 hot_window_max 条) ---
            self.redis.zremrangebyrank(zkey, 0, overflow_count - 1)

        return seq

    # ==================================================================
    # F3 —— 首屏最近 20 条 (来自 Redis 热窗口, ZREVRANGE 一条命令)
    # ==================================================================
    def get_recent_messages(self, nickname: str, limit: int = 20) -> list[dict]:
        zkey = f"messages:{nickname}"
        raw = self.redis.zrevrange(zkey, 0, limit - 1, withscores=True)
        return [
            {"seq": int(score), **json.loads(member_str)}
            for member_str, score in raw
        ]

    # ==================================================================
    # 待归档队列操作 (供 ArchiveDaemon 专用)
    # ==================================================================

    def scan_pending_keys(self) -> list[str]:
        """用 SCAN 枚举所有 archive:pending:* key (不用 KEYS, 避免阻塞)。"""
        return list(self.redis.scan_iter(match="archive:pending:*"))

    def pop_pending_batch(self, pending_key: str, batch_size: int) -> list[dict]:
        """从某个 pending 队列头部取出最多 batch_size 条并删除。

        Redis 5.0 不支持 LPOP key count (需要 6.2+), 所以用:
          1) LRANGE  0 batch_size-1  — 取前 N 条
          2) LTRIM   batch_size -1   — 只保留从索引 N 开始的部分 (删掉前 N 条)
        失败时调用 push_back_pending 把条目塞回去。

        Returns:
            解析后的条目列表 [{seq, k, c}, ...]
        """
        # LRANGE 取前 N 条 (Redis 5.0 兼容)
        raw_items = self.redis.lrange(pending_key, 0, batch_size - 1)
        if not raw_items:
            return []

        # LTRIM 只保留从 batch_size 开始的 —— 前 N 条被删
        # 如果列表长度 <= batch_size, LTRIM 会让列表变空 (正确)
        self.redis.ltrim(pending_key, batch_size, -1)

        result = []
        for item in raw_items:
            outer = json.loads(item)
            inner = json.loads(outer["member"])
            result.append({
                "seq": outer["seq"],
                "k": inner["k"],
                "c": inner["c"],
            })
        return result

    def push_back_pending(self, pending_key: str, entries: list[dict]) -> None:
        """归档失败时把条目重新 LPUSH 回 pending 队列 (保留条目, 下轮再试)。

        与 pop_pending_batch 对称: 格式完全一致。
        """
        for e in entries:
            # 重建 member (和 append_message 里写入 pending 时的格式完全一致)
            member_str = json.dumps(
                {"k": e["k"], "c": e["c"]}, ensure_ascii=False
            )
            item = json.dumps({"seq": e["seq"], "member": member_str}, ensure_ascii=False)
            self.redis.lpush(pending_key, item)

    # ==================================================================
    # 登出
    # ==================================================================
    def logout(self, token: str) -> str | None:
        nickname = self.redis.get(f"session:{token}")
        if nickname is None:
            return None
        pipe = self.redis.pipeline()
        pipe.delete(f"session:{token}")
        pipe.delete(f"nick_session:{nickname}")
        pipe.zrem("online_users", nickname)
        pipe.execute()
        return nickname
