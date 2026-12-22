"""常驻服务的环境设置。独立 CLI 读取设置时不初始化预热线程或数据库。"""

import os

ENV_VAR = "TSA_RESIDENT"
DEFAULT_MODE = "background"
_OFF_VALUES = frozenset({"off", "0", "false", "no"})
_MODES = frozenset({"off", "first-use", "background"})


def mode() -> str:
    """客户端与服务端共用同一开关。未知值沿用默认方式。"""
    value = os.environ.get(ENV_VAR, "").strip().lower()
    if value in _OFF_VALUES:
        return "off"
    if value in _MODES:
        return value
    return DEFAULT_MODE
