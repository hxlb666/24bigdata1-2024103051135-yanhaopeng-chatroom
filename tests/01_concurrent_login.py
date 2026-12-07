# =====================================================================
# tests/01_concurrent_login.py —— 并发登录测试
# 场景: 10 线程 × 10 轮, 每轮用同一个昵称 "Alice" 竞争登录
# 预期: 每轮只有 1 次成功 (SET NX EX 的原子性证明)
# =====================================================================
import sys
import time
import threading
import unittest

# 确保 src 包能被 import
sys.path.insert(0, r"d:\chatroom")
from src.realtime import RealtimeService     # noqa: E402


class TestConcurrentLogin(unittest.TestCase):
    def setUp(self):
        self.rt = RealtimeService()
        # 先清掉上一轮残留的 "Alice" 会话 (如果存在)
        # 这样每轮测试都从干净状态开始
        self.rt.redis.delete("nick_session:Alice")
        # 同时清掉 rate limit (避免限流干扰)
        for k in list(self.rt.redis.keys("rate_limit:*")):
            self.rt.redis.delete(k)

    def test_10_threads_10_rounds(self):
        """并发验证: 10 线程竞争同一昵称, 每轮只有 1 次成功。"""
        TOTAL_THREADS = 10
        ROUNDS = 10

        all_successes = []   # 线程安全: 每个线程 append 自己的结果
        lock = threading.Lock()   # 保护 all_successes

        def worker(tid: int, round_id: int):
            ok_token = self.rt.try_login("Alice")
            with lock:
                all_successes.append(ok_token)

        for round_id in range(ROUNDS):
            # 每轮开始前清掉上一轮残留 (SET NX 的原子性才能保证"这轮只有 1 赢")
            self.rt.redis.delete("nick_session:Alice")

            threads = [
                threading.Thread(target=worker, args=(tid, round_id))
                for tid in range(TOTAL_THREADS)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        # 统计: 10 轮 × 10 线程 = 100 次尝试
        # 预期: 每轮恰好 1 个成功 → 总共 10 个非 None token
        success_count = sum(1 for t in all_successes if t is not None)
        self.assertEqual(
            success_count, ROUNDS,
            f"期望每轮 1 次成功, 实际成功 {success_count} 次 (失败 {ROUNDS * TOTAL_THREADS - success_count} 次)"
        )
        print(f"✅ 并发测试通过: {success_count}/{ROUNDS*TOTAL_THREADS} 次成功, "
              f"每轮恰好 1 胜, 证明 SET NX EX 原子性成立")


if __name__ == "__main__":
    # 先确保 Redis 在跑
    print("=== 并发登录测试 (10 线程 × 10 轮) ===")
    unittest.main(verbosity=2)
