"""钉死提交的公开仓库。14 个与 real-world corpus 相同，其余 8 种语言各补一个小仓库。"""

from __future__ import annotations

# 2026-12-03 用 git ls-remote HEAD 钉死。评测复用 corpus 清单里已有的提交。
EXTRA_REPOS: list[dict[str, object]] = [
    {
        "id": "bash-bats",
        "language": "bash",
        "repo": "https://github.com/bats-core/bats-core.git",
        "commit": "8b3fb2506ec35ab5c5ad63be2494041b829bd881",
        "exclude": [],
    },
    {
        "id": "lua-penlight",
        "language": "lua",
        "repo": "https://github.com/lunarmodules/Penlight.git",
        "commit": "eef9c81a7c62b4ffbf4445d7cc25195c79e11dae",
        "exclude": [],
    },
    {
        "id": "html-h5bp",
        "language": "html",
        "repo": "https://github.com/h5bp/html5-boilerplate.git",
        "commit": "257742f715f4b495ae6547fc0be1c82233e0c64b",
        "exclude": [],
    },
    {
        "id": "css-pico",
        "language": "css",
        "repo": "https://github.com/picocss/pico.git",
        "commit": "a07563ddc856e6ed31a740e33b0397814227d469",
        "exclude": [],
    },
    {
        "id": "sql-pagila",
        "language": "sql",
        "repo": "https://github.com/devrimgunduz/pagila.git",
        "commit": "6ea53f812254c91a602f61c0ef62beca3fa676b1",
        "exclude": [],
    },
    {
        "id": "yaml-compose-spec",
        "language": "yaml",
        "repo": "https://github.com/compose-spec/compose-spec.git",
        "commit": "6b3a2a93e77c30ded1aa8264307e74d1208a6eae",
        "exclude": [],
    },
    {
        "id": "md-commonmark",
        "language": "markdown",
        "repo": "https://github.com/commonmark/commonmark-spec.git",
        "commit": "8a5f7646e9f67c3004f023d262b3e6b596afc2ed",
        "exclude": [],
    },
    {
        "id": "json-schema-tests",
        "language": "json",
        "repo": "https://github.com/json-schema-org/JSON-Schema-Test-Suite.git",
        "commit": "e2a68a15cd490750fd6b95e604e4054d7d978d1f",
        "exclude": [],
    },
]
