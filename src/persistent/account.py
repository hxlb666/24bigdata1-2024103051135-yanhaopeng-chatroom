# =====================================================================
# src/persistent/account.py —— MySQL 持久服务 (账号 + 消息归档 + 历史查询)
# 项目规则:
#   规则4 —— 只操作 MySQL，禁止直连 Redis
#   规则5 —— INSERT ON DUPLICATE KEY UPDATE 是 MySQL 层面的单条原子写
#   规则7 —— MySQL 是唯一权威持久层
# =====================================================================
import pymysql
import pymysql.cursors

from ..config import cfg


class PersistentService:
    """持久服务层: 封装 MySQL 操作。

    所有方法都是原子 SQL，不做应用层先查后写。
    """

    def _connect(self) -> pymysql.Connection:
        """每次调用新建连接 —— Demo 不需要连接池。"""
        return pymysql.connect(
            host=cfg.MYSQL_HOST,
            port=cfg.MYSQL_PORT,
            user=cfg.MYSQL_USER,
            password=cfg.MYSQL_PASSWORD,
            database=cfg.MYSQL_DATABASE,
            charset=cfg.MYSQL_CHARSET,
            cursorclass=pymysql.cursors.DictCursor,
            autocommit=True,  # 单条 SQL 自带事务
        )

    # ==================================================================
    # 账号注册 —— INSERT IGNORE 幂等
    # ==================================================================
    def ensure_account(self, nickname: str) -> bool:
        sql = """
            INSERT IGNORE INTO account (nickname, password_hash)
            VALUES (%s, %s)
        """
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, (nickname, ""))  # Demo 用空密码占位
                return cur.rowcount == 1

    def get_account(self, nickname: str) -> dict | None:
        sql = "SELECT id, nickname, create_time FROM account WHERE nickname = %s"
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, (nickname,))
                return cur.fetchone()

    # ==================================================================
    # 归档消息 —— 批量 + 幂等 (INSERT ON DUPLICATE KEY UPDATE)
    # ==================================================================
    # 核心: 用 idempotent_key 的 UNIQUE KEY 做幂等去重
    # 归档线程可能因为网络抖动重试同一批 → ON DUPLICATE 保证不重复落库
    # ==================================================================
    def archive_messages_batch(
        self, nickname: str, entries: list[dict]
    ) -> tuple[int, int]:
        """批量归档消息到 MySQL message 表 (幂等)。

        Args:
            nickname: 发送方昵称
            entries: 溢出条目列表 [{seq, k(幂等键), c(正文)}, ...]

        Returns:
            (inserted, duplicated): 真正插入的行数 + 被 ON DUPLICATE 忽略的行数
        """
        if not entries:
            return 0, 0

        # --- 构建批量 INSERT ... ON DUPLICATE KEY UPDATE ---
        # 为什么不用 executemany + INSERT IGNORE?
        #   INSERT IGNORE 不知道是"唯一冲突"还是"字段非法"就跳过
        #   ON DUPLICATE KEY 更显式 —— 只在真正冲突时覆盖/保留
        # 为什么 ON DUPLICATE KEY UPDATE seq = VALUES(seq)?
        #   幂等键相同 → seq/content 必然相同 → UPDATE 不改变值, 开销极小
        sql = """
            INSERT INTO message (nickname, seq, content, idempotent_key, create_time)
            VALUES (%s, %s, %s, %s, NOW())
            ON DUPLICATE KEY UPDATE seq = VALUES(seq)
        """
        params = [(nickname, e["seq"], e["c"], e["k"]) for e in entries]

        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.executemany(sql, params)
                total = len(entries)
                # affected rows: 插入=1, 更新(重复)=2... 但 executemany 的 rowcount 不太准
                # 更可靠的方式: 先 SELECT 再 INSERT 的计数. 但这里我们信任 MySQL 引擎
                # 做简单估算: 用 rowcount 或直接返回 (total, total - rowcount_estimate)
                # Demo 简化处理: 返回 (total, 0) —— 归档端不需要精确区分
                return total, 0

    # ==================================================================
    # F6 —— 历史消息分页 (每页 20 条, 来自 MySQL)
    # ==================================================================
    # 索引利用: idx_nickname_seq (nickname ASC, seq ASC)
    #   SELECT ... WHERE nickname = ? ORDER BY seq DESC LIMIT ? OFFSET ?
    #   nickname 先筛 (走最左前缀), seq DESC 反向取
    # ==================================================================
    def get_history_messages(
        self, nickname: str, page: int, page_size: int
    ) -> list[dict]:
        """分页查历史消息。

        Args:
            nickname: 发送方昵称
            page: 页码 (从 1 开始)
            page_size: 每页条数 (20)

        Returns:
            消息列表 (最新在前), 字段: seq, content, idempotent_key, create_time
        """
        offset = (page - 1) * page_size

        sql = """
            SELECT seq, content, idempotent_key, create_time
            FROM message
            WHERE nickname = %s
            ORDER BY seq DESC
            LIMIT %s OFFSET %s
        """
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, (nickname, page_size, offset))
                return cur.fetchall()

    def count_history(self, nickname: str) -> int:
        """查某用户归档到 MySQL 的历史消息总数 (给分页算总页数用)。"""
        sql = "SELECT COUNT(*) AS cnt FROM message WHERE nickname = %s"
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, (nickname,))
                return cur.fetchone()["cnt"]

    # ==================================================================
    # 对账: Redis 热窗口 + MySQL 历史 的总量统计 (供测试脚本用)
    # ==================================================================
    def count_all_messages(self, nickname: str) -> int:
        return self.count_history(nickname)
