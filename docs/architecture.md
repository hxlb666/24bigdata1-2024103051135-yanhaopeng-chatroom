# 架构图与数据流向

## 整体架构 (Mermaid C4)

```mermaid
flowchart LR
    subgraph "视图层 (Flask)"
        A1[POST /api/login]
        A2[POST /api/send]
        A3[GET /api/messages/recent]
        A4[GET /api/messages/history]
        A5[GET /api/online]
    end

    subgraph "实时服务层 (Redis)"
        B1[F1 登录 SET NX EX]
        B2[F4 限流 SET NX EX]
        B3[F7 热窗口 ZADD + ZREMRANGEBYRANK]
        B4[F5 在线 ZADD + ZRANGEBYSCORE]
    end

    subgraph "持久服务层 (MySQL)"
        C1[account 注册 INSERT IGNORE]
        C2[archive 归档 INSERT ON DUPE]
        C3[history 分页 SELECT LIMIT/OFFSET]
    end

    subgraph "归档守护线程 (异步)"
        D[ArchiveDaemon<br/>每3s扫 archive:pending:*]
    end

    A1 --> B1 --> C1
    A2 --> B2
    A2 --> B3 -->|LPUSH 溢出| P[pending 队列]
    A3 --> B3
    A4 --> C3
    A5 --> B4

    P -->|LRANGE+LTRIM| D
    D -->|INSERT ON DUPE| C2
```

**严格对应项目规则**:
- 规则 3: 三层分离, 视图层不直连存储
- 规则 5: B1/B2/B3 全是单条 Redis 原子命令
- 规则 7: 热窗口缓存 (B3) → 归档异步 (D) → MySQL 权威 (C2/C3)

## 六条核心数据流向

### 流向 1: 登录 (F1 + F2)

```
客户端 POST /api/login {nickname}
    │
    ▼
视图层: 校验 1-32 字符
    │
    ▼
RealtimeService.try_login("Alice")
    │ SET NX EX nick_session:Alice token 1800
    │ 一条命令: 判断 + 写入 + 设 TTL (规则 5)
    ▼
成功 → 写反索引 SET session:{token} Alice 1800
    │
    ▼
PersistentService.ensure_account("Alice")
    │ INSERT IGNORE INTO account ... (规则 5 MySQL 等价物)
    │ 唯一冲突静默跳过, 不报错
    ▼
返回 {token, nickname}
```

**原子性证据**: 10 线程并发 → 每轮只有 1 个 SET NX 成功 → 每轮恰好 1 胜 (tests/01)

---

### 流向 2: 发消息 (F4 + F7)

```
客户端 POST /api/send {content}
    │
    ▼
① refresh_session(token)  → 续期 + 标记在线
    │
    ▼
② check_rate_limit(nick, content)  → SET NX EX rate_limit:Alice:hash 120 (规则 5)
    │ 已存在 → 返回 (False, remaining)  → 429 前端倒计时
    │ 不存在 → (True, 0) → 继续
    ▼
③ append_message(nick, content)  → 原子闭环:
    │  ZADD messages:Alice {member_json} seq         ← 热窗口原子写入
    │  ZCARD → 若 > 200:
    │    ZRANGE 取溢出条目
    │    LPUSH archive:pending:Alice  ← 不丢数据!
    │    ZREMRANGEBYRANK 删溢出      ← F7 热窗口约束
    ▼
返回 {seq}  (调用方不关心 overflow)
```

---

### 流向 3: 读热消息 (F3)

```
客户端 GET /api/messages/recent
    │
    ▼
RealtimeService.get_recent_messages(nick, limit=20)
    │
    │ ZREVRANGE messages:{nick} 0 19 WITHSCORES
    │ 一条命令: 按分数倒序取最新 20 条
    │ 热窗口 ≤ 200 条, 全在 Redis 里 → 亚毫秒级
    ▼
返回 [{seq, k, c}, ...]  (source: redis_hot)
```

---

### 流向 4: 读历史消息 (F6)

```
客户端 GET /api/messages/history?page=2
    │
    ▼
PersistentService.get_history(nick, page=2, page_size=20)
    │
    │ SELECT seq, content, idempotent_key, create_time
    │ FROM message
    │ WHERE nickname = ?
    │ ORDER BY seq DESC
    │ LIMIT 20 OFFSET 20
    │
    │ 索引利用: idx_nickname_seq (nickname ASC, seq ASC)
    │ 最左前缀: 先筛选 nickname → 再按 seq DESC 反向取
    ▼
返回 [{seq, content, ...}, ...], pagination: {page, total, total_pages}
  (source: mysql_persistent)
```

---

### 流向 5: 在线与登出 (F5)

```
在线列表:
  ZADD  online_users {nick: now_ts}   ← 每次 API 调用都刷时间戳
  ZRANGEBYSCORE online_users (now-600) +inf  ← 10 分钟内有活动

登出:
  DEL session:{token}               ← Pipeline 原子删
  DEL nick_session:{nick}
  ZREM online_users nick
```

---

### 流向 6: 故障分支 (MySQL 不可用)

```
正常归档:
  archive:pending:Alice
    │ LRANGE 前 100 + LTRIM 删前 100
    ▼ INSERT INTO message ... ON DUPLICATE KEY UPDATE seq=VALUES(seq)
    │ MySQL 唯一键冲突 → 静默保留原值 (幂等)
    ▼ 归档成功, pending 清了

MySQL 不可用时:
  archive:pending:Alice
    │ LRANGE + LTRIM 取出
    ▼ INSERT MySQL → OperationalError!
    │ retry+1 重建 item JSON
    ▼ LPUSH 回 archive:pending:Alice
    │ break 出 while, 等下一轮 tick (3 秒后)
    │
    │ ─── MySQL 恢复 ───
    │
    │ 下一轮 tick: 再 pop → INSERT MySQL → 成功!
    ▼ 全部落库, pending 清了

重试耗尽 (> MAX_RETRY=3):
  LPUSH archive:dlq:Alice  ← 死信队列, 人工处理
```
