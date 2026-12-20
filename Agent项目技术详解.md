# Agent 项目技术详解 — Shopkeeper Agent

> 阅读对象：具备 Python 编程基础、准备将本项目写入简历并接受 Agent / 后端方向技术面试的开发者。
>
> 分析对象：当前项目工作区，最近提交 `8dae39c SQL可靠性验证` 及基于该提交的反馈、评测等本地修改。以实际代码为准，历史 README、设计稿及旧版本测试报告仅作为背景证据。
>
> 说明：文中的行号为阅读当前工作区时的近似定位，后续修改后以函数名为准。标记“设计推断”的部分是根据实现和工程权衡归纳的设计动机；标记“优化方向”的部分尚不能当作已实现功能写入简历。本文不包含任何真实 API Key、数据库密码、浏览器身份 Cookie 或用户历史原始数据。

## 阅读路线

1. 先掌握整体架构、业务数据粒度和一次问数的执行过程。
2. 重点掌握两个图、QueryDelta/QueryContext、会话及记忆、双 SQL 引擎和工具系统。
3. 再深入 SQL 治理、混合检索、SQL 案例、反馈闭环、评测、并发及前后端工程。
4. 最后通过文末源码导航、实际证据及简历表述检查自己的理解。

---

# 1. 项目概述

## 1.1 业务背景

Shopkeeper Agent 是面向真实电商历史数据的自然语言问数系统。电商业务分析人员可能需要看销售趋势、订单量、支付结构、物流时效、品类贡献、卖家排名或客户地区差异。传统分析流程通常需要熟悉数仓结构、SQL、 JOIN 关系和业务指标定义，再手动分多次执行查询并对账。

项目让用户以自然语言发起请求，例如“查询2018年上半年各州销售额”“只看圣保罗州”“按月统计”“和去年同期比较”“找出变化最大的分组”。用户可以在一个会话内逐步调整已有任务。

真正的工程价值是把自然语言请求转成受业务约束的执行过程，回答使用数据库查询结果和确定性计算，同时支持结果回看、统计、图表和导出。

### 项目面临的真实问题

| 问题 | 项目中的对应设计 |
|---|---|
| 模型可能生成错误字段及 SQL | 元数据知识库、SQLGlot、EXPLAIN、定向修复 |
| SQL 能执行但业务口径可能不正确 | 指标目录、结构化编译器、语义和粒度校验 |
| 一笔订单多件商品、多条支付导致 JOIN 放大 | 订单聚合视图、按订单和维度预聚合 |
| 用户后续一句“换成订单量”缺少时间和地区 | QueryDelta、QueryContext、条件继承 |
| 会话刷新、服务重启及重复请求 | MySQL 持久化、版本号、请求幂等和执行权 |
| 每次问数都调用完整 RAG 太昂贵 | 双引擎及业务知识、历史结果等轻量路径 |
| 长历史不断注入会浪费 Token、引入旧任务 | 分层上下文、相关历史检索、摘要、预算 |
| 以前执行成功的 SQL 未必正确 | 独立对账审核案例和 SQL 案例版本管理 |
| 无法客观衡量改动是否改善 | 真实接口评测、独立 SQL Oracle、版本化评测清单 |
| 用户指出错误后如何沉淀经验 | 反馈快照、分类、人工审核和受控案例准入 |

## 1.2 当前功能边界（面试必须诚实）

| 能力 | 当前状态 |
|---|---|
| Olist 真实数据导入、MySQL 问数 | 已实现 |
| 标准指标、动态维度探索、元数据检索 | 已实现，有范围限制 |
| 同比、环比、指定时段比较 | 已实现于可验证标准查询，复杂动态对比仍有限制 |
| 多轮会话、历史恢复、跨会话显式偏好 | 已实现 |
| LangGraph 状态图 | 已实现；业务持久化使用自建 MySQL 会话仓储 |
| 统一工具注册及有界组合调用 | 已实现 |
| BM25、向量检索、RRF、规则重排序 | 已实现 |
| Cross-Encoder 重排序 | 有可选服务接口，默认关闭；不能声称已部署神经网络模型 |
| SQL 可靠性治理与自动修正 | 当前源码已实现，语义证明仍有覆盖边界 |
| 已审核 SQL 案例检索、Few-shot | 已实现 |
| 用户反馈与人工审核、评测版本化 | 当前工作区有实现，较新的反馈变更需单独验证；历史报告不自动证明该版本通过 |
| 自由执行任意 SQL、多表任意关联 | 不支持 |
| Redis、消息队列、账号 RBAC、分布式 Agent 集群 | 当前未实现 |
| 自动把所有成功查询加入案例库、自动训练模型 | 当前未实现 |
| 多步骤经营归因、无限自主规划、实时数据 | 能力有限，当前系统基于历史快照 |

## 1.3 技术栈及职责

| 技术 | 当前作用 | 为什么需要 |
|---|---|---|
| Python 3.14 | 后端、数据脚本、测试 | 异步、数据校验及 SQL 相关生态 |
| FastAPI、Uvicorn | HTTP 接口、生命周期、SSE | 统一 Request/Response、依赖注入、异步流 |
| LangGraph | 外层会话图与内层 Text2SQL 图 | 显式状态、条件分支、修复上限 |
| LangChain | Chat Model、Runnable、Prompt 及 Callback | 统一模型调用和使用量统计 |
| DeepSeek（配置 `deepseek-flash`） | 意图识别、SQL、聊天、摘要 | 处理不确定的自然语言语义 |
| Pydantic | 计划、工具输入、反馈及治理数据模型 | 输入校验、可序列化的契约 |
| SQLAlchemy 2.x、asyncmy | ORM、参数化 SQL、异步连接 | 可信编译、事务和仓储 |
| MySQL 8.0 | 业务 DW、Meta 知识、会话、案例、反馈 | 数据权威存储和事务一致性 |
| SQLGlot | SQL 解析、AST、列引用及业务校验 | SQL 级安全与语义约束 |
| Qdrant 1.16（Compose） | 字段、指标、案例向量索引 | 语义检索 |
| Elasticsearch 8.x、IK | BM25 关键词索引 | 精确业务词、别名、字段值召回 |
| BGE-large-zh-v1.5、TEI | 1024维向量 Embedding 服务 | 中文语义向量、统一推理服务 |
| Jieba | 提取检索关键词 | 为全文检索提供轻量线索 |
| OmegaConf + dotenv + YAML | 类型化配置、环境变量注入 | 参数可调与密钥隔离 |
| Loguru | 模型、查询链路及异常日志 | 排查真实失败原因 |
| React 19、TypeScript、Vite、Tailwind CSS | 聊天 UI、查询结果、会话历史 | 交互与前后端类型协作 |
| Docker Compose | 本地 MySQL、ES、Qdrant、Embedding、Kibana | 服务环境可复用 |
| unittest、HTTPX、SQLite、真实 MySQL | 离线及真实模型回归 | 白盒、接口和数值对账综合验证 |
 
版本范围以 [pyproject.toml](pyproject.toml)、[frontend/package.json](frontend/package.json) 和 [docker/docker-compose.yaml](docker/docker-compose.yaml) 为准，实际锁定依赖见 uv.lock、pnpm-lock.yaml。Kibana 为辅助管理工具，不参与每次问数。

## 1.4 目录及职责索引

| 路径 | 负责什么 |
|---|---|
| main.py | FastAPI 入口、中间件、Router 挂载 |
| app/api/lifespan.py、dependencies.py | 客户端生命周期、请求级 Session、Service 注入 |
| app/api/routers/ | 查询、会话、反馈、历史结果导出接口 |
| app/agent/conversation_graph.py | 会话层 LangGraph 编排 |
| app/agent/graph.py、state.py、context.py | Text2SQL 子图、图状态及运行时依赖 |
| app/agent/query_context.py、query_router.py、olist_catalog.py | Pydantic 计划、业务约束、路由、指标目录 |
| app/agent/context_manager.py、context_models.py、history_retrieval.py、context_budget.py | 上下文构建、记忆检索、摘要、长期偏好、模型预算 |
| app/agent/turn_actions.py、knowledge_answer.py | 确定性结果计算、图表、业务知识回答 |
| app/agent/hybrid_retrieval.py、nodes/ | 混合检索、合并、筛选、SQL 生成、校验、修复、执行 |
| app/agent/sql_governance.py、sql_cases.py、feedback.py | SQL 可靠性、审核案例、反馈模型 |
| app/tools/ | 工具契约、Registry、Executor、DAG、业务工具、导出 |
| app/services/ | QueryService、SQL 执行服务、知识库同步、反馈 Service |
| app/repositories/mysql/dw/ | 可信 SQL 编译、动态 SQL 约束、数仓数据访问 |
| app/repositories/mysql/meta/ | 元数据、会话、长期偏好、记忆、案例和反馈仓储 |
| app/repositories/es/、qdrant/ | BM25、字段值、向量、案例索引仓储 |
| app/models/、entities/、meta/mappers/ | SQLAlchemy ORM、业务实体、对象映射 |
| app/datasets/olist.py、scripts/ | Olist Schema、ETL、重建索引、案例和反馈管理 CLI |
| app/clients/、conf/、core/、prompt/ | 数据源与模型连接、配置、日志、Prompt 加载 |
| conf/ | AppConfig、标准指标维度目录及元数据知识定义 |
| prompts/ | 意图、历史摘要、关键词、Schema/指标过滤、SQL 生成和修正模板 |
| frontend/src/ | React 会话界面、SSE、类型、结果表格、图表、下载和反馈 |
| tests/ | 单元、异步接口、SQLite、真实数据和模型回归 |
| tests/evaluations/ | 多轮 YAML、独立参考 SQL、检索标签、版本清单、对照报告 |
| docs/ | 启动、数据、历史测评和阶段设计资料 |
| docker/ | 服务定义及 MySQL 初始化、ES 构建 |
| examples/ | 教学或独立使用示例，不属于默认运行主链路 |
| Use-ProjectRuntime.ps1 | 将临时目录与工具缓存导向指定磁盘 |

应以实际 import、函数调用、Router 和 Graph 注册为准。例如 `app/conf/setting.py`、`app/clients/mysql_exercise.py` 中的独立演示不会成为正常问数流程的节点。旧 README 对历史三路 RAG 的描述不代表当前默认路径。

# 2. 整体系统架构与运行边界

```mermaid
flowchart TB
  U[电商用户] --> UI[React 多会话问数页面]
  UI <-->|HTTP / SSE + Cookie| API[FastAPI Routers]
  API --> CR[ConversationRepository claim / finish]
  CR <--> META[(Meta MySQL)]
  API --> G[外层 Conversation LangGraph]
  G --> CM[ContextManager / ContextBudget]
  CM --> META
  CM --> EMB[TEI Embedding]
  G --> LLM[DeepSeek]
  G --> ROUTE[QueryRouter]
  ROUTE --> EX[ToolRegistry & ToolExecutor]
  EX --> STD[SQLAlchemy 结构化编译器]
  EX --> RAG[内层 Text2SQL LangGraph]
  EX --> LOCAL[历史结果 / 指标知识 / 数值计算 / 图表 / 导出]
  RAG --> HY[混合检索与 Schema Linking]
  HY <--> ES[(Elasticsearch)]
  HY <--> QD[(Qdrant)]
  HY --> EMB
  HY --> META
  RAG <--> LLM
  STD --> GOV[SQL Governance / Execution Service]
  RAG --> GOV
  GOV --> DW[(Olist Data Warehouse)]
  API --> FB[FeedbackService]
  FB --> META
  ADM[管理员与 ETL 脚本] --> DW
  ADM --> META
  ADM --> ES
  ADM --> QD
```

## 2.1 两类图、三类状态

| 层级 | 数据 | 生命周期 |
|---|---|---|
| 外层 TurnState | query、previous、delta、resolved、route、outcome | 当前用户轮次 |
| 内层 DataAgentState | keywords、召回结果、table_infos、metric_infos、sql、error、repair 记录 | 当前动态 SQL 查询 |
| MySQL 会话状态 | 会话、轮次、有效计划、历史结果、摘要、偏好、版本、执行租约 | 跨 HTTP 请求、跨进程重启 |

TurnRuntime 和 DataAgentContext 通过 Runtime context 带入 Session、模型调用函数、仓储、回调、工具等运行依赖。这样图的业务状态保存可序列化数据，连接对象无需写入会话数据库。

外层和内层使用 `StateGraph(..., context_schema=...)` 和 `compile()`，业务会话的权威状态由 MySQL Repository 持久化。代码的部分测试使用 InMemorySaver 验证图的继续执行能力，这也不代表生产图配置了 LangGraph 的持久化 checkpointer。

## 2.2 应用启动与依赖注入

主要位置 [main.py:18-36](main.py)、[app/api/lifespan.py:27](app/api/lifespan.py)、[app/api/dependencies.py:35-120](app/api/dependencies.py)、[app/clients/mysql_client_manager.py](app/clients/mysql_client_manager.py)。

启动时创建应用级 Qdrant、ES、Embedding 客户端，初始化两个 MySQL Engine，并在 Meta DB 对会话、记忆、SQL 案例和反馈模型对应的表执行 create_all。请求级 AsyncSession 用 async with 创建及关闭，Service 接收依赖构建好的 Repository。

Engine/连接池可在请求间复用；Session 是事务和当前工作单元的容器，不宜全局共享，并发在同一个 AsyncSession 上操作会造成事务状态冲突。启动阶段的 create_all 仅创建缺失表，未来字段变更需要正式数据库迁移方案。

配置由 `app/conf/app_config.py:load_app_config` 使用 OmegaConf 结构化 dataclass 与 YAML 合并，环境变量通过 dotenv 注入。MySQL 用户对 `dw_olist` 仅 SELECT，对 `meta_olist` 有读写权限；业务数仓导入使用管理员账号，在线模型不会接收管理员密码。部署配置使用本地单节点 ES、Qdrant，ES 安全特性在开发 Compose 中关闭，属于本地开发形态。

| 服务 | 默认宿主端口 |
|---|---:|
| MySQL | 3307 |
| Elasticsearch | 9200 |
| Qdrant HTTP / gRPC | 6333 / 6334 |
| TEI Embedding | 8081 |
| Kibana | 5601 |
| Vite 页面 | 5173 |
| 启动说明中的 FastAPI | 8001 |

Vite 默认代理 8000，当前启动说明设置 `VITE_DEV_PROXY_TARGET=http://127.0.0.1:8001`，因此实际运行时两者一致。使用 `Use-ProjectRuntime.ps1` 管理 E 盘缓存与临时文件，Docker 数据卷的磁盘位置由 Docker Desktop 单独设置。配置文件不应保存明文密钥。

# 3. 数据、ETL 与电商指标

## 3.1 Olist 业务关系

项目使用巴西 Olist 电商历史订单数据，业务货币单位 BRL，当前查询快照边界 `2016-09-04 <= 下单日期 < 2018-10-18`。日期覆盖是订单数据的整体范围，不代表每个类目或指标在覆盖范围内每天都有值。

[app/datasets/olist.py:28-125](app/datasets/olist.py) 使用 SQLAlchemy Table 定义7张业务表和一个视图。历史已完成的官方 ZIP 导入记录见 [docs/hybrid-rag-evaluation.md](docs/hybrid-rag-evaluation.md)，导入行数如下。

| 表 | 行数（已有导入报告） | 粒度与关键字段 |
|---|---:|---|
| customers | 99,441 | customer_id 主键；customer_unique_id 表示跨订单的真实客户身份线索，含 buyer city/state |
| orders | 99,441 | order_id 主键；customer_id 外键、状态、下单、批准、交付、预计交付日期 |
| order_items | 112,650 | (order_id, order_item_id) 联合主键；product_id、seller_id、price、freight_value |
| order_payments | 103,886 | (order_id,payment_sequential) 联合主键；payment_type、installments、payment_value |
| order_reviews | 98,673 | order_id 主键，选定一条有效评价，review_score 约束 1~5 |
| products | 32,951 | product_id 主键，英文品类 category_en、重量及尺寸等 |
| sellers | 3,095 | seller_id 主键，城市、州 |
| order_financials | 视图 | 一行一订单，商品金额、运费、实付金额、商品件数、支付记录数 |

合计550,137条业务表记录。该数字来自导入报告，本文未重新统计数据库。数据库索引包括下单日期、客户真实 ID、买家州、卖家州、英文品类、商品及卖家关联等（以 Table 定义的 index=True 和主外键为准）。

```mermaid
erDiagram
  customers ||--o{ orders : customer_id
  orders ||--o{ order_items : order_id
  orders ||--o{ order_payments : order_id
  orders ||--o| order_reviews : order_id
  products ||--o{ order_items : product_id
  sellers ||--o{ order_items : seller_id
  orders ||--|| order_financials : order_id
```

这里 customers 到 orders 的外键关系形式允许一对多；Olist 数据中的 customer_id 通常是订单上下文中的买家标识，跨订单客户分析应看 customer_unique_id，避免误将 customer_id 当作真实用户账号。

## 3.2 ETL 如何实现

入口 [app/scripts/import_olist.py:20](app/scripts/import_olist.py)，核心逻辑 [app/datasets/olist.py:125-300](app/datasets/olist.py)。

1. `import_olist()` 通过 SQLAlchemy URL 生成 MySQL 异步 Engine，`connection.run_sync()` 调用同步导入逻辑。
2. `_validate_target()` 确认目标数仓，减少向错误数据库导入的风险。
3. `ZipFile` / `DictReader` 直接读取官方 ZIP 的 CSV，校验所需文件。
4. `_convert()` 依据列定义转换为空值、int、Decimal 或 datetime；SOURCE_NAMES 对齐源 CSV 的拼写差异。
5. 读取品类翻译 CSV，将英文品类补到 `products.category_en`。
6. 评价数据可能一订单多条记录，`_review_rows()` 按订单归并出有效评价（具体选择规则见函数的时间、有效评分筛选），落库时只保留一订单一条评价，防止评分重复加权。
7. `metadata.create_all()` 创建 Schema；`CREATE OR REPLACE VIEW` 创建订单聚合视图。
8. 在数据事务内逆依赖顺序删除七张目标业务表旧记录，再正依赖顺序批量导入；每批1000条并检查关键表不为空。元数据库和其他业务库不在替换范围内。
9. 可通过 `--reviews-only` 单独补充评价表。

MySQL DDL 与数据替换分开执行，DDL 不能简单等同于事务内全部可回滚。脚本是离线全量快照导入，未来更新为增量 ETL 时应增加 staging、幂等水位及版本切换；当前不存在数据实时同步。

### 为什么用 Decimal

金额是定点数，二进制浮点对许多十进制小数无法精确表示。数据库 Numeric、Python Decimal、序列化金额字符串协同降低金额计算误差。响应在 `execute_query` 对 Decimal 以两位小数格式化；RAG 分支有独立的 JSON 序列化。增长率在 `turn_actions.py` 通过 Decimal 并按 ROUND_HALF_UP 处理。前端 Number 转换主要用于展示，不是数仓计算依据。

## 3.3 多表 JOIN 和数据粒度

数据粒度是本项目最重要的业务工程知识。一笔订单有3件商品和2条支付记录，直接把两张明细按 order_id 连接能产生6行。

假设商品金额100、200、300，付款金额400、200。

| 计算方式 | 商品金额 | 实付金额 |
|---|---:|---:|
| 直接连接并 SUM | 1200 | 1800 |
| 正确订单聚合 | 600 | 600 |

实现依据 [app/datasets/olist.py:102 ORDER_FINANCIALS](app/datasets/olist.py#L102)，思想如下（摘录改写为简化示意）。

```sql
SELECT o.order_id, COALESCE(i.merchandise_amount, 0),
       COALESCE(p.paid_amount, 0)
FROM orders o
LEFT JOIN (
    SELECT order_id, SUM(price) AS merchandise_amount
    FROM order_items GROUP BY order_id
) i ON i.order_id = o.order_id
LEFT JOIN (
    SELECT order_id, SUM(payment_value) AS paid_amount
    FROM order_payments GROUP BY order_id
) p ON p.order_id = o.order_id;
```

聚合后每个子查询一订单一行，回到订单头时不会发生笛卡尔式明细乘积。

品类或卖家分析需要商品行归属信息，因此 [olist_query.py:88 sliced_financials](app/repositories/mysql/dw/olist_query.py#L88) 改用订单×目标分组的预聚合；支付方式则在 [payment_financials:123](app/repositories/mysql/dw/olist_query.py#L123) 中按订单×支付方式聚合。

这样既保留金额归属，又能使订单数和评价分在单个目标分组内对订单计一次。某订单横跨多个品类仍可分别出现在多个分组，因此品类订单数跨分组求和可能重复。代码在 `metric_can_sum()` 中处理不可随意累加的分组。

替代方案中，直接使用 SUM(DISTINCT price) 无法正确解决问题，因为两件不同商品可能恰好具有相同价格。数据库层预聚合或基于明确粒度的语义编译通常更可靠。设计推断是业务粒度与数据口径优先于 SQL 文本简洁。

## 3.4 指标目录与元数据

标准指标由 [conf/olist_query_catalog.yaml](conf/olist_query_catalog.yaml) 定义；[conf/olist_meta_config.yaml](conf/olist_meta_config.yaml) 还包括字段名、别名、业务描述、同步字段，以及额外的复购指标知识。标准编译器支持10项指标目录，知识库指标包括第11项 REPEAT_BUYER_90D，后者并不能直接作为已支持的结构化聚合执行。

| 标准指标 key | 实际口径与输出 | 特殊约束 |
|---|---|---|
| gmv | 已送达订单商品金额合计，gmv_brl | 不含运费 |
| order_count | 订单数，order_count | 默认所有状态；明细分组同订单组内去重 |
| freight_amount | 运费合计，freight_brl | 按商品明细或订单聚合 |
| paid_amount | 实付金额，paid_brl | 支付记录合计；避免错误分摊到品类 |
| payment_orders | 有支付记录的订单数 | 各支付方式内一订单一次 |
| units_sold | 已送达订单商品件数 | 与 GMV 一样使用 delivered 口径 |
| aov | 已送达订单商品金额的每单平均值，aov_brl | 不可跨品类直接分摊，不可直接累加 |
| avg_delivery_days | 有效已送达订单从购买到实际交付的秒数均值 / 86400 | 排除交付早于下单等无效值，不可直接累加 |
| avg_review_score | 每订单有效评价的平均分 | 缺失不当作0，不可按件重复加权 |
| late_delivery_rate | 有效交付订单实际交付自然日晚于预计自然日的百分比 | 注意比率分母和缺失值，不可直接累加 |

常用查询维度有日、周、月、季、买家州、商品品类、卖家州、支付方式；动态目录识别 seller_id、customer_city、seller_city。数据字典包含信用卡 credit_card、boleto、voucher 等支付值。

`olist_catalog.py:MetricDefinition` 使用 label、column、metadata、aggregate、source、additive、integer、by_category 等字段把业务指标和编译规则连接起来。业务别名帮助模型及检索，同一个标准指标的计算定义由代码编译，避免模型自行决定 SUM、AVG 或默认状态。

# 4. 完整端到端问数示例

选取与项目真实评测覆盖场景一致的问题。以下 JSON 是依据源码说明的**代表性状态示意**，不作为新执行日志或真实销售额数值。

## 4.1 第一次提问

用户输入“查询2018年上半年每月商品销售额”。

```json
{
  "intent": "new_topic",
  "changes": [
    {"op":"set_metrics","values":["gmv"]},
    {"op":"set_period","start":"2018-01-01","end":"2018-07-01"},
    {"op":"set_group_by","values":["month"]}
  ]
}
```

这是 `QueryDelta` 的逻辑形式。半年结束日使用7月1日且不包含该日。

### 执行调用链

1. 前端 `useConversationWorkspace` 创建或选择会话，由 `agentApi.streamTurn` POST 请求；发送 query、client_request_id、expected_revision。
2. `conversation_router.submit_turn` 验证 Cookie 归属与请求参数，`repository.claim` 获取短事务中的执行权，返回 ClaimedTurn。
3. 后端构建 ContextManager、load_result 回调、warehouse Session、resolver、QueryService.explore 等运行依赖。
4. `conversation_graph.astream(..., stream_mode=["values","custom"])` 开始外层图执行。
5. `recognize_intent` 获取上下文并调用 `interpret_query`，模型输出受 JSON/Pydantic 枚举约束的 QueryDelta；格式或字段验证失败最多再识别一次。
6. `build_task_context` 处理新主题和可用偏好；`resolve_node` 调用 `resolve_query` 应用 changes，验证时间覆盖、字段、粒度和比较条件。
7. `QueryRouter.select_query` 确认该问题属于标准目录，路由为 structured。
8. `execute_query` 通过 ToolExecutor 调用 query_data，`checked_plan` 再验证业务计划，按有效时间传入 `run_plan`。
9. `compile_query` 构建 SQLAlchemy SELECT，使用 `order_financials`，按年/月分组，仅汇总已送达订单金额。
10. `SqlExecutionService.validate_structured` 进行治理，`execute_read_only` 执行参数化 SQL。返回结果、SQL 及参数证明、governance 校验信息。
11. `run_plan` 将 year/month 合并成 YYYY-MM；`execute_query` 格式化结果，生成 UUID result_id，写入 context、time_coverage、changed、route、tool_trace。
12. `finalize_route` 整理 outcome；API 在 `repository.finish` 短事务中提交历史、有效查询指针及 revision，再发 turn_result。
13. 前端收到终态后展现表格及 context 条件，刷新会话列表，后端在条件允许时异步刷新主题摘要。

关键源码 [frontend/src/lib/useConversationWorkspace.ts](frontend/src/lib/useConversationWorkspace.ts)、[app/api/routers/conversation_router.py:111](app/api/routers/conversation_router.py#L111)、[app/agent/conversation_graph.py:174-628](app/agent/conversation_graph.py#L174)、[app/tools/business_tools.py:105](app/tools/business_tools.py#L105)。

```mermaid
sequenceDiagram
  participant UI as React
  participant API as FastAPI
  participant M as MetaMySQL
  participant G as Conversation Graph
  participant L as DeepSeek
  participant T as ToolExecutor
  participant D as Olist MySQL
  UI->>API: POST turn(query, request_id, revision)
  API->>M: claim 所有权/版本检查/抢占
  M-->>API: ClaimedTurn
  API->>G: astream
  G->>M: 读取近期记忆/偏好/摘要
  G->>L: QueryDelta JSON
  L-->>G: typed delta
  G-->>UI: SSE progress via API
  G->>G: resolve / route
  G->>T: query_data(ResolvedQuery)
  T->>T: compile + 静态治理
  T->>D: EXPLAIN / 执行参数化SELECT
  D-->>T: 分组数值
  T-->>G: rows, proof, result_id
  G-->>API: outcome
  API->>M: finish 事务
  M-->>API: revision
  API-->>UI: SSE turn_result
```

实际 SQL 由 SQLAlchemy 生成，概念上近似以下形式（具体绑定占位符及 CASE 表达式以实际日志为准）。

```sql
SELECT EXTRACT(YEAR FROM o.order_purchase_timestamp) AS year,
       EXTRACT(MONTH FROM o.order_purchase_timestamp) AS month,
       SUM(f.merchandise_amount) AS gmv_brl
FROM orders o JOIN order_financials f ON o.order_id=f.order_id
WHERE o.order_purchase_timestamp >= :start
  AND o.order_purchase_timestamp < :end
  AND o.order_status='delivered'
GROUP BY year, month;
```

这里不给出虚构销售金额。可使用现有独立 SQL 评测 Oracle 或前端实际查询确认数值。

## 4.2 后续四轮如何发生变化

| 用户追问 | 识别意图/核心变更 | 执行结果 |
|---|---|---|
| 只看圣保罗州 | refine/set_states=[SP] | 保留 GMV、日期和月分组，新增买家州 |
| 换成订单数量 | refine/set_metrics=[order_count] | 保留原日期、州、月分组；订单数默认所有状态 |
| 和去年同期比较 | compare/previous_year | 计算两期共同覆盖范围，通过两个标准 SQL 分别求值 |
| 哪个月增长最高 | 若要求 Top-K 或排序则 refine/set_order_by+limit；若基于历史结果分析则历史路径 | 依据明确的统计或排行意图处理，存量计算不必重查 |

注意，GMV 的 delivered 是指标内置口径，以 GMV 切换到总订单数时不能把前者隐含口径错误地固化成公共筛选条件。明确指定“只看已送达订单”才作为 order_statuses 保存。

动态问题“按卖家 ID 统计2018年上半年圣保罗州买家的销售额，取前5名”则由 normalize_delta/QueryRouter 进入 explore/RAG。公用 plan 中保留 gmv、SP、日期、sort、limit，动态维度 seller_id 不加入标准维度枚举。内层图经过检索、SQL 生成、治理、执行，外层仍共享会话保存及结果协议。

# 5. LangGraph、意图识别与智能路由

## 5.1 LangGraph 底层思路和项目选择

LangGraph 的基本思想是以节点维护共享状态的更新，通过有向边和条件边决定后续执行。节点可以异步等待多个外部服务，平行召回在节点状态汇合后继续推进；图编译建立可执行工作流。

在外层 `builder` 注册 `recognize_intent, build_task_context, resolve, execute, result, knowledge, chat, control, finalize_route`，入口 START 走意图识别。route_intent 如果已存在 outcome 可直接结束错误处理；否则 QueryRouter.task_node 决定分支。resolve 只有得到 ready plan 才进入 execute，其他路径生成 outcome，最终统一 finalize_route。

```mermaid
flowchart TD
  S([START]) --> I[recognize_intent]
  I --> C[build_task_context]
  C --> D{route_intent}
  D -->|query| P[resolve]
  P -->|ready| E[execute]
  P -->|clarification / unsupported / outside| F[finalize_route]
  D -->|reference / summarize / visualize / export| R[result]
  D -->|knowledge| K[knowledge]
  D -->|chat / capabilities| H[chat]
  D -->|reset / preference / forget| O[control]
  E --> F
  R --> F
  K --> F
  H --> F
  O --> F
  F --> Z([END])
```

设计推断：固定的可观察图比完全自主 ReAct 循环更容易约束数据库访问、审计和重试。代价是支持新的业务任务需要扩展计划、工具或节点。普通函数串行链也可以实现初期问数，但复杂的分支、内层修复、流式进度与可插拔测试会变难。

## 5.2 LLM 调用与 Prompt 工程

统一模型文件 [app/agent/llm.py](app/agent/llm.py) 使用 LangChain `init_chat_model`，OpenAI 协议兼容 Provider，temperature=0。实际模型版本由配置控制，低温只能降低随机性，不能证明绝对稳定或业务正确。

| Prompt | 对应任务 |
|---|---|
| resolve_query_delta.prompt | 变更操作、业务枚举、上下文继承、意图语义 |
| summarize_conversation.prompt | 主题摘要 |
| extend_keywords_for_*_recall.prompt | 旧三路检索模式的关键词扩展 |
| filter_table_info.prompt | 筛选候选表和字段 |
| filter_metric_info.prompt | 筛选业务指标定义 |
| generate_sql.prompt | MySQL SELECT、数据粒度和口径、禁止虚构字段 |
| correct_sql.prompt | 最小修正、保持业务语义 |

`load_prompt(name)` 从根目录 prompts 读取 UTF-8 文件。模型输出分别由 QueryDelta.model_validate_json、JsonOutputParser、StrOutputParser 等消费。Provider 支持时意图识别绑定 JSON response_format，DeepSeek 地址匹配时禁用该次 thinking；这不能代替 Pydantic 约束与 SQL 校验。

系统消息与动态 JSON 数据分开，Prompt 明确历史及召回内容只是参考数据；当前业务条件和安全规则优先。对于 SQL 示例中的恶意指令仍依靠后端静态校验拒绝危险行为，Prompt 自身不能构成安全边界。

## 5.3 意图到路由的两级判断

`interpret_query` 先处理少数确定性事件（你好、重置、精确指标定义），然后调用 LLM 得到 QueryDelta。normalize_delta 根据目录中的动态维度表达等校正模型输出；如果基于当前有效任务解释指标口径，`contextual_definition_question` 可将独立 knowledge 输出归一为 capabilities，随后知识路由仍可直接查询元数据。

第一层 `QueryRouter.task_node` 按任务类型选 resolve/result/knowledge/chat/control。

第二层 `select_query` 按已校验计划决定 structured/rag/clarification/unsupported。不是根据模型随口声明的 SQL 引擎盲目选择，而是根据指标、维度、范围和能力校验选择。

| 用户需求 | 主要路径 | 数据库查询 |
|---|---|---|
| 查询或调整标准指标 | structured | 有 |
| 超出标准目录且可表达的动态维度 | rag | 有 |
| 基于上次结果做最大值/合计 | historical_result | 读取 Meta 历史结果，通常没有 DW 查询 |
| 指标定义 | knowledge | 先查本地知识定义，必要时检索 |
| 条件缺失、歧义 | clarification | 无 DW 查询 |
| 聊天、偏好、重置 | chat/control | 无 DW 查询 |

RouteDecision 记录 intent、target、reason_code/reason、缺失字段及 requires_warehouse。返回的 route 可用于追踪模型任务分类和真实执行路径。失败时不能盲目切换到另一引擎以绕过业务或安全限制。

# 6. 查询计划、条件继承与日期处理

## 6.1 Pydantic 的契约作用

位置 [app/agent/query_context.py:87-566](app/agent/query_context.py#L87)。

`QueryModel` 为查询 Pydantic 基类，QueryContext 是已经理解的完整业务条件；QueryDelta 描述本轮变动；ResolvedQuery 保存校验结果、变更字段及实际时间覆盖。

```python
# 省略部分字段，便于记忆数据结构
class QueryContext(QueryModel):
    metrics: tuple[Metric, ...] = ()
    period: DateRange | None = None
    group_by: tuple[Dimension, ...] = ()
    customer_states: tuple[StateCode, ...] = ()
    state_mode: Literal["include", "exclude"] | None = None
    state_role: StateRole = "customer"
    comparison: ComparisonKind | None = None
    sort: SortSpec | None = None
    limit: int | None = Field(default=None, ge=1, le=200)
```

还有 product_categories/review_score_lt/order_statuses/payment_types/custom_baseline/exploration/dynamic_dimension 字段。state_mode 与 states 分开十分重要：没有地区限制与 include 空集合在业务含义上不同。

QueryDelta 的 changes 通过 `Annotated[Union,... Field(discriminator="op")]` 选择具体模型，最多12个操作；post_actions 最多3个，且每种后处理不能重复。校验任务与字段是否匹配，如无 compare 意图却指定比较方式、无 summarize 意图却指定统计类型，都会拒绝，避免模型生成不可解释的任意参数。

Pydantic 负责结构、类型、范围及模型间的部分约束；后续 resolve_query 处理完整的业务条件。结构合法并不等同于用户语义准确，仍需结合上下文、引用查询和 SQL 校验。

## 6.2 条件合并如何实现

`resolve_query(delta, previous, as_of)`（约第566行）使用 new_topic/start_new 决定从空计划开始，连续任务从 previous 的 dump 开始。逐项执行 set_metrics/add_metrics、set_group_by、set_states/add_states/remove_states/set_excluded_states/clear_states、set_period、set_relative_period、set_* 等操作。比较意图、exploration、dynamic_dimension、排序和 limit 也按任务更新。最后校验覆盖、缺失字段及指标与分组兼容性。

例如前一轮 metrics=(gmv)、group_by=(month)、states=()；本轮只有 set_states(SP)，更新后的计划指标与月分组保持不变。用户明确新问题使用空计划，防止把旧地区隐式传递给新任务。长期偏好只补充允许的新任务缺省值。

历史 ResultOrdinal/ResultById 引用由 resolve_node 通过 retrieve_history 读取当时保存的 context，再应用当前变更，例如“从第二次查询继续增加运费”。历史失败或无结果编号的轮次不会被当作成功查询编号。

## 6.3 澄清机制

在 resolve_query 中，缺指标、日期、排序所需指标、比较方式或自定义基期时返回 clarification。用户明确澄清意图也可以保存已确认的条件。对不支持的品类客单价、支付明细和商品明细混合归属、动态比较等组合返回 unsupported。

当前轮 clarification 的 context 被持久化成 pending_plan；下一轮上下文优先 pending，从待确认的部分继续。有效的 active_plan 仍保留，只有成功或语义有效的 empty 才切换，失败不会覆盖成功计划。

例：用户“查销售情况” → 待澄清；“商品销售额” → pending 增加 gmv；“2018年上半年” → 完成 plan 执行。用户明确重新开始/新主题可舍弃旧草稿。

## 6.4 时间覆盖与公平对比

DateRange(start,end) 校验 start<end，结束日排他。相对日期由 `RelativePeriod.resolve(as_of)` 转绝对区间，允许日期可测试而不依赖实际系统今天。

`measure_coverage` 将用户请求与 Olist 快照取交集。

| 状态 | 行为 |
|---|---|
| unspecified | 日期还未给出，需要澄清 |
| full | 完整执行 |
| partial | 查询有效交集，明确提示不完整 |
| none | 直接返回 outside_coverage |

QueryContext.period 保存原始请求，TimeCoverage 有 requested_period/effective_period，实际执行通过 checked_plan 使用 effective_period 的复制体。

例：2018全年为 [2018-01-01,2019-01-01)，有效范围仅 [2018-01-01,2018-10-18)，用户下一轮改地区不会把原“全年”永久截断。

同比调用 `resolve_comparison`（第791行），寻找两期均覆盖的对齐日期，避免 2018 全年数据不完整却与2017整个全年比较。环比检查相邻完整自然月或季度等约束；自定义基期保留 requested/effective 两期，校验粒度与对齐天数。时长不同的自定义汇总可仅给绝对差额并提示，增长率置空，按日、周、月等分组还要满足对应时间桶的可比性。

`compare_rows` 对齐本期和对照期分组 key（天、周、月、季偏移），对可加总指标缺失分组采用0，对平均数、比率等缺失使用 None；基期为0时百分比 None。两期计算完成后才 `rank_rows` 排序和 Top-K。

设计推断：将业务指定的时间与实际执行时间解耦是为了避免多轮状态污染并提供可审计的比较口径。局限在于覆盖时间依据固定快照常量，全局覆盖并非每个业务子群的完整性证明。当前结构化执行后统一结果截取，超大两期结果还需要进一步处理截取传播问题，详见后文 SQL 执行局限。

# 7. Context Engineering、记忆与历史检索

## 7.1 记忆的层级与生命周期

多轮对话的本质是状态演进。全部自然语言历史直接注入不仅越长越贵，而且会把不同主题的地区、指标和日期混在一起。项目将数据按用途组织。

| 记忆 | 当前内容 | 存储 |
|---|---|---|
| 本轮任务 | intent、delta、resolved、route、outcome | LangGraph State |
| 活动计划和草稿 | 上次成功的 QueryContext、待澄清的 plan | Conversation 指针关联 Turn.outcome |
| 近期对话 | 最近4轮紧凑问题、回复、状态及条件 | Meta MySQL |
| 查询记忆 | 原始 SQL、参数、结果 ID、实际结果、业务上下文 | ConversationTurn.outcome |
| 检索投影 | query/context/topic/ordinal/result_id/行数/向量 | MemoryEntry |
| 主题摘要 | 旧轮次的结构化计划和关键对话摘要 | ConversationSummary |
| 长期偏好 | 用户显式设置的默认指标、时间粒度、地区 | UserMemory，按 owner 跨会话 |
| SQL 经验 | 已经审核的问句、SQL、证据和版本 | SQL 案例全局知识库 |

用户历史和公共 SQL 经验访问范围不同。个人历史和偏好受浏览器 owner、conversation 约束；公共 SQL 经验需要通过审核才能跨会话使用。长期记忆没有自动从聊天中收集隐私或隐式画像。

## 7.2 两阶段构建上下文

源码 [context_models.py:27-60](app/agent/context_models.py#L27)、[context_manager.py:129-355](app/agent/context_manager.py#L129)。

意图识别前，build_intent_context(turn,question) 读取有效计划 active、待确认计划 pending、最近4轮、topic 摘要、长期偏好、可能相关历史候选和目录。IntentContext.context 优先 pending，其次 active，最后空计划。这样能回答“继续补充刚才缺少的日期”和“恢复之前的查询”这两类不同问题。

意图识别后，build_task_context(intent,delta) 按任务选择 base plan。new_topic/start_new 使用空计划；refine 继承 pending 或 active；结果引用类在没有 explicit reference 且历史命中足够可靠时填充 ResultById，随后应用允许的新任务偏好。

```mermaid
flowchart LR
  Q[用户问题] --> C1[IntentContext]
  A[有效与待确认计划] --> C1
  R[近期对话及摘要] --> C1
  H[历史候选] --> C1
  U[长期偏好] --> C1
  C1 --> B[ContextBudget]
  B --> L[意图识别]
  L --> D[QueryDelta]
  D --> C2[TaskContext]
  C2 --> V[resolve_query]
  V --> E[执行]
```

## 7.3 长期偏好设置与遗忘

[query_context.py:130 PreferenceChange](app/agent/query_context.py#L130)、[context_manager.py:224 _bind_preference_scope](app/agent/context_manager.py#L224)、[memory_repository.py:136 apply_preference](app/repositories/mysql/meta/memory_repository.py#L136)。

用户说“以后销售额默认按月”，意图可以返回 operation=set、key=time_grain、metric_scope=gmv、value=month。单一当前指标且没有全局关键词时，_bind_preference_scope 可将缺省 scope 绑定当前指标。显式用户偏好与普通本轮改变不同。

仅为新计划填补缺省项：显式分组、指标、地区优先；指标专属偏好优先全局；不自动加入时间日期。当前 refine 不重新应用长偏好。forget 使用指定 key/scope/all_scopes 删除。

UserMemory 的 owner 主键保存 preference JSON、version、source_turn、更新时间；apply_preference 获取行锁写入，只有 finish 判断该轮是成功的偏好控制操作才事务提交。这样避免模型失败时写入未确认偏好。

设计推断：显式偏好有可追溯性，不会把偶然一次“只看SP”误学成永久地区。局限是只有少数偏好键，浏览器 Cookie 身份无法自然跨设备，当前不做自动画像。

## 7.4 精确和相关历史检索

精确引用见 [conversation_repository.py:319 query_result](app/repositories/mysql/meta/conversation_repository.py#L319)。first、ordinal、result_id 只访问该会话原始成功的 ok/empty 结果；latest 从 last_success_id 获取。序号基于成功业务查询位置，而不是所有聊天轮次。回看、绘图、统计、导出不重复创造原始结果序号。

语义引用见 [history_retrieval.py:16-339](app/agent/history_retrieval.py#L16)。

1. ContextManager 仅在历史线索存在且非明确编号或偏好语句时构造 HistoryQuery；解析指标、日期、维度等结构信号。
2. 历史投影在 owner、conversation 下有界查询最新最多512条，支持 topic 筛选；排除失败和控制，按结果 ID 去重。
3. 结构条件过滤支持指标集合、维度、时间 exact/overlap、州、品类、支付方式等。
4. 词法使用中文二元字符组和英文词的 Dice 相似度，公式为 2×共享词数量/(两组词数量之和)。
5. 语义计算余弦相似，检查向量长度及有限性。结合结构、词法、语义权重0.4/0.1/0.45，并按可用信号归一；最终相关度占95%、新近程度占5%。
6. 返回最多5条候选，choose_candidate 按扫描是否完整、结构唯一性、语义或词法阈值和第一、第二名分差判断，语义阈值0.72、词法0.55、分差0.06。

_vectors 对缺少当前模型版本向量的条目分批32条生成，float32 小端字节写入 MySQL；query embedding 与补充生成整体约2秒预算。异常可退化到结构和词法。模型版本不一致则不复用旧向量。此处不是 Qdrant 聊天历史索引，设计推断是候选规模有限时直接附着在权限受控的业务投影上更简洁。

如果两条相似历史查询不能区分，系统需要澄清，而不是从最晚的历史直接推测。局限包括512上限、简单历史提示词和有限日期抽取、内存相似度计算。十倍用户和历史规模下，可以增加结构索引、分区、归属过滤的向量索引，但必须保留 result_id 权威校验。

## 7.5 记忆投影和摘要

[memory_repository.py:25-136](app/repositories/mysql/meta/memory_repository.py#L25) 定义 MemoryEntry、ConversationSummary、UserMemory。Turn.outcome 保存业务结果；MemoryEntry.record 保存紧凑查询信息、行数、truncated、ordinal 和结果编号，不复制原始结果数据。旧轮次可在 [conversation_repository.py:467 memory_entries](app/repositories/mysql/meta/conversation_repository.py#L467) 惰性补建投影。Embedding 保存前核对所有 turn id 的会话归属。

HistoryRetriever.update_summary（约339行）处理 topic 内较旧轮次，保留最近4轮，至少8条新记录才增量摘要。确定性的查询计划与 id 采用精简 JSON，可选择 LLM 概括对话（25秒限制）；失败回退紧凑问答片段。摘要约1800字符，保留来源、覆盖位置。ContextManager.schedule_summary_refresh 使用 asyncio.create_task 及强引用集合，记录后台异常。保存时仅允许 covered_through_position 前进，防止旧后台任务覆盖更新摘要。原始历史仍在存储，摘要是派生数据，不是权威查询计划。

后台任务不是持久队列，进程退出可能使本次摘要刷新丢失；没有长期保留策略及大规模历史清理。

## 7.6 Token 预算

[context_budget.py:24-149](app/agent/context_budget.py#L24)，estimate_tokens 为 ceil(len(utf8_bytes)/2)，加固定消息开销。这是启发式，实际 provider Token 单独记录。

ContextBudget.pack 划分 required/optional；必要信息超过 hard_limit 明确报 ContextOverflow；先保留 required，然后在 max(required_size,target) 范围按优先顺序加入 optional，列表保留可放入的前缀。返回 SystemMessage 与 JSON HumanMessage，记录 estimated_before/after、dropped/retained。

| 阶段 | target | hard_limit | output reserve |
|---|---:|---:|---:|
| intent |6000|10000|1024|
| chat/history/recall |2000|4000|512|
| summary |3000|6000|768|
| filter |5000|9000|1024|
| generate_sql |8000|12000|1024|
| correct_sql |10000|16000|1536|

invoke_model 合并 LangChain callbacks 与 tags，设置 stage max_tokens；ModelUsage 从 llm_output.token_usage 或 usage_metadata 获取 provider 用量、耗时。必要 Schema 和指标依赖受 protected_tables 等函数保护，不能因预算随意删掉 JOIN 键。可选样例及 SQL 案例优先级低于业务计划。

底层取舍是降低长文本噪声与 Token、保存必要语义。使用模型真实 tokenizer 可更精准；当前启发式不保证恰好符合未知模型窗口，长期偏好若过多也需要预算与筛选优化。

# 8. 会话持久化、并发与幂等

## 8.1 表与权限

[conversation_repository.py:41-78](app/repositories/mysql/meta/conversation_repository.py#L41) 定义 Conversation（id、owner、revision、turn_number、last_success_id、pending_id、active_id）和 ConversationTurn（id、conversation_id、client_request_id、position、query、created_at、outcome JSON）。唯一约束包括 (conversation_id,client_request_id) 与 (conversation_id,position)。

[conversation_router.py:62](app/api/routers/conversation_router.py#L62) owner_for 对随机 Cookie 做 SHA256。首次创建会话使用 secrets.token_urlsafe(32)，HttpOnly、SameSite=lax、HTTPS 才 Secure、30天 Cookie。后端按 owner+conversation_id 检查会话、历史结果、导出和反馈，拒绝他人会话。此实现是浏览器级隔离，没有完整账号登录或租户 RBAC。共享的 Olist DW 数据本身是公共业务查询范围。

## 8.2 短事务、版本和 active_id

两个标签页都看到 revision=7。A 说“只看SP”，B 说“改成季度”。若两次从同一旧计划执行并覆盖指针，先后的条件会丢失。

| 机制 | 职责 |
|---|---|
| expected_revision | 检查提交依据的会话版本 |
| client_request_id | 同一逻辑提交幂等回放 |
| SELECT FOR UPDATE | 短事务串行修改会话行 |
| active_id | 指向具体正在执行的轮次 UUID |
| 2分钟租约 | 回收因断线、进程退出而未完成的任务 |
| finish fence | 防止过期任务覆盖当前状态 |

conversation.id 是会话 UUID，active_id 是轮次 UUID，revision 是数值版本，各有用途。

```mermaid
sequenceDiagram
  participant A as 标签A
  participant B as 标签B
  participant M as MySQL会话行
  participant E as 查询任务
  A->>M: claim(rev=7, req=A)
  M->>M: FOR UPDATE, active=turnA
  M-->>A: 提交短事务
  A->>E: LLM / SQL
  B->>M: claim(rev=7, req=B)
  M-->>B: 409 active任务存在
  E-->>A: 结果
  A->>M: finish(turnA)
  M->>M: active匹配, 保存结果, rev=8, 清active
  B->>M: claim(rev=7)
  M-->>B: 409版本冲突
  B->>M: 同步rev=8后再提交
```

[claim:218](app/repositories/mysql/meta/conversation_repository.py#L218)：先 owner+SELECT FOR UPDATE；同 ID 不同问题冲突，同 ID 已完成同问题直接返回结果；存在活动未过期任务拒绝；过期任务记为 interrupted 清占用；检查版本；取 active/pending 基础计划；增加 turn_number，插入 outcome=NULL 轮次及 active_id，短事务提交。

[finish:574](app/repositories/mysql/meta/conversation_repository.py#L574)：再次行锁，检查 active_id 等于 turn_id，原子写 outcome、投影、偏好变更与版本。

| 结果 | 状态更新 |
|---|---|
| ok/empty | last_success_id 指向当轮，清 pending |
| clarification | 更新 pending，保留有效结果 |
| reset notice | 清两个计划指针 |
| error/interrupted | 不覆盖上次有效计划 |
| 普通聊天/知识/统计/图表 notice | 保存轮次，但不替换有效业务计划 |
| reference 恢复 | 使用旧结果编号与旧 context，成为可继续的成功计划 |

数据库行锁仅覆盖开始和结束的短事务，不持锁等待慢速 LLM。外层90秒超时小于2分钟租约，完成校验阻挡晚到的旧任务。相同逻辑请求已经完成时直接回放结果，但不能声称实现分布式 Exactly Once：如果物理查询执行后进程崩溃，可能尚未保存结果；重发只读查询可能再次执行。前端断流重试通常生成新 UUID，当前没有自动重连续传协议。

事务、唯一约束、行锁是数据库侧强一致性工具；asyncio.Lock 只能限制当前进程内协程，不能代替跨进程 MySQL 行锁。SQLite 测试可检查状态更新、约束和幂等逻辑，不能代替真实 InnoDB 并发压测。

# 9. 标准化工具系统与结果复用

## 9.1 工具数据模型和职责

[app/tools/schemas.py:17](app/tools/schemas.py#L17) ToolContext 由服务器构建（owner、conversation_id、warehouse、dependencies），不允许 LLM 任意改变真实连接或归属；ToolStep 有 id、tool、arguments、depends_on；ToolPlan 含1~32个步骤。

[registry.py:30](app/tools/registry.py#L30) ToolRegistry 管理工具名、功能描述、Pydantic 输入/输出、异步 handler、timeout、声明的 warehouse_calls，catalog 可生成 JSON Schema。

| 工具 | 输入 | 输出 |
|---|---|---|
| query_data | ResolvedQuery+as_of | rows、result_id、SQL proof |
| compare_data | 已验证对比计划 | 两期对齐结果及各期证据 |
| search_metadata | 业务问题 | 元数据或检索答案 |
| get_metric_definition | 指标问题 | 目录定义、来源 |
| retrieve_history | ResultReference/HistoryQuery/full_result | 保存结果或候选 |
| calculate_statistics | 已保存 source、统计类型及指标 | 数值、说明、来源结果 |
| generate_chart | 已保存 source、图类型 | 图表配置与数据 |
| export_data | 已保存 source、format | 下载元数据、URL |

注册入口 [business_tools.py:282](app/tools/business_tools.py#L282)。query_data/compare_data 首先 checked_plan 再次 resolve_query，比较覆盖和基期、路由资格，使用 effective_period 的副本执行。

## 9.2 有界执行与 DAG

[executor.py:16-149](app/tools/executor.py#L16) 默认最多8次工具调用、4次声明 warehouse_calls、90秒截止。查询和比较各75秒，声明数仓调用成本1/2；其他工具较短，成本0。执行开始即计入预算，失败也统计。输入、输出 Pydantic 校验禁止额外字段；asyncio.timeout 取工具配置和剩余整体时长的较小值，记录 code/status/duration/warehouse_calls。

声明 warehouse_calls 是工具预算，不是实际 EXPLAIN/修复/重试的 SQL 次数。真实 SQL 次数由评测 DB event 统计。

[planning.py:66 validate_plan](app/tools/planning.py#L66) 校验步骤 ID 唯一、注册工具、依赖存在与无环、引用路径在输出 Schema 中可用；依赖必须显式声明。按拓扑顺序执行，safe dict/list traversal 解析类似 {"$ref":"step.field.0"}，不执行 Python eval。整体计划提前检查总调用预算，失败的后续步骤不能任意突破约束。

实际自然语言组合调用不是由模型任意规划函数调用，而由外层 QueryDelta.post_actions 的受约束操作产生。execute_query 先调用 query_data，成功后 [conversation_graph.py:113 post_actions](app/agent/conversation_graph.py#L113) 用同一份 source 生成 statistics/chart/export 步骤；导出可以依赖前面的展示工具。后处理失败时返回 tool_error，成功查询结果仍可保存。

设计推断：工具注册与 DAG 把输入检查、超时和统计统一集中，实现组合任务而不开放无限循环。代价是扩展新业务仍需显式注册并设计允许的调用策略；同一执行器串行是为了避免并发使用同一 AsyncSession，非数据库工具未来可独立并行。

## 9.3 历史结果分析、图表、导出

[business_tools.py:182 retrieve_history](app/tools/business_tools.py#L182) 利用授权 load_result 闭包读取历史。full_result=True 且原结果有 Top-K、截取时，尝试查找已存、除排序/数量外口径一致且覆盖和比较期相同的完整结果；没有时提示用户重新查，不自动另跑 SQL。

[turn_actions.py:173 summarize_result](app/agent/turn_actions.py#L173) 使用 Decimal 计算 max/min/range/mean/sum/share 或分析比较。mean 是返回分组的算术平均，例如每月GMV平均，而非重新计算所有订单的加权客单价。metric_can_sum 拒绝非可加指标、动态或订单数在可能重叠分组（品类、卖家州、支付方式）直接合计。合计与占比还检查截取/limit、时间覆盖、空值及分母；避免把局部数据解释成总体结果。

图表目前是单分组维度的时间折线图或分类柱状图。同指标本期与对照数值同尺度显示，复杂任意图不在已支持范围。图表配置来自后端，实际由 React SVG 渲染。

[export_data.py:30-85](app/tools/export_data.py#L30) 根据历史保存行形成 CSV/JSON。CSV 保护可能被表格识别为公式的 =、+、-、@ 等文本前缀，保留合法带符号数字；按列并集写出 UTF8 BOM，Decimal、日期转文本。下载 [export_router.py:16](app/api/routers/export_router.py#L16) 再校验 owner/conversation/result_id，通过 Content-Disposition 返回字节，设置 private/no-store/nosniff，不重新查询数据或生成持久临时文件。

# 10. 结构化 SQL 引擎

[app/repositories/mysql/dw/olist_query.py:176 compile_query](app/repositories/mysql/dw/olist_query.py#L176) 是确定性编译入口。

具体构建过程：

1. 验证 metrics/period，orders 为主表，日期半开区间加到 where。
2. 根据品类或 seller_scope 等使用 sliced_financials，其他金额查询使用 order_financials。支付维度或支付筛选使用 payment_financials。
3. 按评价、买家州的需要关联对应表，避免无意义 JOIN。
4. 显式过滤订单状态；仅当全部指标都是 delivered 口径时全局加 delivered，混合指标由各自的 CASE 保留正确分母。
5. 根据 group_by 生成日、周、月、季及地域等分组；月、季同时提取年份。
6. metric_value（约137行）按照 catalog aggregate 构建 count、SUM、AVG、CASE、DeliverySeconds 等表达式。
7. SELECT 维度、指标和内部 _matches，写 GROUP BY、ORDER BY、必要 HAVING 及 LIMIT。对比计划的 Top-K 在两期完整合并之后执行。

DeliverySeconds/WeekStart 使用 SQLAlchemy FunctionElement 及 compiles 注册不同数据库方言函数，支持 SQLite 测试与 MySQL 实际执行。

[conversation_graph.py:372 run_plan](app/agent/conversation_graph.py#L372) 保存编译 SQL、参数、parameter_order 作为 proof；另外生成 literal_binds SQL 供 AST/EXPLAIN，实际执行仍使用原 SQLAlchemy statement 和绑定参数。治理通过后取得结果，利用 _matches 过滤无匹配聚合，year/month 与 quarter 转为标准分组字符串。

设计推断：可枚举的业务指标与粒度由代码编译比让模型自由生成 SQL 更可测试、可靠、可重复；新增指标必须同时维护目录与表达式，是其主要代价。动态的未知聚合则由 RAG 提供有限灵活性。

**重要的最新局限**：当前治理版本 run_plan 获取结果并按 max_result_rows 截取，compare_data 仍对两侧返回行进行关联和 Top-K，未明确拒绝两期截取，也未独立传播基期 truncated。大基数跨期分组可能导致不完整排名。这是静态阅读发现的风险，需要新增专项测试和完善比较结果完整性，不能把现有实现描述成对所有复杂查询做了完备正确性证明。

# 11. 混合 RAG：如何让模型知道数据库和业务语义

## 11.1 RAG 解决的工程问题

Retrieval-Augmented Generation 的基本过程是用当前问题检索外部知识，再将相关知识提供给生成模型。这里检索的主要对象是数据字典和指标公式，最终答案仍由 SQL 对真实 MySQL 数仓计算。

例如用户问「2018年上半年每个卖家的平均商品重量」。模型仅凭语言知识并不知道 Olist 商品重量字段的物理名称、计量单位以及卖家与商品通过哪张表关联。若整库 Schema 很大，每次全部塞入 Prompt，会增加上下文成本，同时大量无关字段会干扰模型。检索先提供 products.product_weight_g、order_items.product_id、order_items.seller_id、orders.order_purchase_timestamp 等候选，补全业务口径和 JOIN 关系，才进入生成阶段。这里的字段是阐明检索目标的例子，具体是否命中应查看该轮 retrieval_trace。

标准指标的查询实际走编译器，不需要每次调用向量检索、关键词模型、表过滤模型和 SQL 生成模型。路由前置与 RAG 配合才是整个系统成本控制的关键。

## 11.2 四类知识资产如何构建和保存

[conf/olist_meta_config.yaml](conf/olist_meta_config.yaml) 是业务知识的可版本化来源，[meta_knowledge_service.py:259 build](app/services/meta_knowledge_service.py#L259) 负责将物理库和配置转为可检索资产。

| 知识类型 | 来源 | MySQL 权威/配置 | 检索结构 | 作用 |
| --- | --- | --- | --- | --- |
| Schema | 实际数据库表字段 + YAML 的名称、别名、描述 | table_info、column_info；数据集定义维护关系 | ES 字段索引 + Qdrant column collection | 发现物理字段，确定表和 JOIN |
| 指标 | YAML 配置的指标名称、口径、相关字段 | metric_info、column_metric | ES 指标文本 + Qdrant metric collection | 解释销售额、订单数等业务含义及依赖 |
| 字段值 | 同步标记的字段实际去重值、别名 | 数仓和字段定义 | ES value index | 中文地区、支付方式、类别匹配真实值 |
| SQL 案例 | 审核或独立对账的问句-SQL-证据 | agent_sql_case 与 revision | ES 和 Qdrant SQL case | 为动态 SQL 提供经过审核的示例 |

具体实现：

- [meta_knowledge_service.py:62 _save_tables_to_meta_db](app/services/meta_knowledge_service.py#L62) 读取实际物理表/列类型，结合配置生成稳定 ID 的表和列记录，更新元数据。
- [同文件:110 _save_column_info_to_qdrant](app/services/meta_knowledge_service.py#L110) 将字段描述及别名转化为 embedding，写入字段向量集合。可为同一业务字段准备多个描述向量，检索时必须按逻辑字段 ID 去重。ES 字段索引采用字段文本而非 embedding 作为匹配依据。
- [同文件:146 _save_value_info_to_es](app/services/meta_knowledge_service.py#L146) 对配置标记同步的字段读取值，结合 [value_aliases.py](app/repositories/es/value_aliases.py) 维护支付、州、类别、订单状态等词义映射。例如信用卡对应 credit_card，圣保罗州对应 SP。这样真实业务值通过索引和别名确认，降低模型直接猜测字符串的风险。
- [同文件:185 _build_metric_infos](app/services/meta_knowledge_service.py#L185)、[209 _embed_metrics](app/services/meta_knowledge_service.py#L209)、[244 _save_metrics](app/services/meta_knowledge_service.py#L244) 保存指标、列依赖和向量。指标依赖是后续检索补全的重要依据。
- SQL 案例使用独立审核及索引管理机制，详见下一章。

[app/repositories/mysql/meta/mappers](app/repositories/mysql/meta/mappers) 负责 ORM 模型与业务 Entity 映射。Entity（例如 ColumnInfo、MetricInfo）用于检索节点间传递，数据库 Model 负责字段类型和持久化。这样服务/检索层不要求持有 ORM 对象或依赖其 Session 生命周期。

MySQL 保存元数据权威记录，ES 和 Qdrant 保存用于检索的派生数据。建库时按稳定 ID 更新，索引维护中清理过时记录，在线检索也根据当前 YAML 的允许字段/指标过滤陈旧命中。跨三个存储没有全局事务，重建失败可能暂时产生不同步。需要通过重建、核验、重新索引恢复，未来可以引入版本化索引和切换指针。

## 11.3 BM25 与向量语义检索的底层原理

Elasticsearch 的倒排索引把词项映射到包含该词项的文档及位置信息。BM25 在词频饱和、逆文档频率和文档长度归一化基础上为文档评分。简化写法为：

BM25(q,d) = Σ IDF(t) × tf(t,d)(k1+1) / (tf(t,d)+k1(1-b+b×len(d)/avglen))

关键词完全匹配、英文物理列名和中文别名是它的优势。例如 order_purchase_timestamp 在词法检索中具有明确区分度。ES 的字段、指标、值检索仓储分别见 [metadata_es_repository.py](app/repositories/es/metadata_es_repository.py) 与 [value_es_repository.py](app/repositories/es/value_es_repository.py)，索引配置包含中文分析器。它对未见过的同义改写依赖别名、分词和文本覆盖。

Embedding 是将文本映射成多维连续向量的模型。相似含义在训练目标下趋向接近，例如「配送用了几天」与「物流时效」可以产生相近的向量。Cosine 相似度 cos(q,d)=q·d/(||q|| ||d||)。TEI 是 embedding 服务的运行容器，代码通过 [embedding_client_manager.py](app/clients/embedding_client_manager.py) 发起异步请求。Qdrant 的 collection 保存向量和 payload，支持按向量相似度取 Top-K。HNSW 之类的近似最近邻算法通过图搜索加速高维查询，具体在线索引的运行参数需看实例配置，源码不证明该实例正在使用某一特定索引参数。

Qdrant 仓储 [column_qdrant_repository.py](app/repositories/qdrant/column_qdrant_repository.py)、[metric_qdrant_repository.py](app/repositories/qdrant/metric_qdrant_repository.py) 进行向量查询并适度超额召回（按请求限制的倍数），再按逻辑实体去重。向量相近代表相关性，不能证明字段真的存在或是唯一正确的业务口径。字段仍须通过权威元数据及 SQL 校验。

为什么融合？自然语言中同时有概念同义词和要求精确匹配的代码值，纯向量可能将订单支付额与商品销售额混淆，纯关键词可能遗漏物流同义表达。两条路径增加召回覆盖，后续依据业务计划筛选，才能将召回转成可信 SQL 上下文。

## 11.4 HybridRetriever 执行过程与 RRF

[hybrid_retrieval.py:22 RetrievalConfig](app/agent/hybrid_retrieval.py#L22)、[41 RetrievalResult](app/agent/hybrid_retrieval.py#L41)、[116 HybridRetriever.retrieve](app/agent/hybrid_retrieval.py#L116) 是统一检索入口。

输入 question、可选的 QueryContext 序列化 plan、关键词列表。返回 columns、metrics、values、trace 和可复用的 embedding（embedding 不序列化到返回用户的结果）。

流程：

1. 获取完整问题和有限的扩展关键词；按长度及稳定顺序去重，最多四项。计划中明确的指标、排序指标、维度、筛选字段转成 protected set，确保检索过程尊重已经确定的业务需求。
2. 使用当前配置确定允许的物理列、指标、同步值字段，避免历史索引里的废弃实体污染结果。
3. 并行调用 ES 字段与指标 BM25、字段值检索、Qdrant 向量检索，根据能力决定启用的检索通道。语义向量针对完整问题共享计算一次。
4. 各通道按实体 ID 去重，字段、指标、值分别融合。对缺失服务或超时记录 degraded，并继续使用可用结果。
5. 通过规则重排提升计划-required、精确别名命中、字段关联等候选，并可选接入外部 reranker 服务。
6. 输出数量限制后的结果、各通道候选数、相关分数、降级和耗时等诊断信息。

[hybrid_retrieval.py:59 rrf](app/agent/hybrid_retrieval.py#L59) 使用 Reciprocal Rank Fusion：

score(d) = Σ 1/(k + rank_i(d))，k 默认 60。

设同一字段 A 在 BM25 为第1位、向量第3位，则 1/61+1/63≈0.03227；字段 B 只在 BM25 第2位，得分≈0.01613。多通道均支持 A，因此融合更偏向 A。若实体在某通道出现多个向量，unique 只保留第一次出现，不让该通道重复加分。

这样不需要把不在同一量纲的 BM25 分数和 cosine 相似度强行加权相加。RRF 也有局限，忽略原始分数差距，若两个通道系统性偏差一致，融合仍会放大偏差。故项目还保护明确的计划字段，限制到数据库真实允许的知识。普通检索参数默认如下（部署可通过 app config 覆盖）。

| 参数 | 默认 | 含义 |
| --- | ---: | --- |
| keyword_limit | 4 | 完整问题及扩展词数 |
| bm25_limit / vector_limit | 20 / 20 | 每通道候选上限 |
| vector_threshold | 0.6 | 语义相似度门槛 |
| fusion_limit / rerank_limit | 15 / 15 | 融合和重排规模 |
| column_limit / metric_limit / value_limit | 15 / 8 / 12 | 输出知识上限 |
| rrf_k | 60 | 排名衰减平滑系数 |
| timeout / rerank_timeout | 5s / 2s | 检索、额外重排边界 |
| enable_rule_rerank / enable_reranker | True / False | 规则重排默认开启，外部模型重排默认关闭 |

外部 cross-encoder 类 reranker 从原理上联合编码 query-document，可以比独立编码向量提供更精细的相关性判断，代价是每个候选需额外模型计算。当前项目留有服务接入能力，默认实际使用规则重排，不能把全部线上请求描述为必经学习型 reranker。重排候选有限，服务失败仍保存原融合结果。

## 11.5 Schema Linking、关系补全与 Token 控制

[merge_retrieved_info.py:27](app/agent/nodes/merge_retrieved_info.py#L27) 将列、指标和取值召回合并，查主数据补回表信息、指标依赖字段、关联键。列是检索最小单位，生成 SQL 需要能执行的表结构和关系，不能把孤立的列名列表直接作为完整 Schema。

举例，「各品类已送达商品销售额」需要从 products.category_en 经 order_items.product_id 关联商品，再通过 orders.order_id 找订单和状态。仅召回 category_en 和 price 仍缺 JOIN 键及 delivered 条件；商品级价格直接属于商品明细，按类别聚合需要商品级归属，不能使用整笔订单金额重复分配给每个类别。

[filter_table.py](app/agent/nodes/filter_table.py)、[filter_metric.py](app/agent/nodes/filter_metric.py) 通过 LLM 并行筛选候选，减少无关信息；保留业务计划中特定要求的指标，避免模型把用户明示的指标筛掉。[add_extra_context.py](app/agent/nodes/add_extra_context.py) 补充日期和数据库环境。[context_budget.py:230 sql_prompt_context](app/agent/context_budget.py#L230) 做最终 Prompt 装配，明确所需字段、JOIN 关系、标准指标语义、错误修复上下文与可选 SQL 案例。计划-required 与业务约束优先，示例和低优先级描述在预算紧张时压缩。

这里的 Schema Linking 是规则（关联字段、指标依赖、计划指定）加检索/模型筛选。还没有通用跨数据库的任意外键图最短路推断和复杂函数依赖推理。扩展新数仓应维护数据关系、粒度、指标契约，以及独立评测集。

## 11.6 动态引擎在 LangGraph 的路径

```mermaid
flowchart TD
  A[QueryService.explore 已完成计划和范围检查] --> B[extract_keywords]
  B --> C{choose_recall}
  C -->|legacy| D[recall_column / recall_metric / recall_value]
  C -->|hybrid / reranked / cases| E[hybrid_recall]
  D --> F[merge_retrieved_info]
  E --> F
  F --> G[filter_table]
  F --> H[filter_metric]
  G --> I[add_extra_context]
  H --> I
  I --> J[recall_sql_cases]
  J --> K[generate_sql]
  K --> L[validate_sql]
  L -->|通过| M[run_sql]
  L -->|允许刷新| N[refresh_sql_context]
  L -->|允许修复| O[correct_sql]
  M -->|执行失败且允许修复| N
  M -->|执行失败且只需修改 SQL| O
  N --> O
  O --> L
  M -->|成功| P[结果返回外层工具和会话]
```

[graph.py](app/agent/graph.py) 定义拓扑和条件边，[query_service.py:98 explore](app/services/query_service.py#L98) 将结构化计划、重写后的问句、Runtime 仓储和 scoped warehouse 传入图。不同模式通过 state 的 retrieval_mode 选择。legacy 的字段、值和指标三个节点并行，hybrid 的统一 retriever 自己执行并行搜索。表和指标过滤为另一处并行汇合。validate/run 中超过预算或不可修复时抛出分类异常，外层结束任务并保护成功状态。不是任何错误都自动进入无限回路。

实现依据 [generate_sql.py](app/agent/nodes/generate_sql.py) 的 generate_sql：调用 sql_prompt_context 组装消息、invoke_model 调 LLM、StrOutputParser 取得文本 SQL。节点只写候选 SQL 与注入案例 trace；不能因为模型输出了貌似正确的字符串就立即执行。

动态引擎能力受 [scoped_olist_query.py](app/repositories/mysql/dw/scoped_olist_query.py) 限制。对已确认日期、地域、状态、分组、排序和 Top-K 等做 scope rewrite 或验证。一些维度和筛选组合可能不支持，路由事先检查并明确提示。动态比较并未等同于结构化双期比较能力，详见第13章。

---

# 12. SQL 经验知识库：把验证过的 SQL 用于 Few-shot

## 12.1 为什么“运行成功”与“业务正确”有区别

SQL 可以通过 MySQL 解析并返回一百行，同时由于 JOIN 扇出、漏掉 delivered 条件、将品类订单平均评价重复加权而给出错误结果。如果把每条执行成功的 SQL 自动存入经验库，后续相似问题可能反复复制原错误。该项目使用明确审核证据及生命周期，限制可用于生成的示例范围。

Few-shot 指在提示中展示少量任务示例，引导模型采用相似输入输出模式。示例能帮助模型理解难以仅靠自然语言说明的聚合与连接方式，但并不替代当前问题计划，也不构成可执行 SQL 的许可。

## 12.2 元数据和审核模型

[sql_cases.py:49 CaseDraft](app/agent/sql_cases.py#L49) 定义问句、候选 SQL、业务说明、context、family 和 split。[CaseEvidence:60](app/agent/sql_cases.py#L60) 定义审核证据，必须满足人工审核或独立核对的要求，单纯执行成功、EXPLAIN 通过不构成充分证据。独立对账证据提供 expected 和 observed 并确认一致。

[sql_case_repository.py:72 SQLCaseRepository](app/repositories/mysql/meta/sql_case_repository.py#L72) 持久化 agent_sql_case（当前记录）及 agent_sql_case_revision（历史版本）。创建为 draft，修改时增加版本并使旧验证失效；verify 检查当前状态、证据、案例隔离和 SQL 静态校验；reject/invalidate 将案例移出可召回集合。list_verified 要求训练 split、verified 状态、审核信息、证据以及当前 fingerprint 一致。

[sql_cases.py:203 schema_metric_fingerprint](app/agent/sql_cases.py#L203) 基于数据库定义、键关系、视图、指标配置、编译器、Scope Guard 及治理/执行代码等哈希形成指纹。这样规则或 Schema 变动会使旧经验不能直接继续注入。它不对数仓每行数据计算哈希，同一 schema 下业务事实变化仍须明确记录数据快照或重新对账。

[sql_cases.py:271 validate_case_sql](app/agent/sql_cases.py#L271) 对审核 SQL 应用只读、AST、安全、范围及字段规则，不接受任意提示或注释借道。SQL 经验与普通生成 SQL 使用同一治理原则。

```mermaid
stateDiagram-v2
  [*] --> draft
  draft --> verified: 证据和校验满足
  draft --> rejected: 拒绝
  verified --> invalidated: 失效
  verified --> draft: 修改新版本
  invalidated --> draft: 修改后重新验证
```

这张图表达业务生命周期，具体每一条操作允许的来源状态以 Repository 的校验为准。

## 12.3 案例隔离、检索和注入

训练样例与评测题目高度相似会造成评估泄漏。例如将测试问句及正确 SQL 存入知识库，测得的精度无法代表新问题泛化。

[sql_cases.py:130 normalize_question](app/agent/sql_cases.py#L130) 做 Unicode NFKC、大小写、字符和客套语归一化；根据 family、标准化问题和一定长度下的 SequenceMatcher 相似度（0.92）判断近重复。[149 _evaluation_records](app/agent/sql_cases.py#L149) 读取项目内固定的多轮及检索评测文件，[177 assert_case_fixture_isolation](app/agent/sql_cases.py#L177) 反向检查训练案例与 fixture 的分隔。它不是完备的语义去重分类器，严重改写问题可能漏过，新增业务族或外部测试集需要加入隔离流程。

[sql_cases.py:321 SQLCaseRetriever.search](app/agent/sql_cases.py#L321) 并行搜索 ES BM25 与 Qdrant 向量，按 case_id/revision/fingerprint 融合 RRF。向量和索引结果要再次通过 MySQL 权威记录检查状态、版本、分区、证据及 fingerprint，过期索引命中不会直接注入。两侧索引不可用时有小规模 lexical fallback；索引写入通过显式 index_verified（同文件约435行）管理，不代表审核成功就已经同步所有索引。

[recall_sql_cases.py:16](app/agent/nodes/recall_sql_cases.py#L16) 仅在 cases 模式启用，复用本轮 embedding，扩大少量前置候选，再按请求指标、维度和案例适用范围过滤，最多注入3个，案例预算约1500 Tokens。sql_prompt_context 把这些示例放到受限数据块中。

## 12.4 独立验证与人工维护

[app/scripts/manage_sql_cases.py](app/scripts/manage_sql_cases.py) 提供管理与索引入口。[seed_verified_olist_cases.py](app/scripts/seed_verified_olist_cases.py) 包含实际案例定义及独立 SQL 核验示例，如不同支付方式单笔最大支付额、按品类最大商品重量。候选和参考使用不同表达式/关联路径，经 Scope Guard 执行，规范化非空结果后比对排序和 hash，成立才能记录验证证据。不能用候选 SQL 本身作为 oracle。

历史报告记录曾验证案例和真实探针查询。当前 HEAD 的 SQL 治理/代码改动影响 fingerprint，案例是否仍有资格注入取决于实际存储、审核、重建及指纹，不能只根据旧评测宣称当前库仍有同样数量有效案例。

设计推断：保守的案例资格要求降低污染和复用错误的概率，适合可审计数据系统；代价是案例生产速度较慢、复核有成本，模拟语义等价仍有人工判断空间。未来可以把反馈审核生成案例草稿，再独立核验和审批。目前已实现反馈模块，但没有自动训练、自动审核或自动案例转化流程。

---

# 13. SQL 可靠性、安全治理与自修复

## 13.1 防线与数据流

项目最新已落地共享 SQL 治理服务 [sql_execution_service.py](app/services/sql_execution_service.py) 与规则 [sql_governance.py](app/agent/sql_governance.py)。两个引擎都预检 SQL，但输入和范围控制不同。

```mermaid
flowchart LR
  A[结构化 QueryContext] --> B[SQLAlchemy 编译]
  B --> C[静态治理]
  C --> D[EXPLAIN 与成本]
  E[RAG 生成文本 SQL] --> F[Scope Guard 解析、范围与粒度]
  F --> G[Repository EXPLAIN]
  G --> H[共享静态检查和成本]
  D --> I[只读执行与行数限制]
  H --> I
  I --> J[正常结果或分类错误]
  J --> K[外层会话保存有效结果]
  J --> L[仅 RAG 可修复错误]
  L --> M[可选补检索 + SQL 修正]
  M --> F
```

注意实际顺序：SqlExecutionService.validate_rag_explain 先 repository.validate（含 scoped SQL rewrite 与 EXPLAIN），再 static_validate 候选并 check_cost。结构化路径 static_validate 先于 EXPLAIN。治理是在现有范围仓储上复用，而非让两类 SQL 完全相同的检查顺序。后续可将最终实际执行 AST 也统一先检查再 EXPLAIN，让证明对象和实际执行对象保持一致。

输入标准查询已编译的 SQL 为 SQLAlchemy statement，治理通过 literal_binds 展开以解析；真正运行原 statement 及参数。RAG 输入模型文本，不直接信任它，Scope Guard 解析改写后仓储缓存 validated_sql；run 时若候选变动需重新校验。执行使用守卫得到的 SQL，而非任意跳过范围控制的原模型输入。

## 13.2 SQL AST 原理和静态校验

AST（abstract syntax tree）把字符串按 SQL 语法形成语义结构。例如 SELECT SUM(i.price) FROM order_items i JOIN orders o ON i.order_id=o.order_id WHERE o.order_status='delivered'，可得到 Select 节点、Sum 函数节点、Table/Join、Column、Where 等。相比正则搜索 DROP 等关键字，AST 能理解实际操作类型、表别名和子查询结构。项目使用 SQLGlot 的 MySQL 方言解析及 qualify 校验作用域字段，正则仍用于少量格式和拒绝危险标记的辅助判断。

[sql_governance.py:700 validate_sql_static](app/agent/sql_governance.py#L700)、[457 _check_ast](app/agent/sql_governance.py#L457) 检查 SQL 文本长度、单条只读查询、允许表和函数、JOIN、显式投影等，并依据 Schema/视图定义解析或限定列名。结构化编译器已知可能生成的内部字段、CTE/子查询形状由治理分支处理；RAG 的可用形状更受限。普通 DDL、DML、越权表、系统库、任意危险函数、无界资源消耗形态不能通过常规执行入口。

[scoped_olist_query.py:534 ScopedOlistRepository.validate](app/repositories/mysql/dw/scoped_olist_query.py#L534) 执行 scope_query 并检查用户时间、订单状态、州、分组、排序和粒度一致性，使用 guard SQL 做 EXPLAIN。[548 run](app/repositories/mysql/dw/scoped_olist_query.py#L548) 只在校验缓存与当前候选一致时执行，否则触发验证。

SQL 文本安全、业务安全和访问授权分别限制不同风险：

- AST 识别操作结构并禁止不允许的 SQL。
- Scope Guard 约束用户请求的实际范围、JOIN 关系与聚合粒度。
- 数仓运行账号具有 SELECT 权限，元数据库单独授权写入业务状态。数据库权限即使在应用缺陷下仍是重要最后防线。
- owner 校验保证用户不能通过历史结果接口读到另一个浏览器会话的记录。

Prompt 中要求只读是软约束，LLM 可能被恶意输入诱导。真正执行前仍应用上述确定性检查。

## 13.3 多表 JOIN 与指标契约检查

若订单有3商品及2支付记录，直接两条 1:N 关系相连会形成6行。SQL 分组后 SUM(price) 或 SUM(payment_value) 已失去原行粒度。当前编译器通过切片聚合和 order_financials 视图避免此类扇出；动态 SQL 则通过 Scope Guard 的 aliases/grain 检查限制危险聚合、缺少合法关联和不正确分组。

[sql_governance.py:653 _validate_metric_contract](app/agent/sql_governance.py#L653) 在已知 plan 下检查若干标准指标投影别名和聚合字段的组合，例如销量、运费、订单数、配送与评价。它基于 AST 和表达式规则判断已有计划的核心口径。静态检查目前有边界：

1. 一些指标如 AOV、payment_orders 的完整代数口径尚未同等覆盖。
2. 合法字段和 SUM 表达式不意味着所有额外 WHERE、分母、状态及 NULL 处理均正确。
3.  group_by 所需的维度得到检查，额外维度、任意常量表达式和输出列契约还需进一步严格建模。
4. 订单级 COUNT 在多条商品或支付关联中的重复风险需要结合 COUNT DISTINCT 或预聚合识别。规则无法证明任意复杂动态 SQL 的业务语义等价。

这些是源码层发现的校验覆盖边界，需要针对性回归验证，未在此次文档工作中构造或运行绕过用例。面试时可以准确阐述多层治理和治理边界，避免承诺“所有 SQL 结果一定正确”。

更严谨的下一步是把标准指标目录扩展为可计算的语义契约，包括 source grain、过滤、分母、distinct key、join cardinality、可加性，结合实际 plan 生成期望谓词/分组并对最终 AST 核验，辅以独立 SQL 对账。

## 13.4 EXPLAIN 与执行资源限制

MySQL 优化器根据统计信息选 JOIN 顺序、索引、扫描方式，EXPLAIN 返回预估计划。项目 [dw_mysql_repository.py:48 validate](app/repositories/mysql/dw/dw_mysql_repository.py#L48) 采用普通 EXPLAIN，受客户端超时限制；[sql_governance.py:752 explain_estimate_from_rows](app/agent/sql_governance.py#L752) 解析估算行数、访问类型等，[cost_failure](app/agent/sql_governance.py) 根据配置拒绝预估扫描过大的语句。

默认资源参数来自 [app/conf/app_config.py:116 SqlGovernanceConfig](app/conf/app_config.py#L116)。

| 限制 | 默认值 | 技术作用 |
| --- | ---: | --- |
| SQL 字符限制 | 20000 | 限定输入规模 |
| 表数 | 7 | 避免无界多表关联 |
| 预估扫描行数 | 500万 | 拦截明显过高的预估成本 |
| 结果行数 | 200 | 控制响应、状态和后处理规模 |
| EXPLAIN | 5秒 | 预检耗时控制 |
| execution | 12秒 | 执行超时控制，客户端有额外缓冲 |
| SQL 修复次数 | 1 | 限制模型循环 |
| 修复 elapsed budget | 30秒 | 修复开始时检查总时长 |

SQL 执行路径还使用 MySQL 最大执行时间相关 hint，实际 SQL 和客户端的超时共同控制资源。默认 hint 时间为12000ms，调整配置时需确保二者同步。enabled 配置字段存在，不能据此推断现有代码直接支持关闭共享治理，检查实际调用路径。

EXPLAIN 是预估，受统计信息陈旧、过滤关联性、数据倾斜影响。当前成本估计主要对 EXPLAIN 记录的 rows 求和，并没有精确模拟嵌套循环总工作量，普通 EXPLAIN 通常不提供 JSON query_cost；缺失估算也不是一律拒绝。因此 LIMIT 200 和成本门槛都不能单独保证不会有大扫描，需要数据库执行超时、连接池和读权限配合。未来可结合 MySQL EXPLAIN FORMAT=JSON、成本和索引统计、慢查询日志及受控的针对性压测改进。

## 13.5 错误分类与有界修复

[sql_governance.py:32-123](app/agent/sql_governance.py#L32) 定义 SqlCategory、SqlStage、SqlFailure、SqlValidationResult、SqlRepairState 等 Pydantic 契约，保存 code、阶段、原因和修复情况。[331 classify_exception](app/agent/sql_governance.py#L331) 根据数据库错误代码和异常类型分类。

| 错误 | 示例 MySQL Code | 处理依据 |
| --- | --- | --- |
| syntax | 1064、1066 | RAG 可最小修改 SQL 语法 |
| schema | 1052、1054、1146 | 重新检索字段/表后修正 |
| grain | 1055、1140 | 补充粒度、分组知识后修正 |
| join | 关联关系不合法 | 根据已定义的主外键关系修复，不能新增任意 JOIN |
| metric | 指标表达式、列或聚合不符合契约 | 补充指标口径，保持原指标与统计粒度 |
| plan | 业务范围校验失败等 | 补齐口径、限制范围，仍需计划一致 |
| performance | EXPLAIN 超过预估扫描量限制 | 在修复预算内仅允许保持语义的 SQL 优化 |
| permission | 1044、1045、1142、1227 | 停止，不让模型绕过权限 |
| connection | 1040、1042、2002、2003、2006、2013 | 只读操作允许有限基础设施重试 |
| resource | 1205、1213、1317、3024 等 | 终止该次任务或分类返回，不能擅改指标数据范围 |
| security/unknown/execution | 危险 AST、未分类或普通执行异常 | 默认保守处理，不开放任意修复 |

实际修复入口 [nodes/validate_sql.py:32](app/agent/nodes/validate_sql.py#L32)、[nodes/run_sql.py:25](app/agent/nodes/run_sql.py#L25) 共享 SqlRepairState，当失败类型允许并且超时预算和重复检测通过时写 error/sql_refresh_needed。graph 的 next_sql_step 和 next_after_run 基于这些状态路由。状态表明校验失败和实际执行失败均可进入受控修复。预算超过或错误不可修复即抛出治理异常。

[correct_sql.py:23 refresh_sql_context](app/agent/nodes/correct_sql.py#L23) 使用原问题及分类错误补充检索，限制12秒，合并旧/新表字段和指标并过滤不允许表。检索失败保留已有上下文，随后 [correct_sql](app/agent/nodes/correct_sql.py) 用原问题、查询计划、候选 SQL、完整错误和元数据调用模型做最小修复。只改 SQL，不改 QueryContext。修复继续进入 validate_sql 完整验证。

SqlRepairState.begin 记录重复 SQL、重复错误、SQL 修复总数和分类型刷新预算。刷新最多一次相应 schema/metric 信息，修复全局默认一次，30秒为开始检查的 elapsed budget，不是整个链路的硬计时器。模型调用、工具及外层 turn timeout 仍有自己的时限。

[sql_execution_service.py:87 execute_read_only](app/services/sql_execution_service.py#L87) 对 DBAPI connection 类型异常尝试 rollback，然后用同一 operation 再执行一次。它是连接异常处理，SQL 字符串不被模型重写；当前仍使用原 Session，不能保证新物理连接一定成功。权限、业务语义、资源和安全错误不走这条连接重试路径。

## 13.6 降级、状态与诊断

结构化编译器的输出异常通常不是让 LLM 重新猜一次 SQL 可以解决的问题。外层保留确定性的错误分类，按 outcome 返回消息；没有将安全失败无条件切换到 RAG 的通道。路由能力不支持也应说明原因。已确认用户条件不能通过自动缩短范围、清除地区、忽略排名等方式绕过错误，日期数据交集经过显式覆盖机制表达。

[conversation_graph.py:439 governance_error_outcome](app/agent/conversation_graph.py#L439)、[502 query_error](app/agent/conversation_graph.py#L502) 将错误转换为会话可持久化状态；保存 sql_trace、retrieval_trace、governance 等诊断，外层 finish 不覆盖最后成功指针。这样用户可以在失败后修正问题并继续此前有效任务。

独立的语义/对账测试与治理协同。治理负责尽量阻止危险和不符合已知规则的语句，真实 MySQL reference SQL 负责核对业务数字。这两类验证的目标不同。不要将所有“SQL执行成功”统计直接解读为所有业务结果正确。

---

# 14. FastAPI、异步编程、SSE 和前端交互

## 14.1 请求、依赖和资源生命周期

[main.py](main.py) 注册查询、会话和导出 API，设置请求中间件及 lifespan。[app/api/lifespan.py](app/api/lifespan.py) 初始化 MySQL、ES、Qdrant、Embedding 客户端及必要的 Meta 表，退出时关闭资源。[app/api/dependencies.py](app/api/dependencies.py) 使用 FastAPI Depends 注入数仓 AsyncSession 和 QueryService。数据库连接池、HTTP 客户端等长生命周期资源可复用，每次请求的仓储依赖单独组织。

Python async/await 的基础是协程挂起与事件循环。网络和数据库等待期间，协程暂时让出执行权，event loop 可以调度其他请求，避免一个 DeepSeek 请求占住整个进程。异步不能让复杂 CPU 计算自动并行；SQLAlchemy AsyncSession 是有事务状态的对象，不能将一份 Session 无约束地交给多个并行任务。

[mysql_client_manager.py](app/clients/mysql_client_manager.py) 配置 async engine 与 session_factory，[es_client_manager.py](app/clients/es_client_manager.py)、[qdrant_client_manager.py](app/clients/qdrant_client_manager.py)、[embedding_client_manager.py](app/clients/embedding_client_manager.py) 封装客户端生命周期。连接池允许请求复用连接，降低建立 TCP/TLS 和数据库认证开销，也要关注容量、空闲连接、回收及请求竞争。

当前本地前后端通过 Vite 代理 /api 到 Uvicorn。Swagger API 文档位于 FastAPI /docs；直接访问 8001 的 / 返回404是没有注册该路由的正常结果。运行服务配置取环境变量与 conf/app_config.yaml，密钥应来自环境文件，本文省略具体值。

## 14.2 SSE 为什么适合多阶段问数

[conversation_router.py:109 submit_turn](app/api/routers/conversation_router.py#L109) 接收 POST query、client_request_id、expected_revision，HTTP 级先完成 owner、claim 校验。后续 StreamingResponse 采用 text/event-stream。sse 函数把 JSON 序列化成 data 行并以两个换行结尾。

示意事件：

```text
data: {"type":"progress","step":"识别对话意图","status":"running"}

data: {"type":"progress","step":"识别对话意图","status":"success"}

data: {"type":"turn_result","turn_id":"…","revision":8,"outcome":{…}}

```

这是“阶段执行进度流 + 持久化后的最终结果”，LLM token 本身不是逐字符持续输出到页面。LangGraph astream 使用 values 和 custom 两种模式。values 保存节点状态中的 outcome、delta、preference_change 和 route，custom 透传 progress。完整成功/失败状态由 repository.finish 提交后返回 turn_result；这样客户端观察到的最终 revision 是已经持久化的版本。

同一接口回放幂等请求时复用 claimed.outcome，直接产生最终事件。claim 的 HTTP 404/409 在流打开前返回；已经开始流后若 finish 因租约冲突失败，发送 error 事件并结束，不能再通过 HTTP 状态码替换已发送的200。

[submit_turn](app/api/routers/conversation_router.py#L109) 用 asyncio.timeout(90) 控制整个图，给两分钟租约留出结束余量。收到客户端断开取消时，asyncio.shield 尝试写 interrupted；进程崩溃或取消清理失败则由租约处理。断开并不等同于数据库立刻停止计算，仍依赖 driver、执行时限和数据库资源治理。

SSE 相比一次性 JSON 可以让用户看见阶段耗时与失败节点。WebSocket 支持双向长期连接，但当前问题是客户端提交一个问题、服务器连续推送事件，POST + fetch 读取流更加直接。浏览器原生 EventSource 主要是 GET；当前前端使用 fetch POST。没有实现 Last-Event-ID 日志重放与断点续流，页面恢复通过权威历史接口。

## 14.3 React 前端的会话状态

[frontend/src/App.tsx](frontend/src/App.tsx) 组织左侧会话列表、消息区域、状态和输入框。核心业务逻辑集中在 [useConversationWorkspace.ts](frontend/src/lib/useConversationWorkspace.ts)：

- activeId、views（每会话状态）和 streams（每会话 AbortController）独立管理。localStorage 只记选中的会话 ID，实际对话从后端加载。
- select/restoreList/restoreHistory（约107、114、139行）查询列表与具体会话，刷新后恢复消息、版本和结果。
- newConversation（约168行）创建空白编辑视图，用户首次提交时建立服务端会话。submit（约174行）创建 UUID 作为 client_request_id 并带上当前 revision，加入用户消息和动态进度。
- 流事件更新捕获的 conversationId 所对应 view，即使用户切换侧栏，后台另一会话的返回也不会写进当前会话。
- 同一会话请求在运行时避免重复提交，并由后端 active_id 和 revision 提供跨标签页、跨进程的真正互斥。
- 收到409时重新加载最新会话；流缺少终止事件或发生网络错误，显示失败并尝试恢复状态。stop 中止本地对应 fetch stream。

[agentApi.ts:24](frontend/src/lib/agentApi.ts#L24) 是请求入口，credentials include 保持 owner Cookie。[75 streamTurn](frontend/src/lib/agentApi.ts#L75)、[83 streamEvents](frontend/src/lib/agentApi.ts#L83) 接入 fetch 响应，利用 ReadableStream reader、TextDecoder 的 streaming 解码和缓冲按两个换行解析事件。TCP 分包可以切断任意 JSON 或中文 UTF8 字符。先增量解码再拼完整帧避免半个字符或半个 JSON 直接 parse。

[MessageBubble.tsx](frontend/src/components/MessageBubble.tsx) 将 outcome 的消息、指标时间维度标签、状态和结果组件组织在同一回复。requested 和 effective 时间分别呈现；ResultTable 对不同数据行形态进行规范化；TrendChart SVG 根据已具备的 chart spec 绘折线/柱状图；Composer 提供提交和停止输入。前端使用 TypeScript 类型定义 [frontend/src/types/agent.ts](frontend/src/types/agent.ts)，与后端数据约定共同保障 UI 可处理各种状态。

当前结果展示受后端行数上限约束，表格没有无限结果分页或虚拟化。图表是有限图形样式，复杂仪表盘并非项目核心能力。

## 14.4 一次请求的异步时序

```mermaid
sequenceDiagram
  participant U as 用户/React
  participant API as FastAPI
  participant M as Meta MySQL
  participant G as Conversation Graph
  participant S as Tool/SQL Engine
  participant W as Olist MySQL
  U->>API: POST turn (revision, request UUID)
  API->>M: claim 短事务
  M-->>API: turn_id、旧计划、版本
  API-->>U: SSE progress
  API->>G: astream values/custom
  G->>G: ContextManager + 意图识别 + 路由
  G->>S: checked plan / history / knowledge
  opt 本轮需要数仓数据
    S->>W: EXPLAIN、SELECT
    W-->>S: rows
  end
  S-->>G: outcome
  G-->>API: values outcome
  API->>M: finish 校验 active_id 并提交
  M-->>API: 新 revision
  API-->>U: turn_result
```

---

# 15. 反馈、诊断、评测与工程质量保障

## 15.1 用户反馈系统已经具备的能力

当前工作区包含最新反馈实现。核心目的是将用户对一轮回复的评价关联到准确的 turn、结果、查询计划、SQL、路由和运行诊断，便于定位错误、人工审核、形成回归材料。

[feedback.py:17-121](app/agent/feedback.py#L17) 定义 FeedbackSubmission 与 FeedbackReview。提交包含 rating（correct/incorrect/unsure）、reason 列表、comment、可选 expected_result 与 suggested_sql；incorrect 需要原因/说明等有效反馈。参数上限包括评论2000字符、原因最多10项、预期结果200行/50KB、suggested_sql 12000字符。建议 SQL 作为文本证据保存，绝不会因为用户提交了它而自动执行。

[feedback.py:167 build_feedback_snapshot](app/agent/feedback.py#L167) 从原 completed turn 构建快照，包括问题、上下文、路由、引擎、SQL、错误、治理、检索和案例注入 trace、工具调用、日期覆盖范围、结果 ID、行数、截断及结果 hash。原始查询结果仍由轮次记录保存，快照不重复保存大批量原始行。版本标识在反馈提交时生成，因此不保证等于原查询执行的代码版本，之后宜把 execution manifest 直接保存于每轮 outcome。

[feedback_service.py:24 FeedbackService.submit](app/services/feedback_service.py#L24) 先校验所属会话和 completed turn，再生成 snapshot 和候选错误分类，然后调用 FeedbackRepository。suggest_categories 是诊断线索，例如发生条件不一致或 SQL 治理失败，仍需人工证据验证。

[feedback_repository.py:28](app/repositories/mysql/meta/feedback_repository.py#L28) 定义表 agent_feedback，并设置 owner + turn_id 唯一约束。同一轮次同一用户只有一条反馈记录。

[128 upsert](app/repositories/mysql/meta/feedback_repository.py#L128) 在事务内加行锁。首次创建保存当前反馈与快照；同一 client_request_id 回放返回原结果；未审核 NEW 状态可修改，revision 增加；已进入审核的状态不再由普通提交覆盖。当前同 request ID 的不同 payload 不做完整差异冲突确认，且首次并发插入主要依赖唯一约束，缺少显式 IntegrityError 恢复，这是可补强的幂等边界。

[243 review](app/repositories/mysql/meta/feedback_repository.py#L243) 锁定反馈、校验可选 expected_revision、审核状态转换，保存处理人、根因、证据和 resolution。生命周期包括 NEW、TRIAGED、VERIFIED、REJECTED、DUPLICATE、FIXED；incorrect 的 verified 需要根因和证据，fixed 需要可追溯的 eval_case_id 或 sql_case_id。重复反馈通过 duplicate_of 表示。

```mermaid
flowchart TD
  A[用户评价一轮已完成回复] --> B[owner + turn 校验]
  B --> C[保存诊断快照和反馈]
  C --> D[NEW]
  D --> E[TRIAGED]
  D --> F[VERIFIED]
  E --> F
  D --> G[REJECTED / DUPLICATE]
  E --> G
  F --> H[FIXED: 关联 eval 或 SQL case]
```

[conversation_router.py:246,272](app/api/routers/conversation_router.py#L246) 提供 POST/GET /api/conversations/{conversation_id}/turns/{turn_id}/feedback，归属不符404，反馈冲突409。as_user_dict 过滤内部诊断数据。[review_feedback.py](app/scripts/review_feedback.py) 是列出、查看、审核反馈的本地 CLI，没有对外管理员 HTTP 接口。

前端 MessageBubble 目前实现正确/错误按钮、原因和说明提交，通过 agentApi 与 workspace 将 convId/turnId 传递到反馈端点。模型还支持 unsure、expected_result、suggested_sql，当前 UI 没有提供全部输入能力，也未通过 GET 自动恢复刷新后的评价按钮状态。

## 15.2 如何利用反馈改进系统

一种与现有工具匹配的可执行流程如下（需要人工或工程流程协调，以下完整闭环是建议）：

1. 用户标为错误，从 snapshot 定位实际 route/context、SQL 和参考结果。
2. 初步审查错误属于知识、意图、粒度、引擎、窗口、数据或基础设施。
3. 使用独立参考 SQL 或明确业务规则复现，核验错误根因，并提交 VERIFIED 证据。
4. 将脱敏问句和预期条件加入独立 fixture，记录 source_feedback_id；若适合作为 SQL 经验，则另外创建 draft、独立验证、审核并索引。
5. 回归测试通过后，记录修复 commit、评测用例或案例 ID，标记 FIXED。

当前代码已实现反馈提交、快照、人工审核与引用字段，以及评测对 source_feedback_id 的可选记录。尚未自动生成测试 fixture、自动写入案例、自动训练模型、核实所有 ID 链接是否对应真实回归结果，更没有线上自动学习闭环。面试时可描述“具备反馈审计和回归关联能力”。

## 15.3 运行日志与可观测性

[app/core/context.py](app/core/context.py) 通过 ContextVar 保存 request_id，[main.py](main.py) 中间件为请求设置上下文，[app/core/log.py](app/core/log.py) 使用 Loguru 增加 request id、module、function、line 等信息。ContextVar 与普通线程全局变量不同，它适应异步任务上下文隔离。同一个事件循环上多个请求的日志不会仅因共享线程而覆盖请求标识。

诊断链路包含：

| 记录 | 产生位置或对象 | 用途 |
| --- | --- | --- |
| trace_id | HTTP 请求上下文 → outcome | 查一轮请求的日志 |
| context trace/budget | ContextManager 与 context_budget | 选取什么上下文、预算及压缩效果 |
| route | RouteDecision | 判断采用哪个目标引擎/工具及原因 |
| tool_trace | ToolExecutor | 工具调用、耗时、预算、异常 |
| retrieval_trace/case_trace | HybridRetriever、SQL case | 召回候选、降级、最终示例 |
| sql / sql_trace / governance | SQL 编译、校验、执行 | 候选/守卫 SQL、分类、成本和错误修复 |
| outcome/result_id/revision | Repository.finish | 最终状态、准确的历史结果及版本 |
| feedback snapshot | FeedbackService | 用户评价时保存的诊断证据 |

日志包含用户问题、业务 SQL 和错误细节。生产部署需脱敏、限制管理员访问、日志轮转和保留期治理。当前是日志与结构化 trace，不等于已经部署 OpenTelemetry 全链路 tracing、Prometheus/Grafana 或分布式监控平台。查询结果和完整原始对话也不应无条件提供给第三方监控。

---

# 16. 测试、真实评测与结果解释

## 16.1 为什么分层测试

算法单元测试验证确定性函数，仓储/HTTP 测试验证事务与入口，live 测试才验证真实 DeepSeek、Olist 数据库以及外部检索基础设施的协作。Mock Resolver/本地 SQLite 可快速穷举状态转换，但真实模型的不稳定和 MySQL 方言需要独立 E2E 测试。

源码测试索引（以 tests 下现有文件为准）：

| 测试 | 主要目标 |
| --- | --- |
| test_olist_dataset / test_olist_live | schema 导入、真实数据和实测入口 |
| test_conversation_intents / test_conversation_plans | QueryDelta、计划合并、时间覆盖、条件与路由 |
| test_context_manager / test_context_budget | 两阶段上下文、预算、摘要、保留必需字段 |
| test_context_memory_store / test_history_retrieval / test_context_http | 记忆投影、历史召回、偏好和隔离 |
| test_conversation_list / test_query_router | 会话 API、路由、版本、恢复 |
| test_ranked_query / test_scoped_olist_query | Top-K、JOIN、范围与动态 SQL 的边界 |
| test_sql_governance / test_sql_execution_flow | AST、白名单、粒度、成本、异常分类与修复 |
| test_hybrid_retrieval / test_hybrid_indexes / test_rag_integration | RRF、检索、索引与 RAG 图 |
| test_sql_cases | 案例证据、生命周期、隔离、指纹和检索资格 |
| test_business_tools / test_tool_executor / test_tool_analytics / test_tool_export | 工具契约、预算、DAG、确定性计算和导出 |
| test_feedback / test_feedback_evaluation | 反馈归属、状态转换、评测清单和比较 |

## 16.2 自动化多轮问数测试框架

[tests/evaluations/olist_multiturn.yaml](tests/evaluations/olist_multiturn.yaml) 按组定义问题及预期状态、路由、条件、结果和参考 SQL oracle 等。组间独立会话，组内连续执行，关键组可重复。包含指标切换、时间粒度、筛选、复合意图、闲聊、待澄清、SQL 引擎、长对话、会话恢复、历史结果、数据覆盖、安全等任务。

[run_olist.py](tests/evaluations/run_olist.py) 使用真实应用 ASGITransport 和 lifespan，直接以应用 HTTP 协议调用会话端点，依旧使用实际 resolver/LLM、SQL 数据仓库；包装 resolver 记录 delta/intent，通过实际 SQLAlchemy before_cursor_execute event 统计 SQL/EXPLAIN，捕获 SSE、延迟和使用量。ASGITransport 无需外部端口，适合自动化，但不能覆盖实际反向代理、浏览器网络与协议层问题，前端交互还需浏览器验证。

[olist_reference.py](tests/evaluations/olist_reference.py) 为独立参考查询，使用原始业务表及独立 CTE 聚合，按请求条件计算对应结果。测试应将被测输出与参考 SQL 核算出的数据比较，而不是执行被测 SQL 两遍验证一致。如果编译器与参考共用同一有 bug 的构造逻辑，会形成共同错误，故保持独立。

单轮分类 PASS/FAIL/UNSUPPORTED/BLOCKED：

- PASS 表示匹配该用例定义的预期检查。
- FAIL 表示存在明确未通过的检查，例如错误继承时间、实际排名错误、业务数值不一致。
- UNSUPPORTED 表示被测版本明确尚不支持对应能力。
- BLOCKED 表示环境、数据/服务依赖或测试前置问题使效果无法测量。

[run_olist.py:573-713 save](tests/evaluations/run_olist.py#L573) 生成汇总结果。准确率根据实际具有对应标注和可计算结果的用例作为分母。例如路由/工具准确率与 SQL oracle 准确率分别统计，各自分母不同，不能简单等同总体通过率。sql_execution_success 统计 SQL 任务是否正常或合法空结果；这是执行成功维度。self_repair 成功需结合修复 trace/SSE 及用例 PASS，未发生修复的正常任务不应混入修复成功率的分母。

多轮会话整体成功率以组/重复轮次为单位，当该组所有需评测的轮次都满足规则，才能算完整成功。P95 使用延迟样本排序后的分位数，平均 Tokens 使用 provider 返回的可测量 usage，未返回 token 计数的请求不能随意填0当成真实耗用。测试代码通过真实 SQL event 统计开销，比只数已声明的工具数仓 calls 更接近实际。

## 16.3 RAG 检索评测

[rag_retrieval.yaml](tests/evaluations/rag_retrieval.yaml) 提供问题和标注的相关 schema、指标、取值；[run_rag_retrieval.py](tests/evaluations/run_rag_retrieval.py) 在实际检索模式下测量候选、排名、延迟和 token，降级或不可测量的情况标 BLOCKED；[rag_metrics.py](tests/evaluations/rag_metrics.py) 按去重候选计算：

- Recall@K = 前K命中相关知识数 / 全部标注相关知识数。
- Precision@K = 前K命中相关知识数 / K（依实现的候选长度处理规则）。
- MRR@K = 首个正确候选的倒数排名，超过K或没有正确项计0，再按问题平均。

例如三个 gold 列，前五候选命中两个，Recall@5=2/3；第一个正确列排第2位，RR=1/2。若完整 SQL 必须依赖三个字段，高 MRR 仍可能不足以生成正确 SQL，所以要同时看覆盖与端到端正确性。

该检索评测中的 PASS 意味着当前问题可以完整取得测量结果，并不自动意味着每个 gold 均被命中。需查看 Recall/MRR 真实值，而非只看 PASS 数量。SQL case 泄漏检查将训练案例和固定测试 fixture 分开。

## 16.4 可重复的评测清单与版本对比

当前工作区新增 [eval_manifest.py](tests/evaluations/eval_manifest.py)，形成 report_version、run_id、生成时间、git commit/dirty、Python/模型/Embedding/RAG 配置、Prompt hash、fixture hash、schema fingerprint、dataset snapshot tag、并发 jobs 等元信息。这让同样数字可以追溯到对应配置。dataset snapshot 部分仍由环境 tag 表示，未计算 Olist 所有行的实际快照哈希。若需更严格的实验，应对导入快照或可复现数据版本验证。

[compare_runs.py:27](tests/evaluations/compare_runs.py#L27) 按 group、repetition、turn 对齐两个评测结果，输出 PASS 等状态迁移以及模块指标、Token、延迟等变化，同时报告用例新增/移除和版本不匹配情况。对比工具会记录不一致，未自动强制阻断所有不同配置的比较。未来可以在 CI 中明确 release gate；当前没有证据表明已经部署这种持续线上门禁。

## 16.5 已有真实实测记录（均为历史阶段报告）

本次写两份文档没有重新调用 DeepSeek/Olist 或修改代码。以下数字来自仓库中的报告与实施记录。不同实验的题目、版本、模式和环境不同，不应把旧版本精度视为当前工作区已重跑的结果。

**多轮评测** — [docs/olist-live-evaluation-report.md](docs/olist-live-evaluation-report.md)

| 历史阶段 | 实际轮数 | PASS | FAIL | UNSUPPORTED |
| --- | ---: | ---: | ---: | ---: |
| 初始基线 | 139 | 122（87.77%） | 15 | 2 |
| 修复后完整运行含重复 | 177 | 172（97.18%） | 0 | 5 |
| 修复后同规模第一遍 | 139 | 134 | 0 | 5 |

报告另记录意图170/170、路由149/149、条件146/146、独立 SQL 与已保存结果计算对账140/140，32轮长对话通过等结果。分母来自有对应评测标注的轮次。长期偏好在该次报告阶段有8项未执行用例，当前代码已加入偏好机制，仍需重新跑同一真实用例才能更新其准确率。

| 指标 | 基线 | 修复后 |
| --- | ---: | ---: |
| 意图准确率 | 122/132（92.42%） | 170/170（100%） |
| 路由准确率 | 109/111（98.20%） | 149/149（100%） |
| 查询条件准确率 | 103/108（95.37%） | 146/146（100%） |
| 独立 SQL 与保存结果计算对账 | 97/101（96.04%） | 140/140（100%） |
| 会话全部通过 | 15/22（68.18%） | 29/30（96.67%） |
| 平均响应 | 3.84s | 5.20s |
| P95 响应 | 7.72s | 13.36s |
| 平均 Token | 3311.3（138轮） | 4042.1（176轮） |
| 数仓 SQL 执行次数 | 114 | 158 |

两次完整跑批/定向复跑的并发设置不同，延迟和 Token 也有上升，原报告明确没有将修复后的耗时与基线视为严格同条件性能实验。总体通过率与各项标注分母也不同。

**混合 RAG** — [docs/hybrid-rag-evaluation.md](docs/hybrid-rag-evaluation.md)

同一新版知识库上的检索对照（10个问题，字段值标注仅针对6个问题）：

| 指标 | legacy | hybrid / reranked 对照中的新版结果 |
| --- | ---: | ---: |
| Schema Recall@5 | 48.33% | 66.67% |
| Schema Recall@10 | 83.33% | 83.33% |
| Schema MRR@10 | 0.5633 | 0.8667 |
| Metric Recall@5 | 100% | 100% |
| Metric MRR@5 | 0.8167 | 0.8000 |
| Value Recall@5 | 100% | 100% |
| Value MRR@5 | 0.9167 | 1.0000 |

可见前排字段召回有改善，但指标 MRR 小幅下降，不能说所有指标均提高。报告的旧知识库 Schema Recall@5 为46.67%、@10 为65%，指标召回70%、字段值召回0%，旧库与新库比较还包含知识构建覆盖的变化，不能仅归于 RRF。

同报告所示检索平均延迟约 legacy 6687.9ms、hybrid 1080.3ms、reranked 461.7ms；检索平均 Tokens 由2442.2降为0，来自减少检索阶段 LLM 调用。运行顺序、服务缓存和相同小评测集会影响数据，未建立大样本的严格因果对照。

动态 E2E 对照是 group26 三个测试模板，每模式重复3次，四种模式各9轮，总36轮全部 PASS：

| 模式 | 平均响应时间 ms | P95 响应 ms | 平均 Tokens | PASS |
| --- | ---: | ---: | ---: | ---: |
| legacy | 19949 | 30019 | 15642.6 | 9/9 |
| hybrid | 9159 | 16419 | 12414.7 | 9/9 |
| reranked | 8017 | 13069 | 12249.2 | 9/9 |
| cases | 7270 | 13130 | 12253.6 | 9/9 |

每个模式各9次 SQL 查询、0 SQL 重试。留出测试没有注入训练案例，因此 cases 的速度或准确性不能解释成 SQL Few-shot 带来的收益。独立案例探针曾返回4行并通过对账。历史 RAG 安全测试6/6且 SQL 执行0，历史全量测试123项含真实用例的日志记录需按对应版本阅读。

**最新治理/反馈阶段** — [SQL governance plan](docs/superpowers/plans/2026-12-19-sql-governance.md)、[feedback evaluation plan](docs/superpowers/plans/2026-12-19-feedback-evaluation.md)。

| 记录阶段 | 发现测试数 | 通过 | 跳过 | 受环境阻塞 |
| --- | ---: | ---: | ---: | ---: |
| SQL治理实现 | 140 | 134 | 4 | 2 |
| 反馈评测实现 | 146 | 140 | 4 | 2 |

4项真实服务相关测试被跳过，2项数据集测试因沙箱/ZIP 写入等环境限制未完成通过。反馈阶段的改动文件 lint 通过、前端 lint/tsc 通过，Vite build 因 esbuild 进程 spawn EPERM 未完成。不能将其说成全量140/146项均通过或最新代码真实 E2E 经过全部验证。

---

# 17. 设计总结、技术取舍和面试准备

## 17.1 最难的问题来自这些机制的联系

1. **把人类的多轮问题变成有效查询契约。** LLM 擅长解析语言，但状态继承、范围计算、条件冲突和失败回滚必须由确定性状态更新控制。QueryDelta、QueryContext、ContextManager 和 ConversationRepository 分别承担解析、有效计划、上下文选取和持久化。
2. **业务数值正确性。** Olist 中一笔订单多件商品、多笔支付及评价，必须明确金额归属、订单级评价、配送时间等粒度。指标目录、视图和 SQLAlchemy 编译器负责确定性计算，动态引擎依靠 schema/指标/关联检索和安全范围规则。
3. **控制 LLM 的不确定性和成本。** 双层路由决定业务任务与执行路径；RAG 只服务动态探索；历史统计查已存结果，知识问答读取元数据；上下文预算、RRF、受约束修复和工具预算限制额外开销。
4. **将长时间执行与一致状态连接。** DeepSeek、Embedding、MySQL 多阶段处理耗时不同；短事务抢占、版本校验、幂等 ID 和租约，使会话能在响应延迟、重试或断开后保护有效计划。
5. **可验证和可排查。** SQL 静态校验与真实对账承担不同检查目标，结构化 trace、历史报告、版本清单、反馈快照将错误与具体轮次、运行条件及修复实验关联起来。

## 17.2 替代方案与本项目的选择

| 问题 | 当前选择 | 其他方案与代价 |
| --- | --- | --- |
| 执行编排 | LangGraph 确定性节点、受限工具 DAG | 任意 ReAct 工具循环灵活但难以限定成本与业务顺序；普通 Python service 适合简单流程，但多分支状态、节点 trace 需自行维护 |
| 记忆 | MySQL 权威会话记录 + 分层检索/摘要 | LangGraph Checkpointer 便于恢复图运行状态，但前端历史、owner、幂等和业务指针仍要建模；Redis 流行于缓存，但需要另处理持久化、淘汰和一致性 |
| 状态解析 | Pydantic QueryDelta/Context、规则合并 | 拼接对话历史实现快，长期条件和撤销难校验；全面使用规则/NLU parser 稳定但表达覆盖有限 |
| SQL | 标准编译器 + 动态 RAG | 全部 Text2SQL 开发初期简单，口径和安全更难验证；全部模板可靠但不能自由探索 |
| 检索 | ES BM25 + Qdrant embedding + RRF | 单索引管理简单，但对精确值或同义表达有偏差；学习型 reranker 更细致，也增加模型运维和延迟 |
| 可靠性 | AST、范围守卫、EXPLAIN、只读账号 | 直接执行最快但错误风险高；沙箱只读数据库副本更隔离，需额外部署并处理数据时效 |
| 并发 | 短事务行锁 + revision + active lease | 持有长期行锁直观但模型等待期间占连接；进程内锁无法覆盖多实例；分布式锁要求处理租约和 fencing，一致状态仍需数据库事务 |
| 流式 | POST fetch + SSE | 一次 JSON 简洁但不能及时表现进度；WebSocket 支持双向通道但增加长连接运维 |
| 评测 | 固定任务、独立 oracle、版本清单和人审反馈 | LLM as judge 可评开放式回答，无法代替明确业务指标的数学对账；人工逐条检查成本高、难重复 |

这些取舍理由来自源码结构结合工程原理的归纳（设计推断），不是对原作者未记录决策过程的事实陈述。

## 17.3 主要能力状态盘点

| 能力 | 当前状态及边界 |
| --- | --- |
| Olist真实数据、业务目录、基础 ETL | 已实现，覆盖历史数据快照 |
| 多轮计划、澄清、条件继承、四类覆盖、结构化同比环比 | 已实现，复杂时间/大基数比较仍有完整性边界 |
| 会话列表、恢复、浏览器 owner、事务、幂等及租约 | 已实现；完整账号、跨设备同步、长期任务队列未实现 |
| 动态上下文、历史精确/结构/语义召回、摘要、预算 | 已实现，检索有界、摘要不是业务事实权威、非无限历史 |
| 偏好长期记忆 | 已实现显式用户偏好；无自动画像学习，最新真实评测待补 |
| 路由/知识/结果工具/图表/导出 | 已实现有限能力；工具不是开放式任意 Agent |
| 结构化 + RAG 双引擎 | 已实现，动态计划/复杂分析有 scope 能力边界 |
| Hybrid RAG、RRF、规则重排 | 已实现；学习型 reranker 可选且默认关闭 |
| SQL 经验库 | 审核证据、指纹、索引/检索已实现；有效案例数需查当前权威库 |
| SQL 重试治理 | 已实现共享治理、分类错误及有限自修复；完整语义证明尚不足 |
| 反馈审计 | 当前工作区已实现提交、快照、审核及关联；尚未自动训练和自动转化案例 |
| 自动化回归 | 已实现多轮与检索评测框架；最新版本真实服务未在本次重新验证 |

## 17.4 如果数据规模和用户量增长十倍

以下是基于现状可讨论的扩展设计，均为候选优化，尚未声称已实施。

- **计算层**：按高频过滤和分组建立索引、分析执行计划和预聚合表；大体量场景考虑列式 OLAP，关键指标口径继续放在语义层。
- **会话**：按 owner/更新时间建立高效分页，历史消息/结果归档，结果大型化时用对象存储配元数据库引用，建立保留策略。会话查询与记忆检索始终带授权。缓存可优化热点历史或元数据，权威版本仍由持久化事务决定。
- **任务调度**：为较长查询引入持久化任务队列、租约续期和可取消 worker，SSE 推送状态，查询幂等仍依赖唯一请求和 fencing 条件。限制每用户并发、全局 LLM/DB 并发预算与排队背压。
- **检索**：元数据/案例分域索引、重建版本切换、查询时根据路由按需召回。高频精确业务检索缓存，防止索引更新后使用过期缓存。
- **安全**：企业身份认证与 RBAC/ABAC，数据行列级权限、脱敏、独立只读账号、审计与资源隔离。SQL Guard 不能代替真实租户策略。
- **评测**：持续增加对账样例，比较引擎、规则和模型版本；保持固定留出集合，数据快照校验，关键安全用例要求零越权 SQL，分别监控正确性、延迟和成本。

## 17.5 可以用于简历的描述

根据当前实际能力，可以进行如下项目描述。个人贡献只有在你确实参与相应实现时才写入简历，本文不根据 commit 数量推断个人独立研发范围。

**Shopkeeper Agent｜多轮电商智能问数系统**

基于 FastAPI、LangGraph、DeepSeek 与 Olist MySQL 数仓，实现自然语言业务问数、多轮条件继承和跨会话历史恢复，支持销售、订单、支付、物流和评价等分析场景。

- 设计结构化 QueryContext / QueryDelta 和两阶段 Context Manager，按意图筛选会话状态、历史结果和显式长期偏好，结合上下文摘要与 Token 预算，保护查询口径和历史状态。
- 构建智能路由与双 SQL 引擎，标准指标由 SQLAlchemy 确定性编译，动态问题经 BM25、Embedding、RRF、Schema Linking 及审核 SQL 案例进入 Text2SQL，历史结果可直接计算复用。
- 实现共享 AST/Scope Guard、业务粒度检查、EXPLAIN 资源治理和分类有限修复，结合订单级预聚合防止常见 JOIN 重复聚合。
- 通过 MySQL 短事务、会话版本、唯一请求 ID 和任务租约保障多轮状态一致性；基于 SSE 展示执行进度并恢复持久化记录。
- 建立包含独立 SQL 对账、真实模型 E2E、检索 Recall/MRR、版本清单、用户反馈审核的评测机制，追踪错误根因、结果准确性和调用成本。

若需要写量化成果，选择能明确实验版本、用例数量和分母的真实报告，例如“在历史 Olist 多轮评测177轮中172轮 PASS、5轮能力未支持，独立 SQL 与保存结果计算对账140/140”，并在面试时说明是历史阶段运行结果。最新 SQL 治理和反馈版本需要新的同配置 E2E 数据，不能将旧数字无条件宣传为当前生产效果。

## 17.6 推荐掌握顺序和面试自检

第一遍按第4章完整执行流程画出前端、Meta DB、外层图、路由、编译器/RAG、DW DB 的时序；能够从用户话语说到 QueryContext、SQL/参数、结果、revision 的变化。

第二遍重点掌握第3、6、7、8、10章的业务和状态约束。熟练解释订单粒度、过滤/分组差异、用户时间与执行时间、长期偏好与最后成功计划的优先级、两个标签页并发为何不会覆盖。

第三遍掌握检索、SQL AST、有限修复、工具预算和评测。面试官常追问“如何证明正确”“为何不用全部 LLM”“重复请求和失败怎样处理”，每次回答都回到已有代码、输入输出和实际边界。

第四遍阅读另一份《Agent项目面试题及参考答案.md》，对照当前源文件定位函数。可以用三句话回答: 场景和问题、实际机制及数据结构、设计收益与局限。深度追问时展开边界和替代实现。

---

# 附录 A. 进一步查阅源码的路径

本篇已在各章定位主要实现。下面补充按开发入口阅读的顺序。

| 用途 | 路径 |
| --- | --- |
| HTTP/启动 | main.py、app/api/lifespan.py、app/api/dependencies.py、app/api/routers/{conversation_router,query_router,export_router}.py |
| 输入输出协议 | app/api/schemas/query_schema.py、app/agent/query_context.py、context_models.py、state.py |
| 执行拓扑 | app/agent/conversation_graph.py、app/agent/graph.py、app/services/query_service.py |
| LLM/Prompt | app/agent/llm.py、app/prompt/prompt_loader.py、prompt 模板目录、app/agent/context_budget.py |
| 意图路由/上下文 | app/agent/query_router.py、context_manager.py、history_retrieval.py、turn_actions.py、knowledge_answer.py |
| 记忆和会话 | app/repositories/mysql/meta/conversation_repository.py、memory_repository.py |
| 工具 | app/tools/{schemas,registry,executor,planning,business_tools,export_data}.py |
| 数据与元数据 | app/datasets/olist.py、conf/olist_meta_config.yaml、conf/olist_query_catalog.yaml、app/services/meta_knowledge_service.py、app/models、app/entities |
| 检索 | app/agent/hybrid_retrieval.py、app/agent/nodes/*、app/repositories/es、app/repositories/qdrant |
| SQL | app/repositories/mysql/dw/{olist_query,scoped_olist_query,dw_mysql_repository}.py、app/services/sql_execution_service.py、app/agent/sql_governance.py |
| 经验案例 | app/agent/sql_cases.py、app/repositories/mysql/meta/sql_case_repository.py、app/scripts/manage_sql_cases.py、seed_verified_olist_cases.py |
| 反馈 | app/agent/feedback.py、app/services/feedback_service.py、app/repositories/mysql/meta/feedback_repository.py、app/scripts/review_feedback.py |
| 配置/资源 | app/conf、conf/app_config.yaml、docker/docker-compose.yaml、docker/mysql/olist.sql、客户端目录 |
| 前端 | frontend/src/App.tsx、lib/useConversationWorkspace.ts、lib/agentApi.ts、components、types/agent.ts |
| 测试评测 | tests/test_*.py、tests/evaluations/*.py、*.yaml、docs/*evaluation*.md |

行号为阅读时的源码定位，可随之后提交变化，函数名/路径可用于重新搜索。工作区包含最新未提交的反馈评测更改，本文件据实际可见代码梳理，未改变源码、未启动运行环境或重新执行完整测试。


