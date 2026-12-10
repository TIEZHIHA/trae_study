# -*- coding: utf-8 -*-
"""
RAG 灌库：切块 -> 向量化 -> 写 Qdrant（并镜像 SQLite）。

用法：
    python -m rag.ingest             # 增量：已存在的 chunk 跳过
    python -m rag.ingest --rebuild   # 重建：清空集合与镜像后全量灌入

输出 JSON：scanned / added / skipped / store / points / dim。
embedding 未就绪（Ollama 或模型缺失）时直接失败，不写半成品索引。
"""
import argparse
import json
import sys

import config
import embed

from . import chunk, store


def run(rebuild=False):
    if not embed.available():
        return {"ok": False, "reason": f"embedding 未就绪：{config.OLLAMA_HOST} / {config.EMBED_MODEL}",
                "scanned": 0, "added": 0, "skipped": 0, "store": store.kind()}

    chunks = chunk.collect()
    if rebuild:
        store.reset()

    existing = set() if rebuild else store.existing_ids()
    todo = [c for c in chunks if c["chunk_id"] not in existing]

    vectors = embed.embed([c["text"] for c in todo]) if todo else []
    dim = len(vectors[0]) if vectors else 0
    points = []
    for c, v in zip(todo, vectors):
        points.append({
            "chunk_id": c["chunk_id"],
            "vector": v,
            "payload": {
                "chunk_id": c["chunk_id"], "doc_id": c["doc_id"],
                "source": c["source"], "section": c["section"],
                "title": c["title"], "entities": c["entities"], "text": c["text"],
            },
        })

    store_kind = store.kind()
    qdrant_written = 0
    qdrant_error = ""
    if points and store_kind == "qdrant":
        try:
            info = store.ensure_collection(dim)
            if info.get("recreated") and not rebuild:
                # 维度变化导致集合被重建：把全量候选重新写入，避免丢历史块
                all_vecs = vectors if len(todo) == len(chunks) else embed.embed(
                    [c["text"] for c in chunks])
                points = [{
                    "chunk_id": c["chunk_id"], "vector": v,
                    "payload": {
                        "chunk_id": c["chunk_id"], "doc_id": c["doc_id"],
                        "source": c["source"], "section": c["section"],
                        "title": c["title"], "entities": c["entities"], "text": c["text"],
                    },
                } for c, v in zip(chunks, all_vecs)]
                todo = chunks
                dim = len(all_vecs[0]) if all_vecs else dim
            qdrant_written = store.upsert(points)
        except Exception as e:  # Qdrant 中途掉线/写入失败：退回 SQLite，不丢已算向量
            store_kind = "sqlite-fallback"
            qdrant_error = f"{type(e).__name__}: {e}"

    mirrored = store.upsert_sqlite(points)
    return {
        "ok": True,
        "scanned": len(chunks),
        "added": len(todo),
        "skipped": len(chunks) - len(todo),
        "store": store_kind,
        "qdrant_written": qdrant_written,
        "qdrant_error": qdrant_error,
        "sqlite_mirrored": mirrored,
        "points": store.count(),
        "dim": dim,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="RAG 语料灌库")
    parser.add_argument("--rebuild", action="store_true", help="清空后全量重建")
    args = parser.parse_args(argv)
    result = run(rebuild=args.rebuild)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
