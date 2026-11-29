.PHONY: real-world-corpus

# 发布前真实仓库回归。不进默认 PR CI。
real-world-corpus:
	uv run python -m scripts.real_world_corpus --report real-world-corpus-results.json
