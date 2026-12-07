# =====================================================================
# src/config.py — 从环境变量读取配置
# 职责: 唯一职责是把 os.environ 里的值规整成一个 Config 对象，其他模块统一 import
# 不做任何业务逻辑，不连 Redis / MySQL
# =====================================================================
import os

# ---------------------------------------------------------------------
# 关键: 加载 .env 文件到 os.environ
# 项目规则6 要求口令不进仓库 —— .env 存真实凭据，.env.example 给模板
# load_dotenv() 必须在 os.getenv() 之前调用，否则 .env 里的值读不到
# override=False 表示: 如果操作系统已经设了同名环境变量 (比如 CI/CD)，
#                    .env 里的值不会覆盖它 —— 遵循"显式系统环境 > .env 文件"
# ---------------------------------------------------------------------
from dotenv import load_dotenv, find_dotenv

# find_dotenv() 自动向上查找 .env —— 无论从哪个工作目录启动都能找到
# load_dotenv() 把 .env 里的 KEY=VALUE 注入到 os.environ 里
load_dotenv(find_dotenv(), override=False)


class Config:
    # ---------- Flask ----------
    FLASK_APP = os.getenv("FLASK_APP", "app.py")
    FLASK_ENV = os.getenv("FLASK_ENV", "development")
    SECRET_KEY = os.getenv("FLASK_SECRET_KEY", "dev-secret-key-change-me")

    # ---------- MySQL 连接 ----------
    # persistent 层用 PyMySQL 读取这些值
    MYSQL_HOST = os.getenv("MYSQL_HOST", "127.0.0.1")
    MYSQL_PORT = int(os.getenv("MYSQL_PORT", "3306"))
    MYSQL_USER = os.getenv("MYSQL_USER", "root")
    MYSQL_PASSWORD = os.getenv("MYSQL_PASSWORD", "")
    MYSQL_DATABASE = os.getenv("MYSQL_DATABASE", "chatroom")
    MYSQL_CHARSET = os.getenv("MYSQL_CHARSET", "utf8mb4")

    # ---------- Redis 连接 ----------
    # realtime 层用 redis-py 读取这些值
    REDIS_HOST = os.getenv("REDIS_HOST", "127.0.0.1")
    REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))
    REDIS_PASSWORD = os.getenv("REDIS_PASSWORD") or None   # 空字符串 → None（redis-py 连接时会忽略）
    REDIS_DB = int(os.getenv("REDIS_DB", "0"))

    # ---------- 业务常量 ----------
    SESSION_TTL = 1800                    # F2: 会话 30 分钟
    ONLINE_OFFLINE_GAP = 600              # F5: 10 分钟无活动离线
    RATE_LIMIT_WINDOW = 120               # F4: 120 秒限流窗口
    NICKNAME_MIN = 1
    NICKNAME_MAX = 32

    # 项目规则7: 热窗口最多 200 条
    HOT_WINDOW_MAX = int(os.getenv("HOT_WINDOW_MAX", "200"))

    # F6: 历史分页每页 20 条
    HISTORY_PAGE_SIZE = 20

    # 归档守护线程参数
    ARCHIVE_INTERVAL_SEC = 3              # 每 3 秒扫一次 Redis 里的溢出消息
    ARCHIVE_BATCH_SIZE = 100              # 每批最多归档多少条，避免 MySQL 单 SQL 过大


# 单例: 整个进程共用一份配置
cfg = Config()
