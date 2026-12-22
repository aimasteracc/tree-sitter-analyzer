"""启动时确定的索引读取预算。环境配置不能关闭上限或降低原有默认值。"""

import os


def _bounded_int(name: str, default: int, ceiling: int) -> int:
    raw = os.environ.get(name, "").strip()
    if len(raw) > len(str(ceiling)) or not raw.isascii() or not raw.isdecimal():
        return default
    value = int(raw)
    return value if default <= value <= ceiling else default


SNAPSHOT_MIB = _bounded_int("TSA_INDEX_SNAPSHOT_MIB", 512, 4096)
CERTIFICATION_SECONDS = _bounded_int("TSA_INDEX_CERTIFICATION_SECONDS", 60, 300)
CAPACITY_REASONS = frozenset({"INDEX_SNAPSHOT_CAPACITY", "INDEX_BACKUP_BUDGET"})


def capacity_hint(reason: str) -> str:
    """不能从容量失败推断索引缺失、源码过期或认证超时。"""
    return (
        f"{reason}. Snapshot counts and freshness are unknown. "
        "Do not rebuild on this signal alone. Try a scoped navigation query. "
        f"The shared snapshot budget is {SNAPSHOT_MIB} MiB. Release unused readers "
        "or, if memory permits, set TSA_INDEX_SNAPSHOT_MIB (512–4096) before "
        "starting TSA. An index plus overhead above 4096 MiB cannot fit even at the maximum. "
        "Read the target file before editing."
    )
