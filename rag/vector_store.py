import contextlib
import math
import os
import threading
import uuid
import warnings
import weakref

import chromadb
from langchain_chroma import Chroma
from langchain_core.documents import Document
from langchain_text_splitters import RecursiveCharacterTextSplitter

from model.factory import get_embed_model
from rag.kb_generation import GenerationStore, resolve_generation_db_path
from utils.config_handler import chroma_conf, rag_conf
from utils.exceptions import RetrievalError
from utils.file_handler import get_file_md5_hex, listdir_with_allowed_type, pdf_loader, txt_loader
from utils.logger_handler import logger, safe_exception_fields
from utils.path_tool import get_abs_path


class _GenerationResources:
    def __init__(self):
        self.lock = threading.RLock()
        self.maintenance_lock = threading.Lock()
        self.readers: dict[str, int] = {}


_resources_lock = threading.Lock()
_resources = weakref.WeakValueDictionary()


def _generation_resources(db_path: str) -> _GenerationResources:
    key = os.path.normcase(os.path.realpath(db_path))
    with _resources_lock:
        resources = _resources.get(key)
        if resources is None:
            resources = _GenerationResources()
            _resources[key] = resources
        return resources


def _normalize_relevance_score(raw) -> float | None:
    """把底层相关性分数归一化到 [0, 1]，越高越相关；无法解析时返回 None（表示未知）。

    不同距离度量（cosine / l2 / ip）产生的原始分数范围不同，且可能为负或大于 1，
    统一做钳制保证语义稳定：负分（不相关）→ 0，越界正分 → 1。
    """
    try:
        score = float(raw)
    except (TypeError, ValueError):
        return None
    if math.isnan(score) or math.isinf(score):
        return None
    return max(0.0, min(1.0, score))


class _GenerationRetriever:
    """按活动代号检索的 retriever：每次 invoke 重新解析活动集合。

    容器 / Agent 可能长期持有 retriever 对象，不能让它永远抓住旧集合；
    每次调用只读取当前活动代号，一次查询内的召回、过滤、元数据属于同一代。
    """

    def __init__(self, service: "VectorStoreService", k: int, source_files):
        self._service = service
        self._k = k
        self._source_files = source_files

    def invoke(self, query, config=None, **kwargs):
        return self._service.search_with_scores(
            query, k=self._k, source_files=self._source_files
        )

    def get_relevant_documents(self, query, **kwargs):
        return self.invoke(query)


class VectorStoreService:
    def __init__(self, embedding_function=None, persist_directory: str | None = None, collection_name: str | None = None):
        # 配置快照：构建器按实例配置工作，测试可整体替换而无需改全局模块状态
        self.settings = dict(chroma_conf)
        self.rag_settings = dict(rag_conf)
        self.embedding_function = embedding_function or get_embed_model()
        self._unidentified_embedding = self.embedding_function
        self._unidentified_embedding_id = f"unidentified:{uuid.uuid4().hex}"
        persist = persist_directory or self.settings["persist_directory"]
        self.persist_directory = persist if os.path.isabs(persist) else get_abs_path(persist)
        self.collection_name = collection_name or self.settings["collection_name"]

        # 所有代号集合共用同一个 Chroma 客户端（同一持久化目录）
        self._client = chromadb.PersistentClient(path=self.persist_directory)
        self._store = GenerationStore(
            resolve_generation_db_path(
                self.persist_directory, self.settings.get("kb_sync") or {}
            )
        )
        self._chroma_cache: dict[str, Chroma] = {}
        self._resources = _generation_resources(self._store.db_path)
        self._readers = self._resources.readers
        self._resource_lock = self._resources.lock
        self._legacy_checked = False

        # 旧集合（agent）：保留原行为，既是旧库兼容入口，也是首次构建前的兜底目标
        self.vector_store = Chroma(
            collection_name=self.collection_name,
            embedding_function=self.embedding_function,
            client=self._client,
            # 新建集合显式声明 cosine 空间，保证 relevance score 语义为余弦相似度；
            # 对已存在的集合（如早期 l2 集合）该参数会被忽略，不影响现有数据。
            collection_metadata={"hnsw:space": "cosine"},
        )

        self.spliter = RecursiveCharacterTextSplitter(
            chunk_size=self.settings["chunk_size"],
            chunk_overlap=self.settings["chunk_overlap"],
            separators=self.settings["separators"],
            length_function=len,
        )

    # ------------------------------------------------- 代号状态与资源
    @property
    def generation_store(self) -> GenerationStore:
        return self._store

    @property
    def chroma_client(self):
        return self._client

    @property
    def generation_resource_lock(self):
        """同库实例共享：活动目标选择、读者注册及维护删除必须持有此锁。"""
        return self._resource_lock

    @property
    def generation_maintenance_lock(self):
        """同库进程内构建与维护互斥，不随持久化锁租期过期而被接管。"""
        return self._resources.maintenance_lock

    def embedding_identity(self) -> str:
        """稳定身份由模型显式声明；未知注入实例只允许本服务实例内复用。

        包装器应转发被包装模型的 kb_embedding_identity；计数/阻塞子类可继承该值。
        未声明身份的模型在重启、更换实例后全量重算，不按类名或维度猜测语义。
        """
        identity = getattr(self.embedding_function, "kb_embedding_identity", None)
        if isinstance(identity, str) and identity:
            return identity
        if self._unidentified_embedding is not self.embedding_function:
            self._unidentified_embedding = self.embedding_function
            self._unidentified_embedding_id = f"unidentified:{uuid.uuid4().hex}"
        return self._unidentified_embedding_id

    def close(self) -> None:
        """释放代号库连接（Chroma 客户端由进程统一回收，不在这里强制关闭）。"""
        with self._resource_lock:
            self._chroma_cache.clear()
        self._store.close()

    def is_collection_in_use(self, collection_name: str) -> bool:
        """进程内读者引用计数：有在途查询时维护清理不删该集合。"""
        with self._resource_lock:
            return self._readers.get(collection_name, 0) > 0

    def _open_active_collection(self, name: str) -> Chroma:
        with self._resource_lock:
            chroma = self._chroma_cache.get(name)
            if chroma is None:
                try:
                    # 指针指向的集合必须已存在；不存在时明确报错，绝不静默创建空集合造成空窗
                    chroma = Chroma(
                        client=self._client,
                        collection_name=name,
                        embedding_function=self.embedding_function,
                        create_collection_if_not_exists=False,
                    )
                except Exception as e:
                    logger.error({
                        "event": "kb_active_collection_unavailable",
                        "collection": name,
                        **safe_exception_fields(e),
                    })
                    raise RetrievalError("活动知识索引不可用", original=e) from e
                self._chroma_cache[name] = chroma
            return chroma

    def _legacy_chunk_count(self) -> int:
        return len(self.vector_store.get(include=[]).get("ids", []))

    def _adopt_legacy_once(self) -> None:
        """首次使用时把已有旧集合登记为活动代（不搬移、不删除任何向量）。"""
        if self._legacy_checked:
            return
        with self._resource_lock:
            if self._legacy_checked:
                return
            self._legacy_checked = True
            try:
                if self._store.get_active() is not None:
                    return
                count = self._legacy_chunk_count()
                if count > 0:
                    self._store.adopt_legacy(
                        collection_name=self.collection_name, chunk_count=count
                    )
                    logger.info({
                        "event": "kb_legacy_collection_adopted",
                        "collection": self.collection_name,
                        "chunk_count": count,
                    })
            except Exception as e:
                # 接入失败不影响检索：本次回退到旧集合直读
                logger.warning({
                    "event": "kb_legacy_adopt_failed",
                    **safe_exception_fields(e),
                })

    def _active_target(self) -> tuple[int | None, Chroma, str]:
        try:
            active = self._store.get_active()
        except Exception as e:
            raise RetrievalError("活动索引状态不可读", original=e) from e
        if active is None:
            self._adopt_legacy_once()
            try:
                active = self._store.get_active()
            except Exception as e:
                raise RetrievalError("活动索引状态不可读", original=e) from e
        if active is None:
            return None, self.vector_store, self.collection_name
        generation, name = active
        record = self._store.get(generation) or {}
        if not record.get("legacy") and record.get("embedding_id") != self.embedding_identity():
            raise RetrievalError("查询模型与活动知识索引不兼容，请使用原模型查询或完成重建后再切换")
        return generation, self._open_active_collection(name), name

    @contextlib.contextmanager
    def _active_view(self):
        with self._resource_lock:
            generation, chroma, name = self._active_target()
            self._readers[name] = self._readers.get(name, 0) + 1
        try:
            yield generation, chroma
        finally:
            with self._resource_lock:
                self._readers[name] = max(0, self._readers.get(name, 1) - 1)

    # ------------------------------------------------- 检索接口
    @staticmethod
    def _build_source_filter(source_files: list[str] | tuple[str, ...] | str | None) -> dict | None:
        """构造 Chroma 元数据过滤条件，用于把检索范围限定在指定知识库文件内。"""
        if not source_files:
            return None

        if isinstance(source_files, str):
            source_files = [source_files]

        source_files = [s for s in source_files if s]
        if not source_files:
            return None

        if len(source_files) == 1:
            return {"source_file": source_files[0]}

        return {"source_file": {"$in": list(source_files)}}

    def get_retriever(self, k: int | None = None, source_files: list[str] | str | None = None):
        """获取检索器。

        返回的 retriever 在每次 invoke 时解析当前活动代号，不会长期握住旧集合。
        :param k: 召回数量，默认取配置中的 k
        :param source_files: 可选，将检索范围限定在指定的知识库文件（用于诊断类定向检索）
        """
        return _GenerationRetriever(self, k or self.settings["k"], source_files)

    def search_with_scores(self, query: str, k: int | None = None, source_files: list[str] | str | None = None) -> list[Document]:
        """带相关性分数的检索：向量相关性分数写入 metadata['relevance_score']。

        一次调用固定一个活动代号：query 向量、source_file 过滤、元数据与引用同代。
        :param k: 召回数量，默认取配置中的 k
        :param source_files: 可选，将检索范围限定在指定的知识库文件
        """
        search_kwargs: dict = {"k": k or self.settings["k"]}

        source_filter = self._build_source_filter(source_files)
        if source_filter:
            search_kwargs["filter"] = source_filter

        # 底层分数可能落在 [0,1] 之外（取决于距离度量与向量是否归一化），
        # langchain 会发出 UserWarning；这里统一钳制到 [0,1]，故屏蔽该告警。
        with self._active_view() as (generation, chroma), warnings.catch_warnings():
            warnings.filterwarnings("ignore", message="Relevance scores must be between 0 and 1")
            scored_pairs = chroma.similarity_search_with_relevance_scores(query, **search_kwargs)

        documents: list[Document] = []
        for doc, raw_score in scored_pairs:
            score = _normalize_relevance_score(raw_score)
            if score is None:
                doc.metadata.pop("relevance_score", None)
            else:
                doc.metadata["relevance_score"] = score
            # 结果绑定本次查询实际命中的代号：调用方可用它核对「这批引用来自哪一代」，
            # 发布切换后不会把新旧代的块混在同一份来源列表里。旧集合兜底路径没有代号，不写该字段。
            if generation is not None:
                doc.metadata["generation"] = generation
            documents.append(doc)
        return documents

    def count(self) -> int:
        """返回活动集合中的文档块数量（公开接口，供健康检查等使用）。

        langchain-chroma 未暴露计数方法，这里通过公开的 get() 取回全部 id 计数，
        不触碰底层私有属性；知识库规模（数千块）下仅取 id 的开销可接受。
        """
        with self._active_view() as (_generation, chroma):
            result = chroma.get(include=[])
        return len(result.get("ids", []))

    # ------------------------------------------------- 索引重建
    def rebuild(self, *, cancel_event: threading.Event | None = None):
        """构建并发布；取消与发布顺序遵循 build_generation 的共享发布锁规则。"""
        from rag.kb_builder import build_generation

        return build_generation(self, cancel_event=cancel_event)

    def generation_status(self) -> dict:
        from rag.kb_builder import generation_status

        return generation_status(self)

    def cleanup_generations(self, *, keep_previous: int = 1, force: bool = False) -> dict:
        from rag.kb_builder import cleanup_generations

        return cleanup_generations(
            self, keep_previous=keep_previous, force=force, is_in_use=self.is_collection_in_use
        )
    @staticmethod
    def _enrich_metadata(documents: list[Document], file_path: str, chunk_index_offset: int = 0) -> list[Document]:
        file_name = os.path.basename(file_path)
        file_type = os.path.splitext(file_name)[1].lstrip(".")
        for i, doc in enumerate(documents):
            doc.metadata["source_file"] = file_name
            doc.metadata["file_type"] = file_type
            doc.metadata["chunk_index"] = chunk_index_offset + i
            if "page" not in doc.metadata:
                doc.metadata["page"] = -1
        return documents

    def load_document(self):
        """旧版入库路径（MD5 追加到旧集合），保留用于兼容；新流程请用 rebuild()。"""
        def check_md5_hex(md5_for_check: str):
            if not os.path.exists(get_abs_path(chroma_conf["md5_hex_store"])):
                open(get_abs_path(chroma_conf["md5_hex_store"]), "w", encoding="utf-8").close()
                return False

            with open(get_abs_path(chroma_conf["md5_hex_store"]), encoding="utf-8") as f:
                for line in f.readlines():
                    line = line.strip()
                    if line == md5_for_check:
                        return True

                return False

        def save_md5_hex(md5_for_check: str):
            with open(get_abs_path(chroma_conf["md5_hex_store"]), "a", encoding="utf-8") as f:
                f.write(md5_for_check + "\n")

        def get_file_documents(read_path: str):
            if read_path.endswith("txt"):
                return txt_loader(read_path)

            if read_path.endswith("pdf"):
                return pdf_loader(read_path)

            return []

        allowed_files_path: list[str] = listdir_with_allowed_type(
            get_abs_path(chroma_conf["data_path"]),
            tuple(chroma_conf["allow_knowledge_file_type"]),
        )

        for path in allowed_files_path:
            md5_hex = get_file_md5_hex(path)
            # 日志只记录文件名：完整绝对路径属于本地环境信息，不进日志
            file_name = os.path.basename(path)

            if check_md5_hex(md5_hex):
                logger.info({"event": "knowledge_load_skipped", "file": file_name, "reason": "md5_exists"})
                continue

            try:
                documents: list[Document] = get_file_documents(path)

                if not documents:
                    logger.warning({"event": "knowledge_load_skipped", "file": file_name, "reason": "empty_document"})
                    continue

                self._enrich_metadata(documents, path)

                split_document: list[Document] = self.spliter.split_documents(documents)

                if not split_document:
                    logger.warning({"event": "knowledge_load_skipped", "file": file_name, "reason": "empty_after_split"})
                    continue

                for i, doc in enumerate(split_document):
                    doc.metadata["chunk_index"] = i

                self.vector_store.add_documents(split_document)

                save_md5_hex(md5_hex)

                logger.info({"event": "knowledge_load_success", "file": file_name, "chunk_count": len(split_document)})
            except Exception as e:
                logger.error({
                    "event": "knowledge_load_failed",
                    "file": file_name,
                    **safe_exception_fields(e),
                })
                continue


if __name__ == "__main__":
    vs = VectorStoreService()

    result = vs.rebuild()
    print(result.to_dict())

    retriever = vs.get_retriever()

    res = retriever.invoke("迷路")
    for r in res:
        print(r.page_content)
        print(r.metadata)
        print("-" * 20)
