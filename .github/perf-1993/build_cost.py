"""#1993 same-host-v3：同一台机器上的建库成本与正确性对照。

用法：python build_cost.py <worktree> <source_dir> <out_dir> <plan.json>

plan.json：
  {"max_files": 60000, "workers": 3,
   "queries": [["IndicesService.createIndex", "path/IndicesService.java"], ...],
   "edit": {"file": rel, "old": "...", "new": "..."},
   "rename": {"from": rel, "to": rel},
   "delete": rel}

步骤（都在 out_dir 下的新目录里，源码目录本身不动）：
  copy → empty（全量建库）→ nochange（增量，无改动）→ edit → rename → delete（各自增量）
  → oracle（把最终源码复制到独立目录后全量重建）。
每步记录墙钟时间、进程与进程树的峰值内存、.ast-cache 与 index.db 大小、发布与认证字段。
empty、edit、rename、delete 与 oracle 之后各问一遍 queries（独立 CLI 进程）。
差分：最终答复对照 oracle；阴性对照：改动前（empty 后）的答复对照 oracle，必须能看到差异。
"""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import psutil

AN_HOUR_NS = 3600 * 1_000_000_000
IGNORE = shutil.ignore_patterns(".git", ".ast-cache")


def now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="milliseconds")


def tree_size(path: Path) -> int:
    total = 0
    for base, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.stat(os.path.join(base, name)).st_size
            except OSError:
                pass
    return total


def run_measured(cmd: list[str], env: dict[str, str], cwd: Path, timeout: float) -> dict[str, Any]:
    started = now()
    t0 = time.perf_counter()
    proc = psutil.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, cwd=str(cwd))
    peak_rss = peak_wset = peak_tree = 0
    import threading

    out: dict[str, bytes] = {}

    def drain(name: str, stream: Any) -> None:
        out[name] = stream.read()

    threads = [threading.Thread(target=drain, args=(n, s)) for n, s in (("stdout", proc.stdout), ("stderr", proc.stderr))]
    for t in threads:
        t.start()
    while proc.poll() is None:
        if time.perf_counter() - t0 > timeout:
            proc.kill()
            break
        try:
            info = proc.memory_info()
            peak_rss = max(peak_rss, info.rss)
            peak_wset = max(peak_wset, getattr(info, "peak_wset", 0))
            tree = info.rss + sum(c.memory_info().rss for c in proc.children(recursive=True))
            peak_tree = max(peak_tree, tree)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
        time.sleep(0.2)
    for t in threads:
        t.join()
    seconds = time.perf_counter() - t0
    stdout = out.get("stdout", b"").decode("utf-8", "replace")
    try:
        answer: Any = json.loads(stdout)
    except json.JSONDecodeError:
        answer = None
    return {
        "started": started,
        "seconds": round(seconds, 3),
        "exit": proc.returncode,
        "peak_rss_mib": round(peak_rss / 2**20, 1),
        "peak_working_set_mib": round(peak_wset / 2**20, 1),
        "peak_tree_rss_mib": round(peak_tree / 2**20, 1),
        "answer": answer,
        "stdout_tail": None if answer is not None else stdout[-2000:],
        "stderr_tail": out.get("stderr", b"").decode("utf-8", "replace")[-2000:],
    }


class Bench:
    def __init__(self, worktree: Path, out: Path, plan: dict[str, Any]) -> None:
        self.out, self.plan = out, plan
        home = out / "home"
        home.mkdir(parents=True)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("REPRO_")}
        self.env.update(
            PYTHONPATH=str(worktree),
            PYTHONIOENCODING="utf-8",
            HOME=str(home),
            USERPROFILE=str(home),
            TSA_INDEX_WORKERS=str(plan.get("workers", 3)),
        )
        if plan.get("diag"):
            # 第 4 次全仓：认证判定目录身份变化时写诊断日志（diag/sitecustomize.py）。
            diag = Path(__file__).parent / "diag"
            self.env["PYTHONPATH"] = str(diag) + os.pathsep + str(worktree)
            self.env["TSA_DIAG_LOG"] = str(out / "diag.log")
        if plan.get("timing"):
            # #1993 项目 1：建库各段计时（timing/sitecustomize.py），只在建库进程里生效。
            timing = Path(__file__).parent / "timing"
            self.env["PYTHONPATH"] = str(timing) + os.pathsep + self.env["PYTHONPATH"]
        self.steps: list[dict[str, Any]] = []
        self.answers: dict[str, dict[str, Any]] = {}

    def cli(self, root: Path, *args: str, timeout: float = 4 * 3600, extra_env: dict[str, str] | None = None) -> dict[str, Any]:
        # Windows 未开长路径时，可用扩展长度前缀 \\?\ 让 Win32 API 读取超过 260 字符的路径。
        root_arg = "\\\\?\\" + str(root) if self.plan.get("extended_root") else str(root)
        cmd = [sys.executable, "-X", "utf8", "-m", "tree_sitter_analyzer", "--project-root", root_arg, *args, "--format", "json"]
        return run_measured(cmd, {**self.env, **(extra_env or {})}, self.out, timeout)

    def save_raw(self, step: str, rec: dict[str, Any]) -> None:
        raw = self.out / "raw"
        raw.mkdir(exist_ok=True)
        (raw / f"{step}.json").write_text(json.dumps(rec, indent=1, ensure_ascii=False), "utf-8")

    def index(self, root: Path, step: str, mode: str) -> dict[str, Any]:
        before = active_generation(root)
        timing_env = {"TSA_TIMING_DIR": str(self.out / "timing" / step)} if self.plan.get("timing") else None
        rec = self.cli(root, "--full-index", "--full-index-mode", mode, "--full-index-max-files", str(self.plan.get("max_files", 60000)), extra_env=timing_env)
        self.save_raw(step, rec)
        a = rec["answer"] or {}
        ast = (a.get("phases") or {}).get("ast_cache") or {}
        cache = root / ".ast-cache"
        gens = cache / "index-generations"
        db = cache / "index.db"
        kept = 0
        after = active_generation(root)
        if after is not None:
            db = gens / "generations" / str(after) / "index.db"
            kept = len([p for p in (gens / "generations").iterdir() if p.is_dir()])
        summary = {
            "step": step,
            "mode": mode,
            "root": root.name,
            **{k: rec[k] for k in ("started", "seconds", "exit", "peak_rss_mib", "peak_working_set_mib", "peak_tree_rss_mib")},
            "published": a.get("published"),
            "publication_reason": a.get("publication_reason"),
            "active_generation_before": before,
            "active_generation_after": after,
            "generation_id": a.get("generation_id"),
            "scope_complete": a.get("scope_complete"),
            "certification_errors": a.get("certification_errors"),
            "manifest_certification_failed": a.get("manifest_certification_failed"),
            "candidate_snapshot": a.get("candidate_snapshot"),
            "total_files": a.get("total_files"),
            "total_symbols": a.get("total_symbols"),
            "elapsed_seconds": a.get("elapsed_seconds"),
            "phase_seconds": {k: (v or {}).get("elapsed_seconds") for k, v in (a.get("phases") or {}).items() if isinstance(v, dict)},
            "ast_cache": {k: ast.get(k) for k in ("status", "mode_used", "files_indexed", "files_cached", "processed", "errors", "backfill_errors", "changed_during_run", "truncated_by_max_files")},
            "index_db_bytes": db.stat().st_size if db.exists() else None,
            "generations_kept": kept,
            "ast_cache_bytes": tree_size(cache) if cache.exists() else None,
            "stdout_tail": rec["stdout_tail"],
            "stderr_tail": rec["stderr_tail"][-600:],
        }
        self.steps.append(summary)
        self.save()
        print(json.dumps({k: summary[k] for k in ("step", "seconds", "exit", "published", "peak_tree_rss_mib")}), flush=True)
        return summary

    def ask(self, root: Path, label: str) -> None:
        results = {}
        for name, file in self.plan["queries"]:
            rec = self.cli(root, "--callers", name, "--callers-file", file, "--call-no-bodies", timeout=1800)
            self.save_raw(f"ask_{label}_{name}", rec)
            a = rec["answer"] or {}
            ev = a.get("source_evidence") or {}
            results[name] = {
                "seconds": rec["seconds"],
                "exit": rec["exit"],
                "callers": sorted({(c.get("file"), c.get("call_site_line"), f"{c.get('receiver')}.{c.get('name')}") for c in a.get("callers") or []}),
                "dispatch": sorted({(x.get("file"), x.get("line"), x.get("caller")) for x in a.get("java_dispatch_sites") or []}),
                "caller_count": a.get("caller_count"),
                "name_only_total": a.get("name_only_sites_total"),
                "completeness": a.get("completeness"),
                "completeness_reasons": a.get("completeness_reasons"),
                "freshness": ev.get("freshness"),
                "reason": ev.get("reason"),
                "etag": a.get("answer_etag"),
                "truncated": a.get("truncated"),
            }
        self.answers[label] = results
        self.save()

    def save(self) -> None:
        (self.out / "steps.json").write_text(json.dumps(self.steps, indent=1, ensure_ascii=False), "utf-8")
        (self.out / "answers.json").write_text(json.dumps(self.answers, indent=1, ensure_ascii=False, default=list), "utf-8")


def active_generation(root: Path) -> str | None:
    active = root / ".ast-cache" / "index-generations" / "active.json"
    if not active.exists():
        return None
    return json.loads(active.read_text("utf-8")).get("generation_id")


def copy_tree(source: Path, dest: Path) -> None:
    """robocopy 能处理超过 260 字符的路径；shutil.copytree 在未开长路径的 Windows 上会失败。"""
    if os.name != "nt":
        # 符号链接原样复制（与原 checkout 相同），避免跟随到失效链接时报错。
        shutil.copytree(source, dest, ignore=IGNORE, symlinks=True)
        return
    done = subprocess.run(
        ["robocopy", str(source), str(dest), "/E", "/XD", ".git", ".ast-cache", "/NFL", "/NDL", "/NJH", "/NJS", "/NP", "/R:0", "/W:0"],
        capture_output=True, text=True,
    )
    if done.returncode >= 8:
        raise SystemExit(f"robocopy failed ({done.returncode}): {done.stdout[-2000:]}")


def prune_long_paths(root: Path, limit: int = 259) -> list[dict[str, Any]]:
    """删除完整路径超过 ``limit`` 字符的文件，再删因此变空且路径超长的目录。

    Windows 未开长路径时，TSA 的候选发现进入这类目录会 FileNotFoundError 并整体不发布。
    返回删掉的文件（相对路径与按 TSA 后缀判定的语言），供报告列出偏离。
    """
    from tree_sitter_analyzer.project_graph import _language_from_ext

    # 列目录时 Python 在目录后接 "\*.*"（4 字符），目录超过 255 字符就列不出（第 2 次全仓实测）。
    dir_limit = limit - 4
    ext_root = "\\\\?\\" + str(root)
    removed: list[dict[str, Any]] = []
    for base, dirs, files in os.walk(ext_root, topdown=False):
        normal_base = base[4:]
        base_unlistable = len(normal_base) > dir_limit
        for name in files:
            normal = os.path.join(normal_base, name)
            if len(normal) > limit or base_unlistable:
                rel = os.path.relpath(normal, root).replace("\\", "/")
                removed.append({
                    "path": rel,
                    "chars": len(normal),
                    "dir_chars": len(normal_base),
                    "language": _language_from_ext(rel),
                })
                os.remove(os.path.join(base, name))
        for name in dirs:
            normal = os.path.join(normal_base, name)
            if len(normal) > dir_limit:
                os.rmdir(os.path.join(base, name))  # 自下而上，此时应已为空；非空就报错停下
    return sorted(removed, key=lambda r: r["path"])


def stamp_back(root: Path) -> None:
    stamp = time.time_ns() - AN_HOUR_NS
    for base, dirs, files in os.walk(root):
        for name in files + dirs:
            try:
                os.utime(os.path.join(base, name), ns=(stamp, stamp))
            except OSError:
                pass


def compare(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    keys = ("callers", "dispatch", "caller_count", "completeness")
    diff = {}
    for name in a:
        d = [k for k in keys if json.loads(json.dumps(a[name][k], default=list)) != json.loads(json.dumps(b[name][k], default=list))]
        if d:
            diff[name] = d
    return diff


def main() -> None:
    worktree, source, out, plan_path = (Path(x) for x in sys.argv[1:5])
    if out.exists():
        raise SystemExit(f"{out} exists; use a new directory")
    out.mkdir(parents=True)
    sys.path.insert(0, str(worktree))
    plan = json.loads(plan_path.read_text("utf-8"))
    bench = Bench(worktree, out, plan)
    meta: dict[str, Any] = {
        "head": subprocess.run(["git", "-C", str(worktree), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip(),
        "worktree_tree": subprocess.run(["git", "-C", str(worktree), "write-tree"], capture_output=True, text=True).stdout.strip(),
        "worktree_status_lines": len(subprocess.run(["git", "-C", str(worktree), "status", "--short"], capture_output=True, text=True).stdout.splitlines()),
        "source_head": subprocess.run(["git", "-C", str(source), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip(),
        "python": sys.version,
        "cpu": psutil.cpu_count(logical=False), "threads": psutil.cpu_count(),
        "memory_mib": round(psutil.virtual_memory().total / 2**20),
        "disk_free_gib_before": round(shutil.disk_usage(out).free / 2**30, 1),
        "plan": plan,
        "started": now(),
    }
    subject = out / "subject"
    t0 = time.perf_counter()
    copy_tree(source, subject)
    if plan.get("prune_long_paths"):
        pruned = prune_long_paths(subject)
        meta["pruned_long_paths"] = pruned
        meta["pruned_count"] = len(pruned)
        meta["pruned_with_language"] = [p for p in pruned if p["language"]]
    stamp_back(subject)
    meta["copy_seconds"] = round(time.perf_counter() - t0, 1)
    (out / "meta.json").write_text(json.dumps(meta, indent=1, ensure_ascii=False), "utf-8")

    bench.index(subject, "empty", "full")
    bench.ask(subject, "after_empty")
    bench.index(subject, "nochange", "incremental")

    edit = plan["edit"]
    path = subject / edit["file"]
    data = path.read_bytes()
    os.utime(path)  # 仅 touch：内容不变，只把修改时间改成现在
    assert path.read_bytes() == data
    bench.index(subject, "touch", "incremental")
    assert data.count(edit["old"].encode()) == 1, "edit anchor must be unique"
    path.write_bytes(data.replace(edit["old"].encode(), edit["new"].encode()))
    bench.index(subject, "edit", "incremental")
    bench.ask(subject, "after_edit")

    ren = plan["rename"]
    (subject / ren["to"]).parent.mkdir(parents=True, exist_ok=True)
    (subject / ren["from"]).rename(subject / ren["to"])
    bench.index(subject, "rename", "incremental")
    bench.ask(subject, "after_rename")

    (subject / plan["delete"]).unlink()
    bench.index(subject, "delete", "incremental")
    bench.ask(subject, "after_delete")

    oracle = out / "oracle"
    copy_tree(subject, oracle)
    bench.index(oracle, "oracle", "full")
    bench.ask(oracle, "oracle")

    meta["diff_final_vs_oracle"] = compare(bench.answers["after_delete"], bench.answers["oracle"])
    meta["negative_control_pre_edit_vs_oracle"] = compare(bench.answers["after_empty"], bench.answers["oracle"])
    meta["disk_free_gib_after"] = round(shutil.disk_usage(out).free / 2**30, 1)
    meta["finished"] = now()
    (out / "meta.json").write_text(json.dumps(meta, indent=1, ensure_ascii=False), "utf-8")
    print(json.dumps({"diff_final_vs_oracle": meta["diff_final_vs_oracle"], "negative_control": meta["negative_control_pre_edit_vs_oracle"]}))


if __name__ == "__main__":
    main()
