# 医药知识图谱问答系统

第 6 章《基于数据挖掘的医药问答系统》的可运行工程。主线是 **数据挖掘 → 知识图谱 → 智能问答**：
语料经清洗抽取成三元组进入图谱，提问经实体识别与意图分类后转成参数化查询，答案由模板拼装，不编造。

## 快速开始

```powershell
./up.ps1            # Windows；macOS/Linux 用 ./up.sh
```

或双击 `启动.bat`，浏览器打开 <http://127.0.0.1:8000>；移动端壳 <http://127.0.0.1:8000/mobile>。

容器：`docker compose up -d --wait`（需 Docker Desktop / WSL2）。

## 运行链路

```
data/inbox/*.md + 网页采集
  → clean.parse_document        清洗与解析（六字段）
  → build_graph.extract_triples 实体与关系抽取
  → storage.merge_node/edge     MERGE 入图（label+name 唯一）
  → kb.question_bank            自动生成问句 + 标准答案
  → resources.export_all        词典 / 实体表 / 关系候选表 / 训练集

用户提问
  → qa_service.preprocess       预处理
  → segment.pick_disease        双向最大匹配 + 启发式择优
  → qa_service.classify         规则意图（官方 9 类实现 6 + 额外扩展；3 类待扩展）
  → models.predict              规则未命中时由 BiLSTM / TextCNN 补位
  → storage.query_facts         参数化查询（症状驱动走反向查询）
  → schema.TEMPLATES            模板答案 + 安全提示
```

症状驱动的反向查询：输入「咳嗽怎么办」时，先由 `storage.diseases_by_symptom`
反查可能疾病，再取这些疾病的用药与预防，按「疾病 → 药物 → 护理」分段回答。

## RAG 检索（方案 B）

在知识图谱链路之外补一条原文检索链路，覆盖说明书长文本与图谱未结构化的内容：

```
data/inbox + crawl_samples + 说明书 + clean_kb
  → rag.chunk      按「疾病/药品 + 小节」切块（≤420 字，重叠 60，sha1 去重）
  → rag.ingest     Ollama qwen3-embedding:0.6b 向量化 → Qdrant（SQLite 镜像兜底）
  → rag.pipeline   实体过滤召回 → 词面重排 → 抽取式答案（原文 + [n] 引用）
```

页面 <http://127.0.0.1:8000/rag>；接口 `POST /api/rag`、`GET /api/rag/status`。
`up.ps1` / `up.sh` 首次启动发现索引为空时自动灌库（embedding 不可用则跳过，不阻塞启动）。
Qdrant 不可用时自动退回 SQLite 向量表，状态如实标注 `sqlite-fallback`；
`RAG_LLM=1` 且本地 `qwen2.5:0.5b` 就绪时用模型组织答案，引用校验失败自动退回抽取式。
详见 [docs/方案B.md](docs/方案B.md)。

口语同义词（如「头疼」→「头痛」、「心慌」→「心悸」）定义在 `schema.SYMPTOM_ALIASES`，
启动时由 `storage.ensure_symptom_aliases` 写入症状节点的 alias 字段，随词典一起参与实体识别；
规范名在图谱中不存在的别名会被跳过，不会凭空造节点。

## 四级兜底

| 级别 | 触发条件 | 行为 |
| --- | --- | --- |
| 空结果 | 图谱无对应关系 | 明确说明无记录，不做推测 |
| 低置信度 | 未识别实体 / 意图置信度不足 | 请用户补充具体疾病名 |
| 高风险 | 命中孕妇、胸闷、昏迷等词 | 建议立即就医，不给用药建议 |
| 待扩展 | 命中第二版意图（相互作用等） | 说明未开放及扩展路径 |

安全分支优先于澄清分支：医学场景下“先劝就医”比“先追问”更重要。

## 常用命令

```powershell
py -3 GUI.py                          # 启动服务
py -3 -m models.train_all             # 训练 NER + 意图并导出资产
py -3 -m models.train --ner-epochs 30 # 只训练
py -3 verify.py                       # 验收对照验证（V1–V8 / VA1–VA19 / VB1–VB9 / S1–S4）
py -3 selfcheck.py                    # 对照打分表自检，输出 evidence/self-score.csv
py -3 -m rag.ingest                   # RAG 灌库（--rebuild 全量重建；容器内同样可用）
py -3 msd_crawl.py --source home --limit 400          # 默沙东专题采集（正文→RAG，列表项→图谱）
py -3 msd_crawl.py --source professional --limit 260  # 专业版，补治疗/病因/预后章节
./pack_submission.ps1                 # 打包 dist/<编号>_<姓名>_A（排除权重/数据库/.env）
py -3 -m backup.daemon                # 独立备份守护（容器里用）
```

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 演示页（支持 `?q=问句` 直接演示） |
| GET | `/mobile` | 移动端 APP 壳 |
| GET | `/health` | 组件健康（sqlite/图谱/模型/后台任务） |
| POST | `/ask` | 问答主接口，返回答案、证据、trace、耗时 |
| POST | `/api/rag` | RAG 检索问答，返回带引用的答案与五段耗时 |
| GET | `/api/rag/status` | RAG 引擎状态（Qdrant / SQLite 降级、维度、模型） |
| POST | `/admin/rag/ingest` | RAG 灌库（`{"rebuild": false}` 增量） |
| GET | `/demo/cases` | 8 条演示用例 |
| GET/POST | `/admin/kb/stats`、`/admin/kb/sync` | 知识库统计 / 立即同步 |
| GET/POST | `/admin/kb/pending`、`/admin/kb/approve` | 审核队列 / 审核通过 |
| GET | `/admin/regression` | 题库回归 |
| POST/GET | `/admin/backup/run`、`/admin/backup/status` | 备份 / 状态 |
| GET | `/admin/scheduler/status` | 目录监听与定时任务状态 |
| GET | `/admin/logs?limit=20` | 最近问答 |

## 知识库语料

```markdown
# 疾病名

别名：别名1、别名2
简介：一句话描述

## 药物
- 药品名
```

`## 症状 / ## 检查 / ## 预防` 同理。丢进 `data/inbox/` 后 1.5 秒内被目录监听捕获；重复投放不重复入图（`doc_id=sha256(相对路径+内容)`）。

同一文件内容变更时按路径识别为新版本：旧版本登记与清洗记录被删除，图谱按 `clean_kb` 全量重建，
旧关系不会残留（同步详情里状态为 `updated`），历史版本不会在 `clean_kb` 里越攒越多。

审核模式：`KB_REQUIRE_REVIEW=true` 时先入 `pending_kb`，调用 `/admin/kb/approve` 才进图谱。

### 默沙东专题语料（2026-12-11 扩充）

- `msd_crawl.py` 从官网 sitemap 按科室轮转抽样，遵守 robots、限速 0.5s/页、失败重试一次；URL 全部写回语料。
- 已收录 567 篇专题（大众版 343、专业版 224），正文按「症状/诊断/治疗/病因/预后/并发症/预防」分节，共 5203 个检索片段。
- 其中 348 篇的症状/检查/预防列表项转成结构化疾病记录入图，图谱规模 4100 节点 / 4857 关系。
- 采集报告：`data/corpus/msd/report-home.json`、`report-professional.json`；失败页逐条记录原因。

## 备份与安全

- 默认 `BACKUP_DRY_RUN=true`，只出包不推送；`GITHUB_REPO_URL` / `GITHUB_TOKEN` 只从环境变量读取。
- 包内：配置、源码、词典、语料、题库导出、脱敏日志摘要；排除 `.env`、`*.pt`、`*.db`。
- 备份前扫描 `sk-`、私钥、手机号、身份证、密码赋值，命中即中止。
- 仓库不含任何真实患者数据。

## 与方案原文的偏离

方案原设计为 Docker + MongoDB + Neo4j + 四服务。本机未安装 Docker，存储层改为 **SQLite 单文件**（表名、字段、关系方向、唯一约束对齐原方案），compose 精简为 app + backup + qdrant 三个服务（qdrant 仅服务方案 B 的向量检索）。
问答链路、9 类意图、四级兜底、题库回归、备份与验证脚本保持不变；迁 Neo4j 只需替换 `storage.py`。

> 答案均来自知识图谱既有记录，仅供健康科普参考，不能替代医生面诊与处方。
