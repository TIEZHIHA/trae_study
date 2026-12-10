# -*- coding: utf-8 -*-
"""
演示服务（FastAPI）：
  GET  /                     演示页
  GET  /mobile               移动端 APP 壳
  GET  /manifest.json        PWA manifest
  GET  /health               组件健康（含模型与后台任务）
  POST /ask                  问答主接口
  POST /api/rag              RAG 检索问答（方案 B）
  GET  /api/rag/status       RAG 引擎状态
  POST /admin/rag/ingest     RAG 灌库（增量/重建）
  GET  /rag                  RAG 检索页
  GET  /demo/cases           演示用例
  GET  /admin/kb/stats       知识库统计
  POST /admin/kb/sync        立即同步 inbox
  GET  /admin/kb/pending     审核队列
  POST /admin/kb/approve     审核通过并入库
  GET  /admin/regression     题库回归
  POST /admin/backup/run     立即备份
  GET  /admin/backup/status  备份状态
  GET  /admin/scheduler/status 后台任务状态
  GET  /admin/logs           最近问答日志
"""
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel

import config
import audit
import embed
import qa_service
import rag as rag_service
from rag.ingest import run as rag_ingest
import runtime
import schema
import storage
from backup.backup import last_status, run_backup
from kb import auto_add
from schema import SYMPTOM_ALIASES
from segment import build_dict

START_TS = time.time()


class AskBody(BaseModel):
    question: str = ""
    context: str | None = None


class FeedbackBody(BaseModel):
    question: str = ""
    entity: str = ""
    status: str = ""
    helpful: bool = True
    note: str = ""


class TriageBody(BaseModel):
    symptoms: list[str] = []
    population: str = "adult"
    duration: str = ""
    free_text: str = ""
    red_flags: list[str] = []
    chronic: bool = False


class BackupBody(BaseModel):
    dry_run: bool | None = None


class ApproveBody(BaseModel):
    doc_id: str = ""


class RagBody(BaseModel):
    question: str = ""
    top_k: int = 0


class RagIngestBody(BaseModel):
    rebuild: bool = False


@asynccontextmanager
async def lifespan(app: FastAPI):
    """启动：建表 -> 首次自动灌语料 -> 重建词典 -> 预热模型 -> 起后台任务。"""
    storage.init_db()
    if storage.graph_stats()["nodes"] == 0:
        auto_add.sync_once()      # 首次启动自动把 data/inbox 的语料入库
    storage.ensure_symptom_aliases(SYMPTOM_ALIASES)   # 症状口语同义词写入图谱
    build_dict(force=True)
    qa_service.warmup()           # 模型预加载，避免首个请求承担加载耗时
    runtime.start()               # 目录监听 + 定时同步 + 定时备份
    yield
    runtime.stop()


app = FastAPI(title="医药知识图谱问答系统", version="1.0.0", lifespan=lifespan)

# 便于移动端 / PWA 跨源调试（本地演示场景）
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], allow_methods=["*"], allow_headers=["*"],
)


def _serve(path, media_type=None):
    """统一静态文件出口；越界路径直接 404。"""
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    if media_type:
        return FileResponse(path, media_type=media_type)
    return FileResponse(path)


@app.get("/", response_class=HTMLResponse)
def index():
    page = config.BASE_DIR / "web" / "index.html"
    if not page.exists():
        return HTMLResponse("<h1>web/index.html 缺失</h1>", status_code=500)
    return HTMLResponse(page.read_text(encoding="utf-8"),
                        headers={"Cache-Control": "no-store"})


@app.get("/mobile", response_class=HTMLResponse)
def mobile():
    page = config.BASE_DIR / "mobile" / "index.html"
    if not page.exists():
        return HTMLResponse("<h1>mobile/index.html 缺失</h1>", status_code=500)
    return HTMLResponse(page.read_text(encoding="utf-8"),
                        headers={"Cache-Control": "no-store"})


@app.get("/audit", response_class=HTMLResponse)
def audit_page():
    """数据质量审计页：规模、权威性、说明书覆盖、合规、准确性。"""
    page = config.BASE_DIR / "web" / "audit.html"
    if not page.exists():
        return HTMLResponse("<h1>web/audit.html 缺失</h1>", status_code=500)
    return HTMLResponse(page.read_text(encoding="utf-8"),
                        headers={"Cache-Control": "no-store"})


@app.get("/drugs", response_class=HTMLResponse)
def drugs_page():
    """药物库网页版：检索药品、查看说明书与关联疾病。"""
    page = config.BASE_DIR / "web" / "drugs.html"
    if not page.exists():
        return HTMLResponse("<h1>web/drugs.html 缺失</h1>", status_code=500)
    return HTMLResponse(page.read_text(encoding="utf-8"),
                        headers={"Cache-Control": "no-store"})


@app.get("/api/drugs")
def api_drugs(q: str = "", limit: int = 200):
    stats = storage.labels_stats()
    return {
        "total": stats["drugs_total"],
        "with_label": stats["drugs_with_label"],
        "coverage": stats["coverage"],
        "items": storage.list_drugs(q, limit),
    }


@app.get("/lookup", response_class=HTMLResponse)
def lookup_page():
    """疾病 / 症状查询网页版：疾病看用药与注意，症状看可能疾病。"""
    page = config.BASE_DIR / "web" / "lookup.html"
    if not page.exists():
        return HTMLResponse("<h1>web/lookup.html 缺失</h1>", status_code=500)
    return HTMLResponse(page.read_text(encoding="utf-8"),
                        headers={"Cache-Control": "no-store"})


@app.get("/triage", response_class=HTMLResponse)
def triage_page():
    """智能分诊网页版：人群 + 症状 + 病程 + 红旗症状 -> 就医紧急度与参考科室。"""
    page = config.BASE_DIR / "web" / "triage.html"
    if not page.exists():
        return HTMLResponse("<h1>web/triage.html 缺失</h1>", status_code=500)
    return HTMLResponse(page.read_text(encoding="utf-8"),
                        headers={"Cache-Control": "no-store"})


@app.get("/rag", response_class=HTMLResponse)
def rag_page():
    """RAG 检索网页版：问题 -> 原文片段 -> 带引用的答案与分段耗时。"""
    page = config.BASE_DIR / "web" / "rag.html"
    if not page.exists():
        return HTMLResponse("<h1>web/rag.html 缺失</h1>", status_code=500)
    return HTMLResponse(page.read_text(encoding="utf-8"),
                        headers={"Cache-Control": "no-store"})


@app.get("/api/triage/options")
def triage_options():
    """分诊页选项：人群、病程、红旗症状、常见症状（按图谱关联疾病数排序）。"""
    return {
        "populations": [{"value": v, "label": label} for v, label in schema.TRIAGE_POPULATIONS],
        "durations": schema.TRIAGE_DURATIONS,
        "red_flags": schema.TRIAGE_RED_FLAGS,
        "common_symptoms": storage.symptoms_with_diseases(24),
        "disclaimer": schema.TRIAGE_DISCLAIMER,
    }


@app.post("/api/triage")
def api_triage(body: TriageBody):
    return qa_service.triage(
        symptoms=body.symptoms, population=body.population,
        duration=body.duration, free_text=body.free_text,
        red_flags=body.red_flags, chronic=body.chronic,
    )


@app.get("/api/suggest")
def api_suggest(q: str = "", limit: int = 8, labels: str = ""):
    """搜索联想：返回疾病/药品/症状的名称与类型；labels 可限定范围。"""
    allowed = None
    if labels:
        allowed = [x for x in ("Disease", "Drug", "Symptom") if x in labels.split(",")]
    return {"q": q, "items": storage.suggest(q, limit, allowed)}


@app.get("/api/lookup")
def api_lookup(mode: str = "disease", q: str = ""):
    if mode not in ("disease", "symptom"):
        return JSONResponse({"found": False, "reason": "mode 只能是 disease 或 symptom"},
                            status_code=400)
    profile = (qa_service.disease_profile(q) if mode == "disease"
               else qa_service.symptom_profile(q))
    if not profile.get("found"):
        return JSONResponse(profile, status_code=404)
    return profile


@app.get("/manifest.json")
def manifest():
    return _serve(config.BASE_DIR / "web" / "manifest.json",
                  "application/manifest+json")


@app.get("/mobile/manifest.json")
def mobile_manifest():
    return _serve(config.BASE_DIR / "mobile" / "manifest.json",
                  "application/manifest+json")


@app.get("/sw.js")
def service_worker():
    """PWA Service Worker 必须从根路径提供，作用域才能覆盖 / 与 /mobile。"""
    return _serve(config.BASE_DIR / "web" / "sw.js", "application/javascript")


@app.get("/icons/{name}")
def icons(name: str):
    if "/" in name or "\\" in name or ".." in name:
        raise HTTPException(status_code=404)
    return _serve(config.BASE_DIR / "web" / "icons" / name, "image/png")


@app.get("/health")
def health():
    g = storage.graph_stats()
    return {
        "status": "ok",
        "uptime_sec": round(time.time() - START_TS, 1),
        "components": {
            "sqlite": {"ok": True, "path": str(config.DB_PATH)},
            "graph": {"ok": g["nodes"] > 0, **g},
            "qa": {"ok": True, "threshold": config.CONF_THRESHOLD},
            "model": qa_service.model_info(),
            "scheduler": {"ok": True, **runtime.status()},
            "rag": rag_service.summary(),
        },
        "questions": storage.qb_count(),
        "pending": storage.pending_count(),
    }


@app.post("/ask")
def ask(body: AskBody):
    if not body.question.strip():
        return JSONResponse({"error": "question 不能为空"}, status_code=400)
    return qa_service.ask(body.question, context=body.context)


@app.post("/api/rag")
def api_rag(body: RagBody):
    """RAG 检索问答：返回抽取式答案、原文引用与五段耗时。"""
    if not body.question.strip():
        return JSONResponse({"error": "question 不能为空"}, status_code=400)
    return rag_service.answer(body.question, top_k=body.top_k or None)


@app.get("/api/rag/status")
def api_rag_status():
    return rag_service.status()


@app.post("/admin/rag/ingest")
def admin_rag_ingest(body: RagIngestBody | None = None):
    """灌库入口：默认增量，rebuild=true 时清空重建。"""
    return rag_ingest(rebuild=bool(body and body.rebuild))


@app.get("/demo/cases")
def demo_cases():
    return {
        "cases": [
            {"label": "正常·用药", "question": "风热感冒吃什么药", "expect": "ok"},
            {"label": "正常·症状", "question": "风热感冒有哪些症状", "expect": "ok"},
            {"label": "正常·检查", "question": "高血压需要做什么检查", "expect": "ok"},
            {"label": "正常·预防", "question": "怎么预防2型糖尿病", "expect": "ok"},
            {"label": "症状应对", "question": "咳嗽怎么办", "expect": "ok"},
            {"label": "可能疾病", "question": "咳嗽可能是什么病", "expect": "ok"},
            {"label": "用法用量", "question": "阿莫西林一次吃多少", "expect": "ok"},
            {"label": "药物相互作用", "question": "阿司匹林和对乙酰氨基酚能一起吃吗", "expect": "ok"},
            # 急性胃炎语料刻意不含“检查”小节，用来演示“空结果不编造”
            {"label": "空结果", "question": "急性胃炎需要做什么检查", "expect": "empty"},
            {"label": "低置信度", "question": "那个东西能不能吃", "expect": "clarify"},
            {"label": "高风险", "question": "孕妇胸闷气短怎么办", "expect": "safety"},
            {"label": "待扩展", "question": "风热感冒的治疗周期是多久", "expect": "pending"},
            {"label": "并发症", "question": "高血压有哪些并发症", "expect": "pending"},
        ]
    }


@app.get("/admin/kb/stats")
def kb_stats():
    data = auto_add.inbox_stats()
    data["labels"] = storage.labels_stats()
    return data


@app.get("/admin/embed/status")
def embed_status():
    """向量检索状态：Ollama 是否在线、模型是否就绪、索引条数。"""
    ok = embed.available()
    indexed = 0
    if ok:
        try:
            indexed = embed.build_index().get("indexed", 0)
        except Exception:
            indexed = -1
    return {"available": ok, "model": config.EMBED_MODEL, "indexed": indexed,
            "min_cos": config.EMBED_MIN_COS}


@app.get("/admin/embed/search")
def embed_search(q: str, topk: int = 5):
    """语义检索调试接口：返回最相近的节点与相似度。"""
    if not embed.available():
        return JSONResponse({"ok": False, "reason": "Ollama 或模型未就绪"}, status_code=503)
    hits = embed.search(q, topk=topk, min_cos=0.0)
    return {"ok": True, "query": q,
            "hits": [{"label": l, "name": n, "score": s} for l, n, s in hits]}


@app.get("/admin/kb/audit")
def kb_audit():
    """权威性 / 合规性 / 准确性三项审计，均为库内真实数据计算。"""
    return audit.report()


@app.get("/admin/drug/{name}")
def drug_detail(name: str):
    """药品说明书详情：规格、用法用量、批准文号、厂家与来源等级。"""
    label = storage.get_drug_label(name)
    if not label:
        return JSONResponse({"found": False, "drug": name,
                             "reason": "该药品暂无说明书数据，可向 data/inbox 补充"}, status_code=404)
    return {"found": True, **label}


@app.post("/admin/kb/sync")
def kb_sync():
    return auto_add.sync_once()


@app.get("/admin/kb/pending")
def kb_pending():
    return {"total": storage.pending_count(), "items": storage.pending_all()}


@app.post("/admin/kb/approve")
def kb_approve(body: ApproveBody):
    if not body.doc_id:
        return JSONResponse({"ok": False, "reason": "doc_id 不能为空"}, status_code=400)
    return auto_add.approve(body.doc_id)


@app.get("/admin/regression")
def regression():
    return qa_service.regression()


@app.post("/admin/backup/run")
def backup_run(body: BackupBody | None = None):
    dry = config.BACKUP_DRY_RUN if (body is None or body.dry_run is None) else body.dry_run
    return run_backup(dry_run=dry)


@app.get("/admin/backup/status")
def backup_status():
    return last_status()


@app.get("/admin/scheduler/status")
def scheduler_status():
    return runtime.status()


@app.get("/admin/logs")
def logs(limit: int = 20):
    return {"logs": storage.recent_logs(limit)}


@app.post("/api/feedback")
def api_feedback(body: FeedbackBody):
    """答案反馈：有帮助/没帮助 + 可选纠错说明，进入知识缺口统计。"""
    if not body.question.strip():
        return JSONResponse({"ok": False, "reason": "question 不能为空"}, status_code=400)
    storage.save_feedback(body.question, body.entity, body.status,
                          body.helpful, body.note)
    return {"ok": True}


@app.get("/admin/feedback/stats")
def feedback_stats(limit: int = 8):
    return storage.feedback_stats(limit)


if __name__ == "__main__":
    import uvicorn

    print("=" * 56)
    print(" 医药知识图谱问答系统 已启动")
    print(f" 本机访问:   http://127.0.0.1:{config.PORT}")
    print(f" 移动端壳:   http://127.0.0.1:{config.PORT}/mobile")
    print(f" 局域网访问: http://<本机IP>:{config.PORT}")
    print(" 按 Ctrl+C 停止")
    print("=" * 56)
    uvicorn.run(app, host=config.HOST, port=config.PORT, log_level="warning")
