"""PDF知识文档在安装声明依赖后可从同一内容快照解析。"""
from pathlib import Path

from rag.kb_manifest import parse_snapshot_document


def test_bundled_pdf_parses_from_snapshot_without_modifying_source(tmp_path):
    source = Path(__file__).resolve().parents[1] / "data" / "扫地机器人100问.pdf"
    original = source.read_bytes()
    documents = parse_snapshot_document("pdf", original, scratch_dir=str(tmp_path))
    assert documents
    assert any(document.page_content.strip() for document in documents)
    assert source.read_bytes() == original
    assert list(tmp_path.iterdir()) == []
