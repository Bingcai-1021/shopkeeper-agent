# Shopkeeper Agent 源码学习指南

这个项目把电商业务问题转成 MySQL 查询。比如问「统计华北地区的销售总额」，Agent 要先弄清楚「华北」实际存在哪个字段，以及「销售总额」用哪个字段、按什么口径计算，再生成 SQL 并把查询结果流式返回。

本文逐个解释当前工作区 `app/` 下的 **65 个 Python 文件**，其中 53 个是实现或练习文件，12 个是 `__init__.py`。`main.py`、YAML、提示词和初始化 SQL 位于 `app/` 外，只在理解调用关系时引用。示例用于说明数据流，实际关键词、模型输出与查询结果会随配置和数据变化。

## 阅读导航

| 想弄清楚什么 | 对应章节 |
| --- | --- |
| 一个电商问题如何变成 SQL | [两条主线](#1-两条主线)、[用一个问题串起来](#10-用一个问题串起来) |
| 请求如何进入 Python 代码 | [API 和查询服务](#2-api-和查询服务) |
| `Path`、YAML、Session 和客户端是什么关系 | [配置、客户端和日志](#3-配置客户端和日志) |
| 为什么同时有 `entities`、`models` 和 `mappers` | [业务对象与数据库模型](#4-业务对象与数据库模型) |
| MySQL、Qdrant 和 ES 分别查什么 | [仓储层](#5-仓储层) |
| `sync: true` 设置后到底发生什么 | [知识库怎样构建](#6-知识库怎样构建) |
| LangGraph 的 State、Context、节点与分支 | [图的骨架](#7-图的骨架)及[十二个节点](#8-十二个节点) |
| 怎么在本地边运行边读代码 | [动手阅读路线](#11-动手阅读路线) |

## 1. 两条主线

**构建阶段**把业务说明和真实数仓信息整理成可查的知识。入口是 `python -m app.scripts.build_meta_knowledge -c conf/meta_config.yaml`。通常在准备环境或更新知识时运行。

**问数阶段**接收用户问题，查已经建好的知识，再去数仓计算答案。入口是 `POST /api/query`，API 的每次请求会创建自己的图状态。

```mermaid
flowchart LR
    YAML[表字段与指标配置] --> Build[构建知识库]
    DW[(DW MySQL 业务数据)] -->|字段类型和取值| Build
    Build --> Meta[(Meta MySQL 元数据)]
    Build --> Q[(Qdrant 字段与指标向量)]
    Build --> ES[(Elasticsearch 字段取值)]
    User[用户问题] --> Agent[LangGraph 问数流程]
    Meta -->|补齐结构| Agent
    Q -->|按语义查候选| Agent
    ES -->|按文本查实际值| Agent
    Agent -->|校验和执行 SQL| DW
    DW -->|查询结果| Agent
    Agent --> SSE[流式返回进度与数据]
```

| 部件 | 保存或提供什么 | 在「华北销售总额」里的作用 |
| --- | --- | --- |
| DW MySQL，库名 `dw` | 订单事实表和地区、客户、商品、日期等维度表 | 用真实订单数据求和 |
| Meta MySQL，库名 `meta` | 表说明、列类型、别名、样例和指标依赖 | 查询 `region_id` 等关联字段，补齐表结构 |
| Qdrant | 字段与指标的向量及其元数据 | 让「销售总额」关联到候选金额字段和 `GMV` |
| Elasticsearch | `sync: true` 字段的去重取值及其归属 | 让「华北」关联到 `dim_region.region_name` |
| Embedding 服务 | 把文字转成向量 | 让自然语言和已建索引的业务描述可以计算相似度 |
| LLM | 扩展检索词、筛选候选、生成和修正 SQL | 根据候选表、字段值和指标口径组织 SQL |

`meta` 和 `dw` 是两个逻辑库。当前工程配置可让它们连接同一个 Docker MySQL 服务。事实表 `fact_order` 保存业务记录，维度表 `dim_region` 提供解释订单地区所需的属性，查询时可通过 `region_id` 关联。参见 [业务数仓初始化](../docker/mysql/dw.sql)和[元数据库初始化](../docker/mysql/meta.sql)。

## 2. API 和查询服务

调用顺序是 `main.py → query_handler → QueryService.query() → graph.astream() → SSE`。请求进入接口时，FastAPI 还会通过依赖函数创建本次请求要用的仓储和 Session。

### 仓库根目录的入口 `main.py`

[main.py](../main.py) 创建 `FastAPI(lifespan=lifespan)`、注册 `query_router`，并通过 HTTP 中间件为请求生成 UUID，写入 `request_id_ctx_var`。后续 Loguru 读取同一上下文中的 ID，于是可以把同一次问数的多条日志串起来。这个文件把应用装起来，具体问数步骤由 LangGraph 定义。

### [app/api/lifespan.py](../app/api/lifespan.py)

`@asynccontextmanager` 把应用生命周期分为两段。`yield` 前调用 Qdrant、Embedding、ES、Meta MySQL 和 DW MySQL 的 `init()`，创建可复用的客户端或引擎。应用运行期间通过这些对象处理请求。`yield` 后关闭 Qdrant、ES 和两个 MySQL 引擎，这里没有为 Embedding manager 单独调用关闭方法。

客户端或 Engine 的初始化与首次真实请求是不同时间点。例如 MySQL `init()` 成功后，登录错误仍可能等到第一条 SQL 需要连接时才出现。

### [app/api/dependencies.py](../app/api/dependencies.py)

这是 HTTP 请求所需对象的组装处。`get_meta_session()` 和 `get_dw_session()` 在 `async with` 中 `yield` 出各自的 `AsyncSession`。框架负责在请求的依赖作用域结束时执行退出逻辑。两个 `get_*_mysql_repository` 函数接收对应的 Session，向上返回仓储对象。ES 和两个 Qdrant 仓储直接复用应用启动时准备好的客户端，Embedding 依赖也从 manager 取现有对象。

`get_query_service()` 声明需要这些依赖，并把它们传进 `QueryService`。`Annotated[某类型, Depends(函数)]` 可以读作「这个参数由 FastAPI 调用指定函数提供」。因此连接、仓储和业务服务分开存在，各自的生命周期也不同。

### [app/api/schemas/query_schema.py](../app/api/schemas/query_schema.py)

`QuerySchema` 继承 Pydantic `BaseModel`，声明请求体要有字符串字段 `query`。例如 `{"query": "统计华北地区的销售总额"}`。它定义 HTTP JSON 的输入结构，字段进入工作流后才成为 `DataAgentState.query`。当前模型只定义了这个字段的类型，业务上的问题拆解由后续节点负责。

### [app/api/routers/query_router.py](../app/api/routers/query_router.py)

`@query_router.post("/api/query")` 把处理函数绑定到该路径。`query_handler()` 从已解析的请求体取 `query.query`，调用注入的 `QueryService.query()`，把返回的异步生成器交给 `StreamingResponse`，媒体类型为 `text/event-stream`。因为响应是流式的，用户可以先看到「召回字段信息」之类的进度，再看到最终数据。

### [app/services/query_service.py](../app/services/query_service.py)

`QueryService.query()` 做三件事：

1. 创建只含原始 `query` 的初始 `DataAgentState`，其余字段由节点逐步写入。
2. 用仓储和 Embedding 客户端组成 `DataAgentContext`，调用 `graph.astream(input=state, context=context, stream_mode="custom")`。`custom` 流收到的是节点调用 `runtime.stream_writer(...)` 主动发出的消息。
3. 将每个消息编码为 `data: <JSON>\n\n`。`ensure_ascii=False` 保留直接可读的中文，`default=str` 把日期等无法直接 JSON 序列化的值转成字符串。图中异常被包装成 `type="error"` 的 SSE 消息。

因此工作流有两种输出。节点 `return {"sql": ...}` 更新图状态，后续节点可以读取。节点 `writer({...})` 发出一条流式事件，由服务送给浏览器。校验结果、节点进度和最终 SQL 行数据各有自己的传递路径。

## 3. 配置、客户端和日志

### [app/conf/app_config.py](../app/conf/app_config.py)

`AppConfig` 是应用级配置的 dataclass，包含日志、两套 MySQL、Qdrant、Embedding、ES 和 LLM 子配置。模块用 `Path(__file__).parents[2]` 找到仓库根目录，加载 `.env` 后读入 [conf/app_config.yaml](../conf/app_config.yaml)。`OmegaConf.structured(AppConfig)` 产生结构约束，`merge()` 合并 YAML 值，`to_object()` 把结果转换成可通过 `app_config.db_dw.port` 读取的 Python 对象。YAML 里的 `${oc.env:...}` 可以引用环境变量。

这些步骤在导入模块时执行。当前源码还有 `print(app_config)`，此前终端里出现整份 `AppConfig(...)` 就来自这一行，其中可能含有密码和密钥。学习时记录配置结构或需要的单个无敏感字段即可。

### [app/conf/meta_config.py](../app/conf/meta_config.py)

它定义的是构建知识库所需的**业务配置结构**。`TableConfig` 描述表名、角色、说明和 `columns`。`ColumnConfig` 描述列名、角色、说明、别名以及 `sync`。`MetricConfig` 描述指标名、口径、别名和依赖列 `relevant_columns`。顶层 `MetaConfig` 的 `tables`、`metrics` 可为空，因此可以只跑其中一个构建分支。实际 YAML 在 [conf/meta_config.yaml](../conf/meta_config.yaml)。

举例，`dim_region.region_id` 的 `sync: false` 会跳过 ES 的取值索引，字段本身仍进入元数据与字段向量流程，依旧能用来关联订单和地区表。`province` 的 `sync: true` 则让「北京市」之类的真实字段值可通过 ES 检索。

### [app/conf/setting.py](../app/conf/setting.py)

这是 `pathlib` 练习文件。它打印 `Path(__file__)`、源文件的位置、`.resolve()` 得到的绝对路径、父目录及 `Path.cwd()`。`__file__` 以代码文件为参照，`cwd()` 以进程启动位置为参照。理解这一区别后，就能看懂为什么应用配置相对源码定位，而 `-c conf/meta_config.yaml` 这样的命令行相对路径依赖启动目录。这里的 `print` 位于模块顶层，导入也会运行。

### [app/clients/mysql_client_manager.py](../app/clients/mysql_client_manager.py)

`MySQLClientManager` 把 `DBConfig` 转成 `mysql+asyncmy://...` 连接地址，用 SQLAlchemy 创建 `AsyncEngine` 和 `async_sessionmaker`。Engine 管理连接池，`pool_pre_ping=True` 会在取用连接时做存活检查。Session 工厂按需创建 `AsyncSession`，一次 Session 管理一组数据库操作和事务。配置中的 `expire_on_commit=False` 使提交后 ORM 已加载属性不会默认过期。`close()` 调用 `dispose()` 释放引擎连接池。

模块提供 `meta_mysql_client_manager` 和 `dw_mysql_client_manager` 两个实例，分别使用各自的数据库配置。直接用 `-m` 运行本模块会尝试查询 `fact_order LIMIT 10`，并打印结果列表、首行的 `RowMapping` 类型及 `order_id`。这一示例可以帮助理解「连接已初始化」和「SQL 成功查询」相差哪一步。

### [app/clients/mysql_exercise.py](../app/clients/mysql_exercise.py)

这是独立的同步 SQLAlchemy 练习。`create_engine("sqlite://", echo=True)` 使用 SQLite 内存库，并显示执行的 SQL。`User` 映射 `user_account` 表，`Address` 映射 `address` 表。`Address.user_id` 是数据库外键，`User.addresses` 与 `Address.user` 是通过 `back_populates` 对应的 Python 关联属性。

脚本建表后构造 3 个用户和 3 个地址，`add_all()` 登记用户及其关联对象，`commit()` 执行待写入的 SQL 并提交。`all, delete-orphan` 还指定了关联对象随父对象删除，以及失去所属用户的地址如何处理。最后用 `select(User)`、`where(...in_(...))` 和 `session.scalars(stmt)` 查出 `spongebob`、`sandy`。打印 `<...User object at ...>` 表示拿到了 ORM 对象，查看 `user.name` 才是查看字段。这里的建表和增查写在模块顶层，作为模块导入时也会执行。业务代码中的异步 MySQL 则使用上一个文件。

### [app/clients/qdrant_client_manager.py](../app/clients/qdrant_client_manager.py)

根据地址和端口创建共享的 `AsyncQdrantClient`，`close()` 关闭它。文件末尾的独立示例在 `my_collection` 建一个 10 维向量集合，写入 100 个随机点，用随机查询向量演示 `query_points()`。正式业务的向量维度来自配置，字段和指标也使用各自的集合。把「怎么连 Qdrant」与「业务数据放哪个集合」分开，是 manager 和 repository 的分工。

### [app/clients/es_client_manager.py](../app/clients/es_client_manager.py)

用配置的 `host` 和 `port` 组出 HTTP 地址，创建 `AsyncElasticsearch`。独立示例用 `my-books` 演示创建索引、批量写入和 `match` 搜索，`finally` 释放客户端。示例中 `bulk()` 后紧接 `search()`，代码没有显式等待索引刷新，因此刚插入的文档有可能在第一次搜索时还不可见。正式业务的字段值索引由 ES 仓储定义。

### [app/clients/embedding_client_manager.py](../app/clients/embedding_client_manager.py)

用配置的模型 ID 创建 `HuggingFaceEndpointEmbeddings`，再把同步和异步底层推理客户端都指向本地 TEI 的 `http://<主机>:<端口>/embed`。构建时用 `aembed_documents()` 对字段或指标说明批量向量化，在线召回时用 `aembed_query()` 向量化检索词。两边的向量需要出自相容的模型，输出维度要和 Qdrant 集合一致。文件末尾的独立示例打印一条查询向量的前三个数。

### [app/core/context.py](../app/core/context.py)

声明 `request_id_ctx_var`，用 `ContextVar` 为并发请求保存各自的日志标识，默认值为 `"1"`。`main.py` 的中间件写入它，日志模块读取它。这个上下文用于日志关联，图节点所需的数据库仓储和客户端由 `DataAgentContext` 提供。

### [app/core/log.py](../app/core/log.py)

配置 Loguru 的输出格式、级别、控制台和文件目标。`inject_request_id()` 通过 `logger.patch()` 在每条日志里补上 `extra.request_id`。文件日志写到配置目录的 `app.log`，轮转和保留策略来自应用配置。节点读代码时可以按 `request_id` 跟踪「抽词→召回→生成 SQL→返回数据」。

## 4. 业务对象与数据库模型

以一个 `dim_region.region_name` 字段为例，YAML 中的 `ColumnConfig` 提供业务说明和别名，数仓提供真实类型和样例，Service 将它们组合成 `ColumnInfo`。入库时 Mapper 将它转为 `ColumnInfoMySQL`，SQLAlchemy 再把模型写入 `meta.column_info`。查询时反过来取 ORM 模型，再还原成业务对象。

| 代码位置 | 读代码时怎么区分 |
| --- | --- |
| `conf/` | 描述输入文件的结构，例如哪个字段配置了 `sync` |
| `entities/` | 用普通 dataclass 表达业务数据，供 Service、仓储和图节点传递 |
| `models/` | 用 ORM 表达 Meta MySQL 的表、列、类型和主键 |
| `mappers/` | 在业务对象和 ORM 对象之间转换 |
| `agent/state.py` | 将召回的对象重新组织成节点传递和提示词所需的数据 |

### `app/entities/` 的五种业务对象

| 文件与类 | 字段及使用方式 |
| --- | --- |
| [app/entities/table_info.py](../app/entities/table_info.py) · `TableInfo` | `id` 和 `name` 在构建时都取表名，`role` 区分事实表与维度表，`description` 说明用途。合并节点从 Meta 中查出它，为字段列表补上所在表的业务语义。 |
| [app/entities/column_info.py](../app/entities/column_info.py) · `ColumnInfo` | `id` 用 `表名.字段名` 表示，`table_id` 标明归属。`name`、`role`、`description`、`alias` 来自配置，`type`、`examples` 从数仓读取。Qdrant 命中后也能从 payload 还原这个对象。 |
| [app/entities/metric_info.py](../app/entities/metric_info.py) · `MetricInfo` | 保存 `id`、`name`、`description`、`relevant_columns` 和 `alias`。例如 `GMV` 的描述定义成交金额总和，`relevant_columns` 指向 `fact_order.order_amount`。 |
| [app/entities/column_metric.py](../app/entities/column_metric.py) · `ColumnMetric` | 用 `column_id` 和 `metric_id` 表示一条依赖关系，构建指标时一条依赖生成一条记录。在线合并节点使用召回的 `MetricInfo.relevant_columns` 找依赖列。 |
| [app/entities/value_info.py](../app/entities/value_info.py) · `ValueInfo` | `value` 表示具体取值，`column_id` 表明取值来自哪一列，`id` 区分一条字段值文档。例如 `dim_region.region_name.华北`、`华北`、`dim_region.region_name`。 |

### `app/models/` 的五个 ORM 文件

| 文件与类 | 对应的数据库概念 |
| --- | --- |
| [app/models/base.py](../app/models/base.py) · `Base` | 继承 SQLAlchemy 的 `DeclarativeBase`，给元数据库的 ORM 类提供统一的声明式映射基类。适合和 `mysql_exercise.py` 中的另一份练习 Base 对照。 |
| [app/models/table_info.py](../app/models/table_info.py) · `TableInfoMySQL` | 映射 `meta.table_info`，以表 `id` 为主键，`name`、`role` 和 `description` 保存业务说明。 |
| [app/models/column_info.py](../app/models/column_info.py) · `ColumnInfoMySQL` | 映射 `meta.column_info`。`id` 区分不同表里的同名列，`table_id` 指向所属表。`examples`、`alias` 是 JSON 列，ORM 读取时会还原为 Python 数据结构。 |
| [app/models/metric_info.py](../app/models/metric_info.py) · `MetricInfoMySQL` | 映射 `meta.metric_info`。保存指标编码、名称和说明，以及 JSON 类型的 `relevant_columns`、`alias`。 |
| [app/models/column_metric.py](../app/models/column_metric.py) · `ColumnMetricMySQL` | 映射 `meta.column_metric`。`column_id`、`metric_id` 组成联合主键，同一列和指标的组合只应出现一次。 |

`Mapped[...]` 标记 SQLAlchemy 管理的属性，`mapped_column(...)` 指定列定义。主流程里的这些类可用于 ORM 插入与查询，实际的 `meta` 建库建表脚本位于 [docker/mysql/meta.sql](../docker/mysql/meta.sql)。`ValueInfo` 走 Elasticsearch，所以不需要相应的 Meta MySQL ORM 类。

### 四个 Mapper 文件

这些 Mapper 的方法是 `@staticmethod`，转换时不用构造 Mapper 实例。`to_model()` 用 `asdict()` 展开 dataclass，传给 ORM 模型构造函数。`to_entity()` 从 ORM 的属性取值，组装成 dataclass。构造 Python 对象只是准备数据，实际读写发生在 Session 操作中。

| 文件 | 转换内容 |
| --- | --- |
| [app/repositories/mysql/meta/mappers/table_info_mapper.py](../app/repositories/mysql/meta/mappers/table_info_mapper.py) | `TableInfo ↔ TableInfoMySQL`，搬运表标识、角色、名称和说明。 |
| [app/repositories/mysql/meta/mappers/column_info_mapper.py](../app/repositories/mysql/meta/mappers/column_info_mapper.py) | `ColumnInfo ↔ ColumnInfoMySQL`，保留实际列类型、所属表、别名和样例。在线补字段和关联键时用到返回方向。 |
| [app/repositories/mysql/meta/mappers/metric_info_mapper.py](../app/repositories/mysql/meta/mappers/metric_info_mapper.py) | `MetricInfo ↔ MetricInfoMySQL`，包含 `relevant_columns` 及 `alias` 两个列表。 |
| [app/repositories/mysql/meta/mappers/column_metric_mapper.py](../app/repositories/mysql/meta/mappers/column_metric_mapper.py) | `ColumnMetric ↔ ColumnMetricMySQL`，转换联合主键的两个组成字段。 |

## 5. 仓储层

Manager 负责拿到可用的引擎或客户端。Repository（仓储）用这些连接封装具体的数据访问。Service 负责决定先访问哪一个仓储、用哪些参数、如何组合结果。例如「只挑 `sync: true` 的列」是构建服务的决定，「把选中的值分批写到 `value_index`」由仓储实现。

### [app/repositories/mysql/dw/dw_mysql_repository.py](../app/repositories/mysql/dw/dw_mysql_repository.py)

`DWMySQLRepository` 持有一个 `AsyncSession`，通过 SQLAlchemy `text()` 执行原生 SQL。它服务于构建和在线问数两条链路：

| 方法 | 实际执行与返回 |
| --- | --- |
| `get_column_types(table_name)` | 执行 `SHOW COLUMNS FROM ...`，从返回行里的 `Field` 和 `Type` 组出 `{字段名: MySQL 类型}`。 |
| `get_column_values(table_name, column_name, limit=10)` | 查询 `SELECT DISTINCT ... LIMIT ...`，返回去重值列表。默认最多 10 个用于样例，ES 同步会传入更大的上限。因为没有 `ORDER BY`，这些样例没有固定的排序语义。 |
| `get_db_info()` | 查 `SELECT VERSION()`，再从绑定引擎取方言名，例如 `mysql`，一起交给 SQL 提示词使用。 |
| `validate(sql)` | 执行 `EXPLAIN <sql>`，让数据库尝试解析引用的表、列和查询结构。失败时异常向上传给校验节点。 |
| `run(sql)` | 执行 SQL，通过 `result.mappings().fetchall()` 取得以列名访问的行，再组装为 `list[dict]` 提供给事件流。 |

### [app/repositories/mysql/meta/meta_mysql_repository.py](../app/repositories/mysql/meta/meta_mysql_repository.py)

**构建时**，`save_table_infos()`、`save_column_infos()`、`save_metric_infos()` 和 `save_column_metrics()` 先调用对应 Mapper，再使用 `session.add_all()` 将模型加入 Session。仓储方法本身不提交，由上层 `async with session.begin()` 划定事务。这样可把表和字段，或指标和依赖关系成组写入。

**问数时**，`get_column_info_by_id()`、`get_table_info_by_id()` 使用 `session.get()` 按主键读取。如果查不到会返回 `None`。`get_key_columns_by_table_id()` 用 ORM `select()` 限定 `table_id` 和列角色 `primary_key`、`foreign_key`，再把 ORM 结果转为业务实体。这个方法依照元数据登记的角色查找关联键，供合并节点补给模型。

### [app/repositories/qdrant/column_qdrant_repository.py](../app/repositories/qdrant/column_qdrant_repository.py)

将字段向量放进 `column_info_collection`。`ensure_collection()` 在缺失时创建集合，向量长度取 `app_config.qdrant.embedding_size`，相似度用余弦距离配置。`upsert()` 把一一对应的 ID、向量、payload 组装成 `PointStruct`，默认每 10 个点提交一次。payload 是 `ColumnInfo` 转成的字典，命中后可以恢复字段名称、别名、样例等信息。

`search()` 用查询向量调用 `query_points()`，默认相似度阈值 `0.6`、上限 20 个点，最后返回 `ColumnInfo` 列表。一个字段有多个语义入口，因此单次搜索也可能命中同一个业务字段的多个点，业务去重由召回节点负责。

### [app/repositories/qdrant/metric_qdrant_repository.py](../app/repositories/qdrant/metric_qdrant_repository.py)

这套接口和字段仓储类似，集合是 `metric_info_collection`，payload 和返回类型是 `MetricInfo`，其中包含指标公式所需的字段依赖。创建使用配置中的向量维度和余弦相似度，默认每批写 10 个点，每次搜索阈值 `0.6`、上限 20 个点。字段和指标各自搜索不同集合，所需的上下文可以分别过滤。

### [app/repositories/es/value_es_repository.py](../app/repositories/es/value_es_repository.py)

`ValueESRepository` 管理 `value_index`。mapping 中 `id` 和 `column_id` 是 `keyword`，`value` 是全文检索用的 `text`，索引和检索都使用 `ik_max_word` 中文分词。`dynamic: False` 让未知字段不会自动加入 mapping。IK 插件来自项目的 [Elasticsearch 镜像构建](../docker/elasticsearch/Dockerfile)。当前业务索引名定义在仓储中，ES 配置对象里的 `index_name` 字段没有被这个仓储用来决定名称。

- `ensure_index()` 先检查索引是否存在，仅在缺失时按 mapping 创建。
- `index()` 默认每 20 条 `ValueInfo` 调用一次 `bulk()`。操作描述和字典内容交替出现，`ValueInfo.id` 用作 ES 文档 `_id`，再次写相同 ID 会替换该文档。空列表直接返回。
- `search(keyword)` 在 `value` 上做 `match` 全文查询，默认 `min_score=0.6`、最多 20 条，最后从每条 `_source` 还原 `ValueInfo`。此分数是 ES 的相关度，与 Qdrant 余弦相似度没有共同尺度。

## 6. 知识库怎样构建

### [app/scripts/build_meta_knowledge.py](../app/scripts/build_meta_knowledge.py)

脚本入口用 `argparse` 要求提供 `-c` 或 `--conf`。`args.conf` 是字符串，`Path(args.conf)` 把它变为符合 `build(config_path: Path)` 参数标注的路径对象，之后用 `asyncio.run()` 运行协程。`Path()` 自身只构造路径对象，读取发生在 Service 的 `OmegaConf.load()`。

`build()` 初始化五种 manager 实例，打开 Meta 和 DW 两个 Session，把对应的 MySQL、Qdrant、ES 仓储以及 Embedding 客户端注入 `MetaKnowledgeService`，调用它的 `build(config_path)`。Session 由 `async with` 管理，脚本在后面关闭 MySQL、Qdrant、ES 客户端。这个入口类似 API 的依赖组装，只是触发方式换成命令行。

### [app/services/meta_knowledge_service.py](../app/services/meta_knowledge_service.py)

`MetaKnowledgeService.build()` 使用 `OmegaConf.load()` 读 YAML，用 `MetaConfig` 提供结构，再合并为 dataclass。表和指标是两个可分别执行的分支。两者都有时，先处理表和字段，再处理指标。

| 方法 | 从哪里拿数据 | 怎么处理，写到哪里 |
| --- | --- | --- |
| `_save_tables_to_meta_db()` | YAML 中的表、列定义，DW 的列类型和样例值 | 生成 `TableInfo`、`ColumnInfo`。每列默认取最多 10 个去重样例，`ColumnInfo.id` 按 `表.列` 生成。表与列在一个 MySQL 事务写入，方法把字段实体返回给后续索引。 |
| `_save_column_info_to_qdrant()` | 上一步返回的字段实体 | 对每个字段的名字、描述和每个别名分别建一个 point，使用同一份字段 payload。每批 20 段文本请求 `aembed_documents()`，按顺序对齐向量和 payload，再交给仓储分批写入字段集合。 |
| `_save_value_info_to_es()` | YAML 的 `sync` 开关，DW 的字段真实值 | 按 `表.列` 建开关字典。每个 `sync: true` 的字段最多读取 100,000 个去重真实值，每个值生成 `ValueInfo`，整体交给 ES 仓储批量写入。 |
| `_save_metrics_to_meta_db()` | YAML 的 `metrics` 定义 | 用指标名作为 ID，生成 `MetricInfo`；每个依赖列生成 `ColumnMetric`。两组数据在同一个 Meta MySQL 事务写入。 |
| `_save_metrics_to_qdrant()` | 刚构造的指标实体 | 对指标名、描述、各别名分别向量化，沿用 20 段一批的 Embedding 请求，然后写入指标向量集合。 |

用「地区」理解字段向量和取值索引的差别。`dim_region.region_name` 的字段向量来自列名、业务说明或别名「大区」，用来回答「该选哪个字段」。`华北` 作为该列真实值进入 ES，用来回答「WHERE 条件里应该使用哪个值」。少量 `examples` 也会保存在字段元数据里，某个值即使不在这些样例里，仍可能通过 ES 召回后由合并节点补进去。

**重复构建时要看各仓储的具体行为。** Meta 使用 ORM 新增稳定主键，直接重跑可能因主键重复失败。Qdrant 的点 ID 由 `uuid.uuid4()` 生成，重复生成同一字段的语义入口可能形成新点。ES 对同一个文档 ID 采用覆盖写入，但当前构建流程没有清理旧值的步骤。各存储的事务独立，前一步完成时后一步发生异常，先前提交的数据仍可能保留。

## 7. 图的骨架

### [app/agent/state.py](../app/agent/state.py)

`DataAgentState` 是图执行过程中的共享业务数据。`TypedDict` 声明字典键和类型，便于阅读和静态检查。这里只用 `query` 启动，其他键由节点陆续返回。节点的返回值是局部更新，例如 `{"keywords": [...]}` 更新关键词，原始 `query` 仍供下游读取。

| State 键 | 谁写入，接下来做什么 |
| --- | --- |
| `query` | 查询服务或本地调试入口写入，抽词、三路扩词、过滤和 SQL 节点会读取。 |
| `keywords` | 抽词节点写入，三路召回分别使用。 |
| `retrieved_column_infos`、`retrieved_value_infos`、`retrieved_metric_infos` | 由三路召回各自写一个键，合并节点消费三份结果。 |
| `table_infos`、`metric_infos` | 合并节点先组建候选，各自的过滤节点再更新，生成和修正 SQL 时消费。 |
| `date_info`、`db_info` | 额外上下文节点写入，为 SQL 提供时间参照、方言和版本。 |
| `sql` | 生成节点写初稿，纠错节点可覆盖，最终执行节点读取。 |
| `error` | 校验节点写错误文本或 `None`，图的条件边据此决定下一步。虽然源码标为 `str`，通过分支实际写入 `None`。 |

`ColumnInfoState` 把列的名称、类型、角色、说明、别名和示例值组织成提示词能使用的结构。`TableInfoState` 在表名、角色和说明之外包含这些列。`MetricInfoState` 保留指标名、口径、别名及依赖列。`DateInfoState`、`DBInfoState` 单独描述时间和数据库环境。

### [app/agent/context.py](../app/agent/context.py)

`DataAgentContext` 声明执行图所需的六种外部依赖：字段 Qdrant 仓储、指标 Qdrant 仓储、字段值 ES 仓储、Embedding 客户端、Meta MySQL 仓储和 DW MySQL 仓储。节点从 `runtime.context[...]` 取得它们。

可以用 `recall_column` 区分三样东西：从 `state` 拿用户问题和关键词，从 `runtime.context` 拿 Embedding 与 Qdrant，从 `runtime.stream_writer` 拿发送进度的函数。它向状态写候选字段，用 writer 给用户发进度，两条通道的用途不同。

### [app/agent/graph.py](../app/agent/graph.py)

`StateGraph` 使用 `DataAgentState` 和 `DataAgentContext` 作为结构定义。文件用 `add_node()` 注册 12 个普通节点，`add_edge()` 连出依赖关系，`add_conditional_edges()` 根据 `error` 选择分支，最后 `compile()` 得到对外使用的 `graph`。

```mermaid
flowchart TD
    A([START]) --> K[extract_keywords]
    K --> C[recall_column]
    K --> M[recall_metric]
    K --> V[recall_value]
    C --> J[merge_retrieved_info]
    M --> J
    V --> J
    J --> FT[filter_table]
    J --> FM[filter_metric]
    FT --> X[add_extra_context]
    FM --> X
    X --> G[generate_sql]
    G --> H{validate_sql}
    H -->|error 为 None| R[run_sql]
    H -->|有错误文本| F[correct_sql]
    F --> R
    R --> Z([END])
```

抽词后分成三个同层的召回分支，后一阶段再合并。合并后并行过滤表和指标，两条线各写各的状态键，再由下一阶段补环境信息。校验通过直接执行，失败只修正一次，修正后也直接执行。箭头指向 `run_sql`，说明当前源码没有从修正节点再连回校验节点。

文件的 `__main__` 还提供本地调试入口。它手动组装仓储和 Context，发出示例问题「统计华北地区的销售总额」，打印 `graph.astream()` 的自定义消息。它运行的是整张图，会访问运行所需的真实服务。

### [app/agent/llm.py](../app/agent/llm.py)

`init_chat_model()` 根据应用配置创建共享的聊天模型。`model_provider="openai"` 选择 OpenAI 兼容的调用方式，实际请求位置取自 `base_url`，模型名与密钥也由配置提供。`temperature=0` 用于减少输出波动。关键词扩展、表与指标过滤、SQL 生成和修正复用同一个 `llm`。直接运行模块时，示例会发送「你好」验证模型配置。

### [app/prompt/prompt_loader.py](../app/prompt/prompt_loader.py)

`load_prompt(name)` 把逻辑名映射到项目根目录的 `prompts/<name>.prompt`，用 UTF-8 读取文本。示例 `load_prompt("generate_sql")` 会读 [generate_sql.prompt](../prompts/generate_sql.prompt)，之后由 LangChain `PromptTemplate` 填入问题和上下文。模板内容、变量名和输出格式是理解模型节点时要对照看的三部分。

源码里的 `prompt | llm | output_parser` 表达从左到右的处理顺序：填模板、请求模型、解析回复。扩词与过滤节点使用 `JsonOutputParser` 得到数组或对象，SQL 节点使用 `StrOutputParser` 得到文本。`ainvoke()` 表示异步执行链。表和指标等嵌套数据会先转为 YAML 字符串，再填进模板。

## 8. 十二个节点

多数节点采用同一个结构。进入时送出 `progress/running`，完成时送出 `progress/success`，遇到异常通常记日志、发 `progress/error` 并抛出。图的业务数据通过返回字典更新。有两处需要特别区分：校验失败会写 `error` 以继续纠错，最后的查询数据由 `run_sql` 直接发 `result` 事件。

### 8.1 [app/agent/nodes/extract_keywords.py](../app/agent/nodes/extract_keywords.py)

**读** `query`，**写** `keywords`。`jieba.analyse.extract_tags()` 用 TF-IDF 抽取可能有代表性的词，`allowPOS` 允许名词、地名、动词、英文等词性。随后把未切分的原始问题放回列表，用 `set` 去重，完整问句也能参加检索。词序无保证，这里也没有请求大模型。后续三个节点会按各自目标再扩展一遍。

### 8.2 [app/agent/nodes/recall_column.py](../app/agent/nodes/recall_column.py)

**读** `query`、`keywords`，**写** `retrieved_column_infos`。用 [字段扩词提示词](../prompts/extend_keywords_for_column_recall.prompt) 让 LLM 给出接近字段语义的检索词，例如「销售总额」可能扩成「订单金额」。将候选词与通用关键词合并去重，对每个词调用 `aembed_query()`，然后在字段集合查相近向量。按 `ColumnInfo.id` 保留首次命中，解决同一个字段可能被它的名称、别名和说明重复命中的问题。

### 8.3 [app/agent/nodes/recall_metric.py](../app/agent/nodes/recall_metric.py)

**读** `query`、`keywords`，**写** `retrieved_metric_infos`。用 [指标扩词提示词](../prompts/extend_keywords_for_metric_recall.prompt) 把用户表达扩到业务指标概念，例如「销售总额」与 `GMV`。对合并后的词做 Embedding，查询指标集合，按 `MetricInfo.id` 去重。指标候选同时携带计算口径和依赖列，后面可据此补全金额字段。

### 8.4 [app/agent/nodes/recall_value.py](../app/agent/nodes/recall_value.py)

**读** `query`、`keywords`，**写** `retrieved_value_infos`。[取值扩词提示词](../prompts/extend_keywords_for_value_recall.prompt) 针对可能真实出现在数据库里的内容生成关键词，例如「华北地区」扩成「华北」。与通用关键词合并后直接在 ES 上按文本搜索，按 `ValueInfo.id` 去重，保留实际值和 `column_id`。因此后面既知道该用 `华北`，也知道可以把它关联到 `dim_region.region_name`。

三路召回在图里并行，每条分支内部则在 `for` 循环里逐个 `await` 搜索。仓储的默认上限是每次检索的上限，合并多个关键词后，每一路的候选数量可超过 20。

### 8.5 [app/agent/nodes/merge_retrieved_info.py](../app/agent/nodes/merge_retrieved_info.py)

**读** 三类 `retrieved_*`，**写** `table_infos` 和 `metric_infos`。这是把杂散检索结果变成可用 SQL 上下文的一步：

1. 先把召回到的字段按 `ColumnInfo.id` 放入字典。
2. 遍历指标的 `relevant_columns`，缺少的字段从 Meta 按 ID 读取。例如命中 `GMV` 后可补上 `fact_order.order_amount`。
3. 遍历 ES 命中值，按 `column_id` 找字段，缺少时从 Meta 补齐，把新值追加到该字段的 `examples`。这个追加发生在本次图执行的对象中。
4. 按 `table_id` 把字段归到表下。对每张候选表从 Meta 补主键和外键，避免 `JOIN` 所需的列因语义召回漏掉。
5. 查询表级说明，组装 `TableInfoState` 和 `ColumnInfoState`。把指标另组为 `MetricInfoState` 交给后续节点。

这一步只对已有候选表补关联列。它没有额外构建数据库关系图去搜索所有可能的中间连接表。关联路径是否保留，还要看下一个表过滤节点。

### 8.6 [app/agent/nodes/filter_table.py](../app/agent/nodes/filter_table.py)

**读** `query`、`table_infos`，**写** 裁剪后的 `table_infos`。候选表结构转换成 YAML 传入 [表过滤提示词](../prompts/filter_table_info.prompt)。模型返回「表名 → 列名列表」的 JSON 对象，代码按名字在原始候选里筛选，因此保留的是原有的列类型、样例和说明。提示词要求多表查询保留 `JOIN` 所需主外键，实际裁剪以模型返回的名称为准。

### 8.7 [app/agent/nodes/filter_metric.py](../app/agent/nodes/filter_metric.py)

**读** `query`、`metric_infos`，**写** 裁剪后的 `metric_infos`。[指标过滤提示词](../prompts/filter_metric_info.prompt) 把问题和候选指标交给模型，模型回复一个指标名称列表，也可以是空列表。程序按名称保留原对象，因此指标描述和依赖列原样留下。这一步与表过滤处于同一阶段，各自处理不同的候选数据。

### 8.8 [app/agent/nodes/add_extra_context.py](../app/agent/nodes/add_extra_context.py)

**写** `date_info`、`db_info`。`date.today()` 取服务进程所在环境的本地日期，`strftime()` 生成日期和星期，`(month - 1) // 3 + 1` 计算季度。再通过 DW 仓储取数据库方言和版本。这样模型处理「本季度」时有时间参照，也能尽量按 MySQL 的语法写日期计算。

### 8.9 [app/agent/nodes/generate_sql.py](../app/agent/nodes/generate_sql.py)

**读** `query`、`table_infos`、`metric_infos`、`date_info`、`db_info`，**写** `sql`。节点将结构化信息转成 YAML，填入 [SQL 生成提示词](../prompts/generate_sql.prompt)，经 `StrOutputParser` 获取文本。模板要求纯 SQL，还要求聚合和计算列用清晰的 `AS` 别名，这有助于最终结果字典使用可读的列名。当前节点的动作是请求模型并保存回复，执行在后面。

### 8.10 [app/agent/nodes/validate_sql.py](../app/agent/nodes/validate_sql.py)

**读** `sql`，**写** `error`。调用数仓仓储对 SQL 执行 `EXPLAIN`，成功时返回 `{"error": None}`，失败时捕获错误文本并返回 `{"error": str(e)}`。内层数据库错误分支也发 `progress/success`，表示校验节点已完成检查，是否需要修正由 `error` 字段决定。`EXPLAIN` 能检查语句能否被数据库解析及部分引用问题，销售额口径是否符合用户语义还要看实际 SQL。

### 8.11 [app/agent/nodes/correct_sql.py](../app/agent/nodes/correct_sql.py)

**读** 原问题、上下文、原 `sql` 和 `error`，**写** 新 `sql`。[修正提示词](../prompts/correct_sql.prompt) 要求保持业务语义，并根据报错做必要的修改。比如引用了错误的字段名，可以用上下文中的真实字段替换。节点返回新的 SQL 文本覆盖旧值，当前图随后进入执行节点。

### 8.12 [app/agent/nodes/run_sql.py](../app/agent/nodes/run_sql.py)

**读** 最终 `sql`。节点调用 `DWMySQLRepository.run()`，拿到字典列表后发出 `{"type": "result", "data": result}`，图随即结束。结果行从 SSE 流返回，节点没有将它们存进 `DataAgentState`。执行异常会发失败进度并向上抛，`QueryService` 最终会把异常封装成 `type="error"` 的事件。

## 9. 十二个包入口文件

这些 `__init__.py` 文件标识对应的 Python 包。本项目中的 6 个包含说明性 docstring，其余 6 个为空。它们没有注册路由、启动客户端或执行节点。

| 文件 | 当前内容及所在包的作用 |
| --- | --- |
| [app/agent/__init__.py](../app/agent/__init__.py) | 说明 Agent 包包含 LangGraph 的图编排、状态、上下文和节点。实际编译在 `graph.py`。 |
| [app/agent/nodes/__init__.py](../app/agent/nodes/__init__.py) | 说明节点如何通过 State、Runtime 和 writer 协作。实际注册在 `graph.py`。 |
| [app/api/__init__.py](../app/api/__init__.py) | 说明 API 包负责后端的 HTTP 接口与依赖组装。 |
| [app/api/routers/__init__.py](../app/api/routers/__init__.py) | 说明这是路由包，问数路由由 `query_router.py` 定义。 |
| [app/api/schemas/__init__.py](../app/api/schemas/__init__.py) | 说明这是 API 数据结构包，请求模型即可在 `query_schema.py` 找到。 |
| [app/prompt/__init__.py](../app/prompt/__init__.py) | 说明此包提供模板加载工具，真实模板文本放在根目录 `prompts/`。 |
| [app/repositories/__init__.py](../app/repositories/__init__.py) | 空文件，标识仓储包。 |
| [app/repositories/es/__init__.py](../app/repositories/es/__init__.py) | 空文件，标识 Elasticsearch 仓储包。 |
| [app/repositories/mysql/__init__.py](../app/repositories/mysql/__init__.py) | 空文件，标识 MySQL 仓储包，下分 `dw` 和 `meta`。 |
| [app/repositories/mysql/dw/__init__.py](../app/repositories/mysql/dw/__init__.py) | 空文件，标识查询真实数仓的仓储包。 |
| [app/repositories/mysql/meta/__init__.py](../app/repositories/mysql/meta/__init__.py) | 空文件，标识查询和保存元数据的仓储包。 |
| [app/repositories/qdrant/__init__.py](../app/repositories/qdrant/__init__.py) | 空文件，标识 Qdrant 向量仓储包。 |

## 10. 用一个问题串起来

假设已经建好知识库，请求中传入「统计华北地区的销售总额」。[数仓初始化 SQL](../docker/mysql/dw.sql) 和 [知识库配置](../conf/meta_config.yaml) 包含这个例子要用的字段、值与指标。

| 步骤 | 可能出现的中间信息 | 下一步怎么用 |
| --- | --- | --- |
| 接口收请求 | `query="统计华北地区的销售总额"` | QueryService 创建初始 State。 |
| 抽词与扩词 | 「华北」「销售总额」「订单金额」「GMV」等词 | 三路召回各有自己的扩展词，词组来自示意。 |
| 召回字段 | 可能命中 `fact_order.order_amount` | 确定要聚合的列。 |
| 召回值 | `ValueInfo(value="华北", column_id="dim_region.region_name", ...)` | 确定地区值和它所属的列。 |
| 召回指标 | `GMV`，描述是成交金额总和，依赖 `fact_order.order_amount` | 提供 `SUM` 所需的业务口径。 |
| 合并与过滤 | 订单表的 `order_amount`、`region_id`，地区表的 `region_id`、`region_name` | 为聚合、表关联和地区筛选凑齐条件。 |
| 补环境、生成与校验 | 当前日期、MySQL 方言、SQL 草稿、`EXPLAIN` 结果 | 决定直接执行，还是先修正。 |
| 执行 | `[{"销售总额": ...}]` | 作为 SSE 的 `result.data` 返回。 |

对照真实表结构，一条用于理解的 SQL 可以写成：

```sql
SELECT SUM(o.order_amount) AS `销售总额`
FROM fact_order AS o
JOIN dim_region AS r ON o.region_id = r.region_id
WHERE r.region_name = '华北';
```

`SUM` 对应指标口径，`JOIN` 由共同的地区标识建立关系，`WHERE` 使用召回的数据库取值。模型实际生成的别名与写法可能不同。这条 SQL 也是判断结果是否合理的基准：若 SQL 能执行但拿错列、地区或指标，`EXPLAIN` 仍可能通过。

前端通过 SSE 可以看到类似这样的片段。数字只用来示意事件形状：

```text
data: {"type":"progress","step":"抽取关键词","status":"running"}

data: {"type":"progress","step":"执行SQL","status":"success"}

data: {"type":"result","data":[{"销售总额":12345}]}

```

`data:` 后是 JSON，空行标记一条事件结束。图内分支是并行的，进度消息的先后可以不同。

## 11. 动手阅读路线

| 顺序 | 读或运行什么 | 读完能回答的问题 |
| --- | --- | --- |
| 1. ORM 和数据库 | 跑 `mysql_exercise`，再对照 MySQL manager 和 DW 仓储 | `Engine`、`Session`、ORM 对象和实际 SQL 的关系是什么？ |
| 2. 配置和知识库 | 比较 `app_config.yaml`、`meta_config.yaml`，追踪构建脚本和 Service | 一列从 YAML 变成 `ColumnInfo`，还补了哪些真实数据？ |
| 3. 向量和全文检索 | 并排看两个 Qdrant 仓储和 ES 仓储 | 「订单金额」和「华北」分别进哪个索引，搜索结果长什么样？ |
| 4. 图和节点 | 先看 `graph.py` 与 `state.py`，再追 `recall_value` 和 `merge_retrieved_info` | ES 命中值如何变成模型提示词里的字段样例？ |
| 5. API 与输出 | 对照路由、`QueryService` 和 `run_sql` | 为什么最终数据在 SSE 中能看见，却没有单独的结果 State 键？ |

下面的命令从项目根目录运行。前两个适合单独学习 ORM 和排查 MySQL，第三个需要完整的检索、推理和数据库环境。

```powershell
# 在内存 SQLite 看建表、插入和查询日志
python -m app.clients.mysql_exercise

# 用配置连接真实 DW，查订单表的一小批记录
python -m app.clients.mysql_client_manager

# 手动执行整条 Agent 图，打印各节点的自定义消息
python -m app.agent.graph
```

`-m` 表示从模块搜索路径找到末尾的模块并以主模块运行。在项目根目录启动时，`from app...` 这类包导入能定位到 `app`。带 `if __name__ == "__main__":` 的测试代码只在以主模块运行时触发。`mysql_exercise.py` 则把练习流程写在了模块顶层。

如果尚未初始化知识库，仓库文档中的构建命令是 `uv run python -m app.scripts.build_meta_knowledge -c conf/meta_config.yaml`，会写入 Meta MySQL、Qdrant 和 ES。按 [README 的启动说明](../README.md#quick-start) 准备相应服务与模型。已经构建过的环境先核对已有数据，直接重复构建可能遇到第 6 节所说的主键重复。

### 从症状反推该读哪个文件

| 现象 | 从哪里看起 |
| --- | --- |
| `No module named 'app'` | 检查是否在项目根目录用 `-m` 运行带绝对包导入的模块。 |
| MySQL 报 `1045 Access denied` | 核对 `app_config.yaml` 的 `db_dw` 或 `db_meta` 指向哪个实例，以及该实例里的账号。当前 Docker 对外端口是 `3307`，容器内部 MySQL 端口是 `3306`。 |
| 向量写入或搜索报维度不符 | 对照 Embedding 模型输出维度和 Qdrant 集合配置。`ensure_collection()` 只在集合缺失时创建。 |
| ES 连通但搜不到地区 | 依次确认字段 `sync`、业务 `value_index` 是否有文档、实际查询词及 `min_score`。刚批量写完时还要考虑索引刷新。 |
| 候选字段有了，SQL 却缺关联键 | 对照合并节点补齐的 `table_infos` 和 `filter_table` 裁剪结果。 |
| SQL 跑通但金额不合理 | 对照 `meta_config.yaml` 中指标描述和 `relevant_columns`，再检查 SQL 的聚合列与表关联。比如当前 `AOV` 描述写的是订单成交金额平均值，依赖列却指向 `order_quantity`，两处定义需要对照业务口径理解。 |

### 三个源码追踪练习

1. 从 `dim_region.region_name` 的 YAML 配置出发，写出它在 `ColumnInfo`、Qdrant payload 和 ES `ValueInfo` 中各是什么样子。再用 `sync: false` 的 `region_id` 做对照。
2. 打开 `validate_sql.py` 和 `graph.py`，在纸上画出先生成一条引用错误字段的 SQL 时，`error` 怎样流到 `correct_sql`，修正后的 `sql` 又怎样流到 `run_sql`。
3. 用一次问数的日志或 SSE 片段，把每条进度匹配到相应节点。任选一个召回结果，沿 `column_id` 追到字段的所属表，指出它在哪一步会进入 SQL 提示词。
