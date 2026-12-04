# -*- coding: utf-8 -*-
"""
清洗与解析：clean(raw) -> record
医学语义硬约束：否定词、时间、禁忌、剂量不误删，只做空白/符号/去重处理。
"""
import csv
import io
import json
import re

from schema import FIELD_RELATION

# 章节标题 -> 字段名
SECTION_MAP = {
    "药物": "drug",
    "用药": "drug",
    "药品": "drug",
    "症状": "symptom",
    "症状表现": "symptom",
    "检查": "check",
    "相关检查": "check",
    "预防": "prevent",
    "预防措施": "prevent",
    "说明书": "label",
    "药品说明书": "label",
}

# 分隔符：中英文逗号、顿号、分号、竖线、换行
SPLIT_RE = re.compile(r"[、，,；;\n\|]+")

# CSV 中可作为「药品说明书」的列 -> 规范字段名
CSV_LABEL_COLUMNS = {
    "spec": "规格",
    "dosage": "用法用量",
    "approval_no": "批准文号",
    "manufacturer": "生产企业",
    "indication": "适应症",
    "adverse": "不良反应",
    "contraindication": "禁忌",
    "caution": "注意事项",
    "interaction": "相互作用",
    "storage": "贮藏",
    "validity": "有效期",
}

# CSV 中描述来源的列 -> 规范字段名（挂在疾病记录上）
CSV_SOURCE_COLUMNS = {
    "source": "来源",
    "source_url": "来源链接",
    "source_level": "来源等级",
}


def clean_text(s):
    """None 保护 -> 去 HTML 标签 -> HTML 实体 -> 空白归一 -> strip。"""
    if s is None:
        return ""
    s = str(s)
    s = re.sub(r"<[^>]+>", "", s)          # 去标签
    s = s.replace("&nbsp;", " ").replace("&amp;", "&")
    s = s.replace("&lt;", "<").replace("&gt;", ">")
    s = re.sub(r"[ \t\u3000]+", " ", s)     # 空白归一（保留换行用于分节）
    return s.strip()


def normalize_list(value):
    """切分 -> 逐项清洗 -> 去空 -> 保序去重。支持 list 与分隔符字符串两种输入。"""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        raw_items = []
        for v in value:
            raw_items.extend(SPLIT_RE.split(str(v)))
    else:
        raw_items = SPLIT_RE.split(str(value))

    seen, out = set(), []
    for item in raw_items:
        item = clean_text(item).strip(" .。·-—")
        if not item or item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


def split_kv(line):
    """按中英文冒号切 key/value，返回 (key, value)，无冒号返回 ('', '')。"""
    key, sep, val = line.partition(":")
    if not sep:
        key, sep, val = line.partition("：")
    if not sep:
        return "", ""
    return key.strip(), val.strip()


def parse_markdown(text, source):
    """
    解析 Markdown 语料：
        # 疾病名
        别名: xx, yy
        来源: 国家药监局 / 来源链接: ... / 来源等级: A
        ## 药物 / 症状 / 检查 / 预防
        - 条目
        ## 说明书
        ### 药品通用名
        规格: 0.5g*24片
        用法用量: 口服，一次4片，一日2-3次
    """
    record = {
        "name": "", "alias": [], "desc": "", "source": source,
        "drug": [], "symptom": [], "check": [], "prevent": [],
        "labels": {}, "meta": {},
    }
    current_field = None
    current_drug = None
    for raw_line in text.splitlines():
        line = clean_text(raw_line)
        if not line:
            continue
        if line.startswith("### "):
            if current_field == "label":
                current_drug = line[4:].strip()
                record["labels"].setdefault(current_drug, {})
            continue
        if line.startswith("## "):
            current_field = SECTION_MAP.get(line[3:].strip())
            current_drug = None
            continue
        if line.startswith("# "):
            record["name"] = line[2:].strip()
            current_field = None
            continue
        # 头部元信息
        if current_field is None:
            key, val = split_kv(line)
            if key in ("别名", "alias"):
                record["alias"] = normalize_list(val)
            elif key in ("简介", "描述", "desc"):
                record["desc"] = val
            elif key in ("来源", "来源链接", "来源等级"):
                record["meta"][key] = val
            continue
        # 说明书：每行 key: value
        if current_field == "label":
            key, val = split_kv(line)
            if key and current_drug and val:
                record["labels"][current_drug][key] = val
            continue
        # 其余章节按列表项累积
        record[current_field].append(re.sub(r"^[-*+]\s*", "", line))

    # 列表字段统一走 normalize_list，保证无空值/重复
    for key in ("drug", "symptom", "check", "prevent"):
        record[key] = normalize_list(record[key])
    # 说明书里出现的药品也要进药物列表
    record["drug"] = normalize_list(record["drug"] + list(record["labels"].keys()))
    return record


def parse_json(text, source):
    data = json.loads(text)
    record = {
        "name": clean_text(data.get("name")),
        "alias": normalize_list(data.get("alias")),
        "desc": clean_text(data.get("desc")),
        "source": source,
    }
    for key in ("drug", "symptom", "check", "prevent"):
        record[key] = normalize_list(data.get(key))
    labels = data.get("labels") or {}
    record["labels"] = {clean_text(k): {clean_text(a): clean_text(b) for a, b in v.items()}
                        for k, v in labels.items() if isinstance(v, dict)}
    record["meta"] = {clean_text(k): clean_text(v) for k, v in (data.get("meta") or {}).items()}
    return record


def parse_csv(text, source):
    """CSV 语料：一行一个「疾病-药品」对，按疾病名聚合。

    必需列：disease
    常用列：alias, desc, symptom, drug, check, prevent,
            source, source_url, source_level,
            drug_name, spec, dosage, approval_no, manufacturer,
            indication, adverse, contraindication, caution, interaction, storage, validity
    """
    text = text.lstrip("\ufeff")
    reader = csv.DictReader(io.StringIO(text))
    merged = {}
    for row in reader:
        row = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        name = clean_text(row.get("disease"))
        if not name:
            continue
        rec = merged.setdefault(name, {
            "name": name, "alias": [], "desc": "", "source": source,
            "drug": [], "symptom": [], "check": [], "prevent": [],
            "labels": {}, "meta": {},
        })
        for key in ("alias", "drug", "symptom", "check", "prevent"):
            rec[key] += normalize_list(row.get(key))
        if not rec["desc"] and row.get("desc"):
            rec["desc"] = clean_text(row["desc"])
        for col, field in CSV_SOURCE_COLUMNS.items():
            if row.get(col):
                rec["meta"].setdefault(field, clean_text(row[col]))
        drug_name = clean_text(row.get("drug_name"))
        if drug_name:
            label = rec["labels"].setdefault(drug_name, {})
            for col, field in CSV_LABEL_COLUMNS.items():
                if row.get(col):
                    label[field] = clean_text(row[col])
            rec["drug"].append(drug_name)

    for rec in merged.values():
        for key in ("alias", "drug", "symptom", "check", "prevent"):
            rec[key] = normalize_list(rec[key])
    return list(merged.values())


def parse_document(text, source):
    """入口：按扩展名/内容自动选择解析器，产出单条 record。"""
    if str(source).lower().endswith(".csv"):
        rows = parse_csv(text, source)
        return rows[0] if rows else {"name": "", "alias": [], "desc": "", "source": source,
                                     "drug": [], "symptom": [], "check": [], "prevent": [],
                                     "labels": {}, "meta": {}}
    text = clean_text(text) if not text.strip().startswith("{") else text.strip()
    if text.lstrip().startswith("{"):
        return parse_json(text, source)
    return parse_markdown(text, source)


def parse_documents(text, source):
    """返回 record 列表：CSV 可含多个疾病，Markdown/JSON 恒为一条。"""
    if str(source).lower().endswith(".csv"):
        return parse_csv(text, source)
    return [parse_document(text, source)]


def validate_record(record):
    """返回 (ok, reason)。疾病名为空直接拒收，避免污染图谱。"""
    if not record.get("name"):
        return False, "缺少疾病名称（# 标题）"
    if not any(record.get(k) for k in FIELD_RELATION):
        return False, "没有任何可用关系字段（药物/症状/检查/预防）"
    return True, ""
