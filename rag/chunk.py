# -*- coding: utf-8 -*-
"""
语料切块：把 inbox 文档、网页样例、说明书字段与图谱记录切成可检索片段。

切块原则：
  1. 以「疾病 + 小节」为单位，单块不超过 RAG_CHUNK_SIZE 字，超长按句末切分并保留重叠；
  2. chunk_id = sha1(text)，同一段原文只入库一次，重复灌库不会翻倍；
  3. entities 写入该片段涉及的规范实体名，检索时用于 Qdrant payload 过滤。
"""
import hashlib
import json
import re

import config
import storage
from clean import parse_documents
from crawler import crawl_file

# 小节顺序与中文名，与 clean.FIELD_RELATION 的键一一对应
SECTIONS = (("desc", "简介"), ("symptom", "症状"), ("drug", "药物"),
            ("check", "检查"), ("prevent", "预防"))


def split_text(text, size=None, overlap=None):
    """按句末标点切成不超过 size 字的片段，相邻片段保留 overlap 字重叠。"""
    size = size or config.RAG_CHUNK_SIZE
    overlap = overlap if overlap is not None else config.RAG_CHUNK_OVERLAP
    text = re.sub(r"\s+", " ", (text or "")).strip()
    if not text:
        return []
    if len(text) <= size:
        return [text]
    parts, start = [], 0
    while start < len(text):
        end = min(start + size, len(text))
        if end < len(text):
            window = text[start:end]
            cut = max(window.rfind("。"), window.rfind("；"), window.rfind("！"),
                      window.rfind("？"), window.rfind("，"))
            if cut > size // 2:
                end = start + cut + 1
        piece = text[start:end].strip()
        if piece:
            parts.append(piece)
        if end >= len(text):
            break
        start = max(end - overlap, start + 1)
    return parts


def _chunk_id(text):
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def make_chunks(doc_id, source, section, title, text, entities):
    """生成该段原文的块；同一段文本可能切出多块，chunk_id 各不相同。"""
    out = []
    for piece in split_text(text):
        out.append({
            "chunk_id": _chunk_id(piece),
            "doc_id": doc_id,
            "source": source,
            "section": section,
            "title": title,
            "entities": entities,
            "text": piece,
        })
    return out


def record_chunks(record, source, doc_id):
    """把一条清洗记录（疾病）拆成「简介/症状/药物/检查/预防」片段。"""
    name = (record.get("name") or "").strip()
    if not name:
        return []
    values = []
    for key, _ in SECTIONS:
        v = record.get(key)
        if isinstance(v, (list, tuple)):
            values.extend(str(x).strip() for x in v if str(x).strip())
        elif v:
            values.append(str(v).strip())
    entities = [name] + [str(a).strip() for a in (record.get("alias") or []) if str(a).strip()]
    entities += values
    seen, uniq = set(), []
    for e in entities:
        if e and e not in seen:
            seen.add(e)
            uniq.append(e)

    out = []
    for key, cn in SECTIONS:
        raw = record.get(key)
        if isinstance(raw, (list, tuple)):
            body = "、".join(str(x).strip() for x in raw if str(x).strip())
        else:
            body = (raw or "").strip()
        if not body:
            continue
        text = f"{name}：{body}" if key == "desc" else f"{name}的{cn}：{body}"
        out.extend(make_chunks(doc_id, source, cn, name, text, uniq[:60]))
    return out


def drug_label_chunks():
    """说明书：按字段（用法用量/不良反应/相互作用…）独立成块，便于精确引用。"""
    conn = storage.get_conn()
    out = []
    for row in conn.execute("SELECT drug, fields, source, source_url FROM drug_labels"):
        try:
            fields = json.loads(row["fields"] or "{}")
        except ValueError:
            continue
        drug = (row["drug"] or "").strip()
        if not drug:
            continue
        source = f"药品说明书/{drug}"
        for section, value in fields.items():
            body = (value or "").strip()
            if not body:
                continue
            text = f"{drug}说明书·{section}：{body}"
            out.extend(make_chunks(f"label:{drug}", source, section, drug, text, [drug]))
    return out


def inbox_chunks():
    """data/inbox 下的 Markdown / JSON / CSV 语料。"""
    out = []
    for path in sorted(config.INBOX_DIR.glob("*")):
        if path.suffix.lower() not in (".md", ".json", ".csv"):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for i, record in enumerate(parse_documents(text, path.name)):
            out.extend(record_chunks(record, f"data/inbox/{path.name}",
                                     f"inbox:{path.name}:{i}"))
    return out


def crawl_chunks():
    """data/crawl_samples 下的离线 HTML 样例。"""
    out = []
    for path in sorted(config.CRAWL_SAMPLE_DIR.glob("*.html")):
        try:
            record = crawl_file(path)
        except Exception:
            continue
        out.extend(record_chunks(record, f"data/crawl_samples/{path.name}",
                                 f"crawl:{path.name}"))
    return out


def msd_chunks():
    """data/corpus/msd/topics.jsonl：默沙东分节正文（症状/诊断/治疗/并发症/预后/预防）。"""
    path = config.BASE_DIR / "data" / "corpus" / "msd" / "topics.jsonl"
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        name = (rec.get("name") or "").strip()
        if not name:
            continue
        for sec in rec.get("sections") or []:
            body = (sec.get("text") or "").strip()
            kind = (sec.get("kind") or "简介").strip()
            if not body:
                continue
            text = f"{name}的{kind}：{body}" if kind != "简介" else f"{name}：{body}"
            out.extend(make_chunks(f"msd:{rec.get('url', '')}", f"默沙东/{name}",
                                   kind, name, text, [name]))
    return out


def clean_kb_chunks():
    """图谱清洗层：补齐 inbox 之外的来源（与 inbox 重复的文本后面会按 chunk_id 去重）。"""
    conn = storage.get_conn()
    out = []
    for row in conn.execute("SELECT doc_id, record FROM clean_kb"):
        try:
            record = json.loads(row["record"])
        except ValueError:
            continue
        out.extend(record_chunks(record, f"clean_kb/{row['doc_id']}",
                                 f"clean:{row['doc_id']}"))
    return out


def collect():
    """收集全部候选块，按 chunk_id 去重（同一段原文只保留首次出现的来源）。"""
    seen, out = set(), []
    for group in (msd_chunks(), inbox_chunks(), crawl_chunks(),
                  drug_label_chunks(), clean_kb_chunks()):
        for c in group:
            if c["chunk_id"] in seen:
                continue
            seen.add(c["chunk_id"])
            out.append(c)
    return out
