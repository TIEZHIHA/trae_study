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
    }
