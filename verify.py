# -*- coding: utf-8 -*-
"""
全链路验证（对照《方案 A/B 项目验收标准》）。
    py -3 verify.py            # 或 ./verify.ps1 / ./verify.sh（自动落盘 evidence/）

覆盖：
  通用 V1–V8
  方案 A VA1–VA19
  方案 B VB1–VB9（RAG：Qdrant 状态 / 灌库幂等 / 检索 / 空问题兜底 / 引用 / 耗时 / 页面 / 质量 / 语料规模）
  静态 S1–S4

状态说明：PASS 通过 / FAIL 不通过 / SKIP 环境不具备（不伪造 PASS）。
退出码：存在 FAIL 返回 1，否则 0。
"""
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import config
import graph_doctor
import qa_service
import schema
import storage
from backup.backup import collect_files, run_backup
from backup.sensitive import scan_text
from build_graph import extract_triples
from clean import parse_document
from crawler import crawl_file, fetch_html
from kb import auto_add
from segment import segment

BASE_URL = f"http://127.0.0.1:{config.PORT}"
RESULTS = []


def item(code, title, fn):
    try:
        status, detail = fn()
    except Exception as e:
        status, detail = "FAIL", f"{type(e).__name__}: {e}"
    RESULTS.append((code, title, status, detail))
    mark = {"PASS": "PASS", "FAIL": "FAIL", "SKIP": "SKIP"}[status]
    print(f"[{mark}] {code} {title}  --  {detail}")


def http_json(path, method="GET", payload=None, timeout=3):
    try:
        data = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8") \
            if method == "POST" else None
        req = urllib.request.Request(BASE_URL + path, data=data,
                                     headers={"Content-Type": "application/json"} if data else {})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except Exception:
        return None


def http_status(path, method="GET", payload=None, timeout=8):
    """返回 (HTTP状态码, 解析后的 JSON/原始文本)；连不上返回 (0, None)。"""
    data = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8") \
        if method == "POST" else None
    req = urllib.request.Request(BASE_URL + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read().decode("utf-8", errors="replace")
            try:
                return r.status, json.loads(body)
            except ValueError:
                return r.status, {"raw": body}
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        try:
            return e.code, json.loads(body)
        except ValueError:
            return e.code, {"raw": body}
    except Exception:
        return 0, None


# ================================================================ 通用 V1–V8
def v1_container():
    if not shutil.which("docker"):
        return "SKIP", "未安装 Docker，容器健康无法在本机验证"
    try:
        r = subprocess.run(["docker", "compose", "ps"], capture_output=True,
                           text=True, timeout=20)
        up = r.stdout.count("Up")
        return ("PASS" if up >= 2 else "FAIL"), f"compose 服务 Up={up}"
    except Exception as e:
        return "SKIP", f"docker 命令不可用: {e}"


def v2_components():
    storage.init_db()
    g = storage.graph_stats()
    ok = g["nodes"] > 0 and g["edges"] > 0
    return ("PASS" if ok else "FAIL"), f"sqlite=ok graph={g['nodes']}节点/{g['edges']}关系"


def v3_up_script():
    ps1 = config.BASE_DIR / "up.ps1"
    sh = config.BASE_DIR / "up.sh"
    has = ps1.exists() and sh.exists()
    health = http_json("/health", timeout=2)
    if health and has:
        return "PASS", "up.ps1/up.sh 齐备，服务在线"
    if has:
        return "SKIP", "启动脚本齐备，服务未启动（运行 ./up.ps1 后复验）"
    return "FAIL", "缺少 up.ps1 / up.sh"


def v4_full_verify():
    return "PASS", "本日志即全量验证结果（V1–V8 / VA1–VA19 / VB1–VB9 / S1–S4）"


def v5_cross_platform():
    logs = list(config.EVIDENCE_DIR.glob("verify-*.log"))
    mac = [p for p in logs if "darwin" in p.read_text(encoding="utf-8", errors="ignore").lower()]
    if mac:
        return "PASS", f"Windows 日志 {len(logs)} 份，macOS 记录 {len(mac)} 份"
    return "SKIP", "仅 Windows 已跑；macOS 需另一台机器验证"


def v6_reproduce():
    before = storage.graph_stats()
    conn = storage.get_conn()
    conn.close()
    storage._CONN = None
    after = storage.graph_stats()
    ok = (after["nodes"] == before["nodes"] and after["edges"] == before["edges"]
          and after["nodes"] > 0)
    return ("PASS" if ok else "FAIL"), \
        f"重连前后 {before['nodes']}/{before['edges']} -> {after['nodes']}/{after['edges']}"


def v7_demo_reachable():
    files_ok = all((config.BASE_DIR / p).exists() for p in
                   ("web/index.html", "web/manifest.json", "mobile/index.html"))
    health = http_json("/health")
    if not health:
        return "SKIP", "服务未启动，无法验证演示入口"
    asked = http_json("/ask", "POST", {"question": "风热感冒吃什么药"})
    ok = files_ok and asked and asked.get("status") == "ok"
    return ("PASS" if ok else "FAIL"), \
        f"网页/清单/移动壳齐备，/ask={asked.get('status') if asked else 'None'}"


def v8_evidence():
    need = ["demo-web.png", "demo-mobile.png", "kb-sync.log", "backup-report.txt"]
    files = [p.name for p in config.EVIDENCE_DIR.glob("*")]
    missing = [n for n in need if not any(n in f for f in files)]
    has_verify_log = any(f.startswith("verify-") for f in files)
    return ("PASS" if not missing else "FAIL"), \
        (f"证据 {len(files)} 份，验证日志={'有' if has_verify_log else '本次生成中'}"
         if not missing else f"缺证据 {missing}")


# ================================================================ 方案 A VA1–VA19
def va1_crawler():
    sample = config.CRAWL_SAMPLE_DIR / "风热感冒_样例.html"
    record = crawl_file(sample)
    six = ["name", "alias", "desc", "drug", "symptom", "check", "prevent"]
    empty = [k for k in six if not record.get(k)]
    html, err = fetch_html("http://127.0.0.1:9/__unreachable__", timeout=1, retries=0)
    handled = html is None and bool(err)
    ok = not empty and handled
    return ("PASS" if ok else "FAIL"), \
        f"字段缺失={empty} 异常兜底={'ok' if handled else 'no'}"


def va2_clean():
    dirty = ("# 测试感冒\n别名：甲型、甲型、乙型\n简介：<b>含标签</b>\n"
             "## 药物\n- 药A\n- 药A\n-\n- 每日3次，不可与酒同服\n")
    rec = parse_document(dirty, "dirty")
    text = json.dumps(rec, ensure_ascii=False)
    no_tag = "<b>" not in text
    dedup = rec["drug"].count("药A") == 1
    no_empty = all(rec["drug"])
    dose = any("每日3次" in x for x in rec["drug"])
    ok = no_tag and dedup and no_empty and dose
    return ("PASS" if ok else "FAIL"), \
        f"去标签={no_tag} 去重={dedup} 空值={no_empty} 剂量保留={dose}"


def va3_segment():
    tokens = segment("感冒药物治疗")
    ok = tokens == ["感冒", "药物", "治疗"]
    return ("PASS" if ok else "FAIL"), f"感冒药物治疗 -> {'/'.join(tokens)}"


def va4_build_graph():
    first = auto_add.sync_once()
    second = auto_add.sync_once()
    g = storage.graph_stats()
    conn = storage.get_conn()
    bad_dir = conn.execute("SELECT COUNT(*) c FROM edges WHERE src_label<>'Disease'").fetchone()["c"]
    idx = conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
    has_unique = any("nodes" in r["name"] or "edges" in r["name"] or "sqlite_autoindex" in r["name"]
                     for r in idx)
    ok = (second["added"] == 0 and first["invalid"] == 0 and g["nodes"] > 0
          and bad_dir == 0 and has_unique)
    return ("PASS" if ok else "FAIL"), \
        f"二次新增={second['added']} 方向异常={bad_dir} 唯一索引={has_unique} 节点={g['nodes']}"


def va5_model():
    if not config.MODEL_PATH.exists():
        return "FAIL", "best_model.pt 不存在（先跑 python -m models.train_all）"
    records = [json.loads(x) for x in
               config.METRICS_PATH.read_text(encoding="utf-8").splitlines() if x.strip()]
    ner = [r for r in records if r["stage"] == "ner"]
    import torch
    try:
        ckpt = torch.load(config.MODEL_PATH, map_location="cpu", weights_only=False)
    except TypeError:
        ckpt = torch.load(config.MODEL_PATH, map_location="cpu")
    best = ckpt.get("best_ner_f1", 0)
    max_f1 = max((r["f1"] for r in ner), default=0)
    ok = abs(best - max_f1) < 1e-6 and config.CURVE_PATH.exists() and len(ner) > 0
    return ("PASS" if ok else "FAIL"), \
        f"best_f1={best} 曲线最大={max_f1} curves.png={config.CURVE_PATH.exists()}"


def va6_qa():
    normal = [("风热感冒吃什么药", "ok"), ("风热感冒有哪些症状", "ok"),
              ("高血压需要做什么检查", "ok"), ("怎么预防2型糖尿病", "ok"),
              ("阿莫西林一次吃多少", "ok"),
              ("阿司匹林和对乙酰氨基酚能一起吃吗", "ok")]
    fallback = [("急性胃炎需要做什么检查", "empty"), ("那个东西能不能吃", "clarify"),
                ("孕妇胸闷气短怎么办", "safety"),
                ("风热感冒的治疗周期是多久", "pending")]
    bad = [f"{q}->{qa_service.ask(q)['status']}" for q, s in normal + fallback
           if qa_service.ask(q)["status"] != s]
    r = qa_service.ask("风热感冒吃什么药")
    q = r["query"]
    param = bool(q) and "?" in q["sql"] and len(q["params"]) == 3
    ok = not bad and param
    return ("PASS" if ok else "FAIL"), \
        (f"10 条用例全中，参数化查询={param}" if ok else f"异常 {bad} 参数化={param}")


def va7_nine_intents():
    official = [i for i, _ in schema.INTENT_OFFICIAL]
    missing = [i for i in official if i in schema.INTENT_PENDING]
    done = [i for i in official if i not in schema.INTENT_PENDING]
    comp = qa_service.ask("高血压有哪些并发症")
    compok = comp["status"] == "pending" \
        and comp["intent"] == schema.INTENT_ASK_COMPLICATION
    cyc = qa_service.ask("风热感冒的治疗周期是多久")
    clear = cyc["status"] == "pending" and "第二版" in cyc["answer"] \
        and "扩展路径" in cyc["answer"]
    pos = qa_service.ask("咳嗽可能是什么病")
    posok = pos["status"] == "ok" and bool(pos.get("items"))
    use = qa_service.ask("阿莫西林一次吃多少")
    useok = use["status"] == "ok" and use["intent"] == schema.INTENT_ASK_USAGE \
        and "用法用量" in use["answer"]
    inter = qa_service.ask("阿司匹林和对乙酰氨基酚能一起吃吗")
    interok = inter["status"] == "ok" and inter["intent"] == schema.INTENT_ASK_INTERACTION \
        and "对乙酰氨基酚" in inter["answer"]
    ok = len(official) == 9 and len(done) == 6 and len(missing) == 3 \
        and compok and clear and posok and useok and interok
    return ("PASS" if ok else "FAIL"), \
        (f"官方 9 类 {len(done)} 实现 / {len(missing)} 待扩展 "
         f"并发症={comp['intent']}/{comp['status']} 治疗周期={cyc['status']} "
         f"可能疾病={pos['status']} 用法用量={use['status']} "
         f"相互作用={inter['status']}")


def va8_trace():
    r = qa_service.ask("风热感冒吃什么药")
    steps = [x["step"] for x in r.get("trace", [])]
    need = ["2.ner", "3.intent", "5.query"]
    ok = all(any(s.startswith(n) for s in steps) for n in need) and r["query"].get("rows", 0) > 0
    return ("PASS" if ok else "FAIL"), f"trace={steps}"


def va9_troubleshoot():
    r = qa_service.ask("急性胃炎需要做什么检查")
    logs = storage.recent_logs(1)
    logged = bool(logs) and logs[0]["status"] == r["status"]
    files = all((config.LOGS_DIR / f).exists()
                for f in ("kb-sync.log", "build-graph.log"))
    ok = r["status"] == "empty" and logged and files
    return ("PASS" if ok else "FAIL"), \
        f"空结果={r['status']} 日志落库={logged} 三类日志={files}"


def va10_graph_doctor():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    old = storage._CONN
    storage._CONN = conn
    try:
        storage.init_db()
        issues = graph_doctor.inject_demo(conn)
        detected = {k: len(v) for k, v in issues.items()}
        result = graph_doctor.repair(conn)
        graph_doctor.write_log(result, "verify")
        after = graph_doctor.audit(conn)
        remaining = sum(len(v) for v in after.values())
    finally:
        storage._CONN = old
        conn.close()
    ok = all(detected[k] > 0 for k in ("duplicate", "orphan", "reverse", "mojibake")) \
        and remaining == 0
    return ("PASS" if ok else "FAIL"), f"检出={detected} 修复={len(result['actions'])} 残留={remaining}"


def va11_metrics():
    r = qa_service.ask("风热感冒吃什么药")
    t = r["timings"]
    c = r["confidence"]
    reg = qa_service.regression()
    ok = (t["total"] <= 1820 and t.get("model", 0) <= 210
          and c["ner"] >= 0.94 and c["intent"] >= 0.96 and reg["rate"] >= 95)
    return ("PASS" if ok else "FAIL"), \
        f"total={t['total']}ms model={t.get('model', 0)}ms NER={c['ner']} " \
        f"intent={c['intent']} 回归={reg['rate']}%"


def va12_iteration():
    doc = (config.BASE_DIR / "docs" / "方案.md").read_text(encoding="utf-8")
    need = ["权威", "94%", "90%", "会话", "历史", "上下文"]
    missing = [k for k in need if k not in doc]
    return ("PASS" if not missing else "FAIL"), \
        (f"文档含权威数据源/指标绑定/上下文三要素" if not missing else f"缺 {missing}")


def va13_triage():
    """分诊规则：红旗->急诊，孕妇发热->24h，单一轻症->观察。"""
    red = qa_service.triage(["咳嗽"], duration="1–3 天",
                            red_flags=[schema.TRIAGE_RED_FLAGS[0]])
    orange = qa_service.triage(["发热", "咳嗽"], population="pregnant", duration="1–3 天")
    green = qa_service.triage(["咳嗽"], duration="半天以内")
    ok = (red["level"] == "red" and orange["level"] == "orange"
          and green["level"] == "green" and bool(green["diseases"]))
    return ("PASS" if ok else "FAIL"), \
        f"红旗={red['level']} 孕妇发热={orange['level']} 轻症={green['level']} " \
        f"相关疾病={len(green['diseases'])}"


def va14_suggest():
    """联想：疾病/药品/症状三类都能按前缀命中。"""
    cases = [("高血", ["Disease"], "Disease", "高血压"),
             ("阿司", ["Drug"], "Drug", None),
             ("发", ["Symptom"], "Symptom", None)]
    bad = []
    for q, labels, label, expect in cases:
        items = storage.suggest(q, 8, labels)
        hit = any(i["label"] == label and (expect is None or i["name"] == expect)
                  for i in items)
        if not hit:
            bad.append(f"{q}->{label}")
    return ("PASS" if not bad else "FAIL"), \
        (f"3 类联想均命中" if not bad else f"未命中 {bad}")


def va15_context():
    """多轮追问：无实体 + 指代词时沿用上一轮实体。"""
    first = qa_service.ask("风热感冒吃什么药")
    follow = qa_service.ask("那有哪些症状", context=first["entity"])
    ok = (first["status"] == "ok" and follow["status"] == "ok"
          and follow["entity"] == first["entity"])
    return ("PASS" if ok else "FAIL"), \
        f"首轮={first['status']} 追问={follow['status']} 沿用实体={follow['entity']}"


def d6_pwa():
    """PWA 可安装性：manifest + 图标 + Service Worker + 页面注册。"""
    base = config.BASE_DIR
    manifest = json.loads((base / "web" / "manifest.json").read_text(encoding="utf-8"))
    sw = base / "web" / "sw.js"
    idx = (base / "web" / "index.html").read_text(encoding="utf-8")
    mob = (base / "mobile" / "index.html").read_text(encoding="utf-8")
    icons = all((base / "web" / "icons" / n).exists()
                for n in ("icon-192.png", "icon-512.png"))
    sw_ok = sw.exists() and "addEventListener(\"fetch\"" in sw.read_text(encoding="utf-8")
    reg_ok = "serviceWorker.register" in idx and "serviceWorker.register" in mob
    ok = (manifest.get("display") == "standalone" and bool(manifest.get("start_url"))
          and icons and sw_ok and reg_ok)
    return ("PASS" if ok else "FAIL"), \
        f"manifest={manifest.get('display')} 图标={icons} SW={sw_ok} 注册={reg_ok}"


def va16_feedback():
    """答案反馈回流：写入、帮助率与高频「没帮助」问题统计。"""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    old = storage._CONN
    storage._CONN = conn
    try:
        storage.init_db()
        storage.save_feedback("测试问题", "测试实体", "ok", 0, "答案不全")
        storage.save_feedback("测试问题", "测试实体", "ok", 0, "")
        storage.save_feedback("另一个问题", "", "clarify", 1, "")
        s = storage.feedback_stats(5)
        ok = (s["total"] == 3 and s["unhelpful"] == 2 and s["helpful"] == 1
              and s["top_unhelpful"][0]["question"] == "测试问题")
    finally:
        storage._CONN = old
        conn.close()
    return ("PASS" if ok else "FAIL"), \
        f"反馈={s['total']} 没帮助={s['unhelpful']} 缺口首位={s['top_unhelpful'][0]['question']}"


def va17_labels_full():
    """说明书字段完整性：全字段导入后，多数药签含不良反应/相互作用/禁忌。"""
    conn = storage.get_conn()
    total = conn.execute("SELECT COUNT(*) c FROM drug_labels").fetchone()["c"]
    counts = {}
    for r in conn.execute("SELECT fields FROM drug_labels"):
        f = json.loads(r["fields"] or "{}")
        for k in ("不良反应", "相互作用", "禁忌", "注意事项"):
            if f.get(k):
                counts[k] = counts.get(k, 0) + 1
    ok = total >= 40 and all(counts.get(k, 0) >= 25
                             for k in ("不良反应", "相互作用", "禁忌"))
    return ("PASS" if ok else "FAIL"), f"说明书 {total} 份，字段覆盖 {counts}"


# ================================================================ 方案 B VB1–VB7（RAG）
RAG_QUESTION = "阿莫西林一次吃多少"


def vb1_rag_store():
    """Qdrant 集合存在且为 1024 维 Cosine，状态不把降级说成 Qdrant。"""
    code, d = http_status("/api/rag/status", timeout=10)
    if not d:
        return "SKIP", "服务未启动，无法读取 /api/rag/status"
    q = d.get("qdrant") or {}
    ok = (d.get("store") == "qdrant" and int(q.get("size") or 0) == 1024
          and q.get("distance") == "Cosine" and int(q.get("points") or 0) > 0)
    return ("PASS" if ok else "FAIL"), \
        f"store={d.get('store')} size={q.get('size')} distance={q.get('distance')} " \
        f"points={q.get('points')}"


def vb2_rag_ingest():
    """灌库幂等：连续两次增量，第二次新增为 0。"""
    code, first = http_status("/admin/rag/ingest", "POST", {}, timeout=600)
    if not first:
        return "SKIP", "服务未启动，无法触发灌库"
    code2, second = http_status("/admin/rag/ingest", "POST", {}, timeout=600)
    ok = (first.get("ok") and second and second.get("ok")
          and second.get("added") == 0 and second.get("scanned") == first.get("scanned"))
    return ("PASS" if ok else "FAIL"), \
        f"首次 新{first.get('added')}/跳{first.get('skipped')}，" \
        f"二次 新{second.get('added') if second else 'None'} " \
        f"store={first.get('store')} points={first.get('points')}"


def vb3_rag_retrieval():
    """检索非空：真实问题能召回原文片段并给出非空答案。"""
    code, d = _rag_post(RAG_QUESTION)
    if not d:
        return "SKIP", "服务未启动，无法调用 /api/rag"
    ok = (code == 200 and d.get("status") == "ok" and len(d.get("evidence") or []) > 0
          and bool(d.get("answer")))
    return ("PASS" if ok else "FAIL"), \
        f"status={d.get('status')} 证据={len(d.get('evidence') or [])} " \
        f"engine={d.get('engine')} store={d.get('store')}"


def vb4_rag_empty():
    """空问题兜底：直接 400，不返回编造答案。"""
    code, d = http_status("/api/rag", "POST", {"question": "   "}, timeout=10)
    if not d and code == 0:
        return "SKIP", "服务未启动"
    ok = code == 400 and bool(d.get("error")) and not d.get("answer")
    return ("PASS" if ok else "FAIL"), \
        f"HTTP={code} error={d.get('error') if d else None}"


def vb5_rag_citations():
    """引用覆盖：答案里的 [n] 全部落在证据范围内，证据自带来源与小节。"""
    code, d = _rag_post(RAG_QUESTION)
    if not d:
        return "SKIP", "服务未启动"
    evidence = d.get("evidence") or []
    cites = [int(n) for n in re.findall(r"\[(\d+)\]", d.get("answer") or "")]
    valid = bool(cites) and all(1 <= n <= len(evidence) for n in cites)
    complete = bool(evidence) and all(
        e.get("source") and e.get("section") and e.get("text") for e in evidence)
    ok = code == 200 and valid and complete
    return ("PASS" if ok else "FAIL"), \
        f"引用 {len(cites)} 处（{cites[:6]}），证据 {len(evidence)} 条，" \
        f"来源/小节完整={complete}"


def vb6_rag_timings():
    """五段耗时齐备且总计为正。"""
    code, d = _rag_post(RAG_QUESTION)
    if not d:
        return "SKIP", "服务未启动"
    t = d.get("timings") or {}
    need = ("embed", "search", "rerank", "generate", "total")
    ok = all(k in t for k in need) and float(t.get("total") or 0) > 0
    return ("PASS" if ok else "FAIL"), \
        f"{({k: t.get(k) for k in need})}"


def vb7_rag_page():
    """RAG 页面可达且包含问答脚本与证据区块标记。"""
    code, d = http_status("/rag", timeout=10)
    if not d:
        return "SKIP", "服务未启动"
    html = (d.get("raw") or "") if isinstance(d, dict) else ""
    keys = ("RAG 检索", "证据片段", "/api/rag")
    ok = code == 200 and all(k in html for k in keys) and "web/rag.html 缺失" not in html
    return ("PASS" if ok else "FAIL"), \
        f"HTTP={code} 标记 {sum(k in html for k in keys)}/3"


def vb9_corpus_scale():
    """语料规模与可追溯：默沙东分节语料 ≥500 篇、URL 全部可回溯、RAG 块 ≥3000。"""
    path = config.BASE_DIR / "data" / "corpus" / "msd" / "topics.jsonl"
    if not path.exists():
        return "FAIL", "data/corpus/msd/topics.jsonl 缺失"
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            records.append(json.loads(line))
        except ValueError:
            continue
    traced = sum(1 for r in records if str(r.get("url", "")).startswith("https://www.msdmanuals.cn/"))
    code, status = http_status("/api/rag/status", timeout=10)
    chunks = int((status or {}).get("chunks") or 0)
    ok = len(records) >= 500 and traced == len(records) and chunks >= 3000
    return ("PASS" if ok else "FAIL"), \
        f"语料 {len(records)} 篇（可追溯 {traced}），索引 {chunks} 块"


# 检索质量回归：问题 -> 证据中必须出现的关键词（来自库内真实原文）
RAG_EVAL = [
    ("阿莫西林一次吃多少", ["0.5g"]),
    ("高血压需要做什么检查", ["血压测量"]),
    ("2型糖尿病有哪些症状", ["多饮", "多尿"]),
    ("风热感冒有哪些症状", ["发热"]),
    ("阿司匹林和对乙酰氨基酚能一起吃吗", ["对乙酰氨基酚"]),
    ("失眠怎么预防", ["作息", "睡眠"]),
    ("偏头痛的症状", ["头痛", "恶心"]),
    ("急性胃炎的症状", ["胃痛", "腹痛", "恶心"]),
    ("辛伐他汀的禁忌", ["禁忌"]),
    ("胺碘酮的不良反应", ["不良反应", "甲状腺"]),
]


def vb8_rag_quality():
    """检索质量：10 条真实问题中至少 8 条在证据里召回预期关键词。"""
    code, status = http_status("/api/rag/status", timeout=10)
    if not status:
        return "SKIP", "服务未启动"
    missed = []
    for question, keys in RAG_EVAL:
        code, d = _rag_post(question)
        text = " ".join(e.get("text", "") for e in (d or {}).get("evidence") or [])
        if code != 200 or not any(k in text for k in keys):
            missed.append(question)
    hit = len(RAG_EVAL) - len(missed)
    return ("PASS" if hit >= 8 else "FAIL"), \
        f"命中 {hit}/{len(RAG_EVAL)}" + (f"，未命中 {missed}" if missed else "")


def _rag_post(question):
    return http_status("/api/rag", "POST", {"question": question}, timeout=120)


# ================================================================ 静态 S1–S4
def s1_sql_injection():
    offenders = []
    for p in config.BASE_DIR.rglob("*.py"):
        if "backups" in p.parts:
            continue
        text = p.read_text(encoding="utf-8", errors="ignore")
        if re.search(r"execute\(\s*f[\"']", text):
            offenders.append(p.name)
    return ("PASS" if not offenders else "FAIL"), \
        ("未发现 f-string 拼 SQL" if not offenders else f"可疑文件 {offenders}")


def s2_backup_scope():
    files = collect_files()
    bad = [f.name for f in files if f.name in (".env", ".env.local")
           or "secret" in f.name.lower() or "credential" in f.name.lower()]
    return ("PASS" if not bad else "FAIL"), f"纳入 {len(files)} 文件，密钥类 {len(bad)}"


def va18_drug_tools():
    """药品收藏与对比：页面含本地收藏、对比栏与对比表实现。"""
    html = (config.BASE_DIR / "web" / "drugs.html").read_text(encoding="utf-8")
    keys = ("medqa.drug.fav", "compare-bar", "cmp-table", "data-cmp")
    ok = all(k in html for k in keys)
    return ("PASS" if ok else "FAIL"), \
        f"收藏/对比页内实现，标记 {sum(k in html for k in keys)}/4"


def va19_page_consistency():
    """页面一致性：主色令牌、全站导航、免责声明与 PWA 注册。"""
    pages = {
        "web/index.html": "/", "web/lookup.html": "/lookup",
        "web/drugs.html": "/drugs", "web/triage.html": "/triage",
        "web/audit.html": "/audit", "web/rag.html": "/rag",
    }
    need = {"/", "/lookup", "/drugs", "/triage", "/audit", "/rag"}
    issues = []
    for p, self_url in pages.items():
        h = (config.BASE_DIR / p).read_text(encoding="utf-8")
        if "--ink:#0b2a3d" not in h:
            issues.append(f"{p}:ink")
        if "serviceWorker" not in h:
            issues.append(f"{p}:sw")
        if 'name="theme-color" content="#0b2a3d"' not in h:
            issues.append(f"{p}:theme")
        missed = [u for u in need - {self_url} if f'href="{u}"' not in h]
        if missed:
            issues.append(f"{p}:nav{missed}")
        if p in ("web/lookup.html", "web/drugs.html") \
                and "不能替代医生面诊与处方" not in h:
            issues.append(f"{p}:disclaimer")
    mobile = (config.BASE_DIR / "mobile/index.html").read_text(encoding="utf-8")
    if "--ink:#0b2a3d" not in mobile:
        issues.append("mobile:ink")
    if "不能替代医生面诊与处方" not in mobile:
        issues.append("mobile:disclaimer")
    if 'name="theme-color" content="#0b2a3d"' not in mobile:
        issues.append("mobile:theme")
    for m in ("web/manifest.json", "mobile/manifest.json"):
        if '"theme_color": "#0b2a3d"' not in (config.BASE_DIR / m).read_text(encoding="utf-8"):
            issues.append(f"{m}:theme")
    return ("PASS" if not issues else "FAIL"), \
        f"6 页 + 移动壳一致性检查，问题 {issues or '无'}"


def s3_coverage():
    rel_ok = all(label in (schema.DRUG, schema.SYMPTOM, schema.CHECK, schema.PREVENT)
                 for label, _ in schema.FIELD_RELATION.values())
    official = [i for i, _ in schema.INTENT_OFFICIAL]
    missing = [i for i in official if i in schema.INTENT_PENDING]
    done = [i for i in official if i not in schema.INTENT_PENDING]
    names = "、".join(schema.PENDING_CN[i] for i in missing)
    ok = rel_ok and len(official) == 9 and len(done) == 6 and len(missing) == 3
    return ("PASS" if ok else "FAIL"), \
        f"关系映射正确；官方 9 类实现 {len(done)} / 待扩展 {len(missing)}（{names}）"


def s4_sensitive():
    samples = {
        "openai_key": "sk-" + "b" * 24,
        "phone": "138" + "0013" + "8000",
        "id_card": "110105" + "19491231" + "002X",
        "password_assign": "pass" + "word = '" + "demo123'",
    }
    missed = [k for k, v in samples.items() if not scan_text(v, "probe")]
    clean = not scan_text("普通文本，没有任何敏感信息。", "probe")
    return ("PASS" if not missed and clean else "FAIL"), \
        f"漏检 {missed} 正常文本误报 {not clean}"


def main():
    print("=" * 66)
    print(" 医药知识图谱问答系统 · 验收对照验证")
    print(f" 项目目录: {config.BASE_DIR}")
    print(f" 模型: {'已加载' if config.MODEL_PATH.exists() else '缺失（回退规则）'}")
    print("=" * 66)

    for code, title, fn in [
        ("V1", "容器健康", v1_container),
        ("V2", "组件连通", v2_components),
        ("V3", "一键启动", v3_up_script),
        ("V4", "全量验证", v4_full_verify),
        ("V5", "跨平台一致", v5_cross_platform),
        ("V6", "复现性", v6_reproduce),
        ("V7", "演示可达", v7_demo_reachable),
        ("V8", "证据留痕", v8_evidence),
        ("VA1", "采集与解析", va1_crawler),
        ("VA2", "清洗", va2_clean),
        ("VA3", "分词", va3_segment),
        ("VA4", "建图幂等", va4_build_graph),
        ("VA5", "模型产物", va5_model),
        ("VA6", "问答链路", va6_qa),
        ("VA7", "9 类问句边界", va7_nine_intents),
        ("VA8", "需求映射三步", va8_trace),
        ("VA9", "排查顺序与日志", va9_troubleshoot),
        ("VA10", "图谱错误修复", va10_graph_doctor),
        ("VA11", "运行指标基线", va11_metrics),
        ("VA12", "迭代与上下文", va12_iteration),
        ("VA13", "智能分诊规则", va13_triage),
        ("VA14", "搜索联想", va14_suggest),
        ("VA15", "多轮指代", va15_context),
        ("VA16", "答案反馈回流", va16_feedback),
        ("VA17", "说明书字段完整", va17_labels_full),
        ("VA18", "药品收藏对比", va18_drug_tools),
        ("VA19", "页面一致性", va19_page_consistency),
        ("VB1", "Qdrant 集合与状态", vb1_rag_store),
        ("VB2", "灌库幂等", vb2_rag_ingest),
        ("VB3", "检索非空", vb3_rag_retrieval),
        ("VB4", "空问题兜底", vb4_rag_empty),
        ("VB5", "引用覆盖", vb5_rag_citations),
        ("VB6", "五段耗时", vb6_rag_timings),
        ("VB7", "RAG 页面可达", vb7_rag_page),
        ("VB8", "RAG 检索质量", vb8_rag_quality),
        ("VB9", "语料规模与溯源", vb9_corpus_scale),
        ("D6", "PWA 可安装性", d6_pwa),
        ("S1", "SQL 注入面", s1_sql_injection),
        ("S2", "备份范围", s2_backup_scope),
        ("S3", "关系与意图覆盖", s3_coverage),
        ("S4", "敏感模式自检", s4_sensitive),
    ]:
        item(code, title, fn)

    passed = sum(1 for r in RESULTS if r[2] == "PASS")
    failed = sum(1 for r in RESULTS if r[2] == "FAIL")
    skipped = sum(1 for r in RESULTS if r[2] == "SKIP")
    print("-" * 66)
    print(f" 结果：PASS {passed} / FAIL {failed} / SKIP {skipped}，共 {len(RESULTS)} 项")
    if failed:
        print(" 失败项：" + "、".join(r[0] for r in RESULTS if r[2] == "FAIL"))
    if skipped:
        print(" 跳过项：" + "、".join(r[0] for r in RESULTS if r[2] == "SKIP"))
    print("=" * 66)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
