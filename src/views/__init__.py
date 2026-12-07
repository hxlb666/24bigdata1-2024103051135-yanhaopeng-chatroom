# =====================================================================
# views 包 —— 视图层 (Flask Blueprint)
# 项目规则3: 视图层只调服务层，不直连 Redis/MySQL
# =====================================================================
from .auth import auth_bp
from .chat import chat_bp

__all__ = ["auth_bp", "chat_bp"]
