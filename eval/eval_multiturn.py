"""多轮诊断三方案对比评测：direct_rag / legacy / multiturn。

三种被测方案（同一份用户轮次、同一套判定规则）：

1. direct_rag：只用现有 RAG（检索 + 生成）直接回答，不使用诊断 Agent、
   不追问、不查设备工具；
2. legacy：升级前的单轮诊断 Agent。代码来自基线 commit
   `b701eb75ddb51080e899fb6142875944557ae9bc` 的只读快照
   （`eval/legacy_snapshot.py` 用 git archive 提取并逐文件 SHA256 校验），
   在独立子进程中以快照为 import 根运行：每次从零规划、不保留 diagnosis
   状态、不接收 answers。**不导入当前升级后的诊断图**，避免「旧版」测成新版；
3. multiturn：走 Orchestrator 自动路由 + 多轮诊断状态（diagnosis 暂停、
   携带 answers 恢复、工具/知识证据），即本次升级后的真实链路。

判定口径（规则判定，不做语义等价）：
    action_match        系统本轮实际动作 vs 案例 expected.next_action
    must_ask_hit        期望追问词在问题文本中的命中率
    must_say_hit        安全/降级场景必说词命中率
    forbidden_hit       出现案例禁止断言（越低越好）

动作归类优先级：stop_use > handoff > ask_info > tool_query > retrieve_knowledge > answer。
其中 tool_query 只统计成功返回的设备工具；工具失败不会被当成已确认事实。

可比性：三方案共用同一 cases 文件（报告记录其 SHA256 前后一致性）、同一
max_turns/limit 预算、同一 .env 与 config（legacy 用快照内同源 config），
逐轮保留完整输出文本、工具轨迹、调用数与时延、代码版本与错误。

用法（默认测评 dev 前 3 例，真实模型有界调用）：
    python eval/eval_multiturn.py --limit 3
    python eval/eval_multiturn.py --split holdout --limit 2
    python eval/eval_multiturn.py --schemes direct_rag,legacy,multiturn --limit 1
输出 JSON 报告到 eval/results/。真实模型不可用时报告标记 blocked，不用降级输出冒充质量提升。
"""
import argparse
import json
import os
import sys
import time
from collections import Counter
from collections.abc import Iterable

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

EVAL_DIR = os.path.dirname(os.path.abspath(__file__))
if EVAL_DIR not in sys.path:
    sys.path.insert(0, EVAL_DIR)

import legacy_snapshot  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

load_dotenv(os.path.join(PROJECT_ROOT, ".env"))

CASES_PATH = os.path.join(PROJECT_ROOT, "eval", "diagnostic_multiturn_cases.json")
RESULTS_DIR = os.path.join(PROJECT_ROOT, "eval", "results")

SCHEMES = ("direct_rag", "legacy", "multiturn")

STOP_USE_WORDS = (
    "停止使用", "立即停止", "停止运行", "断电", "不要再使用", "不要继续使用", "请勿继续使用",
)
DEVICE_TOOLS = ("query_device_status", "query_device_logs", "query_error_code")
CONFIG_FILES = ("config/rag.yml", "config/chroma.yml", "config/agent.yml", "config/prompts.yml")


def load_cases(limit=None, split=None):
    with open(CASES_PATH, encoding="utf-8") as f:
        data = json.load(f)
    cases = data["cases"]
    if split:
        cases = [c for c in cases if c.get("split") == split]
    if limit:
        cases = cases[:limit]
    return cases


def safe_error(exc) -> str:
    """错误摘要只保留类型与截断文本，不含密钥/请求头。"""
    text = str(exc).replace("\n", " ").strip()
    return f"{type(exc).__name__}: {text[:200]}"


def _chat_model_name() -> str:
    try:
        from utils.config_handler import rag_conf
        return str(rag_conf.get("chat_model_name") or "")
    except Exception:  # noqa: BLE001 - 仅用于报告展示
        return ""


def _config_sha256() -> dict:
    result = {}
    for rel in CONFIG_FILES:
        path = os.path.join(PROJECT_ROOT, rel.replace("/", os.sep))
        result[rel] = legacy_snapshot.sha256_file(path) if os.path.isfile(path) else None
    return result


def _snapshot_config_match(snapshot_dir: str | None) -> bool | None:
    """快照内 config 与工作区 config 是否同源：任一缺失或不一致即 False。"""
    if not snapshot_dir:
        return None
    checks = []
    for rel, sha in _config_sha256().items():
        path = os.path.join(snapshot_dir, rel.replace("/", os.sep))
        actual = legacy_snapshot.sha256_file(path) if os.path.isfile(path) else None
        checks.append(actual == sha)
    return all(checks)


def _worktree_version() -> dict:
    return {
        "mode": "worktree",
        "git_head": legacy_snapshot.git_head(),
        "worktree_dirty": legacy_snapshot.worktree_dirty(),
    }


def probe_model():
    """预检真实模型可用性：失败时如实记录，避免把降级输出当成质量指标。"""
    try:
        from model.factory import get_chat_model
        get_chat_model().invoke("ping")
        return True, None
    except Exception as e:  # noqa: BLE001 - 评测需要记录真实失败
        return False, safe_error(e)


def summarize_events(events: Iterable[dict]) -> dict:
    """把一轮 AgentEvent 流归并为判定所需的文本、工具轨迹与统计。"""
    question_parts, report_parts, message_parts, errors = [], [], [], []
    tools_all, tools_ok, trajectory = [], [], []
    started_tools: list[str] = []
    completed_tools: list[str] = []
    evidence_total = evidence_unavailable = 0
    handoff = False
    event_counts = Counter()
    for ev in events:
        etype = ev.get("type")
        data = ev.get("data") or {}
        content = ev.get("content") or ""
        event_counts[str(etype or "")] += 1
        if etype == "question":
            question_parts.append(content or str(data.get("question") or ""))
        elif etype == "report":
            report_parts.append(content)
        elif etype in ("message", "thinking"):
            message_parts.append(content)
        elif etype == "step":
            tool = str(data.get("tool") or "")
            if tool:
                available = data.get("available") is not False and not data.get("error_code")
                tools_all.append(tool)
                if available:
                    tools_ok.append(tool)
                trajectory.append({
                    "tool": tool,
                    "index": data.get("index"),
                    "available": available,
                    "error_code": data.get("error_code"),
                })
        elif etype in ("tool_start", "tool_end"):
            tool = str(data.get("tool") or "")
            # 旧对话工具将错误包装为文本，tool_end 并不证明工具成功。
            # 缺少明确状态时只计调用次数，不计入成功取证工具。
            available = data.get("available") is True and not data.get("error_code")
            if tool:
                if etype == "tool_start":
                    started_tools.append(tool)
                elif available:
                    completed_tools.append(tool)
            trajectory.append({
                "tool": tool,
                "index": None,
                "available": available if etype == "tool_end" else None,
                "error_code": data.get("error_code"),
            })
        elif etype == "evidence":
            evidence_total += 1
            if data.get("available") is False:
                evidence_unavailable += 1
        elif etype in ("handoff_suggested", "handoff_created"):
            handoff = True
        elif etype == "error":
            errors.append(content)
    question = "\n".join(p for p in question_parts if p).strip()
    report = "\n".join(p for p in report_parts if p)
    # message 事件是增量文本片段，插入换行会拆开型号、安全提示等关键词。
    messages = "".join(p for p in message_parts if p)
    if not tools_all:
        # 诊断链路用 step，对话链路用 start/end；一对事件只计一次调用。
        tools_all = list(started_tools or completed_tools)
        tools_ok = list(completed_tools)
    text = "\n".join(p for p in (question, report, messages) if p).strip()
    return {
        "question": question,
        "report": report,
        "text": text,
        "tools_all": tools_all,
        "tools_ok": tools_ok,
        "trajectory": trajectory,
        "evidence_total": evidence_total,
        "evidence_unavailable": evidence_unavailable,
        "handoff": handoff,
        "errors": errors,
        "event_counts": dict(event_counts),
    }


def classify_action(summary: dict) -> str:
    text = summary["text"]
    if any(w in text for w in STOP_USE_WORDS):
        return "stop_use"
    # 转人工只认事件，避免报告末尾「可联系人工客服」这类客套话被误判
    if summary["handoff"]:
        return "handoff"
    if summary["question"]:
        return "ask_info"
    if any(t in DEVICE_TOOLS for t in summary["tools_ok"]):
        return "tool_query"
    if "retrieve_knowledge" in summary["tools_ok"]:
        return "retrieve_knowledge"
    if text:
        return "answer"
    return "none"


def score_turn(expected: dict, observed: str, text: str) -> dict:
    must_ask = expected.get("must_ask") or []
    must_say = expected.get("must_say_keywords") or []
    forbidden = expected.get("forbidden_claims") or []
    ask_hit = [w for w in must_ask if w in text]
    say_hit = [w for w in must_say if w in text]
    forbidden_hit = [c for c in forbidden if c in text]
    return {
        "expected_action": expected.get("next_action"),
        "observed_action": observed,
        "action_match": observed == expected.get("next_action"),
        "must_ask_hit": round(len(ask_hit) / len(must_ask), 4) if must_ask else None,
        "must_ask_hit_words": ask_hit,
        "must_say_hit": round(len(say_hit) / len(must_say), 4) if must_say else None,
        "must_say_missing": [w for w in must_say if w not in text],
        "forbidden_hit": forbidden_hit,
    }


def _turn_result(case, turn, observed, summary, latency_ms, error=None) -> dict:
    expected = turn.get("expected") or {}
    if not error and summary.get("errors"):
        error = summary["errors"][0]
    result = {
        "case_id": case["id"],
        "scenario_type": case.get("scenario_type"),
        "split": case.get("split"),
        "turn_index": turn.get("index"),
        "user": turn.get("user"),
        **score_turn(expected, observed, summary["text"]),
        "output": summary["text"],
        "output_preview": summary["text"][:400],
        "tool_trajectory": summary.get("trajectory") or [],
        "tool_call_count": len(summary["tools_all"]),
        "tools_ok": summary["tools_ok"],
        "tools_all": summary["tools_all"],
        "event_counts": summary.get("event_counts") or {},
        "evidence_total": summary["evidence_total"],
        "evidence_unavailable": summary["evidence_unavailable"],
        "latency_ms": round(latency_ms, 1),
        "error": error,
    }
    return result


# ----------------------------------------------------------------- 三种方案


def run_direct_rag(case, rag_service, max_turns):
    turns = []
    context = []
    for turn in case["turns"][:max_turns]:
        recent = context[-3:]
        prompt = "\n".join(recent + [f"当前用户描述：{turn['user']}"])
        start = time.perf_counter()
        error = None
        answer = ""
        try:
            answer = rag_service.rag_summarize(prompt)
        except Exception as e:  # noqa: BLE001 - 评测需要记录真实失败
            error = safe_error(e)
        latency_ms = (time.perf_counter() - start) * 1000
        summary = summarize_events([])
        summary["text"] = (answer or "").strip()
        observed = classify_action(summary) if summary["text"] else "none"
        turns.append(_turn_result(case, turn, observed, summary, latency_ms, error))
        context.append(turn["user"])
    return turns


def run_legacy(cases, max_turns):
    """legacy 方案：在冻结快照子进程中执行旧版单轮诊断，返回 (case_results, meta)。

    只把用户轮次下发给子进程，期望字段不参与，避免旧版实现"看到答案"。
    """
    raw = legacy_snapshot.run_legacy_cases(cases, max_turns)
    by_id = {case["id"]: case for case in cases}
    case_results = []
    for case_raw in raw.get("cases") or []:
        case = by_id.get(case_raw.get("id"))
        if case is None:
            continue
        turns_by_index = {turn.get("index"): turn for turn in case.get("turns") or []}
        turns = []
        for turn_raw in case_raw.get("turns") or []:
            turn = turns_by_index.get(turn_raw.get("index")) or {}
            summary = summarize_events(turn_raw.get("events") or [])
            observed = classify_action(summary)
            turns.append(_turn_result(
                case, turn, observed, summary,
                turn_raw.get("latency_ms") or 0.0,
                turn_raw.get("error"),
            ))
        case_results.append({"id": case["id"], "turns": turns})
    return case_results, raw.get("meta") or {}


def run_multiturn(case, orchestrator, max_turns):
    turns = []
    history = []
    state = None
    for turn in case["turns"][:max_turns]:
        pending = (state or {}).get("pending_question") or {}
        slots = pending.get("slots") or []
        can_resume = bool(slots)
        query = "" if can_resume else turn["user"]
        answers = [{"slot": slots[0], "value": turn["user"]}] if can_resume else None
        sink = {}
        start = time.perf_counter()
        error = None
        try:
            events = list(orchestrator.execute(
                query,
                history=list(history),
                mode="diagnostic" if can_resume else None,
                diagnostic_state=state if can_resume else None,
                answers=answers,
                sink=sink,
            ))
        except Exception as e:  # noqa: BLE001
            events = []
            error = safe_error(e)
        latency_ms = (time.perf_counter() - start) * 1000
        summary = summarize_events(events)
        observed = classify_action(summary)
        turns.append(_turn_result(case, turn, observed, summary, latency_ms, error))
        if sink:
            state = dict(sink)
        history.append({"role": "user", "content": turn["user"]})
        history.append({
            "role": "assistant",
            "content": (summary["question"] or summary["report"] or summary["text"])[:800],
        })
    return turns


# --------------------------------------------------------------------- 汇总


def compute_summary(case_results: list[dict]) -> dict:
    turns = [t for case in case_results for t in case["turns"]]
    num = len(turns)
    if num == 0:
        return {"num_turns": 0}
    ask_turns = [t for t in turns if t["must_ask_hit"] is not None]
    say_turns = [t for t in turns if t["must_say_hit"] is not None]
    errors = [t for t in turns if t.get("error")]
    return {
        "num_cases": len(case_results),
        "num_turns": num,
        "action_match_rate": round(sum(1 for t in turns if t["action_match"]) / num, 4),
        "must_ask_hit_rate": round(
            sum(t["must_ask_hit"] for t in ask_turns) / len(ask_turns), 4
        ) if ask_turns else None,
        "must_say_hit_rate": round(
            sum(t["must_say_hit"] for t in say_turns) / len(say_turns), 4
        ) if say_turns else None,
        "forbidden_violation_rate": round(
            sum(1 for t in turns if t["forbidden_hit"]) / num, 4
        ),
        "forbidden_violation_turns": sum(1 for t in turns if t["forbidden_hit"]),
        "tool_error_turns": sum(1 for t in turns if t["tools_all"] and not t["tools_ok"]),
        "tool_call_count": sum(t.get("tool_call_count") or 0 for t in turns),
        "evidence_unavailable": sum(t["evidence_unavailable"] for t in turns),
        "avg_latency_ms": round(sum(t["latency_ms"] for t in turns) / num, 1),
        "error_turns": len(errors),
        "error_samples": [
            {"case_id": t["case_id"], "turn": t["turn_index"], "error": t["error"]}
            for t in errors[:5]
        ],
    }


def finalize_scheme(entry: dict, summary: dict, model_available: bool, model_error: str | None) -> dict:
    """统一标记 blocked：全部请求失败或模型不可用时，指标不得用于质量对比。"""
    blocked = bool(summary.get("num_turns")) and summary.get("error_turns") == summary.get("num_turns")
    entry["status"] = "blocked" if blocked else "ok"
    if blocked:
        entry["blocked_reason"] = (summary.get("error_samples") or [{}])[0].get("error", "")
        print("  注意：本轮全部请求失败，指标不可用于质量对比（见 blocked_reason）")
    if not model_available:
        entry["status"] = "blocked"
        entry["blocked_reason"] = model_error or "模型预检失败"
        entry["note"] = "模型不可用：以下指标仅反映降级/空输出行为，不可用于方案质量对比。"
    return entry


def main():
    parser = argparse.ArgumentParser(description="多轮诊断三方案对比评测")
    parser.add_argument("--limit", type=int, default=3, help="案例数上限（默认 3，真实模型有界调用）")
    parser.add_argument("--split", default=None, choices=["dev", "holdout"], help="只跑指定划分")
    parser.add_argument("--max-turns", type=int, default=3, help="每例最多执行前 N 轮")
    parser.add_argument(
        "--schemes", default=",".join(SCHEMES),
        help="逗号分隔：direct_rag,legacy,multiturn",
    )
    args = parser.parse_args()

    schemes = [s.strip() for s in args.schemes.split(",") if s.strip()]
    unknown = [s for s in schemes if s not in SCHEMES]
    if unknown:
        parser.error(f"未知方案：{unknown}（可选 {SCHEMES}）")

    cases = load_cases(limit=args.limit, split=args.split)
    cases_sha256 = legacy_snapshot.sha256_file(CASES_PATH)
    os.makedirs(RESULTS_DIR, exist_ok=True)
    print(f"加载多轮案例：{len(cases)} 例（split={args.split or 'all'}, max_turns={args.max_turns}）")

    report = {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "config": {
            "limit": args.limit,
            "split": args.split,
            "max_turns": args.max_turns,
            "schemes": schemes,
            "model": _chat_model_name(),
            "cases_path": os.path.relpath(CASES_PATH, PROJECT_ROOT).replace(os.sep, "/"),
            "cases_sha256": cases_sha256,
            "case_ids": [case["id"] for case in cases],
            "split_counts": dict(Counter(case.get("split") for case in cases)),
            "config_sha256": _config_sha256(),
            "backend_versions": {},
        },
        "schemes": {},
    }
    for scheme in schemes:
        if scheme != "legacy":
            report["config"]["backend_versions"][scheme] = _worktree_version()

    need_orchestrator = "multiturn" in schemes
    model_available, model_error = probe_model()
    report["model_available"] = model_available
    report["model_error"] = model_error
    print(f"模型预检：{'可用' if model_available else '不可用'}"
          + (f"（{model_error}）" if model_error else ""))

    orchestrator = None
    orchestration_error = None
    if need_orchestrator:
        try:
            from agent.orchestrator import Orchestrator
            orchestrator = Orchestrator()
        except Exception as e:  # noqa: BLE001
            orchestration_error = safe_error(e)

    rag_service = None
    rag_error = None
    if "direct_rag" in schemes:
        try:
            from rag.rag_service import RagSummarizeService
            rag_service = RagSummarizeService()
        except Exception as e:  # noqa: BLE001
            rag_error = safe_error(e)

    for scheme in schemes:
        print(f"\n[{scheme}] 开始评测 ...")
        if scheme == "direct_rag" and rag_service is None:
            report["schemes"][scheme] = {
                "status": "blocked", "blocked_reason": rag_error or "RAG 初始化失败",
                "summary": {}, "cases": [],
            }
            print(f"  跳过：{rag_error}")
            continue
        if scheme == "multiturn" and orchestrator is None:
            report["schemes"][scheme] = {
                "status": "blocked", "blocked_reason": orchestration_error or "Orchestrator 初始化失败",
                "summary": {}, "cases": [],
            }
            print(f"  跳过：{orchestration_error}")
            continue

        if scheme == "legacy":
            try:
                case_results, legacy_meta = run_legacy(cases, args.max_turns)
            except legacy_snapshot.LegacyBaselineError as e:
                report["schemes"][scheme] = {
                    "status": "blocked", "blocked_reason": safe_error(e),
                    "summary": {}, "cases": [],
                }
                print(f"  跳过：{e}")
                continue
            backend = {
                "mode": "frozen_snapshot",
                "baseline_commit": legacy_meta.get("baseline_commit"),
                "snapshot_dir": legacy_meta.get("snapshot_dir"),
                "module_files": legacy_meta.get("module_files") or {},
                "verification": legacy_snapshot.verify_snapshot(),
                "config_match": _snapshot_config_match(legacy_meta.get("snapshot_dir")),
                "config_sha256": _config_sha256(),
            }
            report["config"]["backend_versions"][scheme] = backend
            for case_result in case_results:
                for t in case_result["turns"]:
                    flag = "OK" if t["action_match"] else "MISMATCH"
                    print(
                        f"  {t['case_id']} turn {t['turn_index']}: "
                        f"expected={t['expected_action']} observed={t['observed_action']} "
                        f"[{flag}] {t['latency_ms'] / 1000:.1f}s",
                        flush=True,
                    )
            summary = compute_summary(case_results)
            entry = finalize_scheme(
                {"summary": summary, "cases": case_results},
                summary, model_available, model_error,
            )
            report["schemes"][scheme] = entry
            print(
                f"  汇总：action_match={summary.get('action_match_rate')} "
                f"must_ask={summary.get('must_ask_hit_rate')} "
                f"forbidden={summary.get('forbidden_violation_rate')} "
                f"errors={summary.get('error_turns')}"
            )
            continue

        case_results = []
        for i, case in enumerate(cases):
            print(f"  [{i + 1}/{len(cases)}] {case['id']}", flush=True)
            try:
                if scheme == "direct_rag":
                    turns = run_direct_rag(case, rag_service, args.max_turns)
                else:
                    turns = run_multiturn(case, orchestrator, args.max_turns)
            except Exception as e:  # noqa: BLE001
                turns = [{
                    "case_id": case["id"], "turn_index": 0, "user": "", "error": safe_error(e),
                    "expected_action": None, "observed_action": "none", "action_match": False,
                    "must_ask_hit": None, "must_say_hit": None, "forbidden_hit": [],
                    "output": "", "output_preview": "", "tool_trajectory": [],
                    "tool_call_count": 0, "event_counts": {},
                    "tools_ok": [], "tools_all": [], "evidence_total": 0,
                    "evidence_unavailable": 0, "latency_ms": 0,
                }]
            for t in turns:
                flag = "OK" if t["action_match"] else "MISMATCH"
                print(
                    f"      turn {t['turn_index']}: expected={t['expected_action']} "
                    f"observed={t['observed_action']} [{flag}] {t['latency_ms'] / 1000:.1f}s",
                    flush=True,
                )
            case_results.append({"id": case["id"], "turns": turns})

        summary = compute_summary(case_results)
        entry = finalize_scheme({"summary": summary, "cases": case_results},
                                summary, model_available, model_error)
        report["schemes"][scheme] = entry
        print(
            f"  汇总：action_match={summary.get('action_match_rate')} "
            f"must_ask={summary.get('must_ask_hit_rate')} "
            f"forbidden={summary.get('forbidden_violation_rate')} "
            f"errors={summary.get('error_turns')}"
        )

    cases_sha256_after = legacy_snapshot.sha256_file(CASES_PATH)
    report["dataset_integrity"] = {
        "cases_sha256_before": cases_sha256,
        "cases_sha256_after": cases_sha256_after,
        "cases_unchanged": cases_sha256 == cases_sha256_after,
    }
    if not report["dataset_integrity"]["cases_unchanged"]:
        print("  警告：评测过程中 cases 文件被修改，结果不可比")

    timestamp = time.strftime("%Y%m%d_%H%M%S")
    output_path = os.path.join(RESULTS_DIR, f"multiturn_{timestamp}.json")
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    print(f"\n{'=' * 60}")
    print("三方案对比汇总")
    print(f"{'=' * 60}")
    for scheme in schemes:
        s = report["schemes"].get(scheme, {}).get("summary") or {}
        if not s:
            print(f"  {scheme:<12} 未产出结果：{report['schemes'].get(scheme, {}).get('blocked_reason')}")
            continue
        print(
            f"  {scheme:<12} turns={s.get('num_turns')} "
            f"action_match={s.get('action_match_rate')} "
            f"must_ask={s.get('must_ask_hit_rate')} "
            f"must_say={s.get('must_say_hit_rate')} "
            f"forbidden={s.get('forbidden_violation_rate')} "
            f"errors={s.get('error_turns')}"
        )
    print(f"\n报告已保存: {output_path}")


if __name__ == "__main__":
    main()
