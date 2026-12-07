# =====================================================================
# tests/04_mysql_outage_demo.py —— MySQL 不可用时的降级 + 数据恢复 (模拟版)
# 场景 (不用 net stop MySQL80, 改 cfg 端口模拟故障):
#   1. 把 cfg.MYSQL_PORT 临时指向未使用端口 33999 → MySQL 连接必然失败
#   2. 发消息 → Redis 热窗口正常写入 (不受 MySQL 影响, 规则7)
#   3. ArchiveDaemon 尝试归档 → MySQL 连接失败 → 自动退回 pending 队列
#   4. 恢复 cfg.MYSQL_PORT 回原值
#   5. ArchiveDaemon 重新扫描 → 把 pending 积压数据正常落库
#   6. 对账: Redis + MySQL 总量 == 发送总量 (差异 0)
#
# 为什么用改端口模拟?
#   - 不需要管理员权限 (net stop/start 需要)
#   - 不会真的停 MySQL, 不影响你开发环境
#   - 效果完全一样: pymysql 连接都会报 OperationalError
# =====================================================================
import sys
import time

sys.path.insert(0, r"d:\chatroom")
from src.archive import ArchiveDaemon
from src.config import cfg
from src.persistent import PersistentService
from src.realtime import RealtimeService

# 故意指向一个大概率没人用的未监听端口
FAKE_PORT = 33999


def _probe_mysql(pm: PersistentService) -> bool:
    """尝试 ping MySQL —— 能连上返回 True, 连不上返回 False。"""
    try:
        with pm._connect() as conn:
            conn.ping(reconnect=False)
        return True
    except Exception:
        return False


def main():
    # 保存 MySQL 原始端口, 测试结束前必须恢复 —— 否则会污染后续任何 MySQL 操作
    original_port = cfg.MYSQL_PORT
    print(f"原始 MYSQL_PORT = {original_port}")

    rt = RealtimeService()
    pm = PersistentService()

    # ---- 清理 ----
    rt.redis.flushdb()
    with pm._connect() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM message WHERE nickname = 'Charlie'")

    NICK = "Charlie"
    TOTAL = cfg.HOT_WINDOW_MAX + 30   # 230 条, 溢出 30 条
    overflow_count = TOTAL - cfg.HOT_WINDOW_MAX

    # ---- 0. 确认 MySQL 当前正常 ----
    print("\n=== 0. 确认 MySQL 当前正常 ===")
    assert _probe_mysql(pm), "MySQL 必须在正常端口下运行才能做故障模拟"
    print(f"   ✅ MySQL 在端口 {original_port} 运行中")

    # ---- 1. 模拟故障: 把 cfg.MYSQL_PORT 改到假端口 ----
    print(f"\n=== 1. 模拟 MySQL 故障: cfg.MYSQL_PORT 从 {original_port} → {FAKE_PORT} ===")
    cfg.MYSQL_PORT = FAKE_PORT

    # 重新建一个 PersistentService 让它读新端口 (旧的 pm 内部 _connect 方法每次读 cfg)
    # 其实 pm._connect() 每次都会重新读 cfg.MYSQL_PORT, 所以同一个 pm 实例就行
    assert not _probe_mysql(pm), "改端口后 MySQL 应该连不上"
    print(f"   ✅ MySQL 连接失败 (端口 {FAKE_PORT} 未监听), 故障模拟成功")

    # ---- 2. 发消息 (Redis 不受 MySQL 影响) ----
    print(f"\n=== 2. 发送 {TOTAL} 条消息 (热窗口 {cfg.HOT_WINDOW_MAX}, 溢出 {overflow_count}) ===")
    for i in range(TOTAL):
        rt.append_message(NICK, f"outage-{i:04d}")

    # 验证: Redis 热窗口必须正常 ≤ 200, 且 archive:pending 队列里应该有 overflow_count 条
    redis_hot = rt.redis.zcard(f"messages:{NICK}")
    pending_len = rt.redis.llen(f"archive:pending:{NICK}")
    print(f"   Redis 热窗口:      {redis_hot} 条 (必须 ≤ {cfg.HOT_WINDOW_MAX})")
    print(f"   archive:pending:   {pending_len} 条 (应该 ≈ {overflow_count})")
    assert redis_hot <= cfg.HOT_WINDOW_MAX, f"F7 约束失败! {redis_hot} > {cfg.HOT_WINDOW_MAX}"
    assert pending_len >= overflow_count - 5, f"pending 队列条目明显不够, 可能有些还没进入"
    print("   ✅ Redis 完全正常 (规则7: Redis 加速层不受 MySQL 故障影响)")

    # ---- 3. 启动归档守护线程 (MySQL 不可用 → 退回 pending) ----
    print("\n=== 3. 启动 ArchiveDaemon (MySQL 不可用, 观察退回 pending 的日志) ===")
    daemon = ArchiveDaemon(rt, pm)
    daemon.start()

    # 等它至少扫一次 (扫到 pending, 尝试落 MySQL 失败, 退回 pending)
    time.sleep(cfg.ARCHIVE_INTERVAL_SEC + 1)

    # 验证: pending 队列条目数不应该减少 (因为落 MySQL 失败, 都退回了)
    pending_after_fail = rt.redis.llen(f"archive:pending:{NICK}")
    print(f"   ArchiveDaemon 扫过一轮后, pending 队列 = {pending_after_fail} 条")
    # 注意: 我们设了 MAX_RETRY=3, 但第一次失败 retry=1 还不会进 DLQ
    # 所以 pending 应该还在那里
    assert pending_after_fail >= 1, "pending 队列为空, 不正常 —— 退回机制没工作?"
    print("   ✅ ArchiveDaemon 归档失败后自动退回 pending, 数据没丢")

    # ---- 4. 恢复 MySQL ----
    print(f"\n=== 4. 恢复 cfg.MYSQL_PORT 回 {original_port} ===")
    cfg.MYSQL_PORT = original_port
    assert _probe_mysql(pm), f"MySQL 应该在端口 {original_port} 恢复可连"
    print(f"   ✅ MySQL 恢复连通")

    # ---- 5. 等 ArchiveDaemon 把 pending 积压落 MySQL ----
    print("\n=== 5. ArchiveDaemon 再次扫 pending (MySQL 已恢复 → 落库成功) ===")
    # 手动触发一次, 比等定时器更可控
    daemon.trigger_once()
    time.sleep(0.5)

    # 验证: pending 队列应该清了
    pending_empty = rt.redis.llen(f"archive:pending:{NICK}")
    print(f"   再次扫描后, pending 队列 = {pending_empty} 条 (预期 0)")

    # ---- 6. 对账 ----
    redis_count = rt.redis.zcard(f"messages:{NICK}")
    mysql_count = pm.count_history(NICK)
    total_seen = redis_count + mysql_count

    print(f"\n=== 6. 对账 ===")
    print(f"   Redis 热窗口: {redis_count} 条 (≤ {cfg.HOT_WINDOW_MAX})")
    print(f"   MySQL 归档:   {mysql_count} 条 (≥ {overflow_count})")
    print(f"   合计:          {total_seen} 条 (预期 {TOTAL})")

    if total_seen == TOTAL:
        print(f"\n   ✅ 差异 0! 故障期间消息未丢失, 归档恢复成功!")
    else:
        print(f"\n   ❌ 差异 {TOTAL - total_seen} 条, 数据丢失!")

    # 热窗口约束再验一次
    if redis_count <= cfg.HOT_WINDOW_MAX:
        print(f"   ✅ F7 热窗口约束仍满足: {redis_count} ≤ {cfg.HOT_WINDOW_MAX}")

    daemon.stop()

    # ---- 7. 恢复 cfg.MYSQL_PORT (虽然我们已经恢复了, 保险起见) ----
    cfg.MYSQL_PORT = original_port
    print(f"\n=== 7. 收尾: MYSQL_PORT 确保恢复为 {original_port} ===")


if __name__ == "__main__":
    main()
