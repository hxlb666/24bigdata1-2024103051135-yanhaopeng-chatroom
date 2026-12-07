"""一次性修复脚本: 把 MySQL message 表的 seq 从 INT UNSIGNED 改为 BIGINT UNSIGNED。
schema.sql 已更新, 但之前建过的表需要 ALTER。运行一次即可。"""
import sys
sys.path.insert(0, r"d:\chatroom")
from src.config import cfg
import pymysql

with pymysql.connect(
    host=cfg.MYSQL_HOST, port=cfg.MYSQL_PORT,
    user=cfg.MYSQL_USER, password=cfg.MYSQL_PASSWORD,
    database=cfg.MYSQL_DATABASE, charset=cfg.MYSQL_CHARSET,
    autocommit=True,
) as conn:
    with conn.cursor() as cur:
        cur.execute("ALTER TABLE message MODIFY COLUMN seq BIGINT UNSIGNED NOT NULL")
        print("✅ message.seq 已改为 BIGINT UNSIGNED")
        cur.execute("DESCRIBE message")
        for row in cur.fetchall():
            print(f"   {row['Field']:20s} {row['Type']}")
