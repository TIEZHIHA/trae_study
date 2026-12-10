# -*- coding: utf-8 -*-
"""
RAG 问答链路：向量化 -> 混合检索 -> 重排 -> 抽取式答案（可选本地小模型）。

默认抽取式：只回检索到的原文片段并带 [n] 引用，不生成未出现的内容。
RAG_LLM=1 且本地模型可用时，用 qwen2.5:0.5b 组织答案；引用校验不通过自动退回抽取式。
"""
import json
import re
import time
import urllib.error
import urllib.request

import config
import embed
import segment

from . import store

# qwen3-embedding 建议给查询加指令前缀，文档侧不加（非对称检索）
QUERY_INSTRUCT = "Given a medical question, retrieve passages that answer the question"

_LLM_CACHE = {"ts": 0.0, "ok": False, "models": []}


def _embed_query(question):
    text = f"Instruct: {QUERY_INSTRUCT}\nQuery: {question}"
    return embed.embed([text])[0]


def _bigrams(text):
    text = re.sub(r"[\s，。；、！？,.;!?：:（）()【】\[\]\"'“”]", "", text or "")
    return {text[i:i + 2] for i in range(len(text) - 1)} if len(text) > 1 else {text}


def _overlap(query, text):
    q = _bigrams(query)
    if not q:
        return 0.0
    return len(q & _bigrams(text)) / len(q)


def _best_sentence(text, question, limit=180):
    """从片段里挑与问题重合度最高的一句，作为引用原句。"""
    # 去掉「药名说明书·小节：」这类结构前缀，避免前缀抢走重合度
    if "：" in text:
        head, body_text = text.split("：", 1)
        if len(head) <= 24 and body_text.strip():
            text = body_text.strip()
    parts = [p.strip() for p in re.split(r"(?<=[。；！？])|\n", text) if p.strip()]
    if not parts:
        return text[:limit]
    parts.sort(key=lambda p: (_overlap(question, p), len(p)), reverse=True)
    sentence = parts[0]
    return sentence if len(sentence) <= limit else sentence[:limit].rstrip() + "…"


def _llm_models(timeout=2):
    now = time.time()
    if now - _LLM_CACHE["ts"] < 60:
        return _LLM_CACHE["models"] if _LLM_CACHE["ok"] else []
    try:
        with urllib.request.urlopen(config.OLLAMA_HOST.rstrip("/") + "/api/tags",
                                    timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
        models = [m.get("name", "") for m in data.get("models", [])]
        _LLM_CACHE.update(ts=now, ok=True, models=models)
        return models
    except (urllib.error.URLError, OSError, ValueError):
        _LLM_CACHE.update(ts=now, ok=False, models=[])
        return []


def llm_available():
    if not config.RAG_LLM:
        return False
    return any(m == config.RAG_LLM_MODEL
               or m.startswith(config.RAG_LLM_MODEL.split(":")[0]) for m in _llm_models())


def _llm_answer(question, evidence):
    """本地小模型组织答案；失败或引用不合法返回 None，由调用方退回抽取式。"""
    if not llm_available():
        return None
    materials = "\n".join(
        f"[{e['n']}] {e['text']}" for e in evidence
    )
    prompt = (
        "你是医药知识库问答助手。只能使用下面编号的材料回答，禁止编造，"
        "每个结论句末尾用 [编号] 标注来源；材料里没有的内容直接回答“知识库未收录”。\n"
        f"材料：\n{materials}\n问题：{question}\n回答："
    )
    try:
        req = urllib.request.Request(
            config.OLLAMA_HOST.rstrip("/") + "/api/generate",
            data=json.dumps({"model": config.RAG_LLM_MODEL, "prompt": prompt,
                             "stream": False,
                             "options": {"temperature": 0.1, "num_predict": 320}},
                            ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=60) as r:
            data = json.loads(r.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return None
    answer = (data.get("response") or "").strip()
    cites = [int(n) for n in re.findall(r"\[(\d+)\]", answer)]
    if len(answer) < 8 or not cites or any(n < 1 or n > len(evidence) for n in cites):
        return None
    return answer


def _extractive(question, evidence):
    lines = []
    for e in evidence:
        lines.append(f"{e['n']}. {_best_sentence(e['text'], question)} [{e['n']}]")
    return "根据知识库检索到的原文：\n" + "\n".join(lines)


def answer(question, top_k=None):
    t0 = time.perf_counter()
    question = (question or "").strip()
    k = max(1, min(10, int(top_k or config.RAG_TOP_K)))

    entities = []
    for _label, canonical, _surface, _s, _e in segment.find_entities(question):
        if canonical not in entities:
            entities.append(canonical)

    t1 = time.perf_counter()
    vector = _embed_query(question)
    t2 = time.perf_counter()

    hits = store.search(vector, limit=max(k * 4, 12), entities=entities)
    t3 = time.perf_counter()

    scored = []
    for h in hits:
        payload = h.get("payload") or {}
        score = float(h.get("score") or 0) + 0.06 * _overlap(question, payload.get("text", ""))
        if score >= config.RAG_MIN_SCORE:
            scored.append((score, payload))
    scored.sort(key=lambda x: x[0], reverse=True)
    top = scored[:k]
    t4 = time.perf_counter()

    evidence, seen = [], set()
    for i, (score, payload) in enumerate(top, 1):
        text = payload.get("text", "")
        if not text or text in seen:
            continue
        seen.add(text)
        evidence.append({
            "n": len(evidence) + 1, "text": text, "title": payload.get("title", ""),
            "source": payload.get("source", ""), "section": payload.get("section", ""),
            "score": round(score, 4),
        })

    if not evidence:
        return {
            "question": question, "status": "empty", "engine": "extractive",
            "answer": "知识库中没有检索到与该问题直接相关的原文，未生成答案。"
                      "可先向 data/inbox 补充语料，或换一种问法。",
            "evidence": [], "entities": entities, "store": store.kind(),
            "timings": {"embed": round((t2 - t1) * 1000, 2),
                        "search": round((t3 - t2) * 1000, 2),
                        "rerank": round((t4 - t3) * 1000, 2),
                        "generate": 0.0,
                        "total": round((time.perf_counter() - t0) * 1000, 2)},
        }

    engine, notice = "extractive", ""
    text_answer = _llm_answer(question, evidence)
    if text_answer:
        engine = "llm"
    else:
        text_answer = _extractive(question, evidence)
        if config.RAG_LLM:
            notice = "本地模型不可用或输出未通过引用校验，已退回抽取式答案。"
    t5 = time.perf_counter()

    return {
        "question": question, "status": "ok", "engine": engine,
        "answer": text_answer, "evidence": evidence, "entities": entities,
        "store": store.kind(), "notice": notice,
        "timings": {
            "embed": round((t2 - t1) * 1000, 2),
            "search": round((t3 - t2) * 1000, 2),
            "rerank": round((t4 - t3) * 1000, 2),
            "generate": round((t5 - t4) * 1000, 2),
            "total": round((time.perf_counter() - t0) * 1000, 2),
        },
    }


def status():
    info = store.collection_info()
    ok = bool(info.get("points")) and info.get("reachable", False)
    return {
        "ok": ok,
        "store": "qdrant" if info.get("reachable") else "sqlite-fallback",
        "collection": info.get("collection"),
        "qdrant": info,
        "chunks": store.sqlite_count(),
        "embed": {"available": embed.available(), "model": config.EMBED_MODEL,
                  "host": config.OLLAMA_HOST},
        "llm": {"enabled": config.RAG_LLM, "model": config.RAG_LLM_MODEL,
                "available": llm_available()},
        "top_k": config.RAG_TOP_K,
    }


def summary():
    """给 /health 的轻量状态：不访问 Qdrant，避免拖慢健康检查。"""
    return {"chunks": store.sqlite_count(), "collection": config.RAG_COLLECTION,
            "llm": config.RAG_LLM}
