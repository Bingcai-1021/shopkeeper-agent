# 混合 RAG 与已验证 SQL 案例

动态 Text2SQL 路径使用 Elasticsearch BM25、Qdrant 向量召回、精确业务词匹配、RRF 及规则重排序。结构化问数、历史结果计算和会话控制仍按智能路由选择低成本路径。

## 索引构建

在 E 盘项目根目录运行，使用已导入的 Olist 数仓和现有 Docker 服务。

```powershell
.\.venv\Scripts\python.exe -X utf8 -B -m app.scripts.build_meta_knowledge
```

元数据仍以 MySQL 和项目业务目录为准。Schema、指标分别写入现有 Qdrant 集合及 Elasticsearch 元数据索引；真实可同步字段值保存于字段值索引。重复构建使用稳定实体 ID 更新索引，并在成功写入后清理本次同步范围内的旧索引记录。

## SQL 案例管理

SQL 案例由管理员显式管理。草稿、审核通过、驳回、失效及历史修订均存储于 Meta MySQL；只有已验证、当前 Schema 和指标版本有效、属于训练集合且未与保留评测集重复的案例才进入检索索引。

导入单项或多项 YAML 草稿，例如包含 `question`、`sql`、`family`、`split`、`description` 和可选 `context`。范例 SQL 使用系统支持的只读语句，时间与区域范围交由现有 SQL 校验器注入。

```powershell
.\.venv\Scripts\python.exe -X utf8 -B -m app.scripts.manage_sql_cases import .\data\sql-cases.yaml
.\.venv\Scripts\python.exe -X utf8 -B -m app.scripts.manage_sql_cases verify CASE_ID --revision 1 --reviewer REVIEWER --reference REVIEW_REPORT --details REVIEW_FINDINGS
.\.venv\Scripts\python.exe -X utf8 -B -m app.scripts.manage_sql_cases index
```

独立对账时可以额外提供 `--expected` 和 `--observed`，两者必须一致。案例编辑会重置审核状态；失效或驳回必须记录审核者与原因。

```powershell
.\.venv\Scripts\python.exe -X utf8 -B -m app.scripts.manage_sql_cases history CASE_ID
.\.venv\Scripts\python.exe -X utf8 -B -m app.scripts.manage_sql_cases invalidate CASE_ID --revision 2 --reviewer REVIEWER --reason REASON
```

项目另有两条与保留评测集隔离的训练案例。以下显式管理命令在只读 Olist MySQL 上分别运行受校验的候选 SQL 和独立编写的参考 SQL，完整结果一致时才审核入库。

```powershell
.\.venv\Scripts\python.exe -X utf8 -B -m app.scripts.seed_verified_olist_cases
.\.venv\Scripts\python.exe -X utf8 -B -m app.scripts.manage_sql_cases index
```

## 参数与评测

`conf/app_config.yaml` 的 `rag` 配置控制召回数、RRF、重排序、超时及案例 Token 预算。

四种模式为 `legacy`、`hybrid`、`reranked`、`cases`，默认 `cases`。规则重排序在后两种模式启用。可选 Cross-Encoder 服务由 `enable_reranker` 和 `reranker_url` 配置，默认关闭；若服务不可用则保留确定性排序。

```powershell
.\.venv\Scripts\python.exe -X utf8 -B tests/evaluations/run_rag_retrieval.py --modes legacy,hybrid,reranked --output .runtime/rag-retrieval.json
.\.venv\Scripts\python.exe -X utf8 -B tests/evaluations/run_olist.py --groups 26 --rag-mode cases --output .runtime/rag-e2e-cases.json
.\.venv\Scripts\python.exe -X utf8 -B tests/evaluations/probe_sql_cases.py --output .runtime/rag-case-probe.json
```

前两项基于独立标注检索集及保留的真实 SQL 对账集。第三项仅用于训练案例接入验证，其结果不得计入保留评测集准确率。正常查询仍经过现有 SQL 安全、业务范围和 MySQL 校验，SQL 案例正文仅作为模型参考数据。
