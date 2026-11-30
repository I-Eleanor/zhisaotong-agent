"""冻结旧版评测基线：从基线 commit 提取只读代码快照并逐文件校验。

背景：升级后的诊断图与旧版同名（`agent/diagnostic/*`），若 `legacy` 方案直接
调用当前 `Orchestrator`，测到的其实是升级后的代码，对比结论不成立。
本模块用 `git archive` 从基线 commit 提取一份代码快照到
`eval/.legacy_baseline/<commit12>/`，再由 `eval/legacy_bridge.py` 在子进程里
以该目录为 import 根运行旧版诊断 Agent。

约束（与任务一致）：
- 只读基线 HEAD `b701eb75ddb51080e899fb6142875944557ae9bc`，**不** checkout /
  reset / stash，工作区未提交成果保持原样；
- 快照内每个文件记录 SHA256，并与 `docs/upgrade/baseline_inventory.md`
  记录的哈希交叉核对，可独立复算；
- 运行时数据（向量库 / 设备 CSV）不复制，由子进程以项目根为工作目录读取，
  保证与 direct_rag / multiturn 使用同一份语料。

用法：
    python -c "from eval.legacy_snapshot import ensure_snapshot; print(ensure_snapshot()['baseline_commit'])"
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

BASELINE_COMMIT = "b701eb75ddb51080e899fb6142875944557ae9bc"
BASELINE_COMMIT_SHORT = BASELINE_COMMIT[:12]

SNAPSHOT_ROOT = os.path.join(PROJECT_ROOT, "eval", ".legacy_baseline")
SNAPSHOT_DIR = os.path.join(SNAPSHOT_ROOT, BASELINE_COMMIT_SHORT)
MANIFEST_NAME = "snapshot_manifest.json"
MANIFEST_PATH = os.path.join(SNAPSHOT_DIR, MANIFEST_NAME)

# 只提取运行旧版诊断链路所需的代码/配置；不含 api / tests / scripts / frontend。
EXTRACT_PATHS = ("agent", "rag", "model", "utils", "config", "prompts", "mcp_server", "data")

# 基线记录中未纳入版本控制、但运行时需要的环境数据：从项目目录镜像过去。
MIRRORED_RUNTIME_DIRS = ("data/extermal",)

# docs/upgrade/baseline_inventory.md §1.1 记录的 SHA256（独立交叉核对锚点）。
DOCUMENTED_SHA256 = {
    "agent/diagnostic/service.py": "71C8E13FD63CFDAFB81DD0828FDA2570C9928C8C423C1EEBE45D65C35E7248F4",
    "agent/diagnostic/tool_router.py": "D9F90C77C6AC30B28AF225A30BD62235F49ACB13B8F8C99694F4815F9155A515",
    "prompts/diagnostic_report.txt": "208D699AC40107755D28DC8C79C48FCB6952E7264B0183EEA00F70CADC3F769E",
    "config/rag.yml": "09275EE7C005E4F9B26ECC2F4F768C18C3C518E46670712FB4058575B6A1C8AC",
    "config/chroma.yml": "23A80001B2CDCDB5F5A802771596077DDF5102B29B342B91E1BD5C979C542871",
}


class LegacyBaselineError(RuntimeError):
    """基线快照不可用（git 缺失、commit 不存在、哈希校验失败等）。"""


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def _git(*args: str) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", PROJECT_ROOT, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
    except FileNotFoundError as e:
        raise LegacyBaselineError("未找到 git，无法提取基线快照") from e
    except subprocess.TimeoutExpired as e:
        raise LegacyBaselineError("git 命令超时，无法提取基线快照") from e
    if proc.returncode != 0:
        raise LegacyBaselineError(
            f"git {' '.join(args)} 失败：{(proc.stderr or '').strip()[:200]}"
        )
    return proc.stdout


def git_head() -> str:
    """当前工作区 HEAD（仅用于报告版本信息，不参与快照提取）。"""
    try:
        return _git("rev-parse", "HEAD").strip()
    except LegacyBaselineError:
        return ""


def worktree_dirty() -> bool:
    try:
        return bool(_git("status", "--porcelain").strip())
    except LegacyBaselineError:
        return False


def _iter_files(root: str):
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            path = os.path.join(dirpath, name)
            yield os.path.relpath(path, root).replace(os.sep, "/"), path


def _build_manifest(root: str) -> dict:
    files = {rel: sha256_file(path) for rel, path in sorted(_iter_files(root))}
    checks = {}
    for rel, expected in DOCUMENTED_SHA256.items():
        actual = files.get(rel)
        checks[rel] = {
            "expected": expected,
            "actual": actual,
            "match": actual == expected,
        }
    mismatched = [rel for rel, item in checks.items() if not item["match"]]
    if mismatched:
        raise LegacyBaselineError(f"基线快照与记录哈希不一致：{mismatched}")
    return {
        "baseline_commit": BASELINE_COMMIT,
        "git_head": git_head(),
        "worktree_dirty": worktree_dirty(),
        "extracted_paths": list(EXTRACT_PATHS),
        "mirrored_runtime_dirs": list(MIRRORED_RUNTIME_DIRS),
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "file_count": len(files),
        "files": files,
        "documented_sha256": checks,
    }


def _verify_manifest(manifest: dict) -> bool:
    files = manifest.get("files") or {}
    if not files:
        return False
    for rel, expected in files.items():
        path = os.path.join(SNAPSHOT_DIR, rel.replace("/", os.sep))
        if not os.path.isfile(path) or sha256_file(path) != expected:
            return False
    return True


def _mirror_runtime_dirs(root: str) -> None:
    for rel in MIRRORED_RUNTIME_DIRS:
        src = os.path.join(PROJECT_ROOT, rel.replace("/", os.sep))
        if not os.path.isdir(src):
            continue
        dst = os.path.join(root, rel.replace("/", os.sep))
        shutil.copytree(src, dst, dirs_exist_ok=True)


def _extract(force: bool = False) -> dict:
    if os.path.isdir(SNAPSHOT_DIR) and not force:
        try:
            with open(MANIFEST_PATH, encoding="utf-8") as f:
                manifest = json.load(f)
            if manifest.get("baseline_commit") == BASELINE_COMMIT and _verify_manifest(manifest):
                return manifest
        except (OSError, json.JSONDecodeError):
            pass

    os.makedirs(SNAPSHOT_ROOT, exist_ok=True)
    stamp = f"{int(time.time() * 1000)}"
    tmp_dir = os.path.join(SNAPSHOT_ROOT, f".tmp-{stamp}")
    tar_path = os.path.join(SNAPSHOT_ROOT, f".tmp-{stamp}.tar")
    try:
        _git("-c", "core.autocrlf=false", "archive", "--format=tar", "-o", tar_path, BASELINE_COMMIT, "--", *EXTRACT_PATHS)
        os.makedirs(tmp_dir, exist_ok=True)
        with tarfile.open(tar_path) as tf:
            tf.extractall(tmp_dir, filter="data")
        _mirror_runtime_dirs(tmp_dir)
        manifest = _build_manifest(tmp_dir)
        with open(os.path.join(tmp_dir, MANIFEST_NAME), "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)
        if os.path.isdir(SNAPSHOT_DIR):
            shutil.rmtree(SNAPSHOT_DIR)
        os.replace(tmp_dir, SNAPSHOT_DIR)
        return manifest
    finally:
        if os.path.isfile(tar_path):
            os.remove(tar_path)
        if os.path.isdir(tmp_dir):
            shutil.rmtree(tmp_dir, ignore_errors=True)


def ensure_snapshot(force: bool = False) -> dict:
    """确保只读快照存在且哈希一致；返回 manifest。"""
    return _extract(force=force)


def verify_snapshot() -> dict:
    """独立复算快照哈希，返回可写入报告的核对结果。"""
    if not os.path.isfile(MANIFEST_PATH):
        raise LegacyBaselineError("快照 manifest 不存在，请先执行 ensure_snapshot()")
    with open(MANIFEST_PATH, encoding="utf-8") as f:
        manifest = json.load(f)
    mismatched = []
    for rel, expected in (manifest.get("files") or {}).items():
        path = os.path.join(SNAPSHOT_DIR, rel.replace("/", os.sep))
        actual = sha256_file(path) if os.path.isfile(path) else None
        if actual != expected:
            mismatched.append({"file": rel, "expected": expected, "actual": actual})
    documented_ok = all(
        item.get("match") for item in (manifest.get("documented_sha256") or {}).values()
    )
    return {
        "baseline_commit": manifest.get("baseline_commit"),
        "snapshot_dir": SNAPSHOT_DIR,
        "manifest_path": MANIFEST_PATH,
        "file_count": manifest.get("file_count"),
        "mismatched": mismatched,
        "verified": not mismatched and documented_ok,
    }


def bridge_path() -> str:
    return os.path.join(PROJECT_ROOT, "eval", "legacy_bridge.py")


def run_legacy_cases(cases: list, max_turns: int, timeout_seconds: float = 3600.0) -> dict:
    """在冻结快照子进程中执行 legacy 方案，返回逐轮原始事件（未判分）。

    cases 只传用户输入与轮次索引，期望/判定字段不下发，避免旧版实现"看到答案"。
    """
    manifest = ensure_snapshot()
    jobs_dir = os.path.join(SNAPSHOT_ROOT, "jobs")
    os.makedirs(jobs_dir, exist_ok=True)
    stamp = f"{int(time.time() * 1000)}"
    job_path = os.path.join(jobs_dir, f"job_{stamp}.json")
    out_path = os.path.join(jobs_dir, f"out_{stamp}.json")

    payload = {
        "baseline_commit": BASELINE_COMMIT,
        "max_turns": max_turns,
        "cases": [
            {
                "id": case["id"],
                "turns": [
                    {"index": turn.get("index"), "user": turn.get("user")}
                    for turn in case.get("turns", [])[:max_turns]
                ],
            }
            for case in cases
        ],
    }
    try:
        with open(job_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        proc = subprocess.run(
            [
                sys.executable,
                bridge_path(),
                "--cases", job_path,
                "--out", out_path,
                "--snapshot", SNAPSHOT_DIR,
                "--env-file", os.path.join(PROJECT_ROOT, ".env"),
                "--baseline-commit", BASELINE_COMMIT,
            ],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
        )
        if proc.returncode != 0 or not os.path.isfile(out_path):
            detail = (proc.stderr or proc.stdout or "").strip()[-500:]
            raise LegacyBaselineError(f"legacy 子进程执行失败（exit={proc.returncode}）：{detail}")
        with open(out_path, encoding="utf-8") as f:
            result = json.load(f)
    except subprocess.TimeoutExpired as e:
        raise LegacyBaselineError(f"legacy 子进程超时（>{timeout_seconds:.0f}s）") from e
    finally:
        for path in (job_path, out_path):
            if os.path.isfile(path):
                os.remove(path)

    result.setdefault("meta", {})
    result["meta"].update({
        "baseline_commit": manifest.get("baseline_commit"),
        "snapshot_dir": SNAPSHOT_DIR,
        "manifest_path": MANIFEST_PATH,
    })
    return result
