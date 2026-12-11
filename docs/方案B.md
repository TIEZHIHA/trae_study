# 方案 B：RAG 检索问答（Qdrant + 本地向量模型）

## 1. 定位

方案 A 的主线是「知识图谱 + 模板问答」，优点是答案可溯源、不编造，局限是只能回答图谱里已有的结构化关系。
方案 B 在保留 A 的前提下补一条 RAG 链路：把语料切成原文片段，向量化后放进 Qdrant；
提问时先召回片段，再给带 `[n]` 引用的答案，覆盖说明书长文本与图谱未结构化的内容。

两条链路并存，互不替代：

| 链路 | 入口 | 适合的问题 |
| --- | --- | --- |
| 知识图谱问答（A） | `/ask`、`/` | 疾病 → 药物/症状/检查/预防等固定关系 |
| RAG 检索问答（B） | `/api/rag`、`/rag` | 说明书细节、原文表述、跨文档检索 |

## 2. 依赖与技术选型

| 组件 | 选型 | 说明 |
| --- | --- | --- |
| 向量库 | Qdrant（容器 `medqa_qdrant`） | HTTP 6333，集合 `medqa_chunks`，1024 维 Cosine |
| 向量模型 | Ollama `qwen3-embedding:0.6b` | 复用 A 线已有模型，不新增下载 |
| 元数据/降级 | SQLite `rag_chunks` 表 | 记录片段、来源与向量镜像；Qdrant 不可用时直接检索 |
| 生成 | 抽取式（默认）/ `qwen2.5:0.5b`（可选） | `RAG_LLM=1` 且模型存在才启用；引用校验不通过自动退回抽取式 |

不引入 MongoDB：片段元数据、来源、实体过滤字段都在 SQLite 与 Qdrant payload 里，少一个服务少一份运维成本。

## 3. 做法

```
data/inbox + crawl_samples + 默沙东分节语料 + 45 份说明书 + clean_kb
  → rag.chunk        按「疾病/药品 + 小节」切块（≤420 字，重叠 60）
  → rag.ingest       sha1(text) 去重 → Ollama 向量化 → Qdrant + SQLite 镜像
  → rag.pipeline     查询向量化 → Qdrant 召回（实体过滤）→ 词面重排
  → 抽取式答案（原文句 + [n]）或本地小模型组织 → 引用校验
```

关键约束：

- `chunk_id = sha1(text)`，重复灌库不会翻倍；同一段原文只保留首次出现的来源。
- 查询加 `Instruct: Given a medical question...` 前缀，文档侧不加，符合 qwen3-embedding 的非对称用法。
- 召回先按问句中的实体做 payload 过滤；过滤后为空自动退回纯向量检索，避免过滤过严导致空结果。
- 答案只使用召回片段：抽取式逐条标 `[n]`；小模型输出若没有引用或引用越界，直接丢弃并退回抽取式。
- 向量维度以实际 embedding 为准创建集合；维度变化时重建集合并全量回灌。
- SQLite 镜像向量首次加载后常驻内存（`array('f')` + numpy 余弦），降级检索由 3.2s 降到首次 0.12s、后续约 1ms；灌库时 Qdrant 中途失败自动退回 SQLite，已算向量不丢。

## 4. 实施步骤（已执行）

1. `config.py` 增加 `QDRANT_URL / RAG_COLLECTION / RAG_TOP_K / RAG_LLM` 等配置。
2. 新增 `rag/` 包：`chunk.py`（切块）、`store.py`（Qdrant + SQLite 降级）、`ingest.py`（灌库 CLI）、`pipeline.py`（检索问答）。
3. `GUI.py` 新增 `POST /api/rag`、`GET /api/rag/status`、`POST /admin/rag/ingest`、`GET /rag`。
4. `docker-compose.yml` 增加 `qdrant` 服务与 `medqa-qdrant` 命名卷，app 注入 `QDRANT_URL`。
5. 新增 `web/rag.html`，全站顶栏与移动端加入口。
6. `verify.py` 增加 VB1–VB7；`VA19` 页面一致性检查纳入 `/rag`。

## 5. 演示设计

1. 打开 <http://127.0.0.1:8000/rag>，右侧显示 `store=qdrant`、集合维度 1024 / Cosine、点数。
2. 点「阿莫西林一次吃多少」：答案逐条带 `[1][2]`，下方证据卡片给出小节、来源与相似度。
3. 点「阿司匹林和对乙酰氨基酚能一起吃吗」：召回说明书「相互作用」原文，答案只摘原句。
4. 空问题直接 400，不返回答案；知识库没有的问题返回「未收录」而不是编造。
5. 停掉 `medqa_qdrant` 后刷新状态，`store` 变为 `sqlite-fallback`，检索仍可用（走 SQLite 镜像）。

## 6. 验证

```powershell
docker compose up -d --build --wait
docker compose exec -T app python -m rag.ingest        # 增量灌库
./verify.ps1                                           # 含 VB1–VB7
```

| 编号 | 检查 |
| --- | --- |
| VB1 | Qdrant 集合存在，1024 维 Cosine，点数 > 0，状态不谎报 |
| VB2 | 连续两次灌库，第二次新增 0（幂等） |
| VB3 | 真实问题召回非空、答案非空 |
| VB4 | 空问题 400 且不返回答案 |
| VB5 | 答案 `[n]` 全部落在证据范围内，证据带来源与小节 |
| VB6 | `embed/search/rerank/generate/total` 五段耗时齐备 |
| VB7 | `/rag` 页面可达，含检索脚本与证据区块 |
| VB8 | 10 条真实问题至少 8 条在证据中召回预期关键词 |
| VB9 | 默沙东语料 ≥500 篇、URL 全可溯源、索引 ≥3000 块 |

## 7. 已知边界

- 本机 Ollama 只有 embedding 模型，未拉取 `qwen2.5:0.5b`，因此默认走抽取式；`RAG_LLM=1` 且模型就绪后自动切换，失败仍降级。
- 抽取式答案不做多跳推理，只摘与问题最相关的原句；复杂归纳仍需图谱链路或人工。
- SQLite 镜像保存 1024 维向量，库体积会随片段数增长；当前 5203 块量级仍可接受，扩到数万级应只保留 Qdrant。
- 语料扩充走 `msd_crawl.py`：sitemap 按科室轮转抽样，正文分节入库，列表项进图谱；567 篇专题、5203 个片段。
