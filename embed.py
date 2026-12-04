# -*- coding: utf-8 -*-
"""
语义检索（可选）：Ollama + qwen3-embedding:0.6b。

定位：只在「词典匹配不到实体」时补位，不做爬取、不改主链路。
Ollama 未启动或模型未拉取时，available() 返回 False，调用方直接走原逻辑。
"""
import json
import math
import sqlite3
import urllib.error
import urllib.request

import config
import storage

_INDEX_CACHE = {}


def _post(path, payload, timeout=180):
    req = urllib.request.Request(
        config.OLLAMA_HOST.rstrip("/") + path,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def available():
    """Ollama 在线且模型已就绪才返回 True。"""
    if not config.EMBED_ENABLED:
        return False
    try:
        with urllib.request.urlopen(config.OLLAMA_HOST.rstrip("/") + "/api/tags", timeout=3) as r:
            data = json.loads(r.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return False
    names = {m.get("name", "") for m in data.get("models", [])}
    return any(n == config.EMBED_MODEL or n.startswith(config.EMBED_MODEL.split(":")[0]) for n in names)


def embed(texts):
    """批量向量化（按 32 条分批，避免首次冷启动超时），返回 list[list[float]]。"""
    if isinstance(texts, str):
        texts = [texts]
    out = []
    for i in range(0, len(texts), 32):
        batch = texts[i:i + 32]
        data = _post("/api/embed", {"model": config.EMBED_MODEL, "input": batch})
        out.extend(data.get("embeddings") or [])
    return out


def _cos(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def _ensure_table():
    conn = storage.get_conn()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS embeddings ("
        "ref TEXT PRIMARY KEY, label TEXT, name TEXT, vec TEXT)"
    )
    conn.commit()


def build_index(force=False):
    """为图谱全部节点名建向量索引；已建且不强制则直接返回。"""
    _ensure_table()
    conn = storage.get_conn()
    have = conn.execute("SELECT COUNT(*) c FROM embeddings").fetchone()["c"]
    total = conn.execute("SELECT COUNT(*) c FROM nodes").fetchone()["c"]
    if not force and have == total and have > 0:
        return {"indexed": have, "rebuilt": False}
    rows = conn.execute("SELECT label, name FROM nodes").fetchall()
    conn.execute("DELETE FROM embeddings")
    conn.commit()
    names = [r["name"] for r in rows]
    vectors = embed(names)
    for row, vec in zip(rows, vectors):
        conn.execute(
            "INSERT OR REPLACE INTO embeddings(ref, label, name, vec) VALUES(?,?,?,?)",
            (f"{row['label']}:{row['name']}", row["label"], row["name"], json.dumps(vec)),
        )
    conn.commit()
    _INDEX_CACHE.clear()
    return {"indexed": len(vectors), "rebuilt": True}


def search(query, topk=3, min_cos=None):
    """语义检索：返回 [(label, name, score)]，低于阈值的不返回。"""
    if not available():
        return []
    min_cos = config.EMBED_MIN_COS if min_cos is None else min_cos
    build_index()
    conn = storage.get_conn()
    rows = conn.execute("SELECT label, name, vec FROM embeddings").fetchall()
    if not rows:
        return []
    qv = embed(query)[0]
    scored = [(_cos(qv, json.loads(r["vec"])), r["label"], r["name"]) for r in rows]
    scored.sort(reverse=True)
    return [(label, name, round(s, 3)) for s, label, name in scored[:topk] if s >= min_cos]
