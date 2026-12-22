.PHONY: real-world-corpus multilang-eval

# 发布前真实仓库回归。不进默认 PR CI。
real-world-corpus:
	uv run python -m scripts.real_world_corpus --report real-world-corpus-results.json

# 多语言速度、精确率/召回、token 与信任分。结果写到 benchmarks/multilang_eval/results/。
multilang-eval:
	uv run python benchmarks/multilang_eval/run.py --out benchmarks/multilang_eval/results
