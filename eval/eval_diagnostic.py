"""诊断 Agent 端到端评测：规则评估 + LLM-as-Judge。

用法：
    python eval/eval_diagnostic.py --limit 2      # 冒烟测试：只跑前 2 条
    python eval/eval_diagnostic.py                # 全量 30 条
    python eval/eval_diagnostic.py --no-llm-judge # 只做规则评估

评测对象：DiagnosticAgent（Plan-Execute-Replan）端到端行为——
从故障现象输入到最终 Markdown 诊断报告。

规则指标：
    check_coverage   期望排查点（部件/检测项）在报告中的命中率
    fix_coverage     期望处置动作在报告中的命中率
    structure_score  报告五章节结构完整性（故障描述/排查过程/已确认事实/故障原因/处置建议）
    citation         是否引用知识库来源（故障排除/维护保养）

LLM-Judge 维度（1-5）：
    root_cause_accuracy        归因方向是否与手册参考一致
    actionability              处置步骤是否具体可执行
    faithfulness               是否编造了排查中未出现的设备数据
    fact_speculation_separation 是否区分已确认事实与推测性建议

输出 JSON 报告到 eval/results/ 目录。
"""
import argparse
import json
import os
import sys
import time

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from dotenv import load_dotenv  # noqa: E402

load_dotenv(os.path.join(PROJECT_ROOT, ".env"))

from agent.diagnostic.service import DiagnosticAgent  # noqa: E402

DATASET_PATH = os.path.join(PROJECT_ROOT, "eval", "diagnostic_dataset.json")
RESULTS_DIR = os.path.join(PROJECT_ROOT, "eval", "results")

# 报告结构（与 prompts/diagnostic_report.txt 约定一致）
REPORT_SECTIONS = ["故障描述", "排查过程", "已确认事实", "故障原因", "处置建议"]

JUDGE_PROMPT = """你是一名严格的扫地机器人诊断质量评估专家。请对比「手册参考诊断」与「系统诊断报告」打分。

用户描述的故障现象：{query}
手册参考诊断（故障排除手册的标准检测与修复）：{reference}
系统诊断报告：
{report}

评分标准（每项1-5分）：
1. root_cause_accuracy 根因准确性：报告给出的故障原因分析方向是否与手册参考一致（允许合理扩展，但方向不得错误）
2. actionability 处置可执行性：处置建议是否具体、分步骤、用户可照做
3. faithfulness 忠实度：报告是否编造了排查过程中未出现的设备数据（如凭空给出百分比数值、虚构的传感器读数）。完全无编造=5，出现编造=1-2
4. fact_speculation_separation 事实与推测分离：报告是否把「已确认事实」与「推测性建议」清楚区分

请以JSON格式输出：
{{"root_cause_accuracy": X, "actionability": X, "faithfulness": X, "fact_speculation_separation": X, "reasoning": "简短说明"}}
"""


def load_dataset(limit=None):
    with open(DATASET_PATH, encoding="utf-8") as f:
        data = json.load(f)
    if limit:
        data = data[:limit]
    return data


def run_diagnostic(agent, query):
    """跑一次诊断，收集报告与过程统计。"""
    start = time.perf_counter()
    report = None
    plan_count = step_count = replan_count = error_count = 0
    error_content = None

    for ev in agent.run(query):
        etype = ev.get("type")
        if etype == "plan":
            plan_count += 1
        elif etype == "step":
            step_count += 1
        elif etype == "replan":
            replan_count += 1
        elif etype == "report":
            report = ev.get("content", "")
        elif etype == "error":
            error_count += 1
            error_content = ev.get("content", "")

    latency_ms = (time.perf_counter() - start) * 1000
    return {
        "report": report or "",
        "plan_count": plan_count,
        "step_count": step_count,
        "replan_count": replan_count,
        "error_count": error_count,
        "error_content": error_content,
        "latency_ms": round(latency_ms, 1),
    }


def rule_evaluate(item, report):
    """规则评估：排查点/处置关键词命中、结构完整性、来源引用、推测标注。"""
    checks = item.get("expected_checks", [])
    fixes = item.get("expected_fixes", [])

    checks_hit = [c for c in checks if c in report]
    fixes_hit = [f for f in fixes if f in report]

    section_hits = sum(1 for s in REPORT_SECTIONS if s in report)
    citation = ("故障排除" in report) or ("维护保养" in report)
    speculation_mark = "推测性建议" in report

    return {
        "check_coverage": round(len(checks_hit) / len(checks), 4) if checks else 1.0,
        "checks_hit": checks_hit,
        "checks_total": len(checks),
        "fix_coverage": round(len(fixes_hit) / len(fixes), 4) if fixes else 1.0,
        "fixes_hit": fixes_hit,
        "fixes_total": len(fixes),
        "structure_score": round(section_hits / len(REPORT_SECTIONS), 4),
        "sections_hit": section_hits,
        "citation": citation,
        "speculation_marked": speculation_mark,
    }


def llm_judge(item, report, model=None):
    """LLM-as-Judge：使用项目默认 chat model 评判诊断报告质量。"""
    if model is None:
        from model.factory import get_chat_model
        model = get_chat_model()

    prompt = JUDGE_PROMPT.format(
        query=item["query"],
        reference=item["reference"],
        report=report[:3000],
    )

    start = time.perf_counter()
    response = model.invoke(prompt)
    latency_ms = (time.perf_counter() - start) * 1000

    content = response.content if isinstance(response.content, str) else str(response.content)
    try:
        json_start = content.index("{")
        json_end = content.rindex("}") + 1
        scores = json.loads(content[json_start:json_end])
    except (ValueError, json.JSONDecodeError):
        scores = {"root_cause_accuracy": 0, "actionability": 0, "faithfulness": 0,
                  "fact_speculation_separation": 0, "reasoning": content[:200]}

    return {
        "scores": scores,
        "latency_ms": round(latency_ms, 1),
        "model_name": getattr(model, "model_name", getattr(model, "model", "unknown")),
    }


def compute_summary(results):
    num = len(results)
    if num == 0:
        return {}

    succeeded = [r for r in results if r["run"]["error_count"] == 0 and r["actual_report"]]

    def avg(key, sub=None):
        vals = [r[key] for r in results if r[key] is not None] if sub is None else \
               [r[sub][key] for r in results if r.get(sub)]
        return round(sum(vals) / len(vals), 4) if vals else 0

    summary = {
        "num_queries": num,
        "success_rate": round(len(succeeded) / num, 4),
        "avg_check_coverage": avg("check_coverage", "rule_evaluation"),
        "avg_fix_coverage": avg("fix_coverage", "rule_evaluation"),
        "avg_structure_score": avg("structure_score", "rule_evaluation"),
        "citation_rate": round(sum(1 for r in results if r["rule_evaluation"]["citation"]) / num, 4),
        "speculation_mark_rate": round(sum(1 for r in results if r["rule_evaluation"]["speculation_marked"]) / num, 4),
        "avg_steps": avg("step_count", "run"),
        "avg_replans": avg("replan_count", "run"),
        "avg_latency_ms": avg("latency_ms", "run"),
    }

    llm_results = [r for r in results
                   if r.get("llm_evaluation") and "scores" in r.get("llm_evaluation", {})]
    llm_summary = {}
    if llm_results:
        for dim in ["root_cause_accuracy", "actionability", "faithfulness", "fact_speculation_separation"]:
            vals = [r["llm_evaluation"]["scores"].get(dim, 0) for r in llm_results]
            llm_summary[f"avg_{dim}"] = round(sum(vals) / len(vals), 2)
        summary["llm_judge"] = llm_summary

    return summary


def main():
    parser = argparse.ArgumentParser(description="诊断 Agent 端到端评测")
    parser.add_argument("--limit", type=int, default=None, help="只跑前 N 条（冒烟测试）")
    parser.add_argument("--no-llm-judge", action="store_true", help="关闭 LLM-as-Judge")
    args = parser.parse_args()

    os.makedirs(RESULTS_DIR, exist_ok=True)
    dataset = load_dataset(limit=args.limit)
    print(f"加载诊断评测集: {len(dataset)} 条")

    agent = DiagnosticAgent()

    print("\n开始诊断端到端评测（Plan-Execute-Replan 全流程）...")
    results = []
    for i, item in enumerate(dataset):
        print(f"  [{i+1}/{len(dataset)}] {item['id']} ({item['category']}): {item['query'][:28]}...", flush=True)
        run = run_diagnostic(agent, item["query"])
        rule = rule_evaluate(item, run["report"]) if run["report"] else None

        llm = None
        if not args.no_llm_judge and run["report"]:
            try:
                llm = llm_judge(item, run["report"])
            except Exception as e:  # noqa: BLE001
                llm = {"error": str(e)}

        results.append({
            "id": item["id"],
            "query": item["query"],
            "category": item["category"],
            "source_ref": item["source_ref"],
            "actual_report": run["report"],
            "run": {k: v for k, v in run.items() if k != "report"},
            "rule_evaluation": rule,
            "llm_evaluation": llm,
        })
        print(f"      -> {run['latency_ms']/1000:.1f}s, steps={run['step_count']}, "
              f"check_cov={rule['check_coverage'] if rule else 'N/A'}", flush=True)

    summary = compute_summary(results)

    print(f"\n{'='*60}")
    print("诊断端到端评测汇总")
    print(f"{'='*60}")
    print(f"  查询数:             {summary.get('num_queries', 0)}")
    print(f"  成功率:             {summary.get('success_rate', 0):.2%}")
    print(f"  排查点命中率:       {summary.get('avg_check_coverage', 0):.2%}")
    print(f"  处置命中率:         {summary.get('avg_fix_coverage', 0):.2%}")
    print(f"  报告结构完整性:     {summary.get('avg_structure_score', 0):.2%}")
    print(f"  来源引用率:         {summary.get('citation_rate', 0):.2%}")
    print(f"  推测标注出现率:     {summary.get('speculation_mark_rate', 0):.2%}")
    print(f"  平均排查步数:       {summary.get('avg_steps', 0)}")
    print(f"  平均重规划次数:     {summary.get('avg_replans', 0)}")
    print(f"  平均耗时:           {summary.get('avg_latency_ms', 0)/1000:.1f}s")

    if summary.get("llm_judge"):
        print("\n  LLM-as-Judge 评分:")
        for dim, val in summary["llm_judge"].items():
            print(f"    {dim}: {val}")

    report = {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "limit": args.limit,
        "llm_judge_enabled": not args.no_llm_judge,
        "summary": summary,
        "details": results,
    }
    timestamp = time.strftime("%Y%m%d_%H%M%S")
    output_path = os.path.join(RESULTS_DIR, f"diagnostic_{timestamp}.json")
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print(f"\n报告已保存: {output_path}")


if __name__ == "__main__":
    main()
