# 一致性策略

## 总览

```
┌─────────────────────────────────────────────────────────────────┐
│                    三层一致性防线                                 │
│                                                                 │
│  Layer 1 (应用层)                                              │
│    RealtimeService 所有"判断+写入"都是单条 Redis 原子命令 (规则5) │
│    SET NX EX / ZADD / ZREMRANGEBYRANK                          │
│                                                                 │
│  Layer 2 (数据库层)                                             │
│    MySQL UNIQUE KEY 兜底 (INSERT IGNORE / ON DUPLICATE KEY)     │
│    即使 Redis 原子性被突破 (极罕见), MySQL 唯一约束是最后屏障     │
│                                                                 │
│  Layer 3 (归档层)                                               │
│    ArchiveDaemon pending -> MySQL ON DUPE 幂等                   │
│    归档失败退回 pending, retry > 3 进 DLQ                       │
└─────────────────────────────────────────────────────────────────┘
```

---

## 为什么不能只用 Redis

### 1. 唯一性约束 —— Redis 没有 MySQL 的强保证

Redis 的 SET NX 只能保证单 key 的原子性。如果要做"昵称 + 序号"的联合唯一, 需要两个 SET NX 配合 Lua 脚本才能原子化——复杂且易错。MySQL 的 UNIQUE KEY (nickname, seq) 一条索引搞定。

### 2. 历史翻查 —— Redis 热窗口天然不够

Redis ZSet 的 messages:{nickname} 保持 <= 200 条 (规则 7)。F6 翻历史消息必须查 MySQL 的 message 表。如果全放 Redis, 每个用户的全部消息都在内存里——1000 用户 x 10000 条 x 2KB ≈ 20GB Redis, 成本无法接受。

### 3. 内存成本 —— Redis 是 RAM, MySQL 是磁盘

| 存储 | 成本 (1TB) | 可靠性 | 扩展性 |
|------|-----------|--------|--------|
| Redis | 20000+ (E5 内存) | 进程退出数据丢 | 靠集群分片, 复杂 |
| MySQL InnoDB | 500 (SSD) | Redo Log + Binlog 保证 | 原生支持, 成熟 |

**规则 7 的本质**: Redis 只作加速层, MySQL 是唯一权威持久层。热数据走 Redis (快), 冷数据走 MySQL (稳)。

### 4. 归档一致性 —— 必须用 MySQL 的 ON DUPLICATE

ArchiveDaemon 可能因为网络抖动对同一批消息归档两次。如果用 Redis ZSet 做归档存储:
- ZADD 重复 score 的 member 会被覆盖 (丢失原始 create_time!)
- 无法记录归档时间 / 审计日志

MySQL 的 INSERT ... ON DUPLICATE KEY UPDATE seq = VALUES(seq):
- 冲突时静默保留原值, 不覆盖 create_time
- 可以给审计表写一条 LOGIN / SEND_MSG 审计记录

---

## 清空 Redis 重建差异 0 (tests/02)

### 场景

1. FLUSH Redis
2. 发 250 条消息 (热窗口 200 + 溢出 50)
3. ArchiveDaemon 归档溢出到 MySQL
4. 对账: Redis 热窗口 200 + MySQL 历史 50 = 250 = 发送总量

### 为什么差异必须为 0

项目规则 7: MySQL 是唯一权威持久层。如果归档有任何一条丢失:
- tests/02 断言 redis_count + mysql_count == TOTAL_MSGS 会失败
- 说明 ArchiveDaemon 的 LPUSH/ZREMRANGEBYRANK/INSERT ON DUPE 某环节有 bug

### 测试输出 (2026-12-07 已通过)

```
=== 发送 250 条消息 (热窗口上限 200) ===
   Redis 热窗口: 200 条
   MySQL 归档:   50 条
   合计:          250 条 (预期 250)
✅ 对账通过: 差异 0, 热窗口 <= 200
```

---

## 归档失败重试与 DLQ

### 问题场景

MySQL 短暂不可用 (重启、磁盘满、网络抖动) 时:
- ArchiveDaemon LRANGE + LTRIM 取出 pending 批次
- INSERT MySQL -> OperationalError!

### 解决方案: retry + break + DLQ

```
tick 1 (MySQL 故障):
  pop_pending -> INSERT 失败
  retry = 0 + 1 = 1  (未超过 MAX_RETRY=3)
  LPUSH 回 archive:pending  (item 带 retry=1)
  break 出 while, 等 3 秒 (等 MySQL 恢复)

tick 2 (MySQL 故障):
  retry = 1 + 1 = 2
  LPUSH 回 pending
  break

tick 3 (MySQL 故障):
  retry = 2 + 1 = 3
  LPUSH 回 pending
  break

tick 4 (MySQL 恢复):
  pop_pending -> INSERT 成功!
  这批清了, pending 清空

极端: MySQL 宕超过 12 秒
tick 4 (MySQL 仍故障):
  retry = 3 + 1 = 4  (> MAX_RETRY=3)
  LPUSH archive:dlq:Alice  (死信队列!)
  LOG ERROR
```

### 为什么要 break 出 while

如果 MySQL 故障时不 break:
```
pop -> 失败 retry=1 -> LPUSH 回 pending -> 不 break -> 又 pop (刚 LPUSH 的又被取到!)
  -> 失败 retry=2 -> LPUSH -> 又 pop
    -> 失败 retry=3 -> LPUSH -> 又 pop
      -> 失败 retry=4 > 3 -> 全部推 DLQ!
```
同一个 tick 里 100% 会把 MAX_RETRY 用尽, 全部推到 DLQ, 等于没给 MySQL 恢复留窗口。

break 让 retry 跨 tick 累加, 给 MySQL ~9 秒的故障恢复时间。

---

## MySQL 降级 (tests/04)

### 场景

1. cfg.MYSQL_PORT = 33999 (模拟故障, 改端口不用管理员权限)
2. 发 230 条 -> Redis 正常 (规则 7 体现)
3. ArchiveDaemon 扫 -> 失败 -> 退回 pending
4. cfg.MYSQL_PORT = 3306 (恢复)
5. ArchiveDaemon 再扫 -> 成功
6. 对账 = 差异 0

### 测试输出 (2026-12-07 已通过)

```
=== 1. 模拟 MySQL 故障: cfg.MYSQL_PORT 从 3306 -> 33999 ===
   ✅ MySQL 连接失败 (端口 33999 未监听), 故障模拟成功

=== 2. 发送 230 条消息 (热窗口 200, 溢出 30) ===
   Redis 热窗口: 200 条
   archive:pending: 30 条
   ✅ Redis 完全正常 (规则7)

=== 3. ArchiveDaemon 扫过一轮后, pending 队列 = 30 条
   ✅ 归档失败后自动退回 pending, 数据没丢

=== 4. 恢复 cfg.MYSQL_PORT 回 3306
   ✅ MySQL 恢复连通

=== 5. ArchiveDaemon 再次扫
   pending 队列 = 0 条 (预期 0)

=== 6. 对账
   Redis 热窗口: 200 条
   MySQL 归档:   30 条
   合计:          230 条 (预期 230)
   ✅ 差异 0! 故障期间消息未丢失
   ✅ F7 热窗口约束仍满足: 200 <= 200
```

### 降级路径总结

| 组件 | MySQL 不可用时 | 恢复后 | 规则依据 |
|------|---------------|--------|---------|
| send API | 完全正常 (Redis 不受 MySQL 影响) | — | 规则 7 |
| 热窗口约束 | ZREMRANGEBYRANK 正常裁剪 <= 200 | — | 规则 7 |
| ArchiveDaemon | INSERT 失败 -> retry+1 -> 退回 pending | 下一轮 tick 重新 pop -> INSERT 成功 | 规则 5 + 3 |
| pending 队列 | 积压 (retry 跨 tick 累加) | MySQL 恢复后全部清空 | — |
| DLQ | 极端情况 (MySQL 宕 > 12 秒) | 人工处理 | — |
