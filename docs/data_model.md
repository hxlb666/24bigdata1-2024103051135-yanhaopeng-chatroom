# 数据模型

## MySQL 三张表

### account —— 账号表

| 字段 | 类型 | 说明 |
|------|------|------|
| id | BIGINT UNSIGNED AUTO_INCREMENT | 主键 |
| nickname | VARCHAR(32) NOT NULL | 昵称 (业务标识) |
| password_hash | VARCHAR(128) NOT NULL | 密码哈希 (bcrypt/argon2) |
| create_time | DATETIME DEFAULT CURRENT_TIMESTAMP | 创建时间 |
| update_time | DATETIME ON UPDATE CURRENT_TIMESTAMP | 自动刷新 |

**索引**:
| 索引名 | 字段 | 类型 | 用途 |
|--------|------|------|------|
| PRIMARY KEY | id | 主键 | — |
| uk_nickname | nickname | UNIQUE | F1 昵称唯一约束, 注册最后一道防线 |

**DDL**: sql/schema.sql

---

### message —— 消息表

| 字段 | 类型 | 说明 |
|------|------|------|
| id | BIGINT UNSIGNED AUTO_INCREMENT | 主键 |
| nickname | VARCHAR(32) NOT NULL | 发送方 (冗余, 反范式化换查询性能) |
| seq | BIGINT UNSIGNED NOT NULL | 毫秒时间戳序号 (13 位) |
| content | TEXT NOT NULL | 消息正文 (UTF8MB4 支持 Emoji) |
| idempotent_key | VARCHAR(64) NOT NULL | 幂等键 (nick:seq:uuid) |
| create_time | DATETIME DEFAULT CURRENT_TIMESTAMP | 落库时间 |

**索引**:
| 索引名 | 字段 | 类型 | 用途 |
|--------|------|------|------|
| PRIMARY KEY | id | 主键 | — |
| uk_idempotent_key | idempotent_key | UNIQUE | 归档幂等去重, 重试不重复 |
| idx_create_time | create_time | 普通 | 归档任务按时间范围扫描 |
| idx_nickname_seq | nickname, seq | 复合 | F6 历史分页, 最左前缀先筛人再排序 |
| idx_nickname | nickname | 普通 | 某人全部消息简单查询 |

**DDL**: sql/schema.sql

---

### audit_log —— 审计日志表

| 字段 | 类型 | 说明 |
|------|------|------|
| id | BIGINT UNSIGNED AUTO_INCREMENT | 主键 |
| nickname | VARCHAR(32) NOT NULL | 操作用户 |
| action | VARCHAR(32) NOT NULL | LOGIN / LOGOUT / SEND_MSG / ... |
| detail | JSON NULL | 结构化详情 {ip, device, ...} |
| create_time | DATETIME DEFAULT CURRENT_TIMESTAMP | 审计时间 |

**索引**:
| 索引名 | 字段 | 类型 | 用途 |
|--------|------|------|------|
| PRIMARY KEY | id | 主键 | — |
| idx_nickname_time | nickname, create_time | 复合 | "某人某时间段的操作" 查询 |

**DDL**: sql/schema.sql

---

## Redis 六类 Key

| Key Pattern | 类型 | 值 | TTL | 能否重建 | 用途 |
|-------------|------|-----|-----|---------|------|
| messages:{nickname} | ZSet | score=seq<br>member=JSON | 无 (ZREMRANGEBYRANK 裁剪) | 是 — 从 MySQL 归档恢复 | F7 热窗口, <= 200 条 |
| archive:pending:{nickname} | List | JSON item 字符串 | 无 (归档线程清空) | 是 — send 时自动 LPUSH | 待归档溢出队列 |
| session:{token} | String | nickname | 1800s | 是 — 重新登录 | token -> nickname 索引 |
| nick_session:{nickname} | String | token | 1800s | 是 — SET NX 覆盖 | nickname -> token 索引 |
| online_users | ZSet | score=now_ts<br>member=nickname | 无 (ZRANGEBYSCORE 过滤) | 是 — 下次活动自动加回 | F5 在线列表 |
| rate_limit:{nick}:{hash} | String | "1" | 120s (RATE_LIMIT_WINDOW) | 是 — 等过期 | F4 限流哨兵 |

**补充 (测试/运维)**:
| Key Pattern | 类型 | 用途 |
|-------------|------|------|
| archive:dlq:{nickname} | List | 归档失败超过 MAX_RETRY 的死信队列 |

---

## 归档数据结构详解

messages:{nickname} 的 member JSON:
```json
{"k": "Alice:1704067200000:abc12345", "c": "Hello world 🎉"}
```

archive:pending:{nickname} 的 item JSON (外层包裹, 可带 retry):
```json
{"seq": 1704067200000, "member": "{\"k\":\"Alice:1704067200000:abc12345\",\"c\":\"Hello world 🎉\"}", "retry": 1}
```

为什么两层 JSON: member 直接复用热窗口里的序列化格式, 归档时不用再反序列化 + 序列化。
