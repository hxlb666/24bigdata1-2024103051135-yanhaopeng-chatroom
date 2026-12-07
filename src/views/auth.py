# =====================================================================
# src/views/auth.py —— 登录 API
# 项目规则3: 视图层只调服务层，不直连 Redis / MySQL
# 项目规则5: 所有"判断+写入"由服务层的单条 Redis 原子命令完成
# =====================================================================
from flask import Blueprint, jsonify, request

from ..config import cfg
from ..persistent import PersistentService
from ..realtime import RealtimeService

auth_bp = Blueprint("auth", __name__, url_prefix="/api")

# 服务实例 —— 视图层只依赖抽象接口 (两个 Service 类)
realtime = RealtimeService()
persistent = PersistentService()


# ----------------------------------------------------------------------
# F1 + F2 合并: 昵称登录
# ----------------------------------------------------------------------
# 并发 10 次同昵称 → RealtimeService.try_login 里 SET NX EX 只有 1 次成功
# 剩下 9 次 SET 返回 None → 返回 "昵称已被占用"
# ----------------------------------------------------------------------
@auth_bp.post("/login")
def login():
    data = request.get_json(silent=True) or {}
    nickname = (data.get("nickname") or "").strip()

    # ---- 视图层校验 (不是业务校验，是接口入参的合法性) ----
    if not nickname:
        return jsonify({"ok": False, "msg": "昵称不能为空"}), 400

    if len(nickname) < cfg.NICKNAME_MIN or len(nickname) > cfg.NICKNAME_MAX:
        return jsonify(
            {"ok": False, "msg": f"昵称长度 {cfg.NICKNAME_MIN}-{cfg.NICKNAME_MAX} 个字符"}
        ), 400

    # ---- 第一步: Redis 原子竞争 ----
    # SET NX EX 一条命令同时完成"判断+写入" —— 并发安全
    token = realtime.try_login(nickname)
    if token is None:
        return jsonify({"ok": False, "msg": "昵称已被占用，请换一个"}), 409

    # ---- 第二步: MySQL 幂等落库 ----
    # INSERT IGNORE —— 即使 10 并发，MySQL 唯一约束也只让 1 次真的写入
    # 如果 Redis SETNX 成功了但 MySQL 写入失败(极罕见，比如 MySQL 挂了)，
    # 这个 Redis key 会在 SESSION_TTL 后自动过期，不会造成永久"幽灵登录"
    persistent.ensure_account(nickname)

    return jsonify({
        "ok": True,
        "token": token,
        "nickname": nickname,
        "session_ttl": cfg.SESSION_TTL,
    })


# ----------------------------------------------------------------------
# F5: 列出在线用户
# ----------------------------------------------------------------------
@auth_bp.get("/online")
def list_online():
    # 认证: 必须带 token (由前端在 Header 或 Query 里传)
    token = request.headers.get("X-Token") or request.args.get("token")
    if not token or realtime.refresh_session(token) is None:
        return jsonify({"ok": False, "msg": "未登录或会话已过期"}), 401

    online_list = realtime.list_online()
    return jsonify({
        "ok": True,
        "online": online_list,
        "count": len(online_list),
    })


# ----------------------------------------------------------------------
# 登出
# ----------------------------------------------------------------------
@auth_bp.post("/logout")
def logout():
    token = request.headers.get("X-Token") or request.args.get("token")
    if not token:
        return jsonify({"ok": False, "msg": "未登录"}), 401

    nickname = realtime.logout(token)
    if nickname is None:
        return jsonify({"ok": False, "msg": "会话已过期"}), 401

    return jsonify({"ok": True, "msg": f"{nickname} 已登出"})
