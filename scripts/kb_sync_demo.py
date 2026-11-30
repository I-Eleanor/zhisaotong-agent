"""知识库增量同步 / 更新期一致性：可重复离线演示。

演示只用 FakeEmbeddings + 真实临时 Chroma / SQLite，全部落在 D 盘临时目录
（默认 D:\\temp\\kb-sync-demo），不读项目 data/、不写 C 盘、不联网、不调用付费模型。

演示顺序（每一步都打印可核对的事实）：
    1. 准备临时语料（V1）
    2. V1 查询命中
    3. 慢更新（模拟新 Embedding 计算数秒）中：V1 仍可查，不出现半成品
    4. 更新发布：V2 生效，旧内容不再命中
    5. 更新失败：活动版本仍是 V2，检索不受影响
    6. 删除文档后发布：被删内容不再命中
    7. 重启（新实例）读活动代号：仍是最后成功版本，结果绑定该代号

用法：
    python scripts/kb_sync_demo.py
    python scripts/kb_sync_demo.py --root D:\\temp\\kb-sync-demo-2
退出码：0 = 全部步骤符合预期；1 = 有断言失败（打印失败步骤）。
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import sys
import threading
import time
import traceback
from datetime import datetime

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)


class FakeEmbeddings:
    """确定性向量：同一文本永远同一向量；只用于证明索引一致性，不代表语义召回。"""

    def __init__(self, dim: int = 32):
        self.dim = dim
        self.kb_embedding_identity = f"demo:sha256-v1:dim={dim}"

    def _vec(self, text: str):
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        return [float((b % 100) / 50.0 - 1.0) for b in digest[: self.dim]]

    def embed_documents(self, texts):
        return [self._vec(t) for t in texts]

    def embed_query(self, text):
        return self._vec(text)


class GatedEmbeddings(FakeEmbeddings):
    """慢计算：进入 embed_documents 后停住，直到演示主动放行（模拟 3 秒 Embedding）。"""

    def __init__(self, dim: int = 32, delay: float = 0.0):
        super().__init__(dim=dim)
        self.delay = max(0.0, float(delay))
        self.started = threading.Event()
        self.gate = threading.Event()

    def embed_documents(self, texts):
        self.started.set()
        if not self.gate.wait(30):
            raise RuntimeError("demo gate timeout")
        if self.delay:
            time.sleep(self.delay)
        return super().embed_documents(texts)


class FailingEmbeddings(FakeEmbeddings):
    def embed_documents(self, texts):
        raise RuntimeError("demo: simulated embedding failure")


def _fail(message: str):
    raise AssertionError(message)


def _expect(condition, message: str, detail: str = ""):
    if not condition:
        _fail(f"{message} {detail}".strip())


def _contents(docs):
    return [doc.page_content for doc in docs]


class Demo:
    def __init__(self, root: str, delay: float = 0.0):
        self.root = os.path.abspath(root)
        self.delay = max(0.0, float(delay))
        self.run_dir = os.path.join(
            self.root, f"run-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        )
        self.data_dir = os.path.join(self.run_dir, "kb")
        self.chroma_dir = os.path.join(self.run_dir, "chroma")
        self.settings = self._settings()
        self.steps: list[str] = []

    def _settings(self) -> dict:
        from utils.config_handler import chroma_conf

        settings = dict(chroma_conf)
        settings.update({
            "data_path": self.data_dir,
            "persist_directory": self.chroma_dir,
            "collection_name": "agent",
            "md5_hex_store": os.path.join(self.run_dir, "md5.text"),
            "allow_knowledge_file_type": ["txt"],
            "chunk_size": 120,
            "chunk_overlap": 0,
            "separators": ["\n", "。", ""],
        })
        sync = dict(chroma_conf.get("kb_sync") or {})
        sync.update({
            "manifest_db": os.path.join(self.run_dir, "kb_manifest.db"),
            "generation_db": os.path.join(self.run_dir, "kb_generations.db"),
            "scratch_dir": self.run_dir,
            "collection_prefix": "agent_gen_",
            "read_retries": 2,
            "retry_interval_seconds": 0.01,
            "max_retained_generations": 8,
            "max_total_chunks": 20000,
            "build_lock_stale_seconds": 60,
        })
        settings["kb_sync"] = sync
        return settings

    # ------------------------------------------------------------ 基础设施
    def _make_store(self, embeddings=None):
        import rag.vector_store as vmod
        from rag.vector_store import VectorStoreService

        vmod.chroma_conf = self.settings
        return VectorStoreService(
            embedding_function=embeddings or FakeEmbeddings(),
            persist_directory=self.chroma_dir,
            collection_name="agent",
        )

    def _write(self, name: str, text: str):
        path = os.path.join(self.data_dir, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)

    def _remove(self, name: str):
        os.remove(os.path.join(self.data_dir, name))

    def _report(self, label: str, result):
        counts = result.counts or {}
        print(
            f"    [{label}] status={result.status} published={result.published} "
            f"generation={result.generation} active={result.active_after} "
            f"documents={result.document_count} chunks={result.chunk_count} "
            f"reused={result.reused_chunk_count} embedded={result.embedded_chunk_count} "
            f"counts={counts}"
        )
        if result.error:
            print(f"    [{label}] error={result.error}")
        return result

    def _query(self, vs, query: str):
        docs = vs.search_with_scores(query)
        generations = {doc.metadata.get("generation") for doc in docs}
        print(f"    query={query!r} hits={len(docs)} generations={generations}")
        for doc in docs:
            print(f"      - {doc.metadata.get('source_file')}#{doc.metadata.get('chunk_index')}: "
                  f"{doc.page_content.strip()[:60]}")
        return docs

    # ------------------------------------------------------------ 演示步骤
    def step1_prepare(self):
        os.makedirs(self.data_dir, exist_ok=True)
        self._write("保养.txt", "V1：滤网每三个月更换一次，用软布清理灰尘。\n")
        self._write("电池.txt", "电池避免长期亏电，建议两到三年更换。\n")
        print(f"[1] 临时语料已准备：{self.data_dir}")
        print("    文件：保养.txt（V1 三个月）、电池.txt")
        self.steps.append("1. corpus")

    def step2_v1(self, vs):
        first = self._report("build V1", vs.rebuild())
        _expect(first.published and first.generation == 1, "V1 应发布为第 1 代")
        docs = self._query(vs, "滤网")
        _expect(any("V1" in text for text in _contents(docs)), "V1 查询应命中「三个月」版本")
        _expect({d.metadata.get("generation") for d in docs} == {1}, "结果应绑定第 1 代")
        self.steps.append("2. v1 query")
        return first

    def step3_slow_update(self, vs):
        self._write("保养.txt", "V2：滤网每六个月更换一次，先清尘盒再检查滤网。\n")
        slow = GatedEmbeddings(delay=self.delay)
        builder = self._make_store(slow)
        box: dict = {}
        worker = threading.Thread(
            target=lambda: box.setdefault("result", builder.rebuild()), name="demo-build"
        )
        worker.start()
        _expect(slow.started.wait(15), "慢更新应进入 Embedding 阶段")
        print("[3] 慢更新进行中（Embedding 未完成）：")
        docs = self._query(vs, "滤网")
        _expect(any("V1" in text for text in _contents(docs)), "构建期间旧版必须继续可查")
        _expect(all("V2" not in text for text in _contents(docs)), "构建期间不得出现半成品")
        _expect(vs.generation_status()["active_generation"] == 1, "构建期间活动指针不得变化")

        slow.gate.set()
        worker.join(30)
        _expect(not worker.is_alive(), "慢更新应在放行后结束")
        second = self._report("build V2", box["result"])
        _expect(second.published and second.generation == 2, "慢更新应发布为第 2 代")
        docs = self._query(vs, "滤网")
        _expect(any("V2" in text for text in _contents(docs)), "发布后应命中 V2")
        _expect(all("V1" not in text for text in _contents(docs)), "发布后旧内容不再命中")
        _expect({d.metadata.get("generation") for d in docs} == {2}, "发布后结果绑定第 2 代")
        builder.close()
        self.steps.append("3. slow update")
        return second

    def step4_failed_update(self, vs):
        self._write("保养.txt", "V3：滤网每十二个月更换一次（这是一次会失败的更新）。\n")
        failing = self._make_store(FailingEmbeddings())
        failed = self._report("build failed", failing.rebuild())
        _expect(not failed.published and failed.status == "failed", "失败更新不得发布")
        _expect(vs.generation_status()["active_generation"] == 2, "失败后活动指针仍为第 2 代")
        docs = self._query(vs, "滤网")
        _expect(any("V2" in text for text in _contents(docs)), "失败后 V2 继续服务")
        _expect(all("十二个月" not in text for text in _contents(docs)), "失败版本内容不得可见")
        failing.close()
        # 失败不会回滚源文件：把语料恢复成 V2，继续演示删除语义
        self._write("保养.txt", "V2：滤网每六个月更换一次，先清尘盒再检查滤网。\n")
        self.steps.append("4. failed update")

    def step5_delete(self, vs):
        self._remove("电池.txt")
        third = self._report("build after delete", vs.rebuild())
        _expect(third.published, "删除后应成功发布新一代")
        _expect(third.active_after == third.generation, "发布后活动指针应指向新一代")
        print("[5] 删除电池.txt 并发布后：")
        docs = self._query(vs, "电池 亏电")
        _expect(all("电池" not in text for text in _contents(docs)), "被删内容不得再命中")
        self.steps.append("5. delete")
        return third

    def step6_restart(self, vs, expected_generation: int):
        vs.close()
        restarted = self._make_store(FakeEmbeddings())
        try:
            status = restarted.generation_status()
            print(f"[6] 重启后读取活动代号：active={status['active_generation']} "
                  f"collection={status['active_collection']} "
                  f"documents={status['active_document_count']}")
            _expect(
                status["active_generation"] == expected_generation,
                "重启后应读到最后成功活动代",
            )
            docs = restarted.search_with_scores("滤网")
            _expect(any("V2" in text for text in _contents(docs)), "重启后仍可检索 V2")
            _expect(
                {d.metadata.get("generation") for d in docs} == {expected_generation},
                "重启后结果仍绑定活动代号",
            )
        finally:
            restarted.close()
        self.steps.append("6. restart")

    def run(self) -> int:
        if os.path.isdir(self.run_dir):
            shutil.rmtree(self.run_dir)
        os.makedirs(self.data_dir, exist_ok=True)
        print(f"演示目录（仅在 D 盘临时区）：{self.run_dir}")
        vs = self._make_store(FakeEmbeddings())
        try:
            self.step1_prepare()
            self.step2_v1(vs)
            self.step3_slow_update(vs)
            self.step4_failed_update(vs)
            third = self.step5_delete(vs)
            self.step6_restart(vs, third.active_after)
        except AssertionError as exc:
            print(f"\nDEMO FAILED：{exc}")
            traceback.print_exc()
            return 1
        finally:
            vs.close()
        print("\nDEMO PASS：无空窗更新、失败保旧、删除语义与重启恢复均符合预期")
        print("限制：FakeEmbeddings 只证明索引增量/发布/绑定的工程行为，")
        print("      不代表真实语义召回质量、LLM 回答准确率或生产延迟。")
        print(f"临时库保留在 {self.run_dir}（可删除；不触碰项目 data/ 与 chroma_db）")
        return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="知识库增量同步离线演示（D 盘临时库）")
    parser.add_argument("--root", default=r"D:\temp\kb-sync-demo",
                        help="演示根目录（默认 D:\\temp\\kb-sync-demo；拒绝 C 盘）")
    parser.add_argument("--sleep", type=float, default=0.0,
                        help="慢更新停顿时长（秒），默认 0 表示只等事件、不停顿")
    args = parser.parse_args(argv)

    root = os.path.abspath(args.root)
    if root.lower().startswith("c:"):
        print("拒绝在 C 盘生成演示数据；请把 --root 指到 D 盘或其它非系统盘。")
        return 2
    return Demo(root, delay=args.sleep).run()


if __name__ == "__main__":
    sys.exit(main())
