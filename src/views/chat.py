# =====================================================================
# src/views/chat.py —— 消息路由 (F3/F6 + send)
# 项目规则3: 视图层只调服务层，不直连 Redis / MySQL
# =====================================================================
from flask import Blueprint, jsonify, request

from ..config import cfg
from ..persistent import PersistentService
from ..realtime import RealtimeService

chat_bp = Blueprint("chat", __name__, url_prefix="/api")

realtime = RealtimeService()
persistent = PersistentService()


# ----------------------------------------------------------------------
# 统一认证: 从 Header 或 Query 取 token, 返回 nickname 或 None
# 写在这里而不是每个路由里重复 —— DRY 原则
# ----------------------------------------------------------------------
def _auth() -> str | None:
    token = request.headers.get("X-Token") or request.args.get("token")
    if not token:
        return None
    return realtime.refresh_session(token)


# ----------------------------------------------------------------------
# 发送消息 (F7: 热窗口原子约束已嵌入 realtime.append_message)
# ----------------------------------------------------------------------
@chat_bp.post("/send")
def send_message():
    nickname = _auth()
    if nickname is None:
        return jsonify({"ok": False, "msg": "未登录或会话已过期"}), 401

    data = request.get_json(silent=True) or {}
    content = (data.get("content") or "").strip()
    if not content:
        return jsonify({"ok": False, "msg": "消息内容不能为空"}), 400

    # F4: 限流检查 (单条 Redis SET NX EX 原子命令)
    allowed, remaining = realtime.check_rate_limit(nickname, content)
    if not allowed:
        return jsonify({
            "ok": False,
            "msg": f"120 秒内不能重复发送相同内容，请 {remaining} 秒后再试",
            "remaining": remaining,
        }), 429

    # RealtimeService.append_message 内部:
    #   1) ZADD 热窗口 —— 原子写入
    #   2) ZREMRANGEBYRANK —— F7 热窗口原子约束
    #   3) LPUSH archive:pending:{nickname} —— 把溢出写入待归档队列, 不丢数据
    #      (ArchiveDaemon 扫这个队列批量落 MySQL, 调用方不需要关心 overflow)
    seq = realtime.append_message(nickname, content)

    # 把溢出直接塞给 ArchiveDaemon? 不 —— 我们让守护线程定时扫
    # 这样主请求不被 MySQL 可用性阻塞 (规则7: Redis 是热, MySQL 是权威)
    # 如果这里想让归档更及时, 可以 archive_daemon.trigger_once() 但会增加耦合

    return jsonify({"ok": True, "msg": "发送成功", "seq": seq})


# ----------------------------------------------------------------------
# F3 —— 首屏最近 20 条 (来自 Redis 热窗口, 低延迟)
# ----------------------------------------------------------------------
@chat_bp.get("/messages/recent")
def recent_messages():
    nickname = _auth()
    if nickname is None:
        return jsonify({"ok": False, "msg": "未登录或会话已过期"}), 401

    # 规则3: 视图层调 RealtimeService, ZREVRANGE 一条命令取最新 20
    messages = realtime.get_recent_messages(nickname, limit=20)
    return jsonify({"ok": True, "messages": messages, "source": "redis_hot"})


# ----------------------------------------------------------------------
# F6 —— 历史分页 (来自 MySQL 持久层)
# ----------------------------------------------------------------------
@chat_bp.get("/messages/history")
def history_messages():
    nickname = _auth()
    if nickname is None:
        return jsonify({"ok": False, "msg": "未登录或会话已过期"}), 401

    # 分页参数: page 从 1 开始, 默认每页 cfg.HISTORY_PAGE_SIZE=20
    try:
        page = max(int(request.args.get("page", 1)), 1)
    except ValueError:
        return jsonify({"ok": False, "msg": "page 参数无效"}), 400

    page_size = cfg.HISTORY_PAGE_SIZE  # 固定 20, 不开放给前端避免被刷爆

    # 规则3: 视图层调 PersistentService, 不拼 SQL
    history = persistent.get_history_messages(nickname, page, page_size)
    total = persistent.count_history(nickname)

    return jsonify({
        "ok": True,
        "messages": history,
        "source": "mysql_persistent",
        "pagination": {
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": (total + page_size - 1) // page_size if total > 0 else 0,
        },
    })
