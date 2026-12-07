# =====================================================================
# tests/03_latency_and_archive_timing.py —— 发送 P95 延迟 + 归档落地时延
# 场景:
#   1. 直接调用 RealtimeService.append_message 发送 N 条, 测每条耗时 → 统计 P95
#   2. 测 ArchiveDaemon 从"ZADD 后被溢出"到"落 MySQL"的端到端时延
# =====================================================================
import statistics
import sys
import time

sys.path.insert(0, r"d:\chatroom")
from src.archive import ArchiveDaemon
from src.config import cfg
from src.persistent import PersistentService
from src.realtime import RealtimeService


def percentile(data: list[float], p: float) -> float:
    """简易百分位: p=95 → P95。"""
    if not data:
        return 0.0
    s = sorted(data)
    k = (len(s) - 1) * p / 100
    f = int(k)
    c = min(f + 1, len(s) - 1)
    return s[f] if f == c else s[f] * (c - k) + s[c] * (k - f)


def main():
    rt = RealtimeService()
    pm = PersistentService()

    # 清理
    rt.redis.flushdb()
    with pm._connect() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM message WHERE nickname = 'Bob'")

    NICK = "Bob"
    SEND_COUNT = 300

    # ==========================================
    # Part 1: 发送 P95 延迟
    # ==========================================
    print(f"=== Part 1: 发送 {SEND_COUNT} 条消息, 测 P95 延迟 ===")
    latencies_ms: list[float] = []

    for i in range(SEND_COUNT):
        content = f"latency-{i:04d}"
        t0 = time.perf_counter()
        rt.append_message(NICK, content)
        t1 = time.perf_counter()
        latencies_ms.append((t1 - t0) * 1000)  # 转为毫秒

    avg = statistics.mean(latencies_ms)
    p95 = percentile(latencies_ms, 95)
    p99 = percentile(latencies_ms, 99)
    mx = max(latencies_ms)
    print(f"   平均: {avg:.3f} ms")
    print(f"   P95:  {p95:.3f} ms  ← 核心指标")
    print(f"   P99:  {p99:.3f} ms")
    print(f"   最大: {mx:.3f} ms")

    # P95 < 10ms 就算合格 (Redis 本机延迟通常 < 1ms, append_message 只是 ZADD+ZREMRANGEBYRANK)
    ok = p95 < 10.0
    print(f"   {'✅ P95 < 10ms 合格' if ok else '⚠️ P95 偏高, 检查 Redis 连接'}")

    # ==========================================
    # Part 2: 归档落地时延 (ZADD → MySQL INSERT)
    # ==========================================
    print(f"\n=== Part 2: 测归档落地时延 ===")

    # 重启 daemon (清空内部归档计数, 方便单独测本轮)
    daemon = ArchiveDaemon(rt, pm)
    daemon.start()

    # 再发一批溢出消息 (热窗口已经是 Bob 的 200, 再发 60 条 → 溢出 60 条)
    before_send = time.perf_counter()
    for i in range(60):
        rt.append_message(NICK, f"archive-{i:04d}")

    # 轮询 MySQL 直到归档完成 (轮询比 sleep 更准确)
    expected_after = pm.count_history(NICK) + 60   # 预期 MySQL 新增 60 条
    t_poll_start = time.perf_counter()
    while time.perf_counter() - t_poll_start < 10:   # 最多等 10 秒
        if pm.count_history(NICK) >= expected_after:
            break
        time.sleep(0.05)   # 50ms 轮询

    archive_latency = (time.perf_counter() - before_send) * 1000
    daemon.stop()
    print(f"   归档落地时延: {archive_latency:.0f} ms")
    print(f"   MySQL 最终记录数: {pm.count_history(NICK)}")
    ok = archive_latency < 10000
    print(f"   {'✅ 归档在 10s 内完成' if ok else '⚠️ 归档偏慢, 检查 MySQL 负载'}")


if __name__ == "__main__":
    main()
