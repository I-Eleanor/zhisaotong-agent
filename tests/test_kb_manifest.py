"""知识库文档身份与增删改对账的离线测试。

全部使用临时目录 + 临时 SQLite，不加载任何真实模型、不联网、不写活动向量库。
"""
import json
import os

import pytest

from rag import kb_manifest as kb


@pytest.fixture
def kb_root(tmp_path):
    root = tmp_path / "kb"
    root.mkdir()
    return root


@pytest.fixture
def manifest(tmp_path):
    m = kb.KnowledgeManifest(str(tmp_path / "manifest.db"))
    yield m
    m.close()


def _write(root, rel, data, encoding="utf-8"):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        path.write_bytes(data)
    else:
        path.write_text(data, encoding=encoding)
    return path


def _scan(root, manifest, fingerprint="fp-v1", **kwargs):
    return kb.scan_knowledge_base(str(root), manifest, fingerprint, **kwargs)


def test_added_then_unchanged_is_idempotent(kb_root, manifest):
    _write(kb_root, "a.txt", "滤网每三个月更换。")
    _write(kb_root, "b.txt", "电池避免长期亏电。")

    first = _scan(kb_root, manifest)
    assert first.complete is True
    assert first.counts()[kb.STATUS_ADDED] == 2
    assert manifest.summary()["documents"][kb.DOC_STATUS_ACTIVE] == 2

    second = _scan(kb_root, manifest)
    assert second.counts()[kb.STATUS_UNCHANGED] == 2
    assert second.counts()[kb.STATUS_ADDED] == 0
    assert second.counts()[kb.STATUS_MODIFIED] == 0

    records = manifest.records()
    assert len(records) == 2, "重复扫描不应产生重复记录"
    assert all(r["first_seen_generation"] == 1 for r in records)
    assert all(r["last_scan_generation"] == 2 for r in records)
    assert second.generation == 2


def test_same_content_different_paths_are_independent(kb_root, manifest):
    payload = "同一份说明书内容。"
    _write(kb_root, "manual.txt", payload)
    _write(kb_root, "backup/manual-copy.txt", payload)

    report = _scan(kb_root, manifest)
    assert report.counts()[kb.STATUS_ADDED] == 2

    records = {r["document_id"]: r for r in manifest.records()}
    assert set(records) == {"manual.txt", "backup/manual-copy.txt"}
    assert records["manual.txt"]["content_hash"] == records["backup/manual-copy.txt"]["content_hash"]
    assert len(report.duplicates) == 1
    assert report.duplicates[0]["document_ids"] == ["backup/manual-copy.txt", "manual.txt"]


def test_same_basename_in_different_dirs_not_confused(kb_root, manifest):
    _write(kb_root, "room1/notes.txt", "一号房间的说明。")
    _write(kb_root, "room2/notes.txt", "二号房间的说明。")

    report = _scan(kb_root, manifest)
    assert report.counts()[kb.STATUS_ADDED] == 2
    ids = {e.document_id for e in report.entries}
    assert ids == {"room1/notes.txt", "room2/notes.txt"}
    assert all(e.source_file == "notes.txt" for e in report.entries)
    assert len(report.source_file_collisions) == 1, "同名文件应提示按 source_file 过滤的歧义"


def test_modify_and_process_fingerprint_change(kb_root, manifest):
    path = _write(kb_root, "doc.txt", "第一版内容。")
    _scan(kb_root, manifest, fingerprint="fp-v1")

    path.write_text("第二版内容，新增了保养周期。", encoding="utf-8")
    report = _scan(kb_root, manifest, fingerprint="fp-v1")
    assert report.counts()[kb.STATUS_MODIFIED] == 1
    entry = report.by_status(kb.STATUS_MODIFIED)[0]
    assert entry.reason == "content_changed"

    # 内容不变、处理配置变（例如切分参数 / Embedding 变化）也应判定为 modified
    report2 = _scan(kb_root, manifest, fingerprint="fp-v2")
    assert report2.counts()[kb.STATUS_MODIFIED] == 1
    assert report2.by_status(kb.STATUS_MODIFIED)[0].reason == "process_changed"


def test_delete_and_restore(kb_root, manifest):
    keep = _write(kb_root, "keep.txt", "保留文件。")
    gone = _write(kb_root, "gone.txt", "将被删除。")
    _scan(kb_root, manifest)

    os.remove(gone)
    report = _scan(kb_root, manifest)
    assert report.counts()[kb.STATUS_DELETED] == 1
    assert report.by_status(kb.STATUS_DELETED)[0].document_id == "gone.txt"
    assert manifest.get("gone.txt")["status"] == kb.DOC_STATUS_DELETED
    assert manifest.get("keep.txt")["status"] == kb.DOC_STATUS_ACTIVE

    _write(kb_root, "gone.txt", "又放回来了。")
    report2 = _scan(kb_root, manifest)
    assert report2.counts()[kb.STATUS_ADDED] == 1
    assert report2.by_status(kb.STATUS_ADDED)[0].reason == "restored_from_deleted"
    assert manifest.get("gone.txt")["status"] == kb.DOC_STATUS_ACTIVE
    assert keep.exists()


def test_missing_root_does_not_infer_deletions(kb_root, manifest, tmp_path):
    _write(kb_root, "a.txt", "内容。")
    _scan(kb_root, manifest)

    missing = tmp_path / "missing_dir"
    report = _scan(missing, manifest)
    assert report.complete is False
    assert report.deletions_skipped is True
    assert report.counts()[kb.STATUS_DELETED] == 0
    assert manifest.get("a.txt")["status"] == kb.DOC_STATUS_ACTIVE


def test_incomplete_enumeration_does_not_infer_deletions(kb_root, manifest, monkeypatch):
    _write(kb_root, "a.txt", "根目录文件。")
    _write(kb_root, "locked/b.txt", "读不到的目录。")
    _scan(kb_root, manifest)

    real_scandir = os.scandir

    def fake_scandir(path):
        if os.path.basename(os.fspath(path)) == "locked":
            raise PermissionError("denied")
        return real_scandir(path)

    monkeypatch.setattr(kb.os, "scandir", fake_scandir)

    report = _scan(kb_root, manifest)
    assert report.complete is False, "有目录读失败时不能声称完整枚举"
    assert report.deletions_skipped is True
    assert report.counts()[kb.STATUS_DELETED] == 0
    assert any(err["kind"] == "listdir" for err in report.errors)
    assert manifest.get("locked/b.txt")["status"] == kb.DOC_STATUS_ACTIVE


def test_unstable_snapshot_is_not_published(kb_root, manifest, monkeypatch):
    _write(kb_root, "busy.txt", "第一次的稳定内容。")
    first = _scan(kb_root, manifest)
    assert first.counts()[kb.STATUS_ADDED] == 1
    before = manifest.get("busy.txt")["content_hash"]

    def unstable(path, retries=3, interval=0.05):
        raise kb.UnstableContentError("file changed during read")

    monkeypatch.setattr(kb, "read_stable_snapshot", unstable)
    report = _scan(kb_root, manifest)

    failed = report.by_status(kb.STATUS_READ_FAILED)
    assert len(failed) == 1 and failed[0].document_id == "busy.txt"
    assert failed[0].reason.startswith("unstable_content")
    assert manifest.get("busy.txt")["content_hash"] == before, "不稳定快照不得覆盖上次成功记录"
    assert manifest.get("busy.txt")["status"] == kb.DOC_STATUS_ACTIVE, "读取失败不等于删除"


def test_parse_failure_keeps_previous_record(kb_root, manifest):
    path = _write(kb_root, "doc.txt", "正常内容。")
    _scan(kb_root, manifest)
    before = manifest.get("doc.txt")["content_hash"]

    path.write_bytes(b"\xff\xfe\x00invalid")
    report = _scan(kb_root, manifest)
    failed = report.by_status(kb.STATUS_READ_FAILED)
    assert failed and failed[0].reason.startswith("parse_error")
    assert manifest.get("doc.txt")["content_hash"] == before
    assert manifest.get("doc.txt")["status"] == kb.DOC_STATUS_ACTIVE


def test_path_outside_root_rejected(kb_root, manifest, monkeypatch):
    _write(kb_root, "escape.txt", "越界测试。")

    def escape(root_dir, abs_path):
        raise kb.PathOutsideRootError("path escapes root")

    monkeypatch.setattr(kb, "normalize_document_id", escape)
    report = _scan(kb_root, manifest)
    rejected = report.by_status(kb.STATUS_REJECTED)
    assert len(rejected) == 1
    assert rejected[0].reason == "path_outside_root"
    assert manifest.records() == []


def test_normalize_document_id_rejects_traversal(kb_root):
    outside = os.path.join(str(kb_root), "..", "outside.txt")
    with pytest.raises(kb.PathOutsideRootError):
        kb.normalize_document_id(str(kb_root), outside)
    with pytest.raises(kb.PathOutsideRootError):
        kb.normalize_document_id(str(kb_root), os.path.abspath(os.sep + "outside.txt"))


def test_manifest_persists_across_reopen(kb_root, tmp_path):
    _write(kb_root, "a.txt", "持久化测试。")
    db_path = str(tmp_path / "m.db")
    with kb.KnowledgeManifest(db_path) as m:
        first = _scan(kb_root, m)
        assert first.counts()[kb.STATUS_ADDED] == 1
        hash_before = m.get("a.txt")["content_hash"]

    with kb.KnowledgeManifest(db_path) as m2:
        record = m2.get("a.txt")
        assert record is not None and record["content_hash"] == hash_before
        second = _scan(kb_root, m2)
        assert second.counts()[kb.STATUS_UNCHANGED] == 1
        assert second.generation == 2, "重建连接后代号应延续，而不是从头再来"


def test_fingerprint_covers_chunking_and_embedding():
    base = kb.describe_processing(
        chroma_settings={"chunk_size": 500, "chunk_overlap": 80, "separators": ["\n", ""]},
        rag_settings={"embedding_model_name": "local-embedding", "embedding_local_path": "m1"},
        embedding_dim=384,
    )
    assert kb.build_process_fingerprint(base) == kb.build_process_fingerprint(dict(base))

    changed_chunk = json.loads(json.dumps(base))
    changed_chunk["chunker"]["chunk_size"] = 300
    assert kb.build_process_fingerprint(changed_chunk) != kb.build_process_fingerprint(base)

    changed_dim = json.loads(json.dumps(base))
    changed_dim["embedding"]["dim"] = 768
    assert kb.build_process_fingerprint(changed_dim) != kb.build_process_fingerprint(base)

    changed_model = json.loads(json.dumps(base))
    changed_model["embedding"]["id"] = "dashscope:text-embedding-v2"
    assert kb.build_process_fingerprint(changed_model) != kb.build_process_fingerprint(base)


def test_scan_history_and_sha256_shape(kb_root, manifest):
    path = _write(kb_root, "a.txt", "内容。")
    report = _scan(kb_root, manifest)
    digest = report.entries[0].content_hash
    assert len(digest) == 64 and all(c in "0123456789abcdef" for c in digest)

    _scan(kb_root, manifest)
    history = manifest.scan_history()
    assert len(history) == 2
    assert history[0]["generation"] == 2
    assert history[0]["unchanged_count"] == 1
    assert history[0]["complete"] == 1
    assert path.exists()


def test_report_serializes_to_json(kb_root, manifest):
    _write(kb_root, "a.txt", "内容。")
    report = _scan(kb_root, manifest)
    payload = json.dumps(report.to_dict(), ensure_ascii=False)
    decoded = json.loads(payload)
    assert decoded["counts"][kb.STATUS_ADDED] == 1
    assert decoded["complete"] is True


def test_cli_returns_nonzero_for_missing_root(tmp_path, capsys):
    missing = tmp_path / "nope"
    db = tmp_path / "cli.db"
    code = kb.main(["--data-path", str(missing), "--manifest-db", str(db), "--json"])
    assert code == 2
    out = json.loads(capsys.readouterr().out)
    assert out["complete"] is False
    assert out["deletions_skipped"] is True


def test_cli_json_output_for_existing_root(kb_root, tmp_path, capsys):
    _write(kb_root, "a.txt", "内容。")
    code = kb.main(["--data-path", str(kb_root), "--manifest-db", str(tmp_path / "cli2.db"), "--json"])
    assert code == 0
    out = json.loads(capsys.readouterr().out)
    assert out["counts"][kb.STATUS_ADDED] == 1
