"""调用边 metadata 的落盘压缩。

列上已经有的标量（language、caller/callee 名字与行号、解析结果）不再写入 JSON。
无条件分支是提取器给每条调用填的默认值，缺省即无条件，也不再写入。
查询仍读列；旧行的 JSON 只在列为空时兜底。这样冷建的 ``edges`` 表不再为
每条调用保存一份重复的默认对象。
"""

from __future__ import annotations

import json
from typing import Any

#: 与 ``edges`` 实列重复的键。写入时丢掉，读取时以列值为准。
REDUNDANT_METADATA_KEYS = frozenset(
    {
        "language",
        "caller_name",
        "caller_line",
        "callee_name",
        "callee_full",
        "callee_resolution",
        "callee_resolved_file",
    }
)

#: ``extract_branch_context`` 在没有控制流时返回的对象。缺这个键即无条件。
UNCONDITIONAL_BRANCH = {
    "condition_text": None,
    "kind": "unconditional",
    "nesting_depth": 0,
}

#: 文本列非空用列，否则回退旧 JSON（压缩前的行）。
SQL_CALLEE_FULL = (
    "CASE WHEN callee_full != '' THEN callee_full "
    "ELSE json_extract(metadata, '$.callee_full') END"
)
SQL_LANGUAGE = (
    "CASE WHEN language != '' THEN language "
    "ELSE json_extract(metadata, '$.language') END"
)
SQL_RESOLVED_FILE = (
    "CASE WHEN callee_resolved_file != '' THEN callee_resolved_file "
    "ELSE json_extract(metadata, '$.callee_resolved_file') END"
)
#: 行号 0 视为未写（调用行从 1 起）。压缩后的行只靠列。
SQL_CALLER_LINE = (
    "CASE WHEN caller_line != 0 THEN caller_line "
    "ELSE COALESCE(json_extract(metadata, '$.caller_line'), 0) END"
)
#: 解析文件的等值条件：新行在列上，旧行在 JSON 里。同一行不会被算出两次。
SQL_RESOLVED_FILE_EQUALS = (
    "(callee_resolved_file = ? OR json_extract(metadata, '$.callee_resolved_file') = ?)"
)
#: 无条件：显式写过的旧行，或压缩后缺省的新行。
SQL_BRANCH_KIND_IS = (
    "(json_extract(metadata, '$.branch.kind') = ? OR "
    "(? = 'unconditional' AND json_extract(metadata, '$.branch.kind') IS NULL))"
)


def compact_metadata(metadata: dict[str, Any] | None) -> str:
    """去掉重复默认值后的 JSON。没有任何剩余键时是 ``{}``。"""
    kept: dict[str, Any] = {}
    for key, value in (metadata or {}).items():
        if key in REDUNDANT_METADATA_KEYS:
            continue
        if key == "branch" and value == UNCONDITIONAL_BRANCH:
            continue
        kept[key] = value
    return json.dumps(kept, ensure_ascii=False, sort_keys=True)
