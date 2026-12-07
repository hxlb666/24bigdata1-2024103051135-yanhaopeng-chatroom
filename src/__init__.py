# =====================================================================
# src/__init__.py —— Flask 应用工厂
# 职责: 组装配置 + 注册蓝图 + 启动归档守护线程 + 返回 app 实例
# =====================================================================
from flask import Flask

from .archive import ArchiveDaemon
from .config import cfg
from .persistent import PersistentService
from .realtime import RealtimeService
from .views import auth_bp, chat_bp

# ------------------------------------------------------------------
# 全局服务单例 —— Flask app 进程内共用
# 按项目规则3, 这些实例只在服务层和视图层之间传递
# ------------------------------------------------------------------
realtime = RealtimeService()
persistent = PersistentService()
archive_daemon = ArchiveDaemon(realtime=realtime, persistent=persistent)


def create_app() -> Flask:
    app = Flask(__name__)
    app.config["SECRET_KEY"] = cfg.SECRET_KEY

    # 注册蓝图 (auth_bp 和 chat_bp 的 url_prefix 都是 /api, 需要冲突吗?
    # Flask 允许多个蓝图挂同 prefix, 只要 route path 不重复就行 —— 我们的 auth 和 chat route 不冲突)
    app.register_blueprint(auth_bp)
    app.register_blueprint(chat_bp)

    # 启动归档守护线程 (daemon=True, Flask 进程退出时自动 kill)
    archive_daemon.start()

    # 进程退出时优雅停止 (Flask 收到 SIGTERM/SIGINT 时会触发)
    import atexit
    atexit.register(archive_daemon.stop)

    return app


if __name__ == "__main__":
    app = create_app()
    app.run(debug=True, port=5000)
