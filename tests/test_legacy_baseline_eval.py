"""旧版评测基线（05）离线回归。

覆盖：
1. 快照来自基线 commit，且哈希与 docs/upgrade/baseline_inventory.md 记录一致；
2. 快照可独立复算，不依赖 git 之外的隐含状态；
3. legacy 子进程确实从快照加载旧版诊断代码（不是当前升级后的工作区代码）；
4. 判定结果保留完整输出、工具轨迹与调用数。
全程不调用真实模型、不下载模型。
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVAL_DIR = os.path.join(PROJECT_ROOT, "eval")


def _load(name):
    path = os.path.join(EVAL_DIR, f"{name}.py")
    spec = importlib.util.spec_from_file_location(f"eval_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


legacy_snapshot = _load("legacy_snapshot")


@pytest.fixture(scope="module")
def manifest():
    if shutil.which("git") is None:
        pytest.skip("未安装 git，无法提取基线快照")
    # 存在 Git 时，缺少基线提交或哈希不一致属于失败，不能静默跳过。
    return legacy_snapshot.ensure_snapshot()


def test_manifest_records_baseline_commit(manifest):
    assert manifest["baseline_commit"] == legacy_snapshot.BASELINE_COMMIT
    assert manifest["file_count"] > 0


def test_manifest_matches_documented_hashes(manifest):
    checks = manifest["documented_sha256"]
    assert checks
    for rel, item in checks.items():
        assert item["match"], f"{rel} 与基线清单记录不一致"


def test_verify_snapshot_recomputes_hashes(manifest):
    report = legacy_snapshot.verify_snapshot()
    assert report["verified"] is True
    assert report["mismatched"] == []


def test_snapshot_differs_from_current_worktree(manifest):
    """升级后的诊断图与基线不同，因此 legacy 必须走快照而非当前代码。"""
    for rel in ("agent/diagnostic/graph.py", "agent/diagnostic/service.py"):
        snap = os.path.join(legacy_snapshot.SNAPSHOT_DIR, rel.replace("/", os.sep))
        current = os.path.join(PROJECT_ROOT, rel.replace("/", os.sep))
        assert legacy_snapshot.sha256_file(snap) != legacy_snapshot.sha256_file(current)


def test_legacy_bridge_imports_from_snapshot(manifest):
    out_path = os.path.join(legacy_snapshot.SNAPSHOT_ROOT, "probe_test.json")
    try:
        proc = subprocess.run(
            [
                sys.executable,
                legacy_snapshot.bridge_path(),
                "--probe-only",
                "--snapshot", legacy_snapshot.SNAPSHOT_DIR,
                "--env-file", os.path.join(PROJECT_ROOT, ".env"),
                "--baseline-commit", legacy_snapshot.BASELINE_COMMIT,
                "--out", out_path,
            ],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )
        assert proc.returncode == 0, (proc.stderr or proc.stdout or "")[-500:]
        with open(out_path, encoding="utf-8") as f:
            data = json.load(f)
    finally:
        if os.path.isfile(out_path):
            os.remove(out_path)

    snapshot = os.path.normcase(os.path.abspath(legacy_snapshot.SNAPSHOT_DIR))
    files = data["module_files"]
    assert files
    for name, path in files.items():
        assert os.path.normcase(os.path.abspath(path)).startswith(snapshot), (
            f"{name} 未从冻结快照加载：{path}"
        )


def test_turn_result_keeps_output_and_tool_trajectory():
    module = _load("eval_multiturn")
    case = {"id": "case-x", "scenario_type": "smoke", "split": "dev"}
    turn = {"index": 1, "user": "扫地机不工作", "expected": {"next_action": "ask_info"}}
    events = [
        {"type": "question", "content": "请问设备型号是？"},
        {"type": "step", "content": "", "data": {"tool": "query_device_status", "index": 1, "available": True}},
        {"type": "step", "content": "", "data": {"tool": "query_device_logs", "index": 2, "available": False}},
        {"type": "report", "content": "报告" * 500},
    ]
    summary = module.summarize_events(events)
    result = module._turn_result(case, turn, module.classify_action(summary), summary, 12.5)

    assert result["output"] == summary["text"]
    assert len(result["output"]) > 400
    assert result["tool_call_count"] == 2
    assert [item["tool"] for item in result["tool_trajectory"]] == [
        "query_device_status", "query_device_logs",
    ]
    assert result["tool_trajectory"][1]["available"] is False
    assert result["latency_ms"] == 12.5


def test_stream_fragments_and_tool_pairs_are_scored_without_corruption():
    module = _load("eval_multiturn")
    summary = module.summarize_events([
        {"type": "message", "content": "请提供型"},
        {"type": "message", "content": "号"},
        {"type": "tool_start", "data": {"tool": "rag_summarize"}},
        {"type": "tool_end", "data": {"tool": "rag_summarize", "available": True}},
    ])
    assert summary["text"] == "请提供型号"
    assert summary["tools_all"] == ["rag_summarize"]
    assert summary["tools_ok"] == ["rag_summarize"]
    assert module.score_turn({"must_ask": ["型号"]}, "answer", summary["text"])["must_ask_hit"] == 1
    failed = module.summarize_events([
        {"type": "step", "data": {"tool": "query_error_code", "error_code": "TOOL_ARGUMENT_INVALID"}},
    ])
    assert failed["tools_ok"] == []
    assert failed["tools_all"] == ["query_error_code"]
    unconfirmed = module.summarize_events([
        {"type": "tool_start", "data": {"tool": "rag_summarize"}},
        {"type": "tool_end", "content": "工具调用失败，请稍后重试", "data": {"tool": "rag_summarize"}},
    ])
    assert unconfirmed["tools_all"] == ["rag_summarize"]
    assert unconfirmed["tools_ok"] == []


def test_multiturn_answer_resumes_diagnostic_instead_of_reclassifying_empty_query():
    module = _load("eval_multiturn")

    class OrchestratorProbe:
        def __init__(self):
            self.calls = []

        def execute(self, query, **kwargs):
            self.calls.append((query, kwargs.get("mode")))
            if len(self.calls) == 1:
                kwargs["sink"]["pending_question"] = {"slots": ["model"]}
                yield {"type": "question", "content": "型号？"}
            else:
                assert kwargs["answers"] == [{"slot": "model", "value": "X1 Omni"}]
                yield {"type": "report", "content": "已恢复诊断"}
            yield {"type": "done"}

    probe = OrchestratorProbe()
    case = {"id": "resume", "split": "dev", "turns": [
        {"index": 1, "user": "不吸尘", "expected": {}},
        {"index": 2, "user": "X1 Omni", "expected": {}},
    ]}
    result = module.run_multiturn(case, probe, 2)
    assert probe.calls == [("不吸尘", None), ("", "diagnostic")]
    assert result[1]["output"] == "已恢复诊断"


def test_finalize_scheme_never_reports_mock_as_quality():
    """模型不可用 / 全部轮次报错时必须 blocked，不能把降级输出当质量提升。"""
    module = _load("eval_multiturn")

    summary = {"num_turns": 1, "error_turns": 0}
    entry = module.finalize_scheme(
        {"summary": summary, "cases": []}, summary, False, "APIStatusError: 402 Insufficient Balance"
    )
    assert entry["status"] == "blocked"
    assert "402" in entry["blocked_reason"]
    assert entry.get("note")

    failed = {"num_turns": 2, "error_turns": 2, "error_samples": [{"error": "boom"}]}
    entry = module.finalize_scheme({"summary": failed, "cases": []}, failed, True, None)
    assert entry["status"] == "blocked"
    assert entry["blocked_reason"] == "boom"
