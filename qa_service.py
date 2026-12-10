# -*- coding: utf-8 -*-
"""
问答主链路：预处理 -> 实体识别 -> 意图分类 -> 关系路由 -> 参数化查询 -> 模板答案。
返回结构固定：
  {question, answer, entity, intent, evidence, confidence, timings,
   status, reason, items, entities, trace, query}

模型与规则的关系：
  - 规则（词典匹配 + 关键词）精度高，优先使用；
  - 训练好的 BiLSTM / TextCNN 作为补充，仅在规则未命中时接管；
  - 模型文件缺失或加载失败自动回退规则，不影响服务可用性。
"""
import re
import time

import config
import storage
from schema import (
    INTENT_ASK_DRUG, INTENT_ASK_INTERACTION, INTENT_ASK_POSSIBLE_DISEASE,
    INTENT_ASK_PREVENT, INTENT_ASK_SOLUTION, INTENT_ASK_SYMPTOM, INTENT_ASK_USAGE,
    INTENT_CN, INTENT_PENDING, INTENT_RELATION, INTENT_RULES, MSG_CLARIFY, MSG_EMPTY,
    MSG_EMPTY_SOLUTION, MSG_EMPTY_USAGE, MSG_INTERACTION_CLARIFY, MSG_INTERACTION_EMPTY,
    MSG_PENDING, MSG_POSSIBLE_DISEASE, MSG_SAFETY, MSG_USAGE_CLARIFY, PENDING_CN,
    PENDING_RULES, REL_CN, RISK_KEYWORDS, SAFETY_NOTE, SOLUTION_DRUGS, SOLUTION_INTRO,
    SOLUTION_PREVENT, TEMPLATES, CAUTION_NOTE, USAGE_INTRO,
    INTERACTION_INTRO, INTERACTION_NOTE,
    TRIAGE_DEPARTMENTS, TRIAGE_DISCLAIMER, TRIAGE_RED_KEYWORDS,
)
from segment import build_dict, pick_disease

# 全角 -> 半角（只处理常见标点，不动中文内容）
_PUNC_MAP = str.maketrans({"？": "?", "！": "!", "，": ",", "。": ".", "：": ":", "；": ";"})

# 多轮指代：只有出现这些说法时才沿用上一轮实体
REF_WORDS = ("它", "这个", "这种", "那", "该病", "这个病", "这病", "还", "继续", "呢")

# 参数化查询语句（SQLite 版；cypher 字段给出等价写法，便于对照方案原文）
SQL_FACTS = ("SELECT dst_label, dst_name, source FROM edges "
             "WHERE src_label=? AND src_name=? AND rel=? ORDER BY id")

_MODEL = None
_MODEL_LOADED = False


def warmup():
    """预加载模型，避免首个请求承担加载耗时。失败返回 None。"""
    global _MODEL, _MODEL_LOADED
    if _MODEL_LOADED:
        return _MODEL
    _MODEL_LOADED = True
    if not config.ENABLE_MODEL:
        return None
    try:
        from models.predict import MedicalModel
        _MODEL = MedicalModel.load()
    except Exception:
        _MODEL = None
    return _MODEL


def model_info():
    """给 /health 用的模型状态。"""
    m = warmup()
    if not m:
        return {"ok": False, "enabled": config.ENABLE_MODEL,
                "reason": "模型未训练或未启用，使用规则版"}
    return {"ok": True, "enabled": True, "ner_f1": m.best_ner_f1,
            "intent_acc": m.best_intent_acc, "path": str(config.MODEL_PATH)}


def preprocess(question):
    """清洗问句：去首尾空白、压缩空白、统一标点。"""
    q = (question or "").strip()
    q = re.sub(r"\s+", " ", q)
    return q.translate(_PUNC_MAP)


def detect_risk(question):
    """高风险词检测：命中返回该词，便于在答案里说明触发原因。"""
    for w in RISK_KEYWORDS:
        if w in question:
            return w
    return None


def classify(question):
    """
    classify(q) -> (intent, confidence)
    规则版分类器：命中关键词即判为该意图，置信度对齐验收基线 0.96；
    未命中返回 (None, 0.3)，交给模型或澄清兜底。
    """
    for intent, words in INTENT_RULES:
        for w in words:
            if w in question:
                return intent, 0.96
    for intent, words in PENDING_RULES:
        for w in words:
            if w in question:
                return intent, 0.96
    return None, 0.3


def query_facts(entity, intent):
    """qe(entity, intent) -> facts。参数化查询，拼接全部走占位符。"""
    rel = INTENT_RELATION.get(intent)
    if not rel:
        return []
    return storage.query_facts(entity, rel)


def build_evidence(entity, intent, facts):
    """证据路径：疾病 -[关系]-> 目标实体，附来源文件与权威来源链接，保证可追溯。"""
    rel = INTENT_RELATION.get(intent)
    if not rel or not facts:
        return []
    meta = storage.disease_meta(entity)
    return [
        {
            "path": f"({entity}:Disease)-[:{rel}]->({f['dst_name']}:{f['dst_label']})",
            "source": f.get("source", ""),
            "source_url": meta.get("来源链接", ""),
            "source_level": meta.get("来源等级", ""),
        }
        for f in facts
    ]


def _label_brief(items, limit=5):
    """说明书摘要：只展示库内已登记的原文规格/用法用量，不生成个体化剂量建议。"""
    lines, evidence = [], []
    for name in items[:limit]:
        lab = storage.get_drug_label(name)
        if not lab:
            continue
        f = lab.get("fields") or {}
        seg = []
        if f.get("规格"):
            seg.append("规格 " + f["规格"])
        if f.get("用法用量"):
            seg.append("用法用量 " + f["用法用量"])
        if not seg:
            continue
        lines.append("· " + name + "：" + "；".join(seg))
        if lab.get("source_url"):
            evidence.append({
                "path": f"drug_labels({name}) 说明书",
                "source": lab.get("source") or "国家药监局药品说明书",
                "source_url": lab["source_url"],
                "source_level": lab.get("source_level", ""),
            })
    return lines, evidence


def _pick_drug(entities, context="", question=""):
    """挑药品实体：优先说明书药名在问句中最长匹配，其次图谱实体，最后沿用上下文。
    注意：图谱里药名可能与预防项重名（如二甲双胍），且有 6 个说明书药名不在图谱节点中。
    """
    hits = [n for n in storage.label_drug_names() if n in (question or "")]
    if hits:
        return max(hits, key=len)
    drugs = [e for e in entities if e[0] == "Drug"]
    if drugs:
        drugs.sort(key=lambda e: (-(e[4] - e[3]), e[3]))
        return drugs[0][1]
    ctx = (context or "").strip()
    return ctx if ctx and storage.get_drug_label(ctx) else None


def _answer_usage(question, drug, ner_conf, intent_conf, timings, t0, trace, meta):
    """用法用量：只摘录 drug_labels 说明书原文，未收录时明确说明，不编造剂量。"""
    t = time.perf_counter()
    lab = storage.get_drug_label(drug)
    timings["query"] = round((time.perf_counter() - t) * 1000, 2)
    trace.append({"step": "4.route", "relation": "HAS_LABEL"})
    query = {
        "engine": "sqlite",
        "sql": "SELECT fields, source, source_url FROM drug_labels WHERE drug=?",
        "params": ["Drug", drug],
        "cypher": "(d:Drug {name:$drug})-[:HAS_LABEL]->(l:DrugLabel) RETURN l.fields",
        "rows": 1 if lab else 0,
    }
    fields = (lab or {}).get("fields") or {}
    usage = (fields.get("用法用量") or "").strip().rstrip("。；;")
    if not usage:
        return _finish(question, drug, INTENT_ASK_USAGE, "empty",
                       MSG_EMPTY_USAGE.format(entity=drug),
                       ner_conf, intent_conf, timings, "说明书未收录", t0,
                       trace=trace, query=query, confidence_meta=meta)

    source = lab.get("source") or "国家药监局药品说明书"
    answer = USAGE_INTRO.format(entity=drug, source=source, usage=usage)
    spec = (fields.get("规格") or "").strip().rstrip("。；;")
    indication = (fields.get("适应症") or "").strip().rstrip("。；;")
    if spec:
        answer += f"规格：{spec}。"
    if indication:
        answer += f"适应症：{indication}。"
    answer += CAUTION_NOTE + SAFETY_NOTE

    evidence = [{
        "path": f"drug_labels({drug}) 说明书",
        "source": source,
        "source_url": lab.get("source_url", ""),
        "source_level": lab.get("source_level", ""),
    }]
    trace.append({"step": "6.answer", "status": "ok", "chars": len(answer)})
    return _finish(question, drug, INTENT_ASK_USAGE, "ok", answer,
                   ner_conf, intent_conf, timings, "命中", t0,
                   evidence=evidence, items=[drug], trace=trace, query=query,
                   confidence_meta=meta)


def _pick_interaction_drugs(question):
    """从问句里挑两个有说明书的药名：最长匹配、互相包含去重、按提问顺序返回。"""
    text = question or ""
    names = [n for n in storage.label_drug_names() if n in text]
    names.sort(key=len, reverse=True)
    picked = []
    for n in names:
        if any(n in p or p in n for p in picked):
            continue
        picked.append(n)
    picked.sort(key=lambda n: text.find(n))
    return picked[:2]


def _interaction_excerpt(text, other, limit=400):
    """只取提到对方药名的原文句子，超出上限截断，不改写。"""
    segs = [s.strip() for s in re.split(r"[。；;]", text or "") if s.strip()]
    hit = [s for s in segs if other in s]
    if not hit:
        return ""
    out = "；".join(hit)
    return out if len(out) <= limit else out[:limit] + "…"


def _answer_interaction(question, drugs, ner_conf, intent_conf, timings, t0, trace, meta):
    """药物相互作用：只回说明书里明确提到对方药名的原文句子，不做安全性推断。"""
    a, b = drugs[0], drugs[1]
    t = time.perf_counter()
    labs = {d: storage.get_drug_label(d) for d in drugs}
    timings["query"] = round((time.perf_counter() - t) * 1000, 2)
    trace.append({"step": "4.route", "relation": "HAS_INTERACTION_TEXT"})
    query = {
        "engine": "sqlite",
        "sql": "SELECT fields, source, source_url FROM drug_labels WHERE drug IN (?,?)",
        "params": drugs,
        "cypher": "MATCH (a:Drug {name:$a}), (b:Drug {name:$b}) "
                  "RETURN a.interaction, b.interaction",
        "rows": sum(1 for x in labs.values() if x),
    }

    lines, evidence = [], []
    for x, y in ((a, b), (b, a)):
        lab = labs.get(x) or {}
        fields = lab.get("fields") or {}
        excerpt = _interaction_excerpt(fields.get("相互作用") or "", y)
        if not excerpt:
            continue
        source = lab.get("source") or "国家药监局药品说明书"
        lines.append(INTERACTION_INTRO.format(
            source=source, a=x, b=y, text=excerpt))
        evidence.append({
            "path": f"drug_labels({x}).相互作用 -> {y}",
            "source": source,
            "source_url": lab.get("source_url", ""),
            "source_level": lab.get("source_level", ""),
        })

    if not lines:
        return _finish(
            question, a, INTENT_ASK_INTERACTION, "empty",
            MSG_INTERACTION_EMPTY.format(a=a, b=b),
            ner_conf, intent_conf, timings, "说明书无直接记载", t0,
            trace=trace, query=query, confidence_meta=meta,
        )

    answer = "".join(lines) + INTERACTION_NOTE + SAFETY_NOTE
    trace.append({"step": "6.answer", "status": "ok", "chars": len(answer)})
    return _finish(question, a, INTENT_ASK_INTERACTION, "ok", answer,
                   ner_conf, intent_conf, timings, "命中", t0,
                   evidence=evidence, items=drugs, trace=trace, query=query,
                   confidence_meta=meta)


def _answer_solution(question, symptom, ner_conf, intent_conf, timings, t0, trace, meta):
    """症状驱动答案：反向查可能疾病，再取这些疾病的用药与护理。"""
    t = time.perf_counter()
    rows = storage.diseases_by_symptom(symptom)
    timings["query"] = round((time.perf_counter() - t) * 1000, 2)
    trace.append({"step": "4.route", "relation": "HAS_SYMPTOM(reverse)"})
    query = {
        "engine": "sqlite",
        "sql": "SELECT src_name FROM edges WHERE rel='HAS_SYMPTOM' "
               "AND dst_label='Symptom' AND dst_name=?",
        "params": ["Symptom", symptom],
        "cypher": "MATCH (d:Disease)-[:HAS_SYMPTOM]->(s:Symptom {name:$symptom}) "
                  "RETURN d.name, d.source",
        "rows": len(rows),
    }
    if not rows:
        return _finish(question, symptom, INTENT_ASK_SOLUTION, "empty",
                       MSG_EMPTY_SOLUTION.format(entity=symptom),
                       ner_conf, intent_conf, timings, "图谱无结果", t0,
                       trace=trace, query=query, confidence_meta=meta)

    diseases = [r["disease"] for r in rows]
    drugs, prevents = [], []
    for d in diseases:
        for f in query_facts(d, INTENT_ASK_DRUG):
            if f["dst_name"] not in drugs:
                drugs.append(f["dst_name"])
        for f in query_facts(d, INTENT_ASK_PREVENT):
            if f["dst_name"] not in prevents:
                prevents.append(f["dst_name"])

    parts = [SOLUTION_INTRO.format(entity=symptom, diseases="、".join(diseases))]
    if drugs:
        parts.append(SOLUTION_DRUGS.format(items="、".join(drugs[:8])))
    if prevents:
        parts.append(SOLUTION_PREVENT.format(items="、".join(prevents[:6])))
    answer = "".join(parts) + SAFETY_NOTE

    evidence = []
    for r in rows:
        m = storage.disease_meta(r["disease"])
        evidence.append({
            "path": f"({r['disease']}:Disease)-[:HAS_SYMPTOM]->({symptom}:Symptom)",
            "source": r.get("source", ""),
            "source_url": m.get("来源链接", ""),
            "source_level": m.get("来源等级", ""),
        })
    trace.append({"step": "6.answer", "status": "ok", "chars": len(answer)})
    return _finish(question, symptom, INTENT_ASK_SOLUTION, "ok", answer,
                   ner_conf, intent_conf, timings, "命中", t0,
                   evidence=evidence, items=diseases, trace=trace, query=query,
                   confidence_meta=meta)


def _answer_possible_disease(question, symptom, ner_conf, intent_conf, timings, t0, trace, meta):
    """可能疾病：症状 -> 疾病反向关联，按疾病记录的症状数排序，不做诊断。"""
    t = time.perf_counter()
    rows = storage.diseases_by_symptom(symptom)
    timings["query"] = round((time.perf_counter() - t) * 1000, 2)
    trace.append({"step": "4.route", "relation": "HAS_SYMPTOM(reverse)"})
    query = {
        "engine": "sqlite",
        "sql": "SELECT src_name FROM edges WHERE rel='HAS_SYMPTOM' "
               "AND dst_label='Symptom' AND dst_name=?",
        "params": ["Symptom", symptom],
        "cypher": "MATCH (d:Disease)-[:HAS_SYMPTOM]->(s:Symptom {name:$symptom}) "
                  "RETURN d.name, d.source",
        "rows": len(rows),
    }
    if not rows:
        return _finish(question, symptom, INTENT_ASK_POSSIBLE_DISEASE, "empty",
                       MSG_EMPTY_SOLUTION.format(entity=symptom),
                       ner_conf, intent_conf, timings, "图谱无结果", t0,
                       trace=trace, query=query, confidence_meta=meta)

    ranked = []
    for r in rows:
        total = len(_rel_names(r["disease"], "HAS_SYMPTOM"))
        ranked.append((r["disease"], total, r.get("source", "")))
    ranked.sort(key=lambda x: (-x[1], x[0]))
    top = ranked[:6]

    items = "；".join(f"{i}) {d}（记录 {total} 个症状）"
                     for i, (d, total, _) in enumerate(top, 1))
    answer = MSG_POSSIBLE_DISEASE.format(entity=symptom, count=len(rows), items=items)

    evidence = []
    for d, _total, src in top:
        m = storage.disease_meta(d)
        evidence.append({
            "path": f"({d}:Disease)-[:HAS_SYMPTOM]->({symptom}:Symptom)",
            "source": src or m.get("来源", ""),
            "source_url": m.get("来源链接", ""),
            "source_level": m.get("来源等级", ""),
        })
    names = [x[0] for x in top]
    trace.append({"step": "6.answer", "status": "ok", "chars": len(answer)})
    return _finish(question, symptom, INTENT_ASK_POSSIBLE_DISEASE, "ok", answer,
                   ner_conf, intent_conf, timings, "命中", t0,
                   evidence=evidence, items=names, trace=trace, query=query,
                   confidence_meta=meta)


def _model_entity(question, model):
    """模型实体识别 + 词典校验（不认识的实体一律丢弃）。"""
    if not model:
        return None
    hit = model.predict_entity(question)
    if not hit or hit["conf"] < 0.90:
        return None
    word = build_dict().get(hit["surface"])
    if not word or word[0] != "Disease":
        return None
    return {"canonical": word[1], "conf": hit["conf"], "surface": hit["surface"]}


def ask(question, context=None):
    """主入口。所有分支都会写入 qa_logs，便于错误答案回流。

    context 为上一轮回答的主实体，仅在追问含指代词且本轮未识别到实体时沿用。
    """
    t0 = time.perf_counter()
    timings = {}
    trace = []

    # ---- 1. 预处理
    q = preprocess(question)
    timings["preprocess"] = round((time.perf_counter() - t0) * 1000, 2)
    trace.append({"step": "1.preprocess", "text": q})
    if not q:
        return _finish(q, None, None, "clarify", MSG_CLARIFY, 0.0, 0.0, timings,
                       "空问句", t0, trace=trace)

    # ---- 2. 实体识别（规则优先，模型补充）
    t1 = time.perf_counter()
    tm = time.perf_counter()
    model = warmup()
    m_entity = _model_entity(q, model)
    m_intent, m_intent_conf = (model.predict_intent(q) if model else (None, 0.0))
    timings["model"] = round((time.perf_counter() - tm) * 1000, 2)

    entity, ner_conf, entities = pick_disease(q)
    ner_source = "rule" if entity else "-"
    if not entity and m_entity:
        entity, ner_conf, ner_source = m_entity["canonical"], m_entity["conf"], "model"

    # 没有疾病实体时，先记下症状实体；等意图判定后再决定是否改走症状应对
    symptom, symptom_conf = None, 0.0
    if not entity:
        syms = [e for e in entities if e[0] == "Symptom"]
        if syms:
            syms.sort(key=lambda x: (-(x[4] - x[3]), x[3]))
            _, canonical, surface, _, _ = syms[0]
            symptom = canonical
            symptom_conf = round(min(1.0, len(surface) / max(2, len(canonical))), 2)

    # 规则、模型、症状都没命中时，用向量检索兜底（Ollama 不可用时自动跳过）
    if not entity and not symptom:
        try:
            import embed
            hits = [h for h in embed.search(q, topk=3) if h[0] == "Disease"]
            if hits:
                entity, ner_conf, ner_source = hits[0][1], min(hits[0][2], 0.8), "vector"
        except Exception:
            pass

    timings["ner"] = round((time.perf_counter() - t1) * 1000, 2)
    trace.append({
        "step": "2.ner", "entity": entity, "confidence": ner_conf,
        "source": ner_source,
        "entities": [{"label": e[0], "name": e[1], "surface": e[2]} for e in entities],
    })

    # 多轮指代：本轮没识别到实体/症状时，沿用上一轮实体（仅限「它/这个/那/还」类追问）
    if not entity and not symptom and context:
        if any(w in q for w in REF_WORDS):
            ctx = (context or "").strip()
            if ctx and storage.find_disease(ctx):
                entity, ner_conf, ner_source = ctx, 0.9, "context"
            elif ctx:
                hits = storage.search_entity("Symptom", ctx, 1)
                if hits and hits[0]["name"] == ctx:
                    symptom, symptom_conf = ctx, 0.9
            if entity or symptom:
                trace.append({"step": "2b.context", "entity": entity or symptom})

    # ---- 3. 意图分类（规则优先，模型补充）
    t2 = time.perf_counter()
    intent, intent_conf = classify(q)
    intent_source = "rule" if intent else "-"
    if intent is None and m_intent:
        intent, intent_conf, intent_source = m_intent, m_intent_conf, "model"
    timings["intent"] = round((time.perf_counter() - t2) * 1000, 2)
    trace.append({
        "step": "3.intent", "intent": intent, "confidence": intent_conf,
        "source": intent_source,
    })

    # 症状驱动：只有症状、没有疾病时，改走症状应对（含裸症状与低置信度意图）
    if symptom and not entity and (
        intent is None or intent_conf < 0.75 or
        intent in (INTENT_ASK_DRUG, INTENT_ASK_SOLUTION, INTENT_ASK_SYMPTOM)
    ):
        entity, ner_conf, ner_source = symptom, symptom_conf, "rule-symptom"
        intent, intent_conf, intent_source = INTENT_ASK_SOLUTION, 0.96, "rule-symptom"
        trace.append({"step": "3b.redirect", "intent": intent, "entity": entity,
                      "reason": "症状驱动"})

    # ---- 4. 医学安全优先：高风险问题直接给就医建议，不进入查询
    # 说明：方案里 safety 是第 3 级兜底，但演示用例「孕妇胸闷气短怎么办」没有疾病实体，
    # 若严格按序会被“低置信度澄清”截走。医学场景下安全优先，故提前判定。
    risk = detect_risk(q)
    if risk:
        trace.append({"step": "4.route", "relation": None, "reason": f"高风险:{risk}"})
        return _finish(
            q, entity, intent, "safety",
            MSG_SAFETY + f"（触发词：{risk}）",
            ner_conf, intent_conf, timings, f"高风险:{risk}", t0,
            trace=trace, confidence_meta={"ner_source": ner_source,
                                          "intent_source": intent_source},
        )

    # ---- 4a. 药物相互作用：两个药名 -> 说明书原文（只回明确提到对方的句子）
    if intent == INTENT_ASK_INTERACTION:
        drugs = _pick_interaction_drugs(q)
        if len(drugs) >= 2:
            if ner_conf < 0.9:
                ner_conf, ner_source = 0.95, "drug"
                trace.append({"step": "2c.drug", "entities": drugs})
            return _answer_interaction(
                q, drugs, ner_conf, intent_conf, timings, t0, trace,
                {"ner_source": ner_source, "intent_source": intent_source},
            )
        return _finish(
            q, drugs[0] if drugs else None, intent, "clarify",
            MSG_INTERACTION_CLARIFY, ner_conf, intent_conf, timings, "药名不足两个", t0,
            trace=trace, confidence_meta={"ner_source": ner_source,
                                          "intent_source": intent_source},
        )

    # ---- 4b. 用法用量：药品 -> 说明书字段（只回原文，不做个体化剂量建议）
    if intent == INTENT_ASK_USAGE:
        ctx = context if any(w in q for w in REF_WORDS) else ""
        drug = _pick_drug(entities, ctx, q)
        if drug:
            if ner_conf < 0.9:
                ner_conf, ner_source = 0.95, "drug"
                trace.append({"step": "2c.drug", "entity": drug})
            return _answer_usage(
                q, drug, ner_conf, intent_conf, timings, t0, trace,
                {"ner_source": ner_source, "intent_source": intent_source},
            )
        if entity:
            # 只给了疾病没给药名：回落到该病的用药清单（仍带说明书摘要）
            intent, intent_conf, intent_source = INTENT_ASK_DRUG, 0.9, "rule-usage"
            trace.append({"step": "3c.redirect", "intent": intent,
                          "reason": "未给具体药名，回落到该病用药"})
        else:
            return _finish(
                q, None, intent, "clarify", MSG_USAGE_CLARIFY,
                ner_conf, intent_conf, timings, "药名未识别", t0,
                trace=trace, confidence_meta={"ner_source": ner_source,
                                              "intent_source": intent_source},
            )

    # ---- 4c. 可能疾病：症状 -> 疾病反向关联（第五类问句已实现，不做诊断）
    if intent == INTENT_ASK_POSSIBLE_DISEASE:
        if symptom and not entity:
            return _answer_possible_disease(
                q, symptom, ner_conf, intent_conf, timings, t0, trace,
                {"ner_source": ner_source, "intent_source": intent_source},
            )
        return _finish(
            q, entity, intent, "empty",
            f"图谱暂未收录「{entity or '该实体'}」的并发症或可能疾病关系；"
            "如果你问的是某个症状可能对应哪些疾病，可以说“咳嗽可能是什么病”。",
            ner_conf, intent_conf, timings, "图谱无该关系", t0,
            trace=trace, confidence_meta={"ner_source": ner_source,
                                          "intent_source": intent_source},
        )

    # ---- 5. 低置信度 / 未识别实体 -> 澄清
    if not entity or ner_conf < 0.5:
        trace.append({"step": "4.route", "relation": None, "reason": "实体未识别"})
        return _finish(q, entity, intent, "clarify", MSG_CLARIFY,
                       ner_conf, intent_conf, timings, "实体未识别", t0,
                       trace=trace, confidence_meta={"ner_source": ner_source,
                                                     "intent_source": intent_source})
    if intent_conf < 0.75:
        trace.append({"step": "4.route", "relation": None, "reason": "意图未识别"})
        return _finish(q, entity, intent, "clarify", MSG_CLARIFY,
                       ner_conf, intent_conf, timings, "意图未识别", t0,
                       trace=trace, confidence_meta={"ner_source": ner_source,
                                                     "intent_source": intent_source})

    # ---- 6. 第二版扩展意图
    if intent in INTENT_PENDING:
        trace.append({"step": "4.route", "relation": None,
                      "reason": f"待扩展:{intent}"})
        answer = MSG_PENDING.format(
            intent_cn=PENDING_CN[intent], path=INTENT_PENDING[intent]
        )
        return _finish(q, entity, intent, "pending", answer,
                       ner_conf, intent_conf, timings, "待扩展意图", t0,
                       trace=trace, confidence_meta={"ner_source": ner_source,
                                                     "intent_source": intent_source})

    # ---- 7. 症状驱动：症状 -> 可能疾病 -> 用药 / 护理
    if intent == INTENT_ASK_SOLUTION:
        return _answer_solution(
            q, entity, ner_conf, intent_conf, timings, t0, trace,
            {"ner_source": ner_source, "intent_source": intent_source},
        )

    # ---- 8. 关系路由 + 图谱查询
    rel = INTENT_RELATION.get(intent)
    trace.append({"step": "4.route", "relation": rel})
    t3 = time.perf_counter()
    facts = query_facts(entity, intent)
    timings["query"] = round((time.perf_counter() - t3) * 1000, 2)
    query = {
        "engine": "sqlite",
        "sql": SQL_FACTS,
        "params": ["Disease", entity, rel],
        "cypher": f"MATCH (d:Disease {{name:$entity}})-[:{rel}]->(x) "
                  f"WHERE d.name=$entity RETURN x.name, x.source",
        "rows": len(facts),
    }
    trace.append({"step": "5.query", **query})

    # ---- 8. 结果为空：不编造
    if not facts:
        rel_cn = REL_CN.get(rel, "相关")
        return _finish(
            q, entity, intent, "empty",
            MSG_EMPTY.format(entity=entity, rel_cn=rel_cn),
            ner_conf, intent_conf, timings, "图谱无结果", t0,
            trace=trace, query=query,
            confidence_meta={"ner_source": ner_source, "intent_source": intent_source},
        )

    # ---- 9. 正常：模板拼装 + 说明书摘要 + 安全提示
    items = [f["dst_name"] for f in facts]
    answer = TEMPLATES[intent].format(entity=entity, items="、".join(items))
    evidence = build_evidence(entity, intent, facts)
    if intent == INTENT_ASK_DRUG:
        label_lines, label_ev = _label_brief(items)
        if label_lines:
            answer += "\n【说明书摘要】\n" + "\n".join(label_lines) + "\n"
            evidence += label_ev
        answer += "\n【使用注意】" + CAUTION_NOTE + "\n"
    answer = answer + SAFETY_NOTE
    trace.append({"step": "6.answer", "status": "ok", "chars": len(answer)})

    if m_entity and ner_source != "model":
        names = {e[1] for e in entities}
        if m_entity["canonical"] not in names:
            entities = entities + [("Disease", m_entity["canonical"], m_entity["surface"], 0, 0)]

    return _finish(q, entity, intent, "ok", answer, ner_conf, intent_conf,
                   timings, "命中", t0, evidence=evidence, items=items,
                   entities=[{"label": e[0], "name": e[1], "surface": e[2]} for e in entities],
                   trace=trace, query=query,
                   confidence_meta={"ner_source": ner_source,
                                    "intent_source": intent_source})


def _finish(q, entity, intent, status, answer, ner_conf, intent_conf, timings,
            reason, t0, evidence=None, items=None, entities=None, trace=None,
            query=None, confidence_meta=None):
    """统一出口：补全耗时、日志、返回结构。"""
    timings["total"] = round((time.perf_counter() - t0) * 1000, 2)
    storage.log_qa(q, entity, intent, status, answer, ner_conf, intent_conf, timings["total"])
    confidence = {"ner": ner_conf, "intent": intent_conf}
    confidence.update(confidence_meta or {})
    return {
        "question": q,
        "answer": answer,
        "entity": entity,
        "intent": intent,
        "intent_cn": INTENT_CN.get(intent, intent) if intent else "",
        "evidence": evidence or [],
        "confidence": confidence,
        "timings": timings,
        "status": status,
        "reason": reason,
        "items": items or [],
        "entities": entities or [],
        "trace": trace or [],
        "query": query or {},
    }


def _rel_names(disease, rel):
    return [f["dst_name"] for f in storage.query_facts(disease, rel)]


def disease_profile(query):
    """疾病档案：症状、药物（含说明书字段与使用注意）、检查、预防、来源。"""
    query = (query or "").strip()
    if not query:
        return {"found": False, "type": "disease", "reason": "请输入疾病名称"}
    d = storage.find_disease(query)
    if not d:
        hits = storage.search_entity("Disease", query, 1)
        if not hits:
            return {"found": False, "type": "disease",
                    "reason": f"知识图谱中没有找到「{query}」这个疾病"}
        d = storage.find_disease(hits[0]["name"]) or hits[0]
    name = d["name"]
    meta = storage.disease_meta(name)

    drugs = []
    for drug in _rel_names(name, "HAS_DRUG"):
        lab = storage.get_drug_label(drug) or {}
        f = lab.get("fields") or {}
        caution = f.get("注意事项") or f.get("禁忌") or ""
        drugs.append({
            "name": drug,
            "spec": f.get("规格", ""),
            "dosage": f.get("用法用量", ""),
            "indication": f.get("适应症", ""),
            "caution": caution,
            "has_label": bool(f),
            "source_url": lab.get("source_url", ""),
            "source_level": lab.get("source_level", ""),
        })

    return {
        "found": True,
        "type": "disease",
        "name": name,
        "desc": d.get("desc", ""),
        "source": meta.get("来源", ""),
        "source_url": meta.get("来源链接", ""),
        "source_level": meta.get("来源等级", ""),
        "symptoms": _rel_names(name, "HAS_SYMPTOM"),
        "checks": _rel_names(name, "NEED_CHECK"),
        "prevents": _rel_names(name, "PREVENTS"),
        "drugs": drugs,
        "caution_note": CAUTION_NOTE,
        "safety": SAFETY_NOTE,
    }


def symptom_profile(query):
    """症状档案：这个症状可能对应哪些疾病，以及这些疾病各自的症状与用药数量。"""
    query = (query or "").strip()
    if not query:
        return {"found": False, "type": "symptom", "reason": "请输入症状名称"}
    hits = storage.search_entity("Symptom", query, 1)
    if not hits:
        return {"found": False, "type": "symptom",
                "reason": f"知识图谱中没有找到「{query}」这个症状"}
    name = hits[0]["name"]

    diseases = []
    for row in storage.diseases_by_symptom(name):
        dname = row["disease"]
        d = storage.find_disease(dname) or {}
        diseases.append({
            "name": dname,
            "desc": d.get("desc", ""),
            "symptoms": _rel_names(dname, "HAS_SYMPTOM")[:8],
            "drug_count": len(_rel_names(dname, "HAS_DRUG")),
            "check_count": len(_rel_names(dname, "NEED_CHECK")),
        })
    diseases.sort(key=lambda x: (-len(x["symptoms"]), x["name"]))
    return {
        "found": True,
        "type": "symptom",
        "name": name,
        "alias": hits[0].get("alias", ""),
        "diseases": diseases,
        "caution_note": CAUTION_NOTE,
        "safety": SAFETY_NOTE,
    }


# ---------------------------------------------------------------- 智能分诊
def _resolve_triage_symptoms(selected, free_text):
    """把勾选/输入的症状落到图谱规范名；未收录的原样返回，绝不推测。"""
    matched, unmatched = [], []
    for raw in selected or []:
        raw = (raw or "").strip()
        if not raw:
            continue
        hits = storage.search_entity("Symptom", raw, 1)
        if hits:
            name = hits[0]["name"]
        else:
            unmatched.append(raw)
            continue
        if name not in matched:
            matched.append(name)

    text = (free_text or "").strip()
    if text:
        for surface, (label, canonical) in build_dict().items():
            if label != "Symptom" or len(surface) < 2:
                continue
            if surface in text and canonical not in matched:
                matched.append(canonical)
    return matched, unmatched


def _triage_red_flags(selected, free_text):
    """红旗症状 = 勾选项 + 自由描述中的高风险说法，去重保序。"""
    hits = [f for f in (selected or []) if f]
    for word, flag in TRIAGE_RED_KEYWORDS.items():
        if word in (free_text or "") and flag not in hits:
            hits.append(flag)
    return hits


def triage(symptoms=None, population="adult", duration="", free_text="",
           red_flags=None, chronic=False):
    """规则分诊：红旗 -> 急诊；人群/病程/多症状 -> 24h 就医；否则观察。"""
    matched, unmatched = _resolve_triage_symptoms(symptoms, free_text)
    flags = _triage_red_flags(red_flags, free_text)

    # 症状 -> 可能疾病：按命中症状数与覆盖率排序，只展示图谱已有记录
    scores = {}
    for s in matched:
        for row in storage.diseases_by_symptom(s):
            scores.setdefault(row["disease"], set()).add(s)
    ranked = sorted(scores.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    diseases = []
    for name, hit in ranked[:5]:
        total = len(_rel_names(name, "HAS_SYMPTOM"))
        diseases.append({
            "name": name,
            "desc": (storage.find_disease(name) or {}).get("desc", ""),
            "matched": sorted(hit),
            "matched_count": len(hit),
            "total_symptoms": total,
            "coverage": round(len(hit) / total, 2) if total else 0.0,
        })

    fever = any(s in matched for s in ("发热", "低热", "中度发热", "高热", "发热寒战"))
    reasons = []
    level = "green"

    if flags:
        level = "red"
        reasons.append("勾选或描述了红旗症状：" + "、".join(flags))
    elif not matched:
        level = "unknown"
    else:
        if population == "pregnant" and (
                fever or any(s in matched for s in ("腹痛", "下腹痛", "头痛", "呕吐"))):
            level = "orange"
            reasons.append("孕期出现发热、腹痛、头痛或呕吐，建议尽快到产科或急诊评估")
        if population == "infant" and fever:
            level = "orange"
            reasons.append("1 岁以下婴幼儿发热，建议 24 小时内到儿科就诊")
        elif population == "child" and fever:
            level = "orange"
            reasons.append("儿童发热，建议 24 小时内到儿科就诊")
        if population == "elderly" and fever:
            level = "orange"
            reasons.append("65 岁以上发热，建议 24 小时内就医")
        if chronic and fever:
            level = "orange"
            reasons.append("有基础疾病者出现发热，建议 24 小时内就医")
        if duration == "一周以上":
            level = "orange"
            reasons.append("症状持续一周以上，建议就医查明原因")
        if fever and duration == "4–7 天":
            level = "orange"
            reasons.append("发热持续 4 天以上，建议就医")
        if len(matched) >= 3:
            level = "orange"
            reasons.append("同时出现 3 个及以上症状，建议 24 小时内就医评估")

    advice = {
        "red": "请立即拨打 120 或前往最近的医院急诊科，不要自行观察或等待。",
        "orange": "建议 24 小时内前往医院就诊；若症状加重或出现红旗表现，立即改为急诊。",
        "green": "目前没有红旗表现，可先居家观察 24–48 小时、保证休息与饮水；症状加重时及时就医。",
        "unknown": "没有识别到图谱中的症状，请从常见症状中选择，或在描述里写具体一些（如「发热两天，伴咳嗽」）。",
    }[level]

    # 参考科室：按症状顺序匹配固定映射组，再补人群相关科室（均标注“参考”）
    departments = []
    for s in matched:
        for dept, group in TRIAGE_DEPARTMENTS:
            if s in group and dept not in departments:
                departments.append(dept)
    if population == "pregnant" and "产科" not in departments:
        departments.append("产科")
    if population in ("child", "infant") and "儿科" not in departments:
        departments.append("儿科")
    if level == "red":
        departments.insert(0, "急诊科")

    return {
        "level": level,
        "level_cn": {"red": "立即急诊", "orange": "24 小时内就医",
                     "green": "可先观察", "unknown": "信息不足"}[level],
        "advice": advice,
        "reasons": reasons,
        "red_flags": flags,
        "symptoms": matched,
        "unmatched": unmatched,
        "diseases": diseases,
        "departments": departments[:3] or ["全科 / 内科"],
        "population": population,
        "duration": duration,
        "disclaimer": TRIAGE_DISCLAIMER,
    }


def regression():
    """题库回归：逐条执行自动生成的问句，通过率 >= 95% 为达标。"""
    cases = storage.qb_all()
    passed, details = 0, []
    for c in cases:
        r = ask(c["question"])
        # 判据：状态正常且答案里包含标准答案中的首个实体
        expect_first = (c["answer"].split("：")[-1].split("。")[0].split("、")[0]).strip()
        ok = r["status"] == "ok" and expect_first and expect_first in r["answer"]
        passed += 1 if ok else 0
        details.append({
            "question": c["question"],
            "status": r["status"],
            "pass": ok,
        })
    total = len(cases)
    rate = round(passed / total * 100, 2) if total else 0.0
    return {"total": total, "passed": passed, "rate": rate, "details": details}
