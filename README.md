# Chatroom —— 分层单体 + Cache-Aside + 热冷分层 聊天系统

> Flask 2.x + Redis 5.0 + MySQL 8.0 实现的聊天后端。遵循 `.trae/rules/project_rules.md` 七条约束。

## 架构类型

| 维度 | 选型 | 规则依据 |
|------|------|---------|
| 整体架构 | 分层单体 (视图层 → 实时服务层 / 持久服务层) | 规则 3 |
| 缓存策略 | Cache-Aside (先查缓存, miss 查数据库回填) | 规则 3 + 7 |
| 冷热分层 | 热数据放 Redis 热窗口 (≤200条), 冷数据异步归档 MySQL | 规则 3 + 7 |
| 原子性保证 | Redis SET NX EX / ZADD / ZREMRANGEBYRANK / MySQL INSERT ... ON DUPLICATE KEY UPDATE | 规则 5 |

## 数据架构说明

```
┌──────────────────────┐          ┌─────────────────────────┐
│  Redis (加速层)       │          │  MySQL (唯一权威持久层)   │
│                      │          │                         │
│  messages:{nick}     │ 热窗口    │  account 表             │
│    ZSet, ≤200条      │ ←──────→ │  message 表             │
│  archive:pending:*  │ 待归档    │  audit_log 表           │
│    List              │          │                         │
│  session:{token}     │ 会话     │                         │
│  nick_session:{nick} │          │                         │
│  online_users        │ 在线列表 │                         │
│  rate_limit:*        │ 限流     │                         │
└──────────────────────┘          └─────────────────────────┘
```

**为什么 Redis 不能替代 MySQL？**

- 唯一性约束: Redis 没有 MySQL 那样基于 UNIQUE KEY 的强原子性唯一检查
- 历史翻查: Redis 热窗口只有 200 条, 翻历史必须回 MySQL
- 内存成本: 全部放 Redis 成本比磁盘高 100 倍以上

## 运行步骤 (Windows PowerShell)

```powershell
# 1. 进入项目
cd d:\chatroom

# 2. 虚拟环境激活 (PowerShell 默认禁止脚本, 先改一次策略)
Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Scope CurrentUser
.\.venv\Scripts\Activate.ps1

# 3. 安装依赖
pip install -r requirements.txt

# 4. 复制环境变量模板, 填入 MySQL/Redis 密码
Copy-Item .env.example .env
# 然后编辑 .env, 把 MYSQL_PASSWORD 改成你的真实密码

# 5. 初始化 MySQL
mysql -u root -p < sql/schema.sql

# 6. 修复 MySQL 表结构 (seq 字段 INT → BIGINT)
python sql/migrate_seq.py

# 7. 启动 Flask + 归档守护线程
python -m src
# 服务跑在 http://localhost:5000

# 8. 跑测试
python tests/01_concurrent_login.py           # 并发原子性
python tests/02_rebuild_and_reconcile.py       # 对账差异 0
python tests/03_latency_and_archive_timing.py # P95 延迟
python tests/04_mysql_outage_demo.py          # MySQL 故障降级
```

## Trae 使用说明

本项目在 `.trae/rules/project_rules.md` 中定义了七条约束, 所有 AI 生成代码都必须遵守:

| 规则 | 内容 | 代码体现 |
|------|------|---------|
| 规则 1 | 关键逻辑写中文注释, 答辩逐段解释 | 每个方法顶部的中文 docstring |
| 规则 2 | Python 3.12 / Flask 2.x / MySQL 8.0(utf8mb4/InnoDB) / Redis 5.0 | requirements.txt / sql/schema.sql |
| 规则 3 | 分层单体 + Cache-Aside + 热冷分层 | src/views/ → src/realtime/ + src/persistent/ |
| 规则 4 | 实时层只 Redis, 持久层只 MySQL | 两个 Service 类各自只 import 一个存储 |
| 规则 5 | 所有"判断+写入"单条 Redis 原子命令 | SET NX EX / ZADD / ZREMRANGEBYRANK / INSERT ON DUPE |
| 规则 6 | 口令不进仓库, .env + .gitignore 忽略 | .env.example / .gitignore / python-dotenv |
| 规则 7 | Redis 加速层, 热窗口 ≤ 200 条 | cfg.HOT_WINDOW_MAX = 200 / ZREMRANGEBYRANK 裁剪 |

## F1-F7 功能验收对照表

| 功能 | 需求 | 实现方法 | 验证测试 |
|------|------|---------|---------|
| **F1** 昵称登录 | 并发 10 次仅 1 次成功 | SET NX EX nick_session:{nick} | tests/01_concurrent_login.py |
| **F2** 会话 30 分钟 | 滑动续期 | EXPIRE session:{token} 每次 API 刷新 | 手动调 /api/login 后等 30 分钟 |
| **F3** 首屏最近 20 条 | 来自 Redis 热窗口, 低延迟 | ZREVRANGE messages:{nick} 0 19 | tests/02 Redis 热窗口计数 |
| **F4** 限流 | 120 秒内同内容拒绝, 提示剩余秒数 | SET NX EX rate_limit:{nick}:{hash} 120s | 连续发相同消息观察 429 |
| **F5** 在线用户 | 10 分钟无活动离线 | ZADD online_users 时间戳 / ZRANGEBYSCORE 过滤 | /api/online |
| **F6** 历史每页 20 条 | 来自 MySQL, 分页翻查 | LIMIT 20 OFFSET (page-1)*20 + idx_nickname_seq | /api/messages/history?page=1 |
| **F7** 热窗口约束 | 最多 200 条 | ZREMRANGEBYRANK 0 -(200+1) | tests/02 热窗口断言 |

## N1-N4 非功能验收对照表

| 指标 | 要求 | 验证 |
|------|------|------|
| **N1** 发送 P95 延迟 | < 10ms | tests/03_latency_and_archive_timing.py |
| **N2** 归档落地时延 | < 10s (3 秒 tick 间隔 + MySQL INSERT) | tests/03 Part 2 |
| **N3** Redis 重建差异 0 | FLUSH Redis 后归档不丢数据 | tests/02_rebuild_and_reconcile.py |
| **N4** MySQL 故障降级 | Redis 正常写入, 归档失败退回 pending | tests/04_mysql_outage_demo.py |
