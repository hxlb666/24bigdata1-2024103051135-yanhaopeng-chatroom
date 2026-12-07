-- =====================================================================
-- 聊天系统数据库初始化脚本
-- 技术栈: MySQL 8.0 / InnoDB / utf8mb4
-- 用法: mysql -u root -p < sql/schema.sql
-- 注意: 脚本使用 CREATE TABLE IF NOT EXISTS，可重复执行、不会破坏既有数据
-- =====================================================================

-- ---------- 第一步: 创建数据库 ----------
-- utf8mb4 支持完整 Unicode，包括 Emoji 和生僻字；mb4_unicode_ci 做大小写不敏感比较
CREATE DATABASE IF NOT EXISTS chatroom
    DEFAULT CHARACTER SET utf8mb4
    DEFAULT COLLATE utf8mb4_unicode_ci;

USE chatroom;

-- ---------- 第二步: 账号表 account ----------
-- 需求约束: 昵称唯一
-- 设计说明:
--   1) nickname 是业务唯一标识（同时建 UNIQUE 约束 + 业务层校验），避免重复注册
--   2) password_hash 存 bcrypt/argon2 哈希值，永远不存明文（符合 .gitignore 里 .env 忽略口令的整体安全策略）
--   3) create_time / update_time 统一命名规范，后续 Python 实体直接映射 createTime / updateTime
--   4) update_time 用 ON UPDATE CURRENT_TIMESTAMP 自动刷新，不用应用层手动维护
CREATE TABLE IF NOT EXISTS account (
    id            BIGINT UNSIGNED  NOT NULL AUTO_INCREMENT COMMENT '主键，雪花号或自增均可，这里用自增保持简单',
    nickname      VARCHAR(32)      NOT NULL                COMMENT '昵称，业务唯一标识，不允许修改(注册即定)',
    password_hash VARCHAR(128)     NOT NULL                COMMENT '密码哈希(bcrypt 60位/argon2 128位都放得下)，永远不存明文',
    create_time   DATETIME         NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    update_time   DATETIME         NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',

    PRIMARY KEY (id),
    UNIQUE KEY uk_nickname (nickname)   -- ⚠️ 昵称唯一约束: 注册时数据库层面强制去重，防止并发下重复
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='账号表';


-- ---------- 第三步: 消息表 message ----------
-- 需求约束:
--   1) 幂等键唯一 (idempotent_key)
--   2) 时间索引 (create_time)
--   3) 昵称+序号复合索引 (nickname, seq)
-- 设计说明:
--   1) idempotent_key 是客户端传来的请求唯一标识(UUID/雪花号)，在重试场景下防止重复落库
--      应用层用 INSERT ... ON DUPLICATE KEY UPDATE 实现幂等写(规则5: 单条命令)
--   2) seq 是同一昵称内消息的递增序号(类似聊天室的"发言第几条")，用 nickname+seq 做复合索引
--      可以高效查到"某人的第 N 到第 M 条消息"——这是分页拉取聊天记录的典型查询模式
--   3) create_time 单列索引支撑"按时间范围拉取"(热窗口滚动、归档任务按时间批量处理)
--   4) content 用 TEXT 而非 VARCHAR，因为消息长度不可控(长文贴)；utf8mb4 保证 Emoji 不丢失
CREATE TABLE IF NOT EXISTS message (
    id              BIGINT UNSIGNED  NOT NULL AUTO_INCREMENT COMMENT '主键',
    nickname        VARCHAR(32)      NOT NULL                COMMENT '发送方昵称，冗余存储而非外键——避免 JOIN，提升查询性能',
    seq             BIGINT UNSIGNED  NOT NULL                COMMENT '同一昵称内的消息递增序号(毫秒时间戳, 13位)，用于有序分页',
    content         TEXT             NOT NULL                COMMENT '消息正文，TEXT 可存 64KB，够用；Emoji 由 utf8mb4 支持',
    idempotent_key  VARCHAR(64)      NOT NULL                COMMENT '客户端生成的幂等键(UUID/雪花号)，重试时用它判重',
    create_time     DATETIME         NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '落库时间',

    PRIMARY KEY (id),
    UNIQUE KEY uk_idempotent_key (idempotent_key),    -- ⚠️ 幂等键唯一: 重试/重复提交只落一次库
    INDEX idx_create_time (create_time),              -- ⚠️ 时间索引: 支撑归档任务按时间范围扫描
    INDEX idx_nickname_seq (nickname, seq),           -- ⚠️ 昵称+序号复合索引: 支撑"某人第 N 条以后的消息"分页查询
    INDEX idx_nickname (nickname)                     -- 单列昵称索引: 支撑"某人全部消息"的简单查询
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='消息表';


-- ---------- 第四步: 审计表 audit_log ----------
-- 需求约束: 昵称+时间复合索引
-- 设计说明:
--   1) 审计表只追加(INSERT ONLY)、不更新、不删除——所以没有 update_time 字段，节省无谓的写入
--   2) action 用 VARCHAR(32) 而非 TINYINT 枚举，因为审计动作种类会随业务演进增加，字符串可读性好、弹性大
--   3) detail 用 JSON 类型存结构化详情(IP、设备、旧值→新值等)，MySQL 8.0 原生支持 JSON 查询函数(JSON_EXTRACT)
--   4) idx_nickname_time 复合索引: 支撑"查某人最近一周的操作记录"这种典型运维查询
--      索引顺序是 nickname 在前(先筛人)、create_time 在后(再按时间排序/范围)，符合最左前缀原则
--   5) 审计表与消息表解耦: 消息落 Redis→归档 MySQL，审计直接写 MySQL(规则3的"归档机制单独批量幂等落库"在审计场景下简化为同步单条写)
CREATE TABLE IF NOT EXISTS audit_log (
    id          BIGINT UNSIGNED  NOT NULL AUTO_INCREMENT COMMENT '主键',
    nickname    VARCHAR(32)      NOT NULL                COMMENT '操作用户昵称',
    action      VARCHAR(32)      NOT NULL                COMMENT '审计动作: LOGIN / LOGOUT / SEND_MSG / DELETE_MSG 等',
    detail      JSON             NULL                    COMMENT '结构化详情: {ip, device, old_value, new_value, ...}',
    create_time DATETIME         NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '审计时间',

    PRIMARY KEY (id),
    INDEX idx_nickname_time (nickname, create_time)   -- ⚠️ 昵称+时间复合索引: 支撑"查某人某时间段的操作"
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='审计日志表';
