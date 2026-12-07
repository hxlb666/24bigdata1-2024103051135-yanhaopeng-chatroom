所有回答用中文，关键逻辑写中文注释，并逐段解释代码，方便我答辩讲解。
技术栈：Python 3.12、Flask 2.x、Jinja2、pymysql、redis-py、MySQL 8.0(utf8mb4/InnoDB)、Redis 5.0。
架构：分层单体 + Cache-Aside + 热冷分层。视图层不得直连 Redis/MySQL，必须经服务层；
实时服务层只操作 Redis，持久服务层只操作 MySQL，归档机制单独批量幂等落库。
所有"判断+写入"必须用单条 Redis 原子命令，禁止先读后写。
禁止把口令写进代码/仓库，用 .env + .env.example，.gitignore 忽略 .env。
Redis 只作加速层，MySQL 是唯一权威持久层；热窗口最多 200 条。
