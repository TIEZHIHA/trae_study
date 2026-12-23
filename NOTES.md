# NOTES：运行说明与已知问题

## 1. 三种启动方式

| 方式 | 命令 | 说明 |
| --- | --- | --- |
| 双击 | `启动.bat` | Windows 本地模式，自动装依赖并打开浏览器 |
| 脚本 | `./up.ps1`（Windows）/ `./up.sh`（macOS/Linux） | 启动后轮询 `/health`，就绪才返回 |
| 容器 | `docker compose up -d --wait` 或 `./up.ps1 -Docker` | 需 Docker Desktop / WSL2 后端 |

服务地址：<http://127.0.0.1:8000>；移动端壳：<http://127.0.0.1:8000/mobile>。

## 2. 验证与打分

```powershell
./verify.ps1          # 全量验证，日志写到 evidence/verify-<时间戳>.log
py -3 selfcheck.py    # 对照验收表自检，输出 evidence/self-score.csv
```

`verify.py` 覆盖：通用 V1–V8、方案 A 专属 VA1–VA19、方案 B 专属 VB1–VB9、静态 S1–S4。
实验报告放在仓库根目录，同一内容三种格式：`实验报告.docx`（学院《学生实验报告》模板，约 6000 字、11 页）、`实验报告.pdf`（同版式导出版，便于直接打印）与 `实验报告.md`（技术版，方案 A/B 汇总、降级实验与验收数据）。

默沙东专题语料：`msd_crawl.py` 采集 567 篇（大众 343 / 专业 224），分节正文进 RAG（5203 块），
列表项进图谱（4100 节点 / 4857 关系）；URL 可溯源，采集报告在 `data/corpus/msd/report-*.json`。
Docker 相关项（V1/V2/V6）已在本机 Docker Desktop 29.9.3 + WSL2 上实跑，compose 四服务（app/backup/qdrant/ollama）全部 Healthy，不再记 SKIP；仅 macOS 跨平台项（V5）仍未实跑，原因见第 7 节。

## 3. 训练模型（可选）

```powershell
py -3 -m models.train_all
```

- 数据由图谱自动生成：`data/train/ner_bio.txt`、`data/train/intent_train.csv`
- 产物：`models/medical_ner_cls/best_model.pt`、`metrics.jsonl`、`metrics.csv`、`curves.png`、`model_card.json`
- 仅当 dev 指标创新高才覆盖模型；删除 `best_model.pt` 即自动回退规则版
- 全量训练在本机 CPU 约 1–3 分钟

## 4. 已知问题与偏离

| 项 | 说明 |
| --- | --- |
| Docker 已安装 | Docker Desktop 29.9.3 + WSL2，`docker compose up -d --wait` 四服务 Healthy；`up.ps1 -Docker` 自动拉取 embedding 模型 |
| 存储层替换 | MongoDB + Neo4j → SQLite 单文件（`medqa.db`）。表名、字段、方向、唯一约束与原方案对齐；迁 Neo4j 只需替换 `storage.py` |
| 服务数量 | 原方案四服务（mongo/neo4j/app/backup）→ 四服务（app/backup/qdrant/ollama）。数据库进程被 SQLite 取代，qdrant 与 ollama 服务 RAG 检索 |
| RAG 生成方式 | 默认抽取式（原文片段 + `[n]` 引用）；本机 Ollama 无 chat 模型，`RAG_LLM=1` 且 `qwen2.5:0.5b` 就绪后自动切换，引用校验失败退回抽取式 |
| 模型选型 | 方案写 BiLSTM + TextCNN，已实现；但训练集由模板自动生成，规模有限，规则与模型是「规则优先、模型补位」的混合路由 |
| 9 类问句 | 官方 9 类实现 6 类（推荐药物/药物相互作用/症状表现/可能疾病/预防措施/相关检查），3 类待扩展（治疗方案/并发症/治疗周期）明确给出扩展路径；另扩展症状应对、用法用量，不静默缺失、不硬凑答案 |
| 患者数据 | 仓库内无任何真实患者数据；语料均为公开科普性描述 |
| 移动端 | 提供 PWA 壳（`/mobile`，可添加到主屏），未编译原生 APK；如需 APK 可用 Capacitor 直接包裹该页 |

## 5. 仓库与备份说明

- 备份默认 `BACKUP_DRY_RUN=true`，只出包不推送；`GITHUB_REPO_URL` / `GITHUB_TOKEN` 只从环境变量读取。
- 推送使用 Deploy Key 或 PAT；本仓库不保存任何凭据。
- 备份包排除 `.env`、`*.pt`、`*.db`、`*.pyc`；命中敏感正则（`sk-`、私钥、手机号、证件号、密码赋值）即中止。
- 备份产物：`backups/backup-<时间戳>.tar.gz`；报告：`evidence/backup-report.txt`。

## 6. 验收自查（2026-12-17 复跑）

| 维度 | 自评 | 说明 |
| --- | --- | --- |
| D1 提交规范 | 见 `evidence/self-score.csv` | 目录名按 `<编号>_<姓名>_A` 打包，见打包说明 |
| D2 环境复现 | 本地 + Docker 双路径已验证；四服务 Healthy | macOS 见第 7 节，如实未跑 |
| D3 核心功能 | 采集/清洗/分词/建图/模型/问答齐备 | 指标见 `metrics.csv` / `model_card.json` |
| D4 知识库自动化 | 目录监听 + 接口 + 定时三种触发齐备 | 审核开关默认关闭 |
| D5 备份安全 | 定时 + 打包 + 排除 + 扫描 + 认证齐备 | 默认 dry run |
| D6 演示 | 网页六区块 + PWA + 移动壳 + 11 条用例 | 截图在 `evidence/`，数据为 4100 节点/4857 关系 |
| D7 代码文档 | 模块分层、配置集中、方案与 NOTES 齐备 | — |

## 7. macOS 验证（未完成，原因如实记录）

尝试用 GitHub Actions 的托管 macOS runner 补齐跨平台证据，失败原因：

| 尝试 | 结果 |
| --- | --- |
| `runs-on: macos-14` | 立即取消，注解 `The configuration 'macos-14-arm64-us-default' is not supported` |
| `runs-on: macos-13` | 排队 24 小时后被取消，注解 `exceeded the maximum execution time while awaiting a runner for 24h` |

结论：该账号下 GitHub 托管 macOS runner 不可用（无可用配额/区域限制），
与仓库是否公开无关。`.github/workflows/macos-verify.yml` 保留为手动触发（`workflow_dispatch`），
在有 macOS runner 配额的环境下可直接使用。

V5 跨平台验证仍需在实体 Mac 上执行 `./up.sh && ./verify.sh`，
把 `evidence/verify-*.log` 带回本机后重跑 `python selfcheck.py` 即可转为 PASS。

## 8. 仓库公开后的安全检查

仓库已设为公开，用 `backup/sensitive.py` 扫描全部 507 个已跟踪文件：
命中 0（无密钥、私钥、手机号、身份证、密码赋值）。`.env`、模型权重、SQLite 库均在 `.gitignore` 中。

## 9. 实现独立性与查重说明（R4）

与课程统一脚手架（up/verify/NOTES/GUI/backup/kb/mobile/web）同源，核心链路为本仓库独立实现：

| 文件 | 行数 | SHA256 前 16 位 | 独立设计点 |
| --- | --- | --- | --- |
| `build_graph.py` | 79 | `56CB861AF11588C0` | `INSERT OR REPLACE` + 五元组唯一索引，先建约束再入边，方向统一 `Disease → 目标` |
| `clean.py` | 247 | `D2FDEA07D9BA5A5A` | 分号/换行切句边界、剂量与否定词保留、字段白名单 |
| `segment.py` | 154 | `6A008FDFD5A3DB76` | 双向最大匹配 + 首字分桶；同名实体按 `疾病>症状>药品>检查>预防` 消歧 |
| `GUI.py` | 448 | `AFDD48DADDB1CC16` | 路由与模板答案分离；四段耗时埋点；RAG 与图谱双链路并存 |

核心 D3 与方案 B 参考实现分叉：本项目 A 线是「规则优先 + BiLSTM/TextCNN 补位」的图谱问答，B 线是「Qdrant + SQLite 镜像 + 抽取式引用」的 RAG，不是同一模板换参数。

## 10. 已知待补

- macOS 实跑（V5）：缺实体 Mac，GitHub Actions 配额不可用，原因见第 7 节。
- 原生 APK：仅 PWA 壳，未用 Capacitor 打包。
- 3 类意图（治疗方案/并发症/治疗周期）：官方 9 类中明确标待扩展，未静默缺失。
