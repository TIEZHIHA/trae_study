# -*- coding: utf-8 -*-
"""
向量存储：Qdrant 为主，SQLite 向量表为降级。

设计取舍：
  - 灌库时同时写 Qdrant 与 SQLite 镜像（镜像很小，撑得住），Qdrant 掉线仍可检索；
  - 状态接口如实返回 store=qdrant / sqlite-fallback，不把降级说成 Qdrant；
  - 向量维度以实际 embedding 为准，创建集合时写入，避免硬编码错配。
"""
import json
import math
import time
import urllib.error
import urllib.request
from array import array

import config
import storage

try:
    import numpy as np
except ImportError:      # numpy 缺失时退回纯 Python 余弦
    np = None

# SQLite 降级检索的内存缓存：避免每次查询都解析 830 份 JSON 向量
_SQLITE_CACHE = None
# Qdrant 可达性短缓存：掉线时不必每个请求都等 2 秒超时
_AVAIL = {"ts": 0.0, "ok": False}


def _req(method, path, payload=None, timeout=8):
    url = config.QDRANT_URL.rstrip("/") + path
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") \
        if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read().decode("utf-8")
        return json.loads(body) if body else {}


def _collection_path():
    return f"/collections/{config.RAG_COLLECTION}"


def available(timeout=2):
    """Qdrant 进程可达（不要求集合已建）；结果缓存 5 秒，避免掉线时每请求等超时。"""
    now = time.time()
    if now - _AVAIL["ts"] < 5:
        return _AVAIL["ok"]
    try:
        _req("GET", "/collections", timeout=timeout)
        ok = True
    except (urllib.error.URLError, OSError, ValueError):
        ok = False
    _AVAIL.update(ts=now, ok=ok)
    return ok


def kind():
    return "qdrant" if available() else "sqlite-fallback"


def _vector_params(info):
    """从集合信息里取 (size, distance)，兼容命名向量。"""
    vectors = (((info.get("result") or {}).get("config") or {})
               .get("params") or {}).get("vectors") or {}
    if isinstance(vectors, dict) and "size" in vectors:
        return int(vectors.get("size") or 0), str(vectors.get("distance") or "")
    for v in vectors.values() if isinstance(vectors, dict) else []:
        if isinstance(v, dict) and v.get("size"):
            return int(v["size"]), str(v.get("distance") or "")
    return 0, ""


def ensure_collection(size):
    """集合不存在则创建；维度不一致则重建。返回 {"ok", "recreated"}。"""
    if not available():
        return {"ok": False, "recreated": False, "reason": "qdrant 不可达"}
    path = _collection_path()
    try:
        info = _req("GET", path)
        have, _ = _vector_params(info)
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        _req("PUT", path, {"vectors": {"size": int(size), "distance": "Cosine"}})
        return {"ok": True, "recreated": True}
    if have == int(size):
        return {"ok": True, "recreated": False}
    _req("DELETE", path)
    _req("PUT", path, {"vectors": {"size": int(size), "distance": "Cosine"}})
    return {"ok": True, "recreated": True}


def _point_id(chunk_id):
    """Qdrant 点 id 只接受 uint64/UUID：取 sha1 前 16 位十六进制转整数。"""
    return int(chunk_id[:16], 16)


def upsert(points, batch=128):
    """批量写入 Qdrant；points 为 [{chunk_id, vector, payload}]。"""
    if not points or not available():
        return 0
    written = 0
    for i in range(0, len(points), batch):
        chunk = points[i:i + batch]
        body = {"points": [
            {"id": _point_id(p["chunk_id"]), "vector": p["vector"], "payload": p["payload"]}
            for p in chunk
        ]}
        _req("PUT", _collection_path() + "/points?wait=true", body)
        written += len(chunk)
    return written


def search(vector, limit=8, entities=None):
    """向量检索；entities 非空时先做 payload 过滤，过滤后为空再退回纯向量。"""
    if not available():
        return search_sqlite(vector, limit, entities)
    try:
        return _search_qdrant(vector, limit, entities)
    except (urllib.error.URLError, OSError, ValueError):
        return search_sqlite(vector, limit, entities)


def _search_qdrant(vector, limit, entities):
    payload = {"query": vector, "limit": int(limit), "with_payload": True}
    if entities:
        payload["filter"] = {"must": [{"key": "entities",
                                       "match": {"any": list(entities)[:60]}}]}
    try:
        res = _req("POST", _collection_path() + "/points/query", payload)
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        # 兼容旧版 Qdrant 的 /points/search
        res = _req("POST", _collection_path() + "/points/search",
                   {k: v for k, v in payload.items() if k != "query"} | {"vector": vector})
    result = res.get("result")
    pts = result.get("points", []) if isinstance(result, dict) else (result or [])
    if not pts and entities:
        payload.pop("filter", None)
        return _search_qdrant(vector, limit, None)
    return [{"score": float(p.get("score") or 0), "payload": p.get("payload") or {}}
            for p in pts]


def count():
    """集合内点数；Qdrant 不可达返回 SQLite 镜像条数。"""
    if available():
        try:
            info = _req("GET", _collection_path())
            return int((info.get("result") or {}).get("points_count") or 0)
        except (urllib.error.URLError, OSError, ValueError):
            pass
    return sqlite_count()


def collection_info():
    base = {"collection": config.RAG_COLLECTION, "url": config.QDRANT_URL,
            "reachable": available()}
    if not base["reachable"]:
        return {**base, "points": sqlite_count(), "size": 0, "distance": ""}
    try:
        info = _req("GET", _collection_path())
        size, distance = _vector_params(info)
        return {**base, "points": int((info.get("result") or {}).get("points_count") or 0),
                "size": size, "distance": distance}
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return {**base, "points": 0, "size": 0, "distance": "",
                    "exists": False}
        raise
    except (urllib.error.URLError, OSError, ValueError):
        return {**base, "reachable": False, "points": sqlite_count(),
                "size": 0, "distance": ""}


# ---------------------------------------------------------------- SQLite 降级
def _ensure_table():
    conn = storage.get_conn()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS rag_chunks ("
        "chunk_id TEXT PRIMARY KEY, doc_id TEXT, source TEXT, section TEXT,"
        "title TEXT, entities TEXT, text TEXT, vec TEXT, dim INTEGER, created_at TEXT)"
    )
    conn.commit()


def upsert_sqlite(points):
    _ensure_table()
    conn = storage.get_conn()
    for p in points:
        meta = p["payload"]
        conn.execute(
            "INSERT OR REPLACE INTO rag_chunks"
            "(chunk_id, doc_id, source, section, title, entities, text, vec, dim, created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (p["chunk_id"], meta.get("doc_id", ""), meta.get("source", ""),
             meta.get("section", ""), meta.get("title", ""),
             json.dumps(meta.get("entities") or [], ensure_ascii=False),
             meta.get("text", ""), json.dumps(p["vector"]), len(p["vector"]),
             storage.now()),
        )
    conn.commit()
    global _SQLITE_CACHE
    _SQLITE_CACHE = None
    return len(points)


def existing_ids():
    _ensure_table()
    conn = storage.get_conn()
    return {r["chunk_id"] for r in conn.execute("SELECT chunk_id FROM rag_chunks")}


def sqlite_count():
    _ensure_table()
    conn = storage.get_conn()
    return conn.execute("SELECT COUNT(*) c FROM rag_chunks").fetchone()["c"]


def _cos(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def _load_sqlite():
    """一次性加载并缓存；有 numpy 时用 float32 数组，830 块约占 3–4MB。"""
    global _SQLITE_CACHE
    if _SQLITE_CACHE is not None:
        return _SQLITE_CACHE
    _ensure_table()
    conn = storage.get_conn()
    rows = conn.execute(
        "SELECT chunk_id, doc_id, source, section, title, entities, text, vec"
        " FROM rag_chunks"
    ).fetchall()
    _SQLITE_CACHE = []
    for r in rows:
        values = json.loads(r["vec"])
        if np is not None:
            vec = np.asarray(values, dtype=np.float32)
            norm = float(np.linalg.norm(vec))
        else:
            vec = array("f", values)
            norm = math.sqrt(sum(x * x for x in vec))
        _SQLITE_CACHE.append({
            "vec": vec, "norm": norm,
            "payload": {
                "chunk_id": r["chunk_id"], "doc_id": r["doc_id"], "source": r["source"],
                "section": r["section"], "title": r["title"], "text": r["text"],
                "entities": json.loads(r["entities"] or "[]"),
            },
        })
    return _SQLITE_CACHE


def search_sqlite(vector, limit=8, entities=None):
    rows = _load_sqlite()
    if not rows:
        return []
    if entities:
        wanted = set(entities)
        filtered = [r for r in rows if wanted & set(r["payload"]["entities"])]
        rows = filtered or rows
    if np is not None:
        query = np.asarray(vector, dtype=np.float32)
        qn = float(np.linalg.norm(query)) or 1.0
        scored = [(float(query @ r["vec"]) / (qn * (r["norm"] or 1.0)), r["payload"])
                  for r in rows]
    else:
        scored = [(_cos(vector, r["vec"]), r["payload"]) for r in rows]
    scored.sort(key=lambda x: x[0], reverse=True)
    return [{"score": round(score, 4), "payload": payload}
            for score, payload in scored[:limit]]


def reset():
    """重建前清理：删 Qdrant 集合 + 清空 SQLite 镜像。"""
    if available():
        try:
            _req("DELETE", _collection_path())
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
        except (urllib.error.URLError, OSError):
            pass
    _ensure_table()
    conn = storage.get_conn()
    conn.execute("DELETE FROM rag_chunks")
    conn.commit()
    global _SQLITE_CACHE
    _SQLITE_CACHE = None
