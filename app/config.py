"""运行配置（全部可用环境变量覆盖，便于 Docker Compose 与自测）。"""

from __future__ import annotations

import os
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _bool(name: str, default: bool = False) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


# SQLite 数据库文件路径（容器内挂载卷 /data/dome.db）
DB_PATH: str = os.environ.get("DOME_DB_PATH", str(_REPO_ROOT / "data" / "dome.db"))

# 允许 POST /api/admin/reset 清空全场数据（演示与自测用；生产可关闭）
ENABLE_RESET: bool = _bool("DOME_ENABLE_RESET", False)

# 首次启动且库为空时，载入「环形接缝 + 领单后更正被退回」演示场景
SEED_DEMO: bool = _bool("DOME_SEED_DEMO", False)

# 首次启动且库为空时，载入「12 台环形接缝 + 全部完工工单 + 临时调暗实测」
# 的联动核查演示场景（/docs 上直接 POST /api/linkage-checks 即可对比两控台）
SEED_LINKAGE_DEMO: bool = _bool("DOME_SEED_LINKAGE_DEMO", False)

# 后台更正重算的人为延时（秒），仅用于验证「领单/完工不等待更正算完」
RECOMPUTE_DELAY_SECONDS: float = float(os.environ.get("DOME_RECOMPUTE_DELAY_SECONDS", "0") or "0")

# 投影机录入上限
MAX_PROJECTORS: int = 32

# 联动核查：单次核查中最多需要回档的机位台数（现场约定）
LINKAGE_RESTORE_LIMIT: int = int(os.environ.get("DOME_LINKAGE_RESTORE_LIMIT", "12") or "12")

# 两种控台「单次能同步换档的台数」容量（可由环境变量覆盖，便于 /docs 对比）
MAIN_CONSOLE_CAPACITY: int = int(os.environ.get("DOME_MAIN_CONSOLE_CAPACITY", "12") or "12")
BACKUP_CONSOLE_CAPACITY: int = int(os.environ.get("DOME_BACKUP_CONSOLE_CAPACITY", "6") or "6")

# 控台档案：联动核查响应中会逐台给出容量与能否胜任的裁定
CONSOLES: list[dict[str, object]] = [
    {
        "console_id": "main",
        "name": "主控调光台",
        "role": "main",
        "capacity": MAIN_CONSOLE_CAPACITY,
    },
    {
        "console_id": "backup",
        "name": "备用控台",
        "role": "backup",
        "capacity": BACKUP_CONSOLE_CAPACITY,
    },
]

# SQLite 写锁等待（毫秒）
BUSY_TIMEOUT_MS: int = 30_000

APP_NAME = "球幕调光发单服务"
APP_VERSION = "1.1.0"
