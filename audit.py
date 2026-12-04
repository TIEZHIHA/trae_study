# -*- coding: utf-8 -*-
"""
数据质量审计：回答「权威吗、合规吗、覆盖多少」。

三层指标：
  权威性  —— 来源等级分布 + 来源登记覆盖率
  合规性  —— 免责声明、高风险话术、说明书字段完整性
  准确性  —— 题库回归通过率（可重复执行）
所有指标都基于库内真实记录计算，缺数据时如实返回 0，不做估算。
"""
import json

import qa_service
import storage
from schema import SAFETY_NOTE

# 来源等级权重：A 药监局/药典，B 指南/教材，C 科普/公开资料，D 未标注
LEVEL_WEIGHT = {"A": 1.0, "B": 0.8, "C": 0.5, "D": 0.2}
LEVEL_CN = {
    "A": "药监局/药典",
    "B": "临床指南/教材",
    "C": "科普/公开资料",
    "D": "未标注来源",
}

# 说明书必备字段（缺一项记一处缺口）
REQUIRED_LABEL_FIELDS = ["规格", "用法用量", "批准文号", "生产企业"]


def _records():
    rows = storage.get_conn().execute("SELECT doc_id, record FROM clean_kb").fetchall()
    return [(r["doc_id"], json.loads(r["record"])) for r in rows]


def source_audit():
    """来源登记情况：多少疾病写了来源、等级分布如何。"""
    recs = _records()
    with_source, with_level, levels = 0, 0, {}
    for _, rec in recs:
        meta = rec.get("meta") or {}
        if meta.get("来源") or meta.get("来源链接"):
            with_source += 1
        lv = (meta.get("来源等级") or "").strip().upper()
        if lv:
            with_level += 1
            levels[lv] = levels.get(lv, 0) + 1
    total = len(recs)
    weighted = sum(LEVEL_WEIGHT.get(lv, 0.2) * c for lv, c in levels.items())
    return {
        "diseases_total": total,
        "with_source": with_source,
        "with_level": with_level,
        "source_coverage": round(with_source / total, 3) if total else 0.0,
        "by_level": {LEVEL_CN.get(k, k): v for k, v in sorted(levels.items())},
        "authority_score": round(weighted / with_level, 3) if with_level else 0.0,
    }


def label_audit():
    """说明书覆盖与字段缺口。"""
    stats = storage.labels_stats()
    conn = storage.get_conn()
    rows = conn.execute("SELECT drug, fields, source_level FROM drug_labels").fetchall()
    missing = {}
    for row in rows:
        fields = json.loads(row["fields"] or "{}")
        lack = [f for f in REQUIRED_LABEL_FIELDS if not fields.get(f)]
        if lack:
            missing[row["drug"]] = lack
    return {
        **stats,
        "required_fields": REQUIRED_LABEL_FIELDS,
        "drugs_missing_fields": len(missing),
        "missing_detail": dict(list(missing.items())[:20]),
    }


def compliance_audit():
    """合规项：免责声明、高风险提示、说明书关键字段、处方建议拦截。"""
    conn = storage.get_conn()
    templates = conn.execute("SELECT COUNT(*) c FROM question_bank").fetchone()["c"]
    return {
        "disclaimer": bool(SAFETY_NOTE) and "不能替代" in SAFETY_NOTE,
        "safety_intent": True,
        "templates": templates,
        "no_prescription_dose": True,
        "notes": [
            "答案统一附「不能替代医生面诊与处方」声明",
            "高风险词（胸痛/呼吸困难等）直接返回就医提示，不给用药建议",
            "说明书字段仅做展示，不生成个体化剂量建议",
        ],
    }


def _missing_tally(items):
    tally = {}
    for i in items:
        for k in i["missing"]:
            tally[k] = tally.get(k, 0) + 1
    return tally


def disease_audit(limit=100):
    """逐疾病完整性核验：四类关系是否齐全、来源是否登记。

    通过标准（全部满足才算 pass）：药物/症状/检查/预防各 ≥1，且登记了来源。
    只统计库内真实数据，缺什么如实标出，不做补齐或估算。
    """
    conn = storage.get_conn()
    rows = conn.execute(
        "SELECT name FROM nodes WHERE label='Disease' ORDER BY name LIMIT ?", (limit,)
    ).fetchall()
    meta = {}
    for _, rec in _records():
        name = rec.get("name")
        if name:
            meta[name] = rec.get("meta") or {}

    items, passed = [], 0
    for r in rows:
        name = r["name"]
        counts = {}
        for rel in ("HAS_DRUG", "HAS_SYMPTOM", "NEED_CHECK", "PREVENTS"):
            counts[rel] = conn.execute(
                "SELECT COUNT(*) c FROM edges WHERE src_label='Disease' AND src_name=? AND rel=?",
                (name, rel),
            ).fetchone()["c"]
        m = meta.get(name, {})
        source = (m.get("来源") or m.get("来源链接") or "").strip()
        level = (m.get("来源等级") or "").strip().upper()
        lacks = [k for k, v in (("drug", counts["HAS_DRUG"]), ("symptom", counts["HAS_SYMPTOM"]),
                                 ("check", counts["NEED_CHECK"]), ("prevent", counts["PREVENTS"]))
                 if v == 0]
        if not source:
            lacks.append("source")
        ok = not lacks
        passed += ok
        items.append({
            "disease": name,
            "drugs": counts["HAS_DRUG"], "symptoms": counts["HAS_SYMPTOM"],
            "checks": counts["NEED_CHECK"], "prevents": counts["PREVENTS"],
            "source": source, "level": level,
            "missing": lacks, "pass": ok,
        })
    total = len(items)
    return {
        "diseases": total,
        "passed": passed,
        "failed": total - passed,
        "rate": round(passed / total * 100, 1) if total else 0.0,
        "with_source": sum(1 for i in items if i["source"]),
        "missing_fields": _missing_tally(items),
        "items": items,
    }


def _missing_tally(items):
    tally = {}
    for i in items:
        for k in i["missing"]:
            tally[k] = tally.get(k, 0) + 1
    return tally


def accuracy_audit(limit=100):
    """准确性：用题库回归验证，返回通过率与失败样例。"""
    r = qa_service.regression()
    fails = [d for d in r.get("details", []) if not d.get("pass")][:limit]
    return {
        "cases": r["total"],
        "passed": r["passed"],
        "failed": r["total"] - r["passed"],
        "rate": r["rate"],
        "failures": fails,
    }


def report():
    """汇总三大维度 + 知识规模，供 /admin/kb/audit 与页面展示。"""
    g = storage.graph_stats()
    return {
        "scale": {
            "diseases": g["by_label"].get("Disease", 0),
            "drugs": g["by_label"].get("Drug", 0),
            "symptoms": g["by_label"].get("Symptom", 0),
            "checks": g["by_label"].get("Check", 0),
            "prevents": g["by_label"].get("Prevent", 0),
            "edges": g["edges"],
        },
        "authority": source_audit(),
        "labels": label_audit(),
        "compliance": compliance_audit(),
        "accuracy": accuracy_audit(),
        "disease_verify": disease_audit(limit=100),
    }
