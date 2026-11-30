"""在冻结的旧版代码快照中执行 legacy 诊断方案（子进程专用）。

由 `eval/legacy_snapshot.py::run_legacy_cases` 拉起：进程启动后把快照目录
放到 `sys.path` 首位并移除项目根，确保 `agent / rag / model / utils` 全部
解析到基线 commit 的代码，而不是当前工作区升级后的代码（尤其诊断图）。

输入：--cases 任务 JSON（只含用户轮次）+ --snapshot 快照目录 + --env-file
输出：--out 原始事件 JSON（每轮 events / latency_ms / error），判分由调用方完成。

隔离性自检：--probe-only 只导入模块并输出模块真实路径，不调用任何模型。
"""
import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(HERE)


class _UnusedConversationAgent:
    """占位对话 Agent：legacy 强制走诊断，不构造真实对话链（避免无关依赖）。"""

    def stream(self, *args, **kwargs):
        raise RuntimeError("legacy 基线不执行对话链路")


def _isolate_imports(snapshot_dir: str) -> str:
    snapshot = os.path.abspath(snapshot_dir)
    if not os.path.isdir(snapshot):
        raise SystemExit(f"快照目录不存在：{snapshot}")
    sys.path = [snapshot] + [
        p for p in sys.path if os.path.abspath(p or ".") != PROJECT_ROOT
    ]
    return snapshot


def _load_env(env_file: str) -> None:
    """从项目 .env 读取密钥/模型配置，但不覆盖已有环境变量。"""
    if env_file and os.path.isfile(env_file):
        from dotenv import load_dotenv
        load_dotenv(env_file, override=False)


def _module_files() -> dict:
    import agent.diagnostic.graph as graph
    import agent.diagnostic.nodes as nodes
    import agent.diagnostic.service as service
    import agent.orchestrator as orchestrator
    import utils.config_handler as config_handler

    return {
        "agent.orchestrator": os.path.abspath(orchestrator.__file__),
        "agent.diagnostic.graph": os.path.abspath(graph.__file__),
        "agent.diagnostic.nodes": os.path.abspath(nodes.__file__),
        "agent.diagnostic.service": os.path.abspath(service.__file__),
        "utils.config_handler": os.path.abspath(config_handler.__file__),
    }


def _events_text(events: list) -> str:
    parts = []
    for ev in events:
        if ev.get("type") in ("question", "report", "message"):
            parts.append(ev.get("content") or "")
    return "\n".join(p for p in parts if p).strip()


def _run_cases(payload: dict) -> dict:
    from agent.orchestrator import MODE_DIAGNOSTIC, Orchestrator

    orchestrator = Orchestrator(conversation_agent=_UnusedConversationAgent())
    max_turns = int(payload.get("max_turns") or 3)
    cases_out = []
    for case in payload.get("cases") or []:
        turns_out = []
        history = []
        for turn in (case.get("turns") or [])[:max_turns]:
            start = time.perf_counter()
            events = []
            error = None
            try:
                events = [
                    dict(ev) for ev in orchestrator.execute(
                        turn.get("user") or "",
                        history=list(history),
                        mode=MODE_DIAGNOSTIC,
                    )
                ]
            except Exception as e:  # noqa: BLE001 - 评测需要保留真实失败
                error = f"{type(e).__name__}: {str(e).replace(chr(10), ' ')[:200]}"
            latency_ms = (time.perf_counter() - start) * 1000
            turns_out.append({
                "index": turn.get("index"),
                "user": turn.get("user"),
                "events": events,
                "latency_ms": round(latency_ms, 1),
                "error": error,
            })
            history.append({"role": "user", "content": turn.get("user") or ""})
            history.append({"role": "assistant", "content": _events_text(events)[:800]})
        cases_out.append({"id": case.get("id"), "turns": turns_out})
    return {"cases": cases_out}


def main() -> None:
    parser = argparse.ArgumentParser(description="旧版诊断基线执行器（冻结快照）")
    parser.add_argument("--cases", required=False, help="任务 JSON 路径")
    parser.add_argument("--out", required=True, help="结果 JSON 输出路径")
    parser.add_argument("--snapshot", required=True, help="基线快照目录")
    parser.add_argument("--env-file", default="", help="项目 .env 路径（只读）")
    parser.add_argument("--baseline-commit", default="", help="基线 commit（写入结果）")
    parser.add_argument("--probe-only", action="store_true", help="只导入模块并输出真实路径")
    args = parser.parse_args()

    snapshot = _isolate_imports(args.snapshot)
    _load_env(args.env_file)
    meta = {
        "baseline_commit": args.baseline_commit,
        "snapshot_dir": snapshot,
        "python": sys.executable,
        "python_version": sys.version.split()[0],
        "cwd": os.getcwd(),
    }

    if args.probe_only:
        result = {"meta": meta, "module_files": _module_files()}
    else:
        if not args.cases:
            parser.error("非 probe 模式必须提供 --cases")
        with open(args.cases, encoding="utf-8") as f:
            payload = json.load(f)
        result = _run_cases(payload)
        result["meta"] = {**meta, "module_files": _module_files()}

    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, default=str)
    print(f"legacy 结果已写入：{args.out}")


if __name__ == "__main__":
    main()
