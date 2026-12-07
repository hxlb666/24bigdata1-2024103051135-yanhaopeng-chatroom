# =====================================================================
# tests/02_rebuild_and_reconcile.py —— 清空 Redis 后重建 + Redis/MySQL 对账
# 场景:
#   1. FLUSH Redis
#   2. 发送一批消息 (超过热窗口, 触发归档)
#   3. 等待归档守护线程把热窗口溢出搬到 MySQL
#   4. 对账: MySQL 归档数 + Redis 热窗口数 == 总共发送数
#   5. 差异必须为 0 (证明幂等归档无丢无重)
# =====================================================================
import sys
import time
import unittest

sys.path.insert(0, r"d:\chatroom")
from src.archive import ArchiveDaemon
from src.config import cfg
from src.persistent import PersistentService
from src.realtime import RealtimeService


class TestRebuildAndReconcile(unittest.TestCase):
    def setUp(self):
        self.rt = RealtimeService()
        self.pm = PersistentService()
        self.daemon = ArchiveDaemon(self.rt, self.pm)

    def test_rebuild_and_reconcile(self):
        # ---- 1. 清空 Redis ----
        self.rt.redis.flushdb()
        # 清 MySQL 里 Alice 的历史 (方便对账)
        with self.pm._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM message WHERE nickname = %s", ("Alice",))

        NICK = "Alice"
        TOTAL_MSGS = cfg.HOT_WINDOW_MAX + 50   # 250 条, 超过 200 热窗口, 溢出 50 条
        HOT_LIMIT = cfg.HOT_WINDOW_MAX

        print(f"=== 发送 {TOTAL_MSGS} 条消息 (热窗口上限 {HOT_LIMIT}) ===")

        # ---- 2. 发送 250 条消息 ----
        for i in range(TOTAL_MSGS):
            content = f"msg-{i:04d}-" + "X" * 20
            seq = self.rt.append_message(NICK, content)

        # ---- 3. 启动归档 + 等它跑完 ----
        self.daemon.start()
        # 等归档线程至少扫一次 (ARCHIVE_INTERVAL_SEC = 3s)
        time.sleep(cfg.ARCHIVE_INTERVAL_SEC + 1)
        # 手动触发一次确保不丢 (最后一次 ZADD 可能刚进热窗口还没被扫到)
        self.daemon.trigger_once()
        self.daemon.stop()

        # ---- 4. 对账 ----
        #   Redis 热窗口里应该有 <= HOT_LIMIT 条 (最后 200 条)
        #   MySQL 里应该有 >= (TOTAL_MSGS - HOT_LIMIT) 条 (前面 50 条)
        redis_count = self.rt.redis.zcard(f"messages:{NICK}")
        mysql_count = self.pm.count_history(NICK)
        total_seen = redis_count + mysql_count

        # 打印对账明细
        print(f"   Redis 热窗口: {redis_count} 条")
        print(f"   MySQL 归档:   {mysql_count} 条")
        print(f"   合计:          {total_seen} 条 (预期 {TOTAL_MSGS})")

        # ---- 5. 断言 ----
        # 关键断言: 总量必须等于发送量 (差异 0)
        self.assertEqual(
            total_seen, TOTAL_MSGS,
            f"对账差异 = {TOTAL_MSGS - total_seen}, 丢失或重复了 {abs(TOTAL_MSGS - total_seen)} 条"
        )
        # 热窗口不能超上限
        self.assertLessEqual(
            redis_count, HOT_LIMIT,
            f"热窗口 {redis_count} 条 > 上限 {HOT_LIMIT}, F7 约束未生效"
        )
        print(f"✅ 对账通过: 差异 0, 热窗口 ≤ {HOT_LIMIT}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
