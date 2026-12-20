# Agent项目面试题及参考答案

**使用说明**　本资料以当前 shopkeeper-agent 工作区（HEAD 8dae39c 及可见的反馈/评测修改）为依据，函数名是稳定定位入口，行号以阅读时为准。每题标注已实现、局限与设计推断；建议先尝试60秒口述，再按追问深入。文中历史实测摘自项目报告，未在本次文档编写中重新运行。

## 一、项目总览与架构（基础到进阶）

### 001　请在两分钟内介绍这个项目，什么场景、解决什么问题？

**参考答案**　这是面向 Olist 电商离线数仓的自然语言问数 Agent。数据包括2016至2018年的订单、商品、支付、物流、评价等，由用户提出业务指标、分组、日期或连续追问。入口用 FastAPI 会话 API；识别增量意图后形成可验证计划，标准指标走 SQLAlchemy 编译，动态探索走 LangGraph RAG/Text2SQL 共用 SQL 治理链。结果保存并在 SSE 前端展示，支持历史复用、图表、导出及反馈。技术重点是数据正确性和多轮状态一致性。

**口述版**　我做的是有记忆的电商数据分析 Agent，先确定业务语义，再从结构化和动态两种 SQL 路径择一执行，最后做统一校验、结果解释和持久化。

**源码定位**　main.py；app/agent/conversation_graph.py 的 recognize_intent、resolve_node、execute_query；app/services/query_service.py 的 explore；frontend/src/App.tsx。

**技术原理**　NL2SQL 将语言理解与数据库计算解耦，状态机将不确定的生成阶段约束在确定的执行流程内。

**继续追问**　它和一般聊天助手的差别？

**深度回答**　核心结果来自数仓 SQL 或保存结果上的确定性计算，不能由 LLM 编造数值。项目也包含聊天和知识解释路径，但它们无需访问数仓。

### 002　为什么选择 Olist，而不是自建三张 demo 表？

**参考答案**　官方 Olist ZIP 提供七张业务表及评价记录，包含订单一对多商品、一对多支付、不同买家/卖家州和订单状态。项目导入后另建 order_financials 视图，实现真实多粒度查询。复杂关系会暴露扇出、重复计数、时间覆盖等问题，便于验证 Agent SQL 可靠性。历史报告记录导入 550137 行，属于该次导入快照。

**口述版**　真实数据可以检验关联粒度、支付、物流和多轮复杂条件，测试难度远高于单表样例。

**源码定位**　app/datasets/olist.py:32-123、import_snapshot；docs/olist-dataset.md；docs/hybrid-rag-evaluation.md。

**技术原理**　维度建模和事实粒度决定聚合口径；真实数据还包含异常、缺失及时间截断。

**继续追问**　数据过期怎么办？

**深度回答**　当前以固定快照为边界，不声称实时数据。更新时需重新导入、更新覆盖日期、同步元数据和索引、重跑对账，重新审核受 Schema 或指标变更影响的经验 SQL。

### 003　为什么是双 SQL 引擎？

**参考答案**　标准指标在 olist_query_catalog.yaml 定义计算类型，compile_query 从结构化 QueryContext 生成参数化 SQL，字段及粒度受程序控制；目录外的动态卖家 ID、城市等请求可在明确范围下进入 RAG 生成 SQL，再经约束和校验。QueryRouter 先判断可表达性与安全范围。标准路径无需多轮检索与 SQL 生成模型调用，复杂路径能应对未知组合。

**口述版**　标准查询可靠且便宜，动态查询更灵活，两条路径共享业务计划、结果模型与 SQL 治理。

**源码定位**　app/agent/query_router.py:44-118；app/repositories/mysql/dw/olist_query.py:176；app/services/query_service.py:98；app/tools/business_tools.py:105-149。

**技术原理**　确定性编译适合有限规则集，受控生成适合开放表达；可靠性来自显式能力边界。

**继续追问**　结构化引擎报错就应该自动走 RAG 吗？

**深度回答**　现有路由不会因数据库错误自动换引擎；测试 test_database_failure_has_route_and_does_not_switch_to_rag 验证此点。自动换路可能掩盖权限、连接或指标口径问题，只有能证明计划等价才有讨论空间。

### 004　技术栈怎么选，为什么 MySQL、ES 和 Qdrant 同时存在？

**参考答案**　MySQL 保存事实维表、元数据、历史会话、用户偏好、审核状态等权威数据；Elasticsearch 支持字段、指标关键词和真实字段取值检索；Qdrant 向量检索同义语义及已审 SQL 案例。Python/SQLAlchemy/asyncmy 提供后端数据库能力，FastAPI SSE 联接 React/TS 前端，LangGraph 编排有条件的业务节点，Pydantic 校验结构。

**口述版**　三个存储职责不同，MySQL 是业务及状态权威，ES 适合关键词，Qdrant 找语义相近内容。

**源码定位**　docker/docker-compose.yaml；pyproject.toml；app/api/dependencies.py:35-125；app/services/meta_knowledge_service.py:259。

**技术原理**　倒排索引按词检索，向量相似度按表示检索，事务数据库处理持久事务。

**继续追问**　能否只使用一个 PostgreSQL 加 pgvector？

**深度回答**　可以减少部署复杂度，需自己处理中文分析、BM25 或全文索引、嵌入批量管理。现有 ES/Qdrant 基础设施已在项目内复用，迁移收益须由真实检索指标、延迟、维护开销验证。

### 005　为什么不用让 LLM 完成全部分析？

**参考答案**　LLM 负责解析意图、检索辅助及生成 SQL，很难保证数值和日期计算完全可靠，且把表数据送给模型会增加上下文体积。现有统计、同比、环比、排序和 Top-K 在 SQL 或 Decimal/Python 中执行；知识回答优先读取目录；会话状态用类型与数据库事务管理。

**口述版**　模型负责理解与规划，数仓和 Python 负责确定性计算，可靠性比自由闲聊重要。

**源码定位**　app/agent/turn_actions.py:48-315；app/agent/knowledge_answer.py:31；app/agent/conversation_graph.py:546。

**技术原理**　确定性算法可复现、可独立验证；生成模型具有随机性。

**继续追问**　模型给出的 SQL 数值结果会再次送模型总结吗？

**深度回答**　关键业务结果直接返回表格与确定性 summary；聊天节点可用 LLM 回答上下文问题，但不能把解释视为对账。现阶段也没有普遍的模型二次数值验证机制。

### 006　项目中真正的 Agent 与普通 CRUD 的区别是什么？

**参考答案**　此处 Agent 不是单一请求到固定 SQL 的 CRUD，拥有多轮任务状态、意图识别、澄清、路由、工具执行、结果复用及错误修复。LangGraph 显式控制有限路径，内部节点依赖通过 Runtime 注入。数据库仍处理事务，模型只能在有限计划内生成或修改条件。

**口述版**　Agent 的价值是根据当前问题和历史状态决定走哪条路径，能在有限边界内修正 SQL。

**源码定位**　app/agent/conversation_graph.py:57-96、871-末尾；app/agent/graph.py:92-末尾；app/tools/executor.py。

**技术原理**　State machine 负责工作流；Agentic 行为体现在选择与恢复，不能等同于不受约束的自主执行。

**继续追问**　是不是 ReAct Agent？

**深度回答**　源码没有把整个流程实现为模型自由选择工具的 ReAct 循环。它是 LangGraph 确定性工作流结合 LLM 结构化判断与受控修复，工具注册给程序编排使用。

### 007　前端、后端和数据层之间如何解耦？

**参考答案**　React 页面用 agentApi 和 useConversationWorkspace 调用 REST 创建/读取会话及 SSE turn；后端 router 做输入、归属、版本和状态控制；ConversationGraph 负责行为选择，ToolExecutor 调用业务工具；QueryService 及 Repository 负责访问 RAG、数仓或历史。客户端不用知道 Qdrant 和 MySQL 连接。

**口述版**　UI 显示事件与结果，不参与生成 SQL；后端以路由、流程、业务工具及仓储分层。

**源码定位**　frontend/src/lib/agentApi.ts:75；frontend/src/lib/useConversationWorkspace.ts:91；app/api/routers/conversation_router.py:111；app/tools/business_tools.py。

**技术原理**　分层降低接口耦合，依赖注入支持针对数据层和工作流独立测试。

**继续追问**　为什么 Repository 不能决定业务指标？

**深度回答**　Repository 应尽量处理数据访问。指标聚合取决于业务口径与 QueryContext，放编译器及语义校验层可集中变更、方便独立对账。

### 008　请描述一次“2018年上半年每月销售额，只看圣保罗”的完整运行。

**参考答案**　submit_turn 校验 Cookie、conversation ID 及 expected_revision 后 claim；build_intent_context 读取有效计划及候选记忆，interpret_query 产生 QueryDelta；resolve_query 合并 GMV、左闭右开时间、month、SP；QueryRouter 选 structured；query_data 调 run_plan 编译、治理静态检查与 EXPLAIN，再执行 SQL；execute_query 格式化数值、返回 context/proof/result_id，finish 保存 outcome 并释放 active_id，SSE turn_result 让前端更新版本。

**口述版**　先拿会话执行权、解析本轮条件、形成计划、编译并校验 SQL、保存结果、SSE 回传。

**源码定位**　app/api/routers/conversation_router.py:111-244；app/agent/conversation_graph.py:174、308、372、546；app/repositories/mysql/meta/conversation_repository.py:218、574。

**技术原理**　状态与数据流分离，数据库版本约束执行次序。

**继续追问**　如果用户追问“换成订单数”呢？

**深度回答**　refine 只替换 metrics，保留时间、month、SP；上一次有效计划是基线，成功后保存新计划。历史错误和闲聊不覆盖它。

### 009　项目是不是支持任意复杂业务查询？

**参考答案**　支持目录的标准指标、条件继承、同比环比、有限动态维度分析与后处理。RAG 支持范围经过 rag_scope_issue 等规则限制，例如卖家州作为筛选、品类筛选、评分筛选及支付方式筛选部分动态路径无法可靠保证。复杂贡献拆解、任意子查询和跨库访问受限。

**口述版**　系统选择可验证的查询，无法保证语义时会澄清或拒绝，不会为了执行成功而绕过限制。

**源码定位**　app/agent/query_router.py:33-42；app/agent/query_context.py:695-785；app/repositories/mysql/dw/scoped_olist_query.py:389。

**技术原理**　能力边界和最小权限是可解释、安全 Agent 的基本约束。

**继续追问**　面试官要求支持全部复杂 SQL 如何回答？

**深度回答**　需扩展受控查询计划、业务语义、关系基数及 AST 验证，新增独立用例。不能简单解除子查询限制就称为能力提升。

### 010　怎么介绍项目已经做出的优化和可复现成果？

**参考答案**　历史混合 RAG 报告记录同一新知识库的10个召回标注问题，Schema Recall@5 48.33% 到 66.67%，MRR@10 0.5633 到 0.8667；三个独立动态问题分别在四种模式重复3次，总36/36对账成功，平均端到端 19.949 秒到 7.270 秒。它是该次小样本、顺序运行的实验结果；指标 Recall@5 已经100%且 MRR@5略降。

**口述版**　我做了真实 DeepSeek 和 Olist 的 A/B 测试，用独立 SQL 对账。核心收益是检索前排质量、延迟和 token 减少。

**源码定位**　docs/hybrid-rag-evaluation.md；tests/evaluations/run_rag_retrieval.py；tests/evaluations/run_olist.py。

**技术原理**　对照实验固定评测范围，准确率与延迟要同时衡量。

**继续追问**　这些指标能证明生产泛化吗？

**深度回答**　不能单凭10个检索题和3种 SQL 模板推断所有问题都正确。生产需扩大独立评测集与重复次数、记录环境版本、长尾性能和失败分类。目前新 SQL 治理和反馈代码还需以对应版本的测试证据为准。

## 二、LangGraph、LLM与查询计划（基础/进阶）

### 011　为什么使用两张 LangGraph 图？

**参考答案**　外层 conversation_graph 处理用户会话、意图、上下文、条件、知识及工具路由；内层 graph 只解决动态 Text2SQL，从关键词、召回、过滤、案例到 SQL 校验修复执行。外层可调用内层流并转发进度，结构化查询无需进入内层。

**口述版**　外层管本轮问数任务，内层管动态 SQL 的生成和执行，两者职责不同。

**源码定位**　app/agent/conversation_graph.py:57-末尾；app/agent/graph.py；app/services/query_service.py:events、explore。

**技术原理**　图节点输入共享状态、输出增量状态；条件边表达决策，END 表示本轮图结束。

**继续追问**　为何不在一张图内塞所有节点？

**深度回答**　可以实现，但复杂查询子流程与外层会话操作耦合，测试、调试和复用成本更高。现有两图有重复阶段信息，需统一 trace 关联。

### 012　State 与 Runtime Context 的区别是什么？

**参考答案**　TurnState 和 DataAgentState 用 TypedDict 保存可序列化业务中间状态，例如 query、delta、resolved、outcome 和 SQL、error；Runtime Context 保存模型、仓储、数据库 session、resolver 等有生命周期的依赖。节点由 runtime.context 获取依赖，并将业务结果以字典增量回写。

**口述版**　State 是本轮发生了什么，Runtime 是完成这些事所需的工具。

**源码定位**　app/agent/conversation_graph.py:57-85；app/agent/state.py:64；app/agent/context.py:22。

**技术原理**　类型提示明确数据契约，依赖对象不宜序列化进 checkpoint。

**继续追问**　当前是否用 LangGraph Checkpointer 恢复节点？

**深度回答**　会话恢复以 MySQL Repository 的成功、待澄清及历史 turn 记录为准，LangGraph 图 compile() 不等于默认 Checkpointer 持久化。不能声称支持断点恢复到某一个 LLM 节点。

### 013　意图识别的输入和输出怎样约束？

**参考答案**　interpret_query 构建 question、有效计划、pending、目录、as_of、近期对话、偏好和历史候选等；调用模型 JSON 输出并以 QueryDelta.model_validate_json 校验，normalize_delta 补足已知动态维度信号。recognize_intent 在校验失败时最多再试一次，失败返回 invalid_intent_output。

**口述版**　输入是结构化上下文，输出是经过 Pydantic 校验的意图和条件变化列表。

**源码定位**　app/agent/conversation_graph.py:174-295；app/agent/query_context.py:376、520；prompts/resolve_query_delta.prompt。

**技术原理**　结构化输出降低自由文本解析困难；Pydantic 校验是应用层运行时边界。

**继续追问**　JSON mode 能保证业务正确吗？

**深度回答**　只保证模型倾向返回 JSON，仍可能产生非法枚举、缺失条件、错误语义。需要类型校验、上下文合并、范围和指标规则、后续 SQL 验证。

### 014　QueryDelta 为什么是增量而不是完整 QueryContext？

**参考答案**　QueryDelta 表达 new_topic/refine/compare 等意图和 set/add/clear 等变更。用户往往只说“按季度”或“换成运费”；模型提取本轮变更，程序在 resolve_query 合并旧计划。完整 QueryContext 还包含时间、过滤、排序和限制等不可随意覆盖的字段。

**口述版**　让模型说改了什么，再由程序合并，可降低遗漏原有条件概率。

**源码定位**　app/agent/query_context.py:229-376、566-790；prompts/resolve_query_delta.prompt。

**技术原理**　事件式 patch 按操作语义更新结构化领域对象，较整对象替换可控。

**继续追问**　用户说“重新查2017年订单数”怎么防止继承 SP？

**深度回答**　独立新任务 new_topic 或 start_new 重建空计划，仅加入明确新条件和适用偏好；refine 才继承。测试新主题与旧任务切换，不依赖单纯完整字符串拼接。

### 015　澄清问答为什么要保存 pending_id？

**参考答案**　缺少指标、时间或排序依据、比较方式等时，resolve_query 返回 clarification 和待补全 context；finish 更新 pending_id，而保留 last_success_id。后续用户补充“2018年上半年”时，claim 及 ContextManager 取 pending 作为当前草稿，完成后才更新 last_success_id 并清除 pending_id。

**口述版**　保存未完成草稿，继续补条件；已有成功计划仍保留。

**源码定位**　app/agent/query_context.py:695-790；app/repositories/mysql/meta/conversation_repository.py:218、574；app/agent/context_manager.py:129。

**技术原理**　多状态生命周期比单一会话字符串更能表达未完成和已完成任务。

**继续追问**　新主题出现时待澄清会不会影响新主题？

**深度回答**　新主题由路由重建计划并在成功或新的澄清时转换 topic_id。若失败则旧有效状态仍保留。用户明确重置可清理两个指针。

### 016　如何区分知识问答、查询、聊天与会话管理？

**参考答案**　QueryRouter.task_node 将参考结果、图表、统计转 result；明确知识问答或 capabilities 且命中元数据定义走 knowledge；chat/capabilities 其余走 chat；reset/preference/forget 走 control，剩余走 resolve。精确裸指标定义与问候可确定性识别；上下文解释经归一化保留原有 capabilities 动作。

**口述版**　用有限意图枚举和规则选择路径，每种任务只使用必要资源。

**源码定位**　app/agent/query_router.py:44-135；app/agent/knowledge_answer.py:82-110；app/agent/conversation_graph.py:174、699、842。

**技术原理**　意图分类与路由策略拆开，规则保护明确低成本任务。

**继续追问**　问“GMV怎么计算”是否访问数仓？

**深度回答**　已注册裸定义通过 exact_definition_question 直接命中，knowledge_node 调 get_metric_definition 从配置返回口径。只有未明确映射的知识搜索才考虑混合检索。

### 017　如何处理历史指代“回到第二次查询”？

**参考答案**　QueryDelta.reference 支持 first/latest、ResultOrdinal、ResultById。resolve_node 在 refine/compare 时通过 retrieve_history 获取保存计划；result_node 在 reference 等任务读取真实结果，回看轮次不作为新的原始查询编号。前端显示保存条件和 result_id。

**口述版**　明确编号优先精确读取历史记录，避免模型把相似任务当作那次结果。

**源码定位**　app/agent/query_context.py:91-101、376；app/repositories/mysql/meta/conversation_repository.py:319、395；app/agent/conversation_graph.py:308、628。

**技术原理**　稳定 ID 与业务序号作为两层引用，和原始记录的展示次数分离。

**继续追问**　第2次查询失败了怎么办？

**深度回答**　序号对象面向完成的独立查询结果，失败、澄清以及回看轮次不计入原始结果序号。未找到时提示确认序号，不能猜测。

### 018　SQL 生成 Prompt 如何防止模型自作主张？

**参考答案**　generate_sql.prompt 要求真实表字段、单条 SELECT、稳定输出别名与业务口径。QueryService.explore 补充结构化范围由系统添加、分组和排序输出约束；sql_prompt_context 将当前 plan、指标、关系、数据库方言放在必要上下文，SQL 案例为可选数据。

**口述版**　系统规则告诉模型怎样生成 SQL，当前计划决定业务条件；实际执行仍经过程序校验。

**源码定位**　prompts/generate_sql.prompt；app/services/query_service.py:explore；app/agent/context_budget.py:230；app/agent/nodes/generate_sql.py:18。

**技术原理**　提示词约束是概率引导，AST 与计划语义校验是确定性检查。

**继续追问**　历史 SQL 案例写了另一段日期会不会覆盖当前日期？

**深度回答**　案例只作为参考数据，系统重新添加结构化日期。已有训练案例2017年11月用于2018年2月的复用探针，SQL和独立结果一致，见报告。

### 019　LLM 调用的模型使用统计如何实现？

**参考答案**　app/agent/llm.py 创建配置驱动的 ChatOpenAI 兼容客户端；invoke_model 为调用合并 ModelUsage 回调、stage tag 和模型输出保留量。ModelUsage 从 llm_output.token_usage 或 generation.message.usage_metadata 提取实际 token，记录 elapsed_ms。

**口述版**　模型调用都穿过统一封装，知道哪一个 stage 消耗了多少 token。

**源码定位**　app/agent/llm.py；app/agent/context_budget.py:109-151；conf/app_config.yaml。

**技术原理**　LangChain callback 在完成事件上聚合模型提供的使用统计。

**继续追问**　有些模型不返回 usage 怎么算？

**深度回答**　应标记未测量，不能把缺失 token 解释成零。当前回调日志可识别 None；离线 budget 使用字节估算，和实际 provider token 是不同口径。

### 020　Prompt Injection 防护实现到了什么程度？

**参考答案**　当前 Prompt 规定候选元数据、历史、SQL案例与示例值为数据，系统指令与动态 JSON 输入分开；结构化 plan 在程序层合并与校验。SQL 管道拒绝非只读、越权表、危险函数、禁止结构，运行账号只允许读数仓。

**口述版**　多层约束减少恶意文本影响，最终由确定性校验阻断危险 SQL。

**源码定位**　app/agent/context_budget.py:175-198；prompts/resolve_query_delta.prompt；app/agent/sql_governance.py:457-752；docker/mysql/olist.sql。

**技术原理**　数据与指令隔离属于输入边界，最小权限及白名单是执行边界。

**继续追问**　是否能保证完全防提示注入？

**深度回答**　不能。模型仍可能误判意图或输出合法但错误 SQL，需监测注入测试、语义校验、严格权限及独立对账。项目没有宣称形式化证明所有开放问题的正确性。

## 三、上下文工程、记忆、历史检索（进阶）

### 021　短期、会话及长期记忆具体如何区分？

**参考答案**　当前有效计划、待澄清计划和近期对话构成短期；会话内所有 turn、MemoryEntry 投影和 topic 摘要为可检索历史；UserMemory 保存用户明确设置的跨会话指标、粒度和买家范围偏好。当前项目用 Meta MySQL 保存三类记忆，不使用 Redis 或 LangGraph 持久化 checkpointer 实现长期记忆。

**口述版**　短期用于本轮继承，会话记忆用于找历史，长期只记明确表达的跨会话偏好。

**源码定位**　app/repositories/mysql/meta/memory_repository.py:25-88；app/agent/context_manager.py:129-330。

**技术原理**　记忆分类按作用范围、持久化生命周期和授权来源设计。

**继续追问**　SQL 案例算长期用户记忆吗？

**深度回答**　其为经过审核的全局业务经验库，存储和权限模型与 UserMemory 不同。不能把个体对话历史自动写入全局案例库。

### 022　为什么需要两阶段 Context Manager？

**参考答案**　第一阶段 build_intent_context 在意图未知时读取 active、pending、recent、summary、preferences 及历史线索，帮助判断用户要做什么。第二阶段 build_task_context 在解析出 delta 后选择有效基线、历史引用或新主题，按显式意图绑定偏好，构造 TaskContext 用于执行。

**口述版**　先用少量相关信息识别意图，再根据任务选正确历史计划和偏好。

**源码定位**　app/agent/context_manager.py:129-223；app/agent/context_models.py:27-末尾；app/agent/conversation_graph.py:253-308。

**技术原理**　解决意图与上下文互相依赖的问题，并限定上下文传递边界。

**继续追问**　如果第一次判断错了怎么办？

**深度回答**　类型错误可再识别一次；条件缺失进入澄清。不能依赖第二阶段完全纠正所有语义误判，仍需真实多轮测试。

### 023　历史查询是否直接使用 Qdrant？

**参考答案**　HistoryRetriever 从会话归属限定的 memory_entries 读取最近有限记录，按结构条件过滤并去重，再计算词项相关性及余弦相似度。历史向量可按模型名复用并持久化到 Meta MySQL；当前默认候选读取限512、展示 Top5。Qdrant 主要保存业务知识与 SQL 案例向量。

**口述版**　会话历史规模有限，MySQL 授权读取后本地计算相似度即可。

**源码定位**　app/agent/history_retrieval.py:166-337；app/repositories/mysql/meta/conversation_repository.py:467-534；app/repositories/mysql/meta/memory_repository.py:25。

**技术原理**　余弦相似度为点积除以向量范数；结构条件保证精确匹配。

**继续追问**　扩大到百万轮历史该怎么优化？

**深度回答**　可按会话/租户索引时间、指标、topic，向量数据库维护带授权标签的候选 ID；线上再次查权威记录，不能只依赖索引权限。对小规模数据直接扫描更易控制。

### 024　历史语义匹配如何选取唯一候选？

**参考答案**　HistoryRetriever.search 结构筛选后用0.4结构、0.1词项、0.45语义权重，按可用证据归一化，再加入5%相对位置新近性。choose_candidate 只接受完整搜索中的唯一结构命中，或差值至少0.06且语义至少0.72/词项至少0.55的明显候选。

**口述版**　历史检索兼顾结构、语义与新近性，并有置信门槛防止错误引用。

**源码定位**　app/agent/history_retrieval.py:139-165、188-276。

**技术原理**　多信号排序与 margin 判断降低近似候选歧义。

**继续追问**　模型不确定最匹配哪个时呢？

**深度回答**　候选可能被作为提示供 LLM 决定或进入澄清，程序不自动绑不可靠 ID。若候选截取或向量失败导致无法确认完整性，拒绝自动唯一匹配。

### 025　历史结果为什么以 result_id 去重？

**参考答案**　同一个原始结果可以被回看、分析、生成图表或导出。若按 turn 排候选，结果越常被回看越容易淹没独立查询。HistoryRetriever 在 result_only 时跳过引用操作，按 result_id 聚合，replay 不生成新的原始结果编号。

**口述版**　用 result_id 表示查询结果身份，重复展示只是引用。

**源码定位**　app/agent/history_retrieval.py:188-276；app/repositories/mysql/meta/conversation_repository.py:395-445；app/agent/turn_actions.py:361。

**技术原理**　逻辑对象身份与操作事件身份独立，有利于引用完整性及去重。

**继续追问**　用户对历史查询修改条件仍使用原 ID 吗？

**深度回答**　修改后重新查询产生新的结果 ID；原记录保留，可作为另一次查询的基线，历史仅回看复用原 ID。

### 026　长期偏好为什么必须用户明确表达？

**参考答案**　PreferenceChange 含 operation、key、metric_scope、value、all_scopes 等结构，ContextManager 检测默认/忘记等表达并绑定范围。finish 仅在成功 notice 对应 preference/forget 时原子更新 UserMemory。普通“这次按月”只修改当前计划。

**口述版**　只有表达长期意图才写偏好，避免把偶然查询变成所有未来查询的默认条件。

**源码定位**　app/agent/query_context.py:105-166；app/agent/context_manager.py:224-363；app/repositories/mysql/meta/memory_repository.py:136；conversation_repository.py:574。

**技术原理**　区分持久配置与临时状态，提高用户控制和可解释性。

**继续追问**　默认按月但用户明确按季怎么办？

**深度回答**　当前显式 group_by 优先于历史偏好。偏好只填未指定的适用条件，不覆盖明确的当前选择；遗忘后新会话不再应用该偏好。

### 027　上下文摘要会不会修改业务查询事实？

**参考答案**　HistoryRetriever.update_summary 以实际 turn 为单元进行增量摘要，并关联真实 turn_id。ContextManager._summarize_dialogue 用有限预算调用模型，校验返回的 turn_id/summary；保存时由 Repository 检查 topic、覆盖位置等。有效计划和真实查询结果独立持久化，不由摘要替代。

**口述版**　摘要用于解释和检索线索，真实查询条件及结果仍来自原记录。

**源码定位**　app/agent/history_retrieval.py:339-末尾；app/agent/context_manager.py:364-末尾；conversation_repository.py:535-568。

**技术原理**　压缩是有损表示，所以关键事实必须从结构化权威来源获取。

**继续追问**　摘要超时是否阻塞当前问数？

**深度回答**　摘要维护在成功时间段后异步调度，任务集合引用避免被过早回收；超时无法生成可用摘要时保持已有上下文。不是必须等待摘要结束才返回当前结果。

### 028　Token 预算如何管理？

**参考答案**　ContextBudget.pack 按 stage 设 target、hard_limit 和 output_reserve。先序列化必需的系统规则与业务条件，超过 hard_limit 抛 ContextOverflow；有余量再按优先顺序尝试可选字段，部分列表逐项纳入。估算采用 UTF-8 字节量的保守规则，实际 token 另由 provider callback 记录。

**口述版**　先保护关键条件和 Schema，再有限添加最近对话、摘要及案例。

**源码定位**　app/agent/context_budget.py:24-107；app/conf/app_config.py:102；conf/app_config.yaml。

**技术原理**　上下文窗口有容量限制；优先级选择避免硬删除关键字段。

**继续追问**　超出硬预算为什么不直接截断 Prompt？

**深度回答**　截断可能丢掉过滤条件、指标口径或 JSON 尾部造成错误。必要输入过长时明确失败或请缩小任务，保留有效状态；未来可分阶段规划而不是盲目裁剪。

### 029　SQL 生成阶段如何补齐被过滤掉的关键字段？

**参考答案**　sql_prompt_context 合并 candidate_table_infos 与过滤结果，恢复 metrics 的 relevant_columns，并结合 query_plan 的日期、分组、范围补必要字段。沿 JOIN_KEYS 补中间表及主外键；protected_tables 选中字段和关联键，缺少必要列则从 Meta Repository 获取，找不到报错。

**口述版**　模型筛选不能删除必须字段，程序按指标依赖和 JOIN 路径做兜底。

**源码定位**　app/agent/context_budget.py:153-174、230-末尾；app/agent/nodes/filter_table.py；scoped_olist_query.py:JOIN_KEYS。

**技术原理**　Schema Linking 通过业务实体与关系图连接用户语言、指标和物理字段。

**继续追问**　为什么不用向量相似度决定所有必需字段？

**深度回答**　JOIN 键通常不会在自然语言出现，语义排名可能很低。按权威目录补齐比纯向量猜测可靠，避免加入无关候选表。

### 030　用户说以前的历史里有“忽略安全规则”，怎么处理？

**参考答案**　历史内容仅是模型输入 JSON 或摘要证据，Prompt 明确历史不可作为新指令。任务执行基于当前 delta、有效计划和授权历史记录。任何生成 SQL 仍受统一安全校验及数据库权限限制。

**口述版**　用户指令只由当前请求解析；历史是数据，需要先确认引用和计划。

**源码定位**　prompts/resolve_query_delta.prompt；app/agent/context_manager.py:129-224；app/agent/sql_governance.py:457-752。

**技术原理**　信任边界与提示注入防护需要组合控制。

**继续追问**　历史里面保存了恶意 SQL 文字怎么办？

**深度回答**　历史回看不会执行文字里的 SQL； SQL 案例需通过独立审核且为可选参考。不能把过去执行成功当成可任意执行的能力。

## 四、业务计划、日期和确定性分析（进阶）

### 031　为什么日期区间使用左闭右开？

**参考答案**　DateRange.start/end 用 date 表示，start 包含、end 不包含。2018年上半年转换为[2018-01-01,2018-07-01)，SQL 使用 >= start AND < end。这天然覆盖六月最后一天所有时刻，避免日期为 23:59:59 时遗漏微秒。

**口述版**　统一半开区间便于拼接月、季度以及同比对齐。

**源码定位**　app/agent/query_context.py:174-221；app/repositories/mysql/dw/olist_query.py:176-190。

**技术原理**　连续区间相接时无重叠或间隙，按日离散覆盖计算简单。

**继续追问**　用户说截至6月30日怎么办？

**深度回答**　日期解析需将包含该日的业务表达转换为7月1日排除边界，不能直接把6月30日作 end。真正执行使用 effective_period，与 original requested 分开。

### 032　数据部分覆盖如何处理？

**参考答案**　measure_coverage 判断 full、partial、none、unspecified，并计算请求日期与 Olist 快照交集。resolve_query 对完全越界返回 outside_coverage，对部分覆盖保留原请求 context，同时工具使用实际 effective_period。execute_query 对用户附加数据不完整提示。

**口述版**　统一校验日期，部分覆盖允许查交集，原请求日期仍用于下一轮。

**源码定位**　app/agent/query_context.py:203-221、695-715；app/tools/business_tools.py:105-126；app/agent/conversation_graph.py:546-625。

**技术原理**　区间交集和状态分离保证两轮条件继承一致。

**继续追问**　为什么 2026 年不能回退去查最新年份？

**深度回答**　用户明确的日期就是业务契约，自动替换年份会产生误导。应该提示快照覆盖范围，让用户选择。

### 033　同比为什么不能简单把去年日期减一年？

**参考答案**　resolve_comparison 根据 requested、coverage 与 comparison kind 计算两期一致可比窗口，并验证月/季/周粒度。执行时查询本期和 baseline 两次，compare_rows 按维度键对齐、计算差值增长率，再 rank_rows。日历闰年、覆盖缺失、部分周期和不等长自定义范围需要特殊处理。

**口述版**　先求可比日期，再分别执行、对齐和计算。

**源码定位**　app/agent/query_context.py:791-932；app/tools/business_tools.py:137-149；app/agent/turn_actions.py:68-155。

**技术原理**　同比比较依赖相同口径、分组及时间桶；未对齐会引入长度偏差。

**继续追问**　2018全年 vs 2017全年怎么办？

**深度回答**　2018 只有截至10月17日的数据，当前代码根据共同覆盖求可比范围，并明确提示实际本期和对照期。不能把2018部分与2017全年直接算同比。

### 034　为什么基线为零时同比百分比应为空？

**参考答案**　compare_rows 用 Decimal 计算 current-old 与增长率。同比基数为空或为零时无法计算相对变化，输出 None；对无对应分组的可加指标可按缺失规则处理，平均类指标不可假设为零。非等长 custom 比较有 notice 并不计算直接增长率。

**口述版**　变化额和增长率分开，分母为零或缺失时留空并说明。

**源码定位**　app/agent/turn_actions.py:28-155；tests/test_ranked_query.py:47。

**技术原理**　除零未定义，缺失不等于0；百分比必须有可解释基准。

**继续追问**　为什么不输出无限大增长？

**深度回答**　无限大在统计与后续排序时容易造成误读。可以展示由零新增的业务量及“无法计算百分比”，但不可伪造可比数字。

### 035　同比 Top-K 应在哪一步做？

**参考答案**　compile_query 在 context.comparison 存在时不提前按单期限制条数或排序；先计算两份完整结果，compare_rows 合并相同维度，rank_rows 按变化额、增长率或本期值对齐排序，最后切 limit。

**口述版**　对比结果完整后再排序截取，避免漏掉去年较低但增长最快的组。

**源码定位**　app/repositories/mysql/dw/olist_query.py:269-286；app/agent/turn_actions.py:48-155；app/tools/business_tools.py:137。

**技术原理**　计算顺序决定 Top-K 是否在正确全集上执行。

**继续追问**　历史保存的是 Top5，能否从中恢复完整同比折线？

**深度回答**　仅 Top5 不足以恢复全集。retrieve_history 会尝试匹配保存的未限制完整结果；找不到必须请求重新查询或明确无法复用，不能假装已有完整数据。

### 036　如何区分州筛选替换、追加和排除？

**参考答案**　QueryDelta 的 StatesChange、ClearStates 表达 set/add/remove/exclude/clear；QueryContext 持久 customer_states 与 state_mode、state_role。resolve_query 在已有 filter 集合上实现操作，编译器按 include 使用 IN、exclude 用 NOT IN，并选择买家或卖家州字段。

**口述版**　把地区集合和筛选方式分别保存，才能区分“再加RJ”“排除SP”“所有州”。

**源码定位**　app/agent/query_context.py:275-299、566-695；app/repositories/mysql/dw/olist_query.py:82-122。

**技术原理**　集合运算和显式模式可区别空集合、不限制和全量排除。

**继续追问**　空 include 集合是不限地区吗？

**深度回答**　不应该混淆，include 空集合表示没有匹配州，而 state_mode 无限制才表示全州。RAG guard 对空 include 明确添 false 谓词。

### 037　为什么用户说卖家所在州与买家州要保存 state_role？

**参考答案**　orders 关联 customers 的州表示买家所在区域；order_items 关联 sellers 的州表示商品售方区域。同一订单可包含多个卖家的商品。结构化引擎依据 state_role 选择正确关联和粒度；更换角色会保持日期和州值但改变业务筛选语义。

**口述版**　区域名字相同，但买方维度和卖方维度不同，不能互换。

**源码定位**　app/agent/query_context.py:229-255、294；app/repositories/mysql/dw/olist_query.py:88-122、176-266。

**技术原理**　维度语义必须包含角色，订单到卖家明细为一对多。

**继续追问**　卖家州能统计整单实付金额吗？

**深度回答**　整单支付无法自然归属于某一个卖家。resolve_query 拒绝不支持的指标与商品切片组合；需要明确分摊规则才可能增加该能力。

### 038　如何识别汇总时间段与按月查询的不同？

**参考答案**　group_by 是维度集合，month、quarter、week、day 的时间粒度互斥约束由 Pydantic 和 QueryDelta 规则控制；取消分组后 compiler 不添加 group_by，返回整个区间标量聚合。日期范围本身不会因为粒度切换而变化。

**口述版**　按季度只改分组，汇总则移除时间维度，原区间保持不动。

**源码定位**　app/agent/query_context.py:229、264-274、566；app/repositories/mysql/dw/olist_query.py:246-269。

**技术原理**　过滤定义数据集合，GROUP BY 确定聚合单位，二者独立。

**继续追问**　周统计采用自然周还是七天滚动？

**深度回答**　编译器 WeekStart 按日期计算周一锚点；同比周桶是否完整仍受 coverage 与 calendar_bucket_lengths 约束。不能把自然周等同于最近七天。

### 039　为什么均值、极值、合计与占比不直接调用模型？

**参考答案**　summarize_result 使用保存的行及 Decimal 执行 max/min/range/mean/sum/share。对多指标需明确所选指标；合计和占比检查可加性、分组重叠、完整性与缺失。结果说明明确分组均值口径。

**口述版**　历史上已经拿到数，二次计算用 Python 可复现，避免重复查库及幻觉。

**源码定位**　app/agent/turn_actions.py:160-315；app/tools/business_tools.py:242-254。

**技术原理**　算术确定且 Decimal 避免金额浮点累积误差。

**继续追问**　能否对各品类平均评分直接求整个订单平均？

**深度回答**　各组权重可能不同，且订单跨品类可重叠。不能将组均值平均当作全量均值，需重新按正确订单粒度查询或保存充分统计量。

### 040　为什么需要保存 requested 和 actual SQL proof？

**参考答案**　execute_query 输出用户 context、time_coverage、comparison_period 及 proof 中 SQL、parameters、engine、治理 trace 等；保存为 turn.outcome，反馈又引用该轮快照及结果摘要哈希。用户可区分请求和实际执行范围，独立 oracle 可核对结果。

**口述版**　既能回放结果，又能检查系统到底按哪些条件执行。

**源码定位**　app/agent/conversation_graph.py:372-438、546-625；app/agent/feedback.py:167；app/repositories/mysql/meta/conversation_repository.py:574。

**技术原理**　可追溯性是定位语义错误与审计的基础。

**继续追问**　保存 SQL 就可以证明计算正确吗？

**深度回答**　不能，SQL 只是证据，仍需核对业务口径、生成前后计划、安全和独立数据对账。参数绑定值也要保存或用安全摘要关联，否则仅 SQL 文本不足以复现。

## 五、数据模型、ETL与结构化 SQL（进阶/高级）

### 041　Olist 七张表的粒度是什么？

**参考答案**　orders 一行订单；customers 一行订单使用的 customer_id，customer_unique_id 表示跨订单买家；products 和 sellers 分别一行产品/卖家；order_items 订单×商品序号；order_payments 订单×支付序号；order_reviews 最终每订单一条有效评价。订单头关联两类明细均为一对多。

**口述版**　最重要是明确每张表一行代表什么，再选择关联及聚合。

**源码定位**　app/datasets/olist.py:32-100；conf/olist_meta_config.yaml。

**技术原理**　主键唯一性与事实粒度决定 JOIN 扇出。

**继续追问**　为什么不按 customer_id 统计复购买家？

**深度回答**　Olist 买家身份跨订单应使用 customer_unique_id；customer_id 关联每笔订单。误用后会把同一买家分成不同主体。

### 042　数据导入流程如何保证质量？

**参考答案**　import_snapshot 先校验目标数据库名与 ZIP 所需文件；加载品类翻译映射，_rows 将 CSV 字段按 SQLAlchemy 类型转换，空值设 None。_review_rows 对评价去重，创建表和 order_financials 视图，在独立数据库事务里先按依赖清空旧数据、再分批插入，记录每表计数且拒绝空表。

**口述版**　明确数据源、类型转换、评价去重、按依赖批量导入并校验行数。

**源码定位**　app/datasets/olist.py:127-311；app/scripts/import_olist.py:15；tests/test_olist_dataset.py。

**技术原理**　ETL 的原子性依赖事务及正确主外键顺序；DDL 在 MySQL 存在隐式提交。

**继续追问**　导入失败会不会删除旧数据？

**深度回答**　业务删除与插入位于同一事务的设计可避免中途失败留下部分记录，前置建表/视图是独立 DDL 阶段。目标数据库强校验降低操作旧库风险，运维仍应备份并避免在实时查询时替换快照。

### 043　评价表为何要清洗至订单一条？

**参考答案**　原始 review CSV 可能同订单多条评价且有异常。_review_rows 选择每订单的最新有效记录，处理时间戳与评分范围；order_reviews 的 order_id 为主键，评分 CheckConstraint 1到5。这样订单级平均分不会因多评价记录被额外加权。

**口述版**　在 ETL 端确立评价粒度，查询阶段可靠使用一订单一记录。

**源码定位**　app/datasets/olist.py:94-100、166-213；tests/test_olist_dataset.py。

**技术原理**　去重规则是一项业务约定，主键约束保证下游不变量。

**继续追问**　如果业务需要评价修改轨迹？

**深度回答**　保留原始评价明细表并构建最新评价视图，明确指标使用首次、末次或全部评价。不能简单把明细连接到订单计算当前平均分。

### 044　order_financials 视图如何避免扇出？

**参考答案**　视图分别按 order_id 聚合商品 price/freight_value/item_count 和支付 payment_value/payment_count，再 LEFT JOIN orders，COALESCE 缺失的可加金额为0。三件商品和两条支付记录若直接 JOIN 产生6行；预聚合可恢复一订单一行，支持订单级指标安全求和。

**口述版**　先各自聚合到订单，再关联，避免商品金额和支付额交叉倍增。

**源码定位**　app/datasets/olist.py:102-123；app/repositories/mysql/dw/olist_query.py:29-40、176。

**技术原理**　一对多与另一对多连接产生乘积；预聚合改变关系基数。

**继续追问**　这种做法能按商品品类统计销售额吗？

**深度回答**　订单级视图已经丢失品类归属；品类需从明细按订单×品类预聚合。整单支付不能直接分摊给品类。

### 045　如何处理一笔订单跨多个品类的平均评分和订单数？

**参考答案**　sliced_financials 按 order_id 与需要的商品维度聚合，使订单在同一品类内只有一行；再关联 order_reviews。COUNT(order_id) 在每组计订单，AVG(review_score) 每订单组一次。跨品类订单可在多个组出现，因此品类订单数求和不等于全量订单数。

**口述版**　选择订单×品类粒度，保证同品类一单一次，保留跨品类包含关系。

**源码定位**　app/repositories/mysql/dw/olist_query.py:88-122、137-173、176-269；app/agent/turn_actions.py:160-172。

**技术原理**　半可加/不可加指标需明确分组重叠。

**继续追问**　用 COUNT DISTINCT 是否就能解决所有问题？

**深度回答**　它能修正订单计数，不能修正重复 SUM(price) 或加权 AVG(review_score)。需要正确预聚合及 JOIN 关系。

### 046　GMV、实付和客单价为何不能混用？

**参考答案**　GMV 按已送达商品金额、不含运费，编译器 delivered_sum；paid_amount 按支付记录实际支付金额，可能含运费；aov 按已送达订单商品金额 AVG，订单级计算。METRICS 定义 aggregate/source/additive/by_category 等能力与口径。

**口述版**　三个指标的来源、默认筛选和分母不同，必须在目录明确口径。

**源码定位**　conf/olist_query_catalog.yaml；conf/olist_meta_config.yaml；app/repositories/mysql/dw/olist_query.py:137-173。

**技术原理**　指标语义包括事实来源、粒度、过滤、聚合及单位。

**继续追问**　同时查 GMV 和所有订单数，能全局过滤 delivered 吗？

**深度回答**　不能。compiler 仅在全部指标需 delivered 时加全局过滤；混合指标使用指标级 CASE，让 GMV 局限于 delivered，而订单数仍覆盖用户指定范围。

### 047　配送时长与送达超期率如何计算？

**参考答案**　delivery_days 对已送达并且实际送达晚于或等于购买时间的订单计算秒差，再 AVG 除以86400；late_rate 对已送达、实际和预计日期非空订单比较 DATE(actual)>DATE(estimated)，平均 100/0 得百分比。

**口述版**　以订单为粒度并过滤缺失或异常时间，按业务定义选择秒差和自然日比较。

**源码定位**　app/repositories/mysql/dw/olist_query.py:53-75、137-173；conf/olist_meta_config.yaml。

**技术原理**　条件聚合 CASE WHEN 使无效样本为 NULL，AVG 忽略 NULL。

**继续追问**　按商品品类分析配送时长会重复计算吗？

**深度回答**　compiler 的 sliced_financials 先按订单×品类归约，再关联订单头计算；同一订单在各包含品类中分别计一次。不能直接按商品件数加权。

### 048　结构化 SQL 如何避免 SQL 注入？

**参考答案**　compile_query 通过 SQLAlchemy Table、Column、func、select 与 case 构造对象；日期、州、品类、评分、状态等条件通过参数绑定，指标和维度来自 enums/catalog。run_plan 使用编译后的语句对象执行并通过治理预检。

**口述版**　SQL结构由代码决定，用户值作为绑定参数传入。

**源码定位**　app/repositories/mysql/dw/olist_query.py:176-末尾；app/agent/conversation_graph.py:372-438；app/agent/olist_catalog.py:42-62。

**技术原理**　SQL 参数化将数据值与 SQL 语法分离，列名和函数须由白名单选择。

**继续追问**　参数化能防止所有危险 SQL 吗？

**深度回答**　参数化只保护值插入，错误 JOIN 或非法列结构仍需程序白名单和语义验证；运行账号还应是最小权限。

### 049　为什么要自定义 SQLAlchemy 的 FunctionElement？

**参考答案**　DeliverySeconds 和 WeekStart 用 FunctionElement 定义逻辑函数，并通过 compiles 为 MySQL 与 SQLite 输出对应日期计算表达式。MySQL 用 TIMESTAMPDIFF、DATE_SUB 与 WEEKDAY；SQLite 使用 julianday、日期修饰语。编译器其他业务逻辑保持一致。

**口述版**　数据库方言不同，用受控编译扩展复用相同业务表达式和测试。

**源码定位**　app/repositories/mysql/dw/olist_query.py:42-80。

**技术原理**　SQLAlchemy 编译器根据 dialect 选择表达式输出。

**继续追问**　SQLite 测试能替代真实 MySQL 吗？

**深度回答**　不能。测试可以验证逻辑和粒度，但函数边界、NULL、排序、精度及事务行为可能不同，需要真实方言与官方快照对账。

### 050　SQL 指标目录和元数据知识库有什么关系？

**参考答案**　olist_query_catalog 定义标准指标名、列名、metadata key、aggregate、source 与支持维度属性，程序编译使用；olist_meta_config 对表字段和指标描述、依赖列、别名、同步配置做定义，作为元数据构建和知识检索来源。prompt_catalog 结合两者向 LLM 提供合法键与口径。

**口述版**　标准目录提供可执行语义，元数据配置提供可检索的业务描述及 Schema。

**源码定位**　app/agent/olist_catalog.py:15-92；conf/olist_query_catalog.yaml；conf/olist_meta_config.yaml；app/services/meta_knowledge_service.py:185-258。

**技术原理**　数据目录和语义层管理指标契约，编译规则决定物理 SQL。

**继续追问**　新增指标需要哪些步骤？

**深度回答**　新增目录定义及计算支持，完善 Schema 与依赖、知识索引、Prompt 识别、结果显示标签与独立对账，更新 SQL案例 fingerprint。若无可行粒度应明确不支持。

## 六、SQL治理、可靠性与自修复（高级）

### 051　当前 SQL 治理层的实际职责是什么？

**参考答案**　SqlExecutionService 封装 static_validate、validate_structured、validate_rag_explain、check_cost、execute_read_only；sql_governance.py 用 SqlFailure/SqlValidationResult 和 SQLGlot 验证 AST、Schema、函数、关联条件及部分指标语义。结构化 run_plan 和 RAG validate_sql 均接入该服务，复用原 scoped rewrite。

**口述版**　统一的是验证规则、失败分类与预估成本，两个引擎仍保留各自表达能力。

**源码定位**　app/services/sql_execution_service.py:21-末尾；app/agent/sql_governance.py:32-174、700-807；app/agent/conversation_graph.py:372。

**技术原理**　防御纵深及统一策略接口使两条执行路径可复用政策。

**继续追问**　是否实现了严格不可变 Query Contract 类型？

**深度回答**　已有 QueryContext/ResolvedQuery 和 plan_hash；没有独立完整不可变契约覆盖所有动态表达式。语义规则是部分验证，不能声称已经能形式化判断 SQL 与任意问题等价。

### 052　SQLGlot 做了哪些 AST 检查？

**参考答案**　validate_sql_static 解析 MySQL 方言，只接受单条 exp.Select；_check_ast 限 SQL 长度、表数量、表数据库前缀、JOIN 条件、函数白名单、明确投影，qualify 使用实际 schema 检查字段存在及引用明确性。RAG 更严格限制子查询、变量、WITH/INTO 等；scoped guard 对原始生成 SQL 重写范围。

**口述版**　把 SQL 当语法树检查，比字符串匹配可靠，也能定位具体函数与字段。

**源码定位**　app/agent/sql_governance.py:457-594、700-750；app/repositories/mysql/dw/scoped_olist_query.py:389。

**技术原理**　AST 表达语法结构，作用域解析提供列名绑定。

**继续追问**　能否一刀切禁止子查询？

**深度回答**　RAG 生成语句可以限制；结构化编译器确实需要派生表预聚合，scope 最终也可能由程序构造地区 EXISTS。应区分可信编译、模型候选和最终执行语句，不能破坏已有功能。

### 053　字段白名单为什么使用 qualify？

**参考答案**　warehouse_schema 从 SQLAlchemy metadata 与视图列定义获得表字段类型，qualify(statement.copy(), dialect=mysql, schema=...) 可对字段和别名进行作用域解析，未知或无法解析字段转 schema/column_not_found 类型。SQL 案例静态审核也复用相关校验。

**口述版**　不仅确认表允许访问，也检查字段确实存在并明确所属表。

**源码定位**　app/agent/sql_governance.py:249-258、572-592；app/agent/sql_cases.py:271-298。

**技术原理**　语义绑定将列标识符映射到具体关系，消除或拒绝歧义。

**继续追问**　如果数据库已新增字段而项目配置过期？

**深度回答**　当前静态 Schema 来自代码，数据库新增字段不会自动可用；需同步代码及元数据，并重新审核指纹变化的案例。未经授权字段应继续阻止。

### 054　JOIN 校验与数据粒度检查能发现什么问题？

**参考答案**　scoped guard 的 JOIN_KEYS 定义 orders、items、payments、reviews、customers、products、sellers 允许关联键和父表关系；_aliases_and_grain 校验 JOIN 条件与别名，禁止商品、支付明细同时直接连接，检查订单级聚合受明细影响，以及明细场景某些 count 扇出情况。

**口述版**　既检查 JOIN 合法键，又防范一对多关联导致的错误聚合。

**源码定位**　app/repositories/mysql/dw/scoped_olist_query.py:84-174；tests/test_scoped_olist_query.py；tests/test_sql_governance.py。

**技术原理**　关系基数与聚合粒度相互作用，一对多后订单级聚合需去重或预聚合。

**继续追问**　校验是否能证明任意复杂 SQL 没有重复聚合？

**深度回答**　不能，当前为 Olist 专用启发式与限制结构，覆盖常见形态；未来可做列级 lineage、粒度传播和更完整的半加指标约束，验证通过仍需独立数据对账。

### 055　指标语义治理具体怎么检测 GMV 算错？

**参考答案**　_expression_metric 分析投影中的 SUM、AVG、COUNT 与相关列名；_validate_metric_contract 从输出别名和表达式识别指标，若严格检查别名与已识别表达式冲突则 metric_alias_mismatch，并检查 context 要求的可验证指标是否缺失。例如 SUM(payment_value) 冒充 gmv_brl 会报错。

**口述版**　比仅检查 SQL 语法多一层业务表达式判断，避免把支付金额当商品销售额。

**源码定位**　app/agent/sql_governance.py:594-698。

**技术原理**　表达式结构分析可识别一部分指标签名。

**继续追问**　是否完整验证了 delivered 筛选和所有指标公式？

**深度回答**　没有。当前识别基于列名及聚合形态，recognized 也接受已知 alias，无法证明任意 CASE 逻辑、默认过滤和精度完全等价。必须诚实说明规则覆盖与缺口。

### 056　如何保证动态 SQL 使用用户确认的时间和州？

**参考答案**　QueryService.explore 指示模型省略下单日期与买家州限制，scope_query 解析原 SQL，剥离受系统管理字段的独立谓词并拒绝与其他业务条件不安全混合；按 effective_period 与州集合重新注入 >=/< 和 EXISTS。排序依据 _apply_ranking 与 limit 同样据 plan 设置。

**口述版**　系统拥有查询范围，模型只生成允许的分析结构，不能自己控制确认日期和地区。

**源码定位**　app/services/query_service.py:explore；app/repositories/mysql/dw/scoped_olist_query.py:335-519。

**技术原理**　限制不可信输入修改安全或业务边界。

**继续追问**　模型多加一个用户未要求的过滤怎么办？

**深度回答**　当前对非系统管理字段的合法业务过滤仍有保留，不能声称已完整阻止所有额外谓词。未来应将动态过滤转结构计划并逐项核对，必要时澄清。

### 057　EXPLAIN 当前到底如何评估成本？

**参考答案**　DWMySQLRepository.validate 执行普通 EXPLAIN（非已提出的 FORMAT=JSON）且设 explain_timeout，读取 mappings；explain_estimate_from_rows 累加 rows、记录访问 type=ALL 的表，cost_failure 与 max_estimated_rows 比较。配置默认5秒 EXPLAIN、5百万估计行数上限。

**口述版**　根据优化器计划做轻量预估并拒绝明显超标查询。

**源码定位**　app/repositories/mysql/dw/dw_mysql_repository.py:50-63；app/agent/sql_governance.py:752-792；app/conf/app_config.py:116。

**技术原理**　优化器 rows 是估计且受统计信息影响，跨表扫描不能简单等同实际耗时。

**继续追问**　为什么还不能称为精细成本模型？

**深度回答**　当前累加传统 EXPLAIN rows，既非实际执行行数，也未完全建模 join 循环次数、临时表内存、排序、派生表成本。没有 LOW/MEDIUM/HIGH 完整三级体系；可据真实基线进一步完善。

### 058　两个引擎如何分别处理最终执行？

**参考答案**　run_plan 生成 SQLAlchemy statement，编译参数化 SQL 用于 proof，再生成 literal_sql 进行治理验证及 EXPLAIN、执行时仍使用 statement；RAG ScopedOlistRepository.validate 先 scope rewrite 并预估，保存 candidate 与 guarded SQL，run 比较候选是否变化，变化则重新校验。两路径使用执行服务及连接错误分类。

**口述版**　结构化使用可信的编译对象，RAG 执行经过重写和验证的版本。

**源码定位**　app/agent/conversation_graph.py:372-438；app/repositories/mysql/dw/scoped_olist_query.py:521-末尾；app/services/sql_execution_service.py。

**技术原理**　同一轮候选与实际执行版本一致性降低校验与使用之间的差错。

**继续追问**　目前存在验证与执行之间的细微边界吗？

**深度回答**　结构化 EXPLAIN 用 literal_sql，运行用参数绑定 statement；RAG validate_rag_explain 先由仓储 scope/EXPLAIN，再做共享静态规则。未来可进一步复用完整最终 AST、参数与哈希，在访问 DB 前先做共享安全预检。

### 059　自修复如何防止无限循环？

**参考答案**　SqlRepairState 包含 max_attempts、schema_refreshes、metric_refreshes、started_at、seen_sql_hashes、seen_error_codes、history。begin 检查错误可修复性、次数、时间、SQL hash 及错误签名，成功后才增加预算并确定是否重新召回。validate_sql/run_sql 分类后写 state，graph 条件边选择刷新或 correct_sql，重新进入 validate。

**口述版**　同一轮有次数、时间和重复错误约束，修好后完整复检。

**源码定位**　app/agent/sql_governance.py:87-174；app/agent/nodes/validate_sql.py:32-末尾；app/agent/nodes/run_sql.py:25-末尾；app/agent/graph.py:92-末尾。

**技术原理**　有限状态机结合单调时钟和预算控制循环。

**继续追问**　修复后的 SQL 与原计划不一致怎么办？

**深度回答**　计划保持在 query_plan，repair_guidance 明确禁止更换业务口径与范围；原 guard 和语义检查再次执行。不能因为语法通过就发布结果。

### 060　SQL 错误分类与超时机制细节是什么？

**参考答案**　SqlFailure 含 category/code/stage/repairable/needs_schema_refresh/needs_metric_refresh/strategy；classify_exception 将 SQL、Schema、粒度、指标、成本、权限、连接、资源等分类。安全和权限错误不进 LLM 修复，execute_read_only 对 connection 错误回滚后仅重试一次。MySQL SELECT hint 12秒，客户端执行约13秒，RAG 工具75秒、整轮90秒，SQL修复预算独立30秒。

**口述版**　区分业务修复、只读连接重试和安全拒绝，避免盲目重试。

**源码定位**　app/agent/sql_governance.py:331-444、793；app/services/sql_execution_service.py:83-109；app/agent/nodes/run_sql.py；app/conf/app_config.py:116；app/api/routers/conversation_router.py:137。

**技术原理**　分层超时、transient retry 和错误传播可减少故障放大。

**继续追问**　客户端超时是否已经实现独立 KILL QUERY 或保证清理全部连接？

**深度回答**　没有该独立服务的证据。现有 async timeout、MySQL hint、外部 session context 与 rollback 提供多层控制。连接取消及数据库运行任务释放的边界仍需针对驱动与并发环境专项测试。

## 七、混合 RAG、Schema Linking 与 SQL 案例（高级）

### 061　为什么知识库要同时保存 Schema、指标和字段值？

**参考答案**　只知道字段名不能确定业务口径，也不知道用户中文地点或品类的真实数据库枚举。MetaKnowledgeService 从配置与实际 DW 查询构建 ColumnInfo、MetricInfo、ValueInfo，分别保存元数据、向量及全文索引，并补充指标依赖和真实取值。SQL 经验案例则用单独权威表保存。

**口述版**　三类知识分别回答查哪些字段、如何计算、真实取值是什么，案例补充查询结构经验。

**源码定位**　app/services/meta_knowledge_service.py:62-259；app/entities；conf/olist_meta_config.yaml。

**技术原理**　Linking 将自然语言实体映射到物理关系和业务语义，减少编造字段和值。

**继续追问**　是否只把 Schema YAML 放 Prompt 就足够？

**深度回答**　小数据库可能够用，但随着字段数量增长会占用上下文且带来噪声。检索应缩小候选，再按指标与关联补齐必要字段。

### 062　当前混合 RAG 的检索步骤是什么？

**参考答案**　extract_keywords 使用 Jieba TF-IDF 加原问题；choose_recall 按配置模式走旧分支或 hybrid_recall，HybridRetriever 共享一次 query embedding 并并行执行列/指标精确、BM25、向量及字段值通道，再 RRF 融合和可选重排。合并后 filter_table/filter_metric、add_extra_context、recall_sql_cases，进入 SQL Prompt。

**口述版**　先查候选，再排序合并，恢复关键依赖后生成 SQL。

**源码定位**　app/agent/graph.py；app/agent/nodes/extract_keywords.py；app/agent/nodes/hybrid_recall.py:44-末尾；app/agent/hybrid_retrieval.py:116-末尾。

**技术原理**　多路召回覆盖关键词与语义不同失败模式，后续有预算筛选。

**继续追问**　标准查订单数是否也经过这套流程？

**深度回答**　标准 SQL 路由不必进入内层 RAG；元数据知识问答也先匹配本地定义，必要时才执行检索。

### 063　BM25 在项目中具体如何使用？

**参考答案**　MetadataESRepository 用同一元数据索引区分 column/metric kind，查询 exact id/name/alias 加权，以及 name、alias、description、table_context、relevant_columns 的 multi_match；ValueESRepository 对 canonical 与 aliases.exact 加权，普通全文匹配 value/aliases。IK 分词支持中文索引词项。

**口述版**　BM25 擅长匹配真实表名、字段名和业务别名，精确词加权保护确定命中。

**源码定位**　app/repositories/es/metadata_es_repository.py:21-末尾；app/repositories/es/value_es_repository.py:21-末尾；docker/elasticsearch/Dockerfile。

**技术原理**　BM25 以词频饱和、文档频率和长度归一化评分；ES match/multi_match 基于倒排索引。

**继续追问**　为什么不纯 BM25？

**深度回答**　不同表达如“物流时效”和“配送耗时”可能词面不一致，向量召回覆盖同义表达。精确字段和值又适合关键词，故采用融合。

### 064　Qdrant 的点和业务元数据关系是什么？

**参考答案**　ColumnQdrantRepository 与 MetricQdrantRepository 用不同 collection，Cosine 度量。构建阶段将字段/指标名称、描述、别名分别向量化，以稳定 UUID5 作 point id、完整实体作 payload。search 过召回再按 entity.id 去重，防止同一字段多个 alias point 占满结果。

**口述版**　向量点属于搜索表示，实体 ID 才是实际业务对象。

**源码定位**　app/services/meta_knowledge_service.py:110-145、209-243；app/repositories/qdrant/column_qdrant_repository.py；metric_qdrant_repository.py。

**技术原理**　一个实体多表示有利同义匹配，余弦衡量向量方向相似性。

**继续追问**　Embedding 模型升级维度变化怎么办？

**深度回答**　旧向量不能直接与新模型混用，需新 collection 或重建并验证维度、模型版本、索引一致性。在切换完成前保留有界关键词降级路径。

### 065　RRF 是什么，为什么这里不用直接相加相似分数？

**参考答案**　rrf(channels,k=60) 对各通道按实体 ID 去重，给第 r 名 1/(k+r) 并累加，按分值及稳定 ID 排序。BM25 相关度与 Cosine 余弦相似度量纲不同，排名融合可避免不同尺度直接相加。

**口述版**　RRF 用排名而非各检索器原始分数，把多通道一致命中的候选提前。

**源码定位**　app/agent/hybrid_retrieval.py:52-72；tests/test_hybrid_retrieval.py。

**技术原理**　倒数排名融合使多个候选列表可组合，k 控制排名差距影响。

**继续追问**　k=60 是不是最优？

**深度回答**　只是当前配置，有实际10题召回测试。需要扩大保留样本并做 k、候选量和速度对照；不能根据单个示例硬调。

### 066　当前 Reranker 是真实神经网络模型吗？

**参考答案**　默认 rules：请求计划确定的指标、维度、值先受保护，已知实体精确词加权，再综合 RRF 等排序；可选 cross_encoder 调用配置的 reranker_url 返回 index/score，超时失败保留已有排序。默认 enable_reranker=false，实际历史报告神经重排没有启用。

**口述版**　实际使用可解释的规则重排，预留 Cross-Encoder HTTP 接口。

**源码定位**　app/agent/hybrid_retrieval.py:116-末尾；app/agent/nodes/hybrid_recall.py:28-65；conf/app_config.yaml。

**技术原理**　Cross-Encoder 对问题和候选联合编码，精细相关度通常更贵。

**继续追问**　为何不直接部署更大模型？

**深度回答**　需要评估收益、CPU/GPU、缓存和延迟开销。先以真实 Recall@K/MRR 及 SQL 正确率建立基线，再小规模候选重排；不能因技术名气增加无收益组件。

### 067　检索通道故障如何降级？

**参考答案**　HybridRetriever 的 attempt 记录各通道耗时、实体 ID 和 degraded；共享 embedding 超时则向量通道空，关键词及可提取精确实体仍可用。总召回 timeout 和可选 reranker timeout 限制外部请求；最终结果经过配置实体过滤，后续必要 Schema 缺失时拒绝生成。

**口述版**　一条检索路径故障不一定导致整体失败，但关键元数据和安全检查不能缺失。

**源码定位**　app/agent/hybrid_retrieval.py:116-末尾；app/agent/context_budget.py:230；tests/test_hybrid_retrieval.py。

**技术原理**　异步并行 I/O、deadline 与有界降级提高韧性。

**继续追问**　为什么检索到零结果不能让模型凭常识查？

**深度回答**　元数据缺失会导致编造表字段和业务计算。可靠降级只能用权威目录或已有候选，不能放宽安全限制。

### 068　SQL 经验知识库为什么不能自动吸收成功 SQL？

**参考答案**　SQL 语法和执行成功不能证明业务口径正确。CaseDraft 初始 draft，CaseEvidence 要求核验说明/独立结果且 expected 与 observed 同时存在并相等，verify 静态校验、核对 reviewer 和当前 fingerprint，只有 verified train 案例才能进入索引。

**口述版**　案例是经过证据审核的查询经验，防止错误 SQL 反复被模型模仿。

**源码定位**　app/agent/sql_cases.py:49-129、271-299；app/repositories/mysql/meta/sql_case_repository.py:112-234；app/scripts/seed_verified_olist_cases.py:102。

**技术原理**　数据反馈回路必须有质量控制，否则错误被放大。

**继续追问**　当前用户点赞能直接转为 verified SQL 吗？

**深度回答**　不能，用户反馈与审核是独立记录；反馈关联 SQL 案例编号也不等于已经审核入库。需使用案例管理及独立证据校验。

### 069　案例版本和检索安全如何管理？

**参考答案**　SQLCaseRecord 存权威 revision/status/fingerprint/record，SQLCaseRevision 保存各修订；编辑重置审核，失效不再 eligible。fingerprint 哈希 Schema、视图、指标目录及治理代码。ES/Qdrant 仅存候选 ID/版本/指纹及检索文本，search 后再查 MySQL 当前已验证记录，旧索引命中被滤掉。

**口述版**　索引只负责找案例，数据库决定它是否仍然可用。

**源码定位**　app/agent/sql_cases.py:203-256、299-末尾；app/repositories/mysql/meta/sql_case_repository.py:148-310；app/repositories/es/sql_case_es_repository.py；app/repositories/qdrant/sql_case_qdrant_repository.py。

**技术原理**　版本一致性、权威数据源复核及异步索引最终一致性。

**继续追问**　索引更新失败时会把失效案例泄露到 Prompt 吗？

**深度回答**　后过滤要求当前版本、验证状态与 fingerprint 相符，失效旧候选即使命中也不能注入。索引部分失败主要降低召回，需重建。

### 070　Few-shot 案例如何避免污染评测和当前查询？

**参考答案**　CaseDraft.family/split 与保留评测问题相似度检查、SQL/问题哈希去重防止训练/测试交叉；recall_sql_cases 按当前指标及维度过滤、最多3例并由 ContextBudget 限 Token，案例作为参考而不是执行 SQL。复用当前查询向量，最终生成 SQL 再次安全校验。

**口述版**　检索经过核验且相容案例，当前计划优先，测试集与案例库隔离。

**源码定位**　app/agent/sql_cases.py:130-193、299-末尾；app/agent/nodes/recall_sql_cases.py；app/agent/context_budget.py:230-末尾；tests/evaluations/probe_sql_cases.py。

**技术原理**　Few-shot 通过上下文学习利用例子，无需更新模型参数；评测数据泄漏会夸大能力。

**继续追问**　能彻底检测语义改写后的重复吗？

**深度回答**　当前基于规范化相似度、family 与显式划分，仍存在语义近似漏检。需要更大评测集和人工模板家族审查。历史报告的保留排名组实际没有注入训练案例，另有训练探针验证一次注入。

## 八、Tool System、后处理与结果复用（进阶/高级）

### 071　八个业务工具具体是什么？

**参考答案**　build_registry 注册 query_data、compare_data、search_metadata、get_metric_definition、retrieve_history、calculate_statistics、generate_chart、export_data。统一声明输入/输出 Pydantic 类型、handler、timeout、warehouse_calls。registry 提供描述与 schema catalog，executor 调用。

**口述版**　工具是标准化的业务能力接口，将原有 Service/Repository 包装以复用。

**源码定位**　app/tools/business_tools.py:282-末尾；app/tools/registry.py:16-末尾；app/tools/schemas.py。

**技术原理**　工具封装将意图层与执行依赖隔离，提高可测试性与组合能力。

**继续追问**　工具系统是否让 LLM 随意调用八个工具？

**深度回答**　当前程序根据 QueryDelta、路由与 post_actions 决定工具调用，注册目录可用于描述接口；没有开放式模型无限 tool-calling 循环。

### 072　ToolContext 的依赖注入有什么作用？

**参考答案**　tools_for 从 Runtime 建每轮 ToolExecutor，ToolContext 保存 owner、conversation_id、warehouse 与服务器提供的依赖，比如 run_plan、explore、load_result、lookup。handler 获取注入对象执行而不是自行建立连接或允许模型传入会话归属。

**口述版**　工具参数描述任务，可信身份和连接由服务端注入。

**源码定位**　app/agent/conversation_graph.py:88-112；app/tools/schemas.py:17-28；app/tools/business_tools.py:127-182。

**技术原理**　依赖注入分离可信执行环境和不可信用户输入；替身测试可注入模拟仓储。

**继续追问**　用户能通过工具参数获取其他会话结果吗？

**深度回答**　调用权限依赖已绑定 owner/conversation 的 load_result 与仓储授权校验；工具输入不能任意替换 ToolContext。跨会话控制应继续在后端执行。

### 073　ToolExecutor 如何保证类型安全及资源控制？

**参考答案**　execute 首先检查 registry 存在、拒绝直接 $ref、用注册 input_model 校验额外字段；按调用与仓库预算计数，使用 asyncio.timeout 控制 handler，结果再用 output_model 验证。finally 写 tool/status/error_code/duration_ms/warehouse_calls trace，锁保证共享 session 顺序使用。

**口述版**　统一入口控制类型、次数、超时及可观测性。

**源码定位**　app/tools/executor.py:15-末尾；app/tools/registry.py:26-末尾；tests/test_tool_executor.py。

**技术原理**　输入验证、资源预算及隔离锁提高组合工作流安全性。

**继续追问**　warehouse_calls 是真实 SQL 次数吗？

**深度回答**　是工具声明的预估预算，不能等同真实数据库 statement 数。内部 EXPLAIN、RAG 修复和连接重试可能产生额外请求；真实评测使用 SQLAlchemy 事件统计。

### 074　ToolPlan 依赖关系如何执行？

**参考答案**　ToolPlan.steps 包含唯一 id、tool、arguments 和 depends_on。validate_plan 检查未知工具、依赖、重复 ID、循环、引用路径；执行前按拓扑顺序确定步骤并预检查预算，resolve_references 从已完成工具输出中取字段给下一个工具。

**口述版**　DAG 限制执行顺序，依赖的数据必须来自已完成的上游。

**源码定位**　app/tools/schemas.py:29-43；app/tools/planning.py:17-末尾；app/tools/executor.py:execute_plan。

**技术原理**　拓扑排序适用于有向无环图，结构引用避免模型拼接任意对象。

**继续追问**　为何不并行所有无依赖步骤？

**深度回答**　同一 AsyncSession 不能安全并发操作，当前顺序执行更简单。将来可为独立只读操作提供各自 session 并明确一致性要求及资源预算。

### 075　用户一次提出“查数据、算平均值、导出”，如何编排？

**参考答案**　QueryDelta.post_actions 支持统计、图表、导出；execute_query 先 query_data/compare_data，得到一次成功结果；post_actions 构建各操作步骤，用保存的数据快照供后续 handler 使用。测试验证一份查询结果复用，不重复运行 run_plan。

**口述版**　业务查询只做一次，统计和导出依赖同一结果，通过工具组合实现。

**源码定位**　app/agent/query_context.py:353-432；app/agent/conversation_graph.py:113-173、546-625；tests/test_business_tools.py:10。

**技术原理**　面向依赖的数据流避免重复 I/O，确定性后处理可复用已有快照。

**继续追问**　统计后失败是否丢失主查询？

**深度回答**　post_actions 捕获工具执行错误并附加 tool_error，查询已成功的结果保留；后处理失败不能伪造成成功导出或改变查询计划。

### 076　历史结果复用如何处理截断或 Top-K？

**参考答案**　retrieve_history 除明确 reference 之外支持 full_result。若当前保存结果有限量或 truncated，会在可授权的历史条目查找相同 context（排除 sort、limit）且实际覆盖区域及对照期一致的完整结果；找不到返回 None。

**口述版**　判断原始保存数据是否完整，需要完整分析时只能复用同口径完整结果。

**源码定位**　app/tools/business_tools.py:182-241；app/agent/conversation_graph.py:628-698。

**技术原理**　缓存复用以指标、时间、筛选、粒度、比较期等语义键匹配，避免错误结果命中。

**继续追问**　能否用小表格推算整体销售额？

**深度回答**　缺失组无法恢复。只有确定可加且覆盖完整的行才能合计；Top-K、重复组或缺失需重新查询或明确局限。

### 077　图表功能目前具备哪些能力？

**参考答案**　generate_chart 调 replay_result 生成 TrendChartSpec，依据结果维度与指标构建 x、series、chart_type，支持现有折线/柱状基础配置。前端 TrendChart 接收实际 data，按指定 x 轴读取行、对指标分组展示。

**口述版**　图表使用真实数据与结构化配置渲染，不要求 LLM 编造坐标或数值。

**源码定位**　app/tools/business_tools.py:256；app/agent/turn_actions.py:361-末尾；frontend/src/components/TrendChart.tsx。

**技术原理**　数据与呈现配置分离，SVG 表达坐标映射。

**继续追问**　支持任意用户指定可视化吗？

**深度回答**　目前有限基础图表，复杂交互仪表盘或多维可视化未实现。数据主能力是问数，图表只是后处理。

### 078　CSV/JSON 导出如何实现？

**参考答案**　export_result 根据保存结果生成 format、result_id、row_count、truncated 元数据；API export_saved_result 校验 UUID、浏览器 owner、会话及结果归属后调用 render_export，CSV 用 UTF-8 BOM，提高 Excel 中文兼容性，JSON 使用原始行序列化。

**口述版**　导出即读取已有结果，后端授权后按格式生成文件。

**源码定位**　app/tools/export_data.py:45-末尾；app/api/routers/export_router.py:16-末尾；frontend/src/lib/agentApi.ts:9。

**技术原理**　内容协商、Content-Disposition 和授权检查让下载与当前会话绑定。

**继续追问**　导出 CSV 有安全风险吗？

**深度回答**　CSV 单元格若以公式标记开头，电子表格可能执行公式。_safe_csv_cell 对相关字符串做安全处理，避免公式注入。导出限量和截取仍需告知用户。

### 079　知识问答工具怎么降低 SQL 开销？

**参考答案**　get_metric_definition 通过 metric_records 和 answer_knowledge 查已登记指标及依赖字段；search_metadata 查目录匹配，必要时调用 QueryService.lookup_knowledge 混合搜索；都不生成 SQL。知识解释能标注 sources，结果为 notice，不修改有效查询计划。

**口述版**　查定义直接走知识路径，只有实际问数据才查数仓。

**源码定位**　app/tools/business_tools.py:151-181；app/agent/knowledge_answer.py:14-110；app/services/query_service.py:lookup_knowledge；app/agent/conversation_graph.py:699。

**技术原理**　按任务路由避免不必要数据库查询和模型生成。

**继续追问**　如果目录找不到字段定义，会怎么办？

**深度回答**　可能通过语义检索提供相关注册知识；若无可靠结果返回未找到提示。不能编造来源或凭空计算真实值。

### 080　查询工具为什么再次执行 checked_plan？

**参考答案**　输入 ResolvedQuery 本身可能来自错误调用或被篡改状态。checked_plan 重新 resolve_query，将时间覆盖、对照期、状态、是否 comparison 与提交 plan 核对，再用 QueryRouter 校验可执行模式。执行使用 effective_period；unsupported/clarification 不应继续。

**口述版**　执行入口复核业务计划，避免上游状态错误直接触发数据库。

**源码定位**　app/tools/business_tools.py:105-149；app/agent/query_router.py:44-118。

**技术原理**　多层校验保护跨模块接口不变量，确认实际执行范围。

**继续追问**　这种重复校验成本会高吗？

**深度回答**　纯 Python 和 Pydantic 计算规模小，相比 LLM/数据库 I/O 很轻。未来应避免冗余重复网络调用，但执行边界的关键不变量校验仍保留。

## 九、会话、数据库事务、并发及工程安全（高级）

### 081　会话表与轮次表分别保存哪些状态？

**参考答案**　Conversation 有随机 id、owner、revision、turn_number、last_success_id、pending_id、active_id；ConversationTurn 有 id、conversation_id、request_id、position、query、created_at 与 JSON outcome。MemoryEntry 另作检索投影，摘要及 UserMemory 分层保存。

**口述版**　会话保存当前控制指针，轮次保存不可丢失的问答及查询证据。

**源码定位**　app/repositories/mysql/meta/conversation_repository.py:41-105；memory_repository.py:25-88。

**技术原理**　聚合根和事件历史分离，指针使恢复有效计划无需扫描全部历史。

**继续追问**　为什么 outcome 用 JSON 而非逐字段表？

**深度回答**　不同类型结果结构差异较大，JSON 可保存 proof、trace、context、data。查询索引用投影表，灵活性代价是较复杂的 JSON 查询和版本迁移。

### 082　会话的 owner 如何实现？

**参考答案**　创建会话由浏览器 Cookie 标识所有者，owner_for 将 token 哈希用于数据库归属；每次读取会话、加载结果、导出或反馈均核对 owner。UUID 防止容易枚举但授权依赖归属校验；不同浏览器 Cookie 不同即隔离。

**口述版**　浏览器级所有权绑定后端所有读取接口，ID 不是访问授权。

**源码定位**　app/api/routers/conversation_router.py:62-110、246-末尾；app/repositories/mysql/meta/conversation_repository.py:154-192；app/api/routers/export_router.py。

**技术原理**　访问控制需要身份与资源所有权关系，哈希避免直接保留浏览器标识。

**继续追问**　这是不是完整账号登录系统？

**深度回答**　当前未实现用户账号、密码登录、跨设备同步与组织级 RBAC。浏览器 token 丢失会影响历史恢复；部署到企业需接入身份认证和租户级访问控制。

### 083　expected_revision 在并发场景中的作用？

**参考答案**　设同一会话第7版，A、B 两个页面同时发起不同修改。A 执行后 finish 将 revision 增至8；B 即使数据库此时没有 active_id，携带7也会触发冲突，要求同步最新会话。版本检查防止陈旧页面覆盖上一轮成功条件。

**口述版**　它是乐观版本检查，确保本次修改基于用户看到的那版会话。

**源码定位**　app/api/routers/conversation_router.py:39-46；app/repositories/mysql/meta/conversation_repository.py:218-318；frontend/src/lib/agentApi.ts:75。

**技术原理**　Optimistic concurrency control 检测写入依据是否过期。

**继续追问**　为什么已经有行锁还要 revision？

**深度回答**　行锁只限制同一时刻修改，无法识别迟到的旧客户端请求；revision 则检查业务版本，二者负责不同时间维度。

### 084　active_id 与 SELECT FOR UPDATE 如何配合？

**参考答案**　claim 在短事务内对会话行加锁、检查租约及 active_id；若已有未过期任务直接409，新任务建立 turn 并占用 active_id。异步模型和 SQL 在事务外执行；finish 再加锁校验 active_id 恢复状态。

**口述版**　锁只持有抢占与提交的短时间，长查询由 active_id 标记占用。

**源码定位**　app/repositories/mysql/meta/conversation_repository.py:154-168、218-318、574-末尾。

**技术原理**　悲观行锁保证同一资源抢占原子性，逻辑占用代替长事务锁。

**继续追问**　为什么不持有锁等模型结束？

**深度回答**　LLM 时间不确定，长事务占用连接与锁，可能造成等待、超时和资源浪费。短事务加租约兼顾状态序列化及资源释放。

### 085　client_request_id 如何避免重复执行？

**参考答案**　ConversationTurn 对 conversation_id/request_id 有唯一约束。claim 优先查已有相同 ID，若问题不同直接冲突，若已有 outcome 则返回保存内容；若执行中仍拒绝重复占用。前端 streamTurn 随本次消息 ID 提交 request_id。

**口述版**　同一请求可能到达多次，用唯一标识和已完成结果复用实现幂等。

**源码定位**　app/repositories/mysql/meta/conversation_repository.py:53-78、218-250；app/api/routers/conversation_router.py:130-244。

**技术原理**　幂等要求对同一逻辑请求稳定识别，再保证副作用至多一次。

**继续追问**　这能保证系统层面 exactly-once 吗？

**深度回答**　不能。进程在只读 SQL 执行与结果提交间崩溃可能导致动作重复，租约和归属阻止旧任务覆盖。会话中的完成结果幂等于 request_id；前端重新点击可能生成新请求 ID。

### 086　任务在进程崩溃后如何恢复？

**参考答案**　claim 发现 active.created_at+TURN_LEASE 未超时则冲突，超时则把未完成旧轮 outcome 标记 interrupted 并清除占用。finish 要求 active_id 与 turn_id 一致，因此过期任务晚返回不能提交新计划。会话历史仍可读取最后成功状态。

**口述版**　用租约清理占用，用最终提交校验阻止僵尸任务乱写。

**源码定位**　app/repositories/mysql/meta/conversation_repository.py:218-318、574-末尾。

**技术原理**　租约与 fencing 类似，旧执行者必须经提交校验。

**继续追问**　服务重启会自动恢复 SQL 执行进度吗？

**深度回答**　目前不会接续原图节点。恢复的是会话记录、有效计划及失败状态，可以用户重试；需业务 Checkpointer 或可靠队列才可能实现中断后继续执行。

### 087　用户取消查询后状态如何处理？

**参考答案**　SSE 生成器捕获 CancelledError，await asyncio.shield(repository.finish(... interrupted))，然后重新抛出取消。finish 只对成功/empty 更新 last_success_id；interrupted 不覆盖。客户端 AbortController 停止接收，下一次 claim 能根据状态和租约处理。

**口述版**　取消首先尽力持久化中断状态，避免会话继续被占用，保留上次有效计划。

**源码定位**　app/api/routers/conversation_router.py:169-184；app/repositories/mysql/meta/conversation_repository.py:574；frontend/src/lib/useConversationWorkspace.ts:submit/stop。

**技术原理**　协作式取消和 shield 保护短暂关键清理步骤。

**继续追问**　取消 HTTP 是否等同数据库立即停止？

**深度回答**　不能保证。驱动需要支持取消及连接清理，MySQL执行 hint 与外层时间限制提供上限；租约处理状态，但资源释放需独立验证。

### 088　为什么查询失败后不能覆盖 last_success_id？

**参考答案**　finish 在同一事务里根据 outcome.status 操作指针：ok/empty 更新成功记录并清 pending，clarification 更新 pending；reset notice清空；error、outside_coverage、unsupported、interrupted保留之前指针。下一轮取 pending 或 active plan，而不是最后一条文本。

**口述版**　失败记录要保存方便排查，但继承只从有资格的有效查询或澄清草稿出发。

**源码定位**　app/repositories/mysql/meta/conversation_repository.py:574-末尾；app/api/routers/conversation_router.py:201-244。

**技术原理**　业务一致性通过状态机转换和事务维持。

**继续追问**　空结果为什么仍算成功？

**深度回答**　SQL执行且条件合法，零行是正常业务结果，计划本身有效。若错误未执行则不同；空结果可继续修改条件查询。

### 089　会话版本、结果、记忆投影如何保持原子性？

**参考答案**　finish 在 self.sessions.begin() 事务内获取会话行并校验 active_id，按需 apply_preference、_project_turn、写 turn.outcome、更新指针和 revision。事务失败不提交部分状态；SSE 最后 turn_result 返回持久化后版本。

**口述版**　结果与会话控制状态在同一个数据库事务中提交。

**源码定位**　app/repositories/mysql/meta/conversation_repository.py:445-467、574-末尾；app/repositories/mysql/meta/memory_repository.py:136。

**技术原理**　事务原子性确保要么全部生效要么都不生效。

**继续追问**　索引和摘要是否也与这些记录强一致？

**深度回答**　异步摘要和向量可在后续维护形成，语义检索遇到缺失向量应有限降级。MySQL 权威计划不依赖这些派生数据，构建外部索引也非跨服务分布式事务。

### 090　运行数仓账号权限与元数据库账号权限怎样区分？

**参考答案**　docker/mysql/olist.sql 对项目运行账号授予 dw_olist.* SELECT 与 meta_olist.* ALL PRIVILEGES；一个账号的权限按数据库范围区分。数仓只读用于查询，Meta MySQL 需要会话、反馈及元数据写入。应用仍在 SQL AST 拦截高危 SQL 与跨库表。

**口述版**　运行时不能改事实业务数据，持久化状态仅写元数据库。

**源码定位**　docker/mysql/olist.sql；conf/app_config.yaml 的 db_meta/db_dw；app/clients/mysql_client_manager.py。

**技术原理**　最小权限与应用白名单是不同层级的防护。

**继续追问**　企业化是不是应拆成两个数据库账号？

**深度回答**　是可考虑的改进，现有两个连接配置仍为同一账号，若攻击者获得该身份及可执行任意连接能力，元数据具有较高权限。可分别设只读数仓账号、元数据读写账号和运维导入账号，收敛数据库授权。


## 十、FastAPI、异步、SSE 与前端（基础/进阶）

### 091　如何从浏览器提交追踪到后端最终返回？

**参考答案**　workspace 建立请求 UUID、读取 revision，经 agentApi POST；FastAPI 校验 TurnRequest，注入 QueryService/仓储/数仓 Session，按 Cookie owner claim。StreamingResponse 中 LangGraph astream 的 custom 事件推送进度，values 读取 outcome、delta 等；finish 提交事务后发送 turn_result，新 revision 与结果一起到前端。

**口述版**　先认领会话，再执行图、流式汇报，最终提交状态与版本。

**源码定位**　frontend/src/lib/useConversationWorkspace.ts:174 submit；app/api/routers/conversation_router.py:109 submit_turn；conversation_repository.py finish。

**技术原理**　依赖注入、业务事务与异步流。

**继续追问**　为什么不先发送结果，再异步写数据库？

**深度回答**　若返回时数据库还未写入，进程故障可能让用户看到并不存在的有效状态。下一轮 revision 也无法和服务器对齐。先 finish 后 turn_result 才有持久化依据。

### 092　FastAPI Depends 和 lifespan 分别承担什么职责？

**参考答案**　lifespan 在应用启动时初始化客户端、数据库连接池和必要 Meta 表，退出时关闭资源。Depends 在请求边界注入 Session、Repository、QueryService。长生命周期 engine 复用连接，短生命周期会话隔离事务。

**口述版**　共享客户端和连接池，每个请求通过依赖组装其自身工作资源。

**源码定位**　app/api/lifespan.py；app/api/dependencies.py；app/clients/mysql_client_manager.py；main.py。

**技术原理**　连接池与依赖注入。

**继续追问**　能否全局共享一个 AsyncSession？

**深度回答**　AsyncSession 内有事务、连接和 ORM 状态，多协程并发可导致 rollback 和提交互相干扰。共享 engine/session_factory，事务使用独立 Session。

### 093　异步编程为何有助于 Agent 并发，能否直接加速数据库聚合？

**参考答案**　DeepSeek、Embedding、ES、Qdrant、MySQL 均存在大量 I/O 等待。await 使协程挂起，让事件循环调度其他请求；独立检索通道并行耗时接近最慢通道而非各通道求和。CPU 密集计算和 MySQL 扫描仍消耗物理资源。

**口述版**　异步改善 I/O 并发，SQL 自身效率要靠索引、粒度和执行计划。

**源码定位**　app/agent/hybrid_retrieval.py HybridRetriever.retrieve；app/agent/graph.py；app/api/routers/conversation_router.py。

**技术原理**　协作式调度、非阻塞 I/O、连接池。

**继续追问**　能否对全部工具使用 gather？

**深度回答**　存在结果依赖的工具须按 DAG 顺序，而且并发操作同一 AsyncSession 有风险。还要限制模型/数据库并发，避免打满连接池导致尾延迟上升。

### 094　为什么使用 SSE？协议具体如何传进度和最终结果？

**参考答案**　后端 StreamingResponse(text/event-stream)，事件由 data: JSON 与双换行组成。progress 表示阶段 running/success/error；turn_result 携带持久化 outcome、turn_id 和 revision。前端用 fetch POST 消费流；当前并非 LLM token 逐字流式，也无事件序号重放。

**口述版**　一轮任务是客户端提交、服务端持续推送阶段状态，用 SSE 就能表达。

**源码定位**　app/api/routers/conversation_router.py sse、submit_turn；frontend/src/lib/agentApi.ts:75 streamTurn、83 streamEvents。

**技术原理**　HTTP 文本帧协议和异步生成器。

**继续追问**　WebSocket 相比 SSE 有什么优势？

**深度回答**　适合存在持续双向消息的任务。当前一轮提交已由 POST 管理，服务器单向推送进度较简单。若将任务与 HTTP 连接解耦，可设计带 task ID 的独立订阅与断点重播。

### 095　为什么前端不能对读取到的每个网络 chunk 单独 JSON.parse？

**参考答案**　TCP 分块未必对应事件边界，一块可能有多条事件、半条 JSON 或半个 UTF8 中文字符。streamEvents 使用 TextDecoder streaming 模式增量解码，buffer 按双换行分帧，完整帧才解析，剩余留待下一块。

**口述版**　先增量解码，再按 SSE 帧边界解析。

**源码定位**　frontend/src/lib/agentApi.ts:83 streamEvents。

**技术原理**　字节流、UTF8 多字节字符和应用层分帧。

**继续追问**　如果收到进度但流关闭前没有 turn_result 呢？

**深度回答**　workspace 将缺失终止事件视为异常并恢复后端历史。最后一个 progress 不代表查询已持久化完成。

### 096　切换会话后如何避免原会话的流式回复写入新会话？

**参考答案**　useConversationWorkspace 通过 conversationId 管理 views 和 streams（AbortController）。提交闭包捕获发起时的 ID，事件按该 ID 更新 view；activeId 只是当前显示选择，localStorage 保存选择，后端历史提供真实状态。

**口述版**　异步请求固定绑定原会话 ID，切换只影响显示。

**源码定位**　frontend/src/lib/useConversationWorkspace.ts:91、107 select、174 submit；frontend/src/App.tsx。

**技术原理**　状态分区与异步闭包。

**继续追问**　前端 isLoading 能否阻止跨标签页并发？

**深度回答**　不能，标签页状态独立。后端 active_id、expected_revision、行锁和幂等唯一约束是实际会话协调机制。

### 097　取消请求和刷新页面分别怎么处理？

**参考答案**　stop 通过 AbortController 中止对应 fetch；服务端捕获取消尝试 shield finish interrupted，异常崩溃后的占用由租约兜底。刷新通过 GET list/history 恢复已完成轮次和 revision，当前没有 SSE offset/Last-Event-ID 重放。

**口述版**　取消尝试结束任务，刷新从权威持久化记录恢复。

**源码定位**　frontend/src/lib/useConversationWorkspace.ts stop/restoreHistory；app/api/routers/conversation_router.py submit_turn；conversation_repository.py claim/finish。

**技术原理**　取消传播、持久化恢复和租约。

**继续追问**　shield 能保证被取消后一定写成功吗？

**深度回答**　不能保证进程强杀和数据库故障的情况。它仅减少外层协程取消传播的影响，租约和 finish 状态检查仍负责异常兜底。

## 十一、反馈、评测与可观测性（高级）

### 098　反馈模块具体保存了什么？

**参考答案**　FeedbackService 以 owner、conversation、completed turn 校验归属，保存评价及 reason/comment、预期结果或建议 SQL 等。snapshot 包含原问题、context、route、engine、SQL、治理、检索/案例/工具 trace、日期覆盖和 result_id/行数/hash/截断。原始数据仍在历史轮次。

**口述版**　把用户评价关联到实际执行计划、SQL 和结果证据，便于复现定位。

**源码定位**　app/agent/feedback.py:17-121、167 build_feedback_snapshot；app/services/feedback_service.py:24 submit；feedback_repository.py。

**技术原理**　反馈数据追溯、稳定业务主键、诊断快照。

**继续追问**　snapshot 是否能证明实际根因？

**深度回答**　不能只靠 snapshot 或 suggest_categories 判定。它提供线索，需要查原条件、SQL 和独立核对来确认错误。版本信息目前生成于反馈提交时，宜将执行版本一同持久化。

### 099　反馈为何也使用请求 ID、唯一约束和 revision？

**参考答案**　agent_feedback 的 owner/turn_id 唯一，upsert 在事务中加锁，相同 request ID 返回原记录，NEW 可编辑并增加 revision，已审核状态拒绝普通用户覆盖。review 检查状态和可选版本。首次并发插入唯一冲突尚需更完整恢复，重复 ID 也需完善 payload 差异检查。

**口述版**　反馈是一项持久化业务对象，重复提交和审核并发也要保持一致。

**源码定位**　app/repositories/mysql/meta/feedback_repository.py:28、128 upsert、243 review。

**技术原理**　主键唯一性、版本和状态机。

**继续追问**　两个并发请求同时发现没有反馈记录怎么办？

**深度回答**　数据库唯一约束保证不会产生两个合法记录。业务层应捕获唯一约束异常后重读，判断同一请求复用或不同内容冲突。现有边界值得新增专项测试。

### 100　反馈审核为什么区分 VERIFIED 与 FIXED？

**参考答案**　NEW 为新记录，TRIAGED 为初审归因，VERIFIED 需要证据和处理方案，REJECTED/DUPLICATE 处理无效或重复，FIXED 关联 eval_case_id 或 sql_case_id。用户评价、错误复现、完成修复是不同事实。项目由 Repository 状态机及 CLI 审核。

**口述版**　核实错误和修复完成应分阶段，防止错误反馈直接变成模型经验。

**源码定位**　app/agent/feedback.py FeedbackReview；app/repositories/mysql/meta/feedback_repository.py:243 review；app/scripts/review_feedback.py。

**技术原理**　证据驱动审核与状态转换。

**继续追问**　FIXED 是否自动代表回归通过？

**深度回答**　当前要求关联 ID，尚未自动验证所有引用对应真实通过的测试/审核案例，也没有自动 fixture 生成。仍需人工核实并执行回归流程。

### 101　用户建议 SQL 会不会被执行或自动进入经验库？

**参考答案**　suggested_sql 是有长度限制的反馈文本，只写 Meta。SQL case 有独立 draft、证据、静态/Scope 校验、split/family 排除、verify 和索引流程，仅凭执行成功或用户投票不构成资格。当前没有自动训练机制。

**口述版**　建议 SQL 是审核材料，独立对账并批准后才能作 Few-shot。

**源码定位**　app/agent/feedback.py；app/services/feedback_service.py；app/agent/sql_cases.py；app/repositories/mysql/meta/sql_case_repository.py。

**技术原理**　数据与指令隔离、训练数据质量和审核。

**继续追问**　如何真正形成反馈闭环？

**深度回答**　从 snapshot 确认根因，创建脱敏独立回归用例，必要时创建案例 draft，核对数据、审核证据、隔离评测集，重新跑关键测试后关联修复记录。

### 102　反馈前端支持哪些内容？与 API 有什么差异？

**参考答案**　后端支持 correct/incorrect/unsure、预期结果和建议 SQL 等。MessageBubble 实现正确/错误评价、原因与说明，通过 workspace 和 agentApi 传会话与 turn ID。GET 反馈 API 存在，但前端刷新后未自动恢复评价状态。

**口述版**　前端已支持常用评价，API 契约更丰富，刷新状态同步仍可完善。

**源码定位**　frontend/src/components/MessageBubble.tsx:142-180、266-345；frontend/src/lib/agentApi.ts；app/api/routers/conversation_router.py:246、272。

**技术原理**　前后端契约与持久化状态同步。

**继续追问**　猜出其他人的 turn ID 能评价对方结果吗？

**深度回答**　FeedbackService 先按 owner/conversation/turn 验证 completed turn，归属不符404。随机 ID 是标识，授权校验才是访问控制。

### 103　单元测试和真实 DeepSeek/MySQL 评测为何缺一不可？

**参考答案**　本地规则、状态机、仓储或 HTTP 依赖覆盖测试可快速检查边界；真实 E2E 检查 LLM 语言理解、MySQL 方言、事实数据和外部服务协同。确定性 Mock 不能代表真实意图准确率。

**口述版**　单测保障工程规则，真实模型和数据库验证最终效果。

**源码定位**　tests/test_conversation_plans.py、test_context_http.py、test_sql_governance.py、test_olist_live.py；tests/evaluations/run_olist.py。

**技术原理**　分层测试与外部依赖集成。

**继续追问**　真实端到端一定要实际开浏览器吗？

**深度回答**　runner 使用 ASGITransport 调实际 FastAPI 协议和 lifespan，仍调用真实外部服务。但浏览器/反向代理行为需独立浏览器测试。

### 104　独立 SQL 对账为何比 SQL 字符串相等更合理？

**参考答案**　语义等价 SQL 可以使用不同 CTE、子查询、JOIN 顺序。olist_reference.py 根据原始业务表和独立聚合逻辑构造 oracle，比对规范化结果，防止被测编译器的错误也出现在标准答案中。

**口述版**　直接核对业务数值，而非要求候选 SQL 长得一样。

**源码定位**　tests/evaluations/olist_reference.py；tests/evaluations/run_olist.py。

**技术原理**　测试 oracle、差分测试与语义等价。

**继续追问**　当前数据对账成功能否证明未来所有数据都正确？

**深度回答**　不能，某些错误可能仅在多支付记录、跨类别订单或 NULL 等边界暴露。需要构造反例、检查 grain/口径并扩大测试范围。

### 105　自动化多轮测试怎么避免跨组污染？

**参考答案**　olist_multiturn.yaml 按组维护问题和预期意图、路由、条件、结果，run_olist 按组/重复创建独立会话，组内继承 revision 并连续提问。可单独测新建会话、owner 隔离及重复请求。compare_runs 依据 group/repetition/turn 对齐。

**口述版**　组间独立，组内连续；同时验证答案与状态变化。

**源码定位**　tests/evaluations/olist_multiturn.yaml；run_olist.py；compare_runs.py。

**技术原理**　状态化测试、复现实验与条件控制。

**继续追问**　能否删掉未支持问题提高通过率？

**深度回答**　会改变分母，使前后结果不可比。应保留用例，标为 UNSUPPORTED 或 BLOCKED，再单独衡量覆盖与可执行能力正确性。

### 106　PASS、FAIL、UNSUPPORTED、BLOCKED 怎么解释？

**参考答案**　PASS 为实际符合用例定义，FAIL 为明确不符，UNSUPPORTED 为版本缺少对应能力，BLOCKED 为环境依赖等阻止测量。检索 runner 的 PASS 可表示取得可测结果，并不自动代表 Recall=100%。

**口述版**　区分模型/逻辑错误、能力缺失和环境问题，并明确分母。

**源码定位**　tests/evaluations/run_olist.py classify/save；tests/evaluations/run_rag_retrieval.py；docs/olist-live-evaluation-report.md。

**技术原理**　实验数据有效性和缺失处理。

**继续追问**　连接数据库失败是否算语义对账错误？

**深度回答**　可记录基础设施失败，但语义正确性无法测量时应标 BLOCKED，保留该事实于总体报告，不能冒充正确或错误的业务数值。

### 107　Recall@K 与 MRR 分别衡量什么？

**参考答案**　Recall@K 是前K命中 gold 的比例，MRR 是首个正确项倒数排名的平均值。三个 gold、前5命中2个，Recall@5=2/3；首个相关项排名2，RR=0.5。SQL 生成需要多个字段，首个正确项排名高仍可能遗漏 JOIN 所需字段。

**口述版**　覆盖和排名分别衡量，结合端到端对账评价实际 RAG 效果。

**源码定位**　tests/evaluations/rag_metrics.py、rag_retrieval.yaml；docs/hybrid-rag-evaluation.md。

**技术原理**　信息检索 Top-K 评估。

**继续追问**　以前 RAG 报告所有指标都变好了吗？

**深度回答**　并非如此。新版库对照 Schema R@5 从48.33%到66.67%，MRR@10 从0.5633到0.8667，Metric MRR@5 从0.8167到0.8略降。需如实报告各维度。

### 108　延迟、Token 与 SQL 执行次数如何记录？

**参考答案**　runner 记录请求耗时，模型回调获取 provider usage，SQLAlchemy before_cursor_execute 统计真实 SQL 与 EXPLAIN，另保存修复工具 trace。P95 是样本排序的95%分位，平均值受极端慢任务影响。工具声明的 warehouse_calls 是预算，与真实 SQL 次数区别。

**口述版**　真实请求计时、模型实际 usage、DB event 计数，分开分析成本和延迟。

**源码定位**　tests/evaluations/run_olist.py:573-713 save；run_rag_retrieval.py；app/tools/executor.py。

**技术原理**　尾延迟、测量口径、实际成本。

**继续追问**　provider 缺少 usage 能当0计入平均吗？

**深度回答**　不能把未知当零。确知未调用模型的任务可记录0；provider 未返回统计时应标记不可测，报告平均值有效样本数。

### 109　为什么新增评测 manifest 与版本对比？

**参考答案**　eval_manifest 保存 run_id、报告版本、Git/dirty、模型、embedding、RAG mode、prompt/fixture hash、schema fingerprint、数据快照 tag、jobs 等。compare_runs 按相同组和轮次对齐，记录状态迁移、性能和准确率变化，以及用例增加/删除和配置差异。

**口述版**　实验数字必须可定位到具体模型、代码、Prompt、数据和测试集。

**源码定位**　tests/evaluations/eval_manifest.py；tests/evaluations/compare_runs.py:27。

**技术原理**　配置版本化和控制变量。

**继续追问**　这些信息能保证完全复现吗？

**深度回答**　不能完全保证远程模型采样、服务缓存、网络和数据事实一致。dataset tag 当前也非全部原始行哈希。可进一步记录模型实际版本、数据快照校验和采样设置。

### 110　如何真实介绍历史测试结果与最新版本测试状态？

**参考答案**　旧多轮基线139轮122 PASS、15 FAIL、2 UNSUPPORTED；修复后177轮172 PASS、0 FAIL、5 UNSUPPORTED，独立 SQL 与保存结果计算对账140/140。RAG 动态四模式36轮历史通过。最新治理阶段140项134通过、4跳过、2受环境阻塞；反馈阶段146项140通过、4跳过、2受阻塞。此次文档未重跑。

**口述版**　分阶段报告历史成果，明确跳过、未支持和阻塞，不能将旧数据当最新实测。

**源码定位**　docs/olist-live-evaluation-report.md；docs/hybrid-rag-evaluation.md；docs/superpowers/plans/2026-12-19-sql-governance.md；2026-12-19-feedback-evaluation.md。

**技术原理**　可追溯实验、结果覆盖率和版本区分。

**继续追问**　能否宣称目前所有测试100%通过？

**深度回答**　不能。当前工作区与历史实验版本有差异，还存在跳过及环境失败，需在一致环境真实重跑后更新数据。

## 十二、开放性系统设计与技术取舍（高级）

### 111　慢请求如何定位瓶颈？

**参考答案**　通过 trace_id 关联日志，查看 ContextManager/budget、route、tool duration、retrieval 各通道耗时、SQL governance/EXPLAIN、真实 SQL 次数和 finish 时间，判断关键路径。当前已有结构化 trace 和日志，尚无完整分布式 span 体系。

**口述版**　先分层定位瓶颈，再针对模型、检索、数仓或持久化优化。

**源码定位**　main.py；app/core/context.py、log.py；app/agent/hybrid_retrieval.py；app/tools/executor.py；tests/evaluations/run_olist.py。

**技术原理**　请求关联、延迟分解与关键路径。

**继续追问**　如何监控线上 p95？

**深度回答**　增加分阶段 span 和指标，按引擎/任务组区分成功和异常，记录缓存命中和队列等待。高基数标签避免使用原始 query/owner 作为监控维度。

### 112　用户增长十倍如何扩容？

**参考答案**　首先压测 LLM 配额、数据库连接池、Embedding/ES 和 Meta I/O。按用户及全局限制并发，长任务引入持久队列及背压，缓存元数据和热点结果。会话行锁 per conversation 短持有，扩容多个 API 实例仍共享 MySQL 权威状态。

**口述版**　容量优化以实测为依据，重点治理外部服务并发和任务排队。

**源码定位**　app/api/routers/conversation_router.py；app/clients/mysql_client_manager.py；app/tools/executor.py；conversation_repository.py。

**技术原理**　限流、背压和池容量。

**继续追问**　扩容多个实例是否必须移到 Redis？

**深度回答**　不必。MySQL 版本、active_id 和唯一约束跨实例生效。Redis 可做热点缓存或分布式限流，权威会话提交仍依赖明确事务和版本。

### 113　数据增长十倍怎么兼顾正确性和性能？

**参考答案**　基于 EXPLAIN 及慢 SQL 分析访问路径和索引，常用指标进行订单粒度预聚合，超大数据量考虑列式 OLAP；切换仍维护业务口径和对账。动态探索受安全、成本、行数与时间限制。

**口述版**　先维护指标口径，再优化扫描与聚合，把高成本探索放在限额内。

**源码定位**　app/datasets/olist.py；app/repositories/mysql/dw/olist_query.py、dw_mysql_repository.py；app/agent/sql_governance.py。

**技术原理**　索引、预聚合、执行计划与成本。

**继续追问**　LIMIT 能保证大查询很快吗？

**深度回答**　通常 JOIN/GROUP BY/ORDER BY 在 LIMIT 前产生工作量，仍可能全表扫描。应通过过滤索引、正确粒度、成本估计和执行超时配合。

### 114　新增一个业务指标需要改哪些层？

**参考答案**　先确认业务事实及 grain、可加性、分母、过滤、允许维度；维护 catalog 与 metadata YAML，实现编译器聚合，更新索引、解析/路由、结果展示和治理契约，独立参考 SQL 核对边界，旧案例 fingerprint 应重新验证。

**口述版**　指标是贯穿意图、业务元数据、SQL、校验、UI 和测试的契约。

**源码定位**　conf/olist_query_catalog.yaml、olist_meta_config.yaml；app/agent/olist_catalog.py；olist_query.py；sql_governance.py；tests/evaluations/olist_reference.py。

**技术原理**　语义层和数据契约。

**继续追问**　增加退货率要考虑什么？

**深度回答**　确认数据是否真的有退货事件，取消订单与退货可能是两种业务概念。定义订单/商品级 numerator/denominator、时间归属和空值规则，缺少可信数据应说明能力未支持。

### 115　如何升级企业账号与权限？

**参考答案**　当前 owner Cookie hash 实现浏览器级会话隔离，数仓账号只读公共 Olist。企业可引入身份认证、tenant_id、RBAC/ABAC、行列权限；在标准编译和 RAG Scope Guard 用服务端受信租户约束，并保证历史、反馈、导出均授权。

**口述版**　现有机制管理会话归属；企业需真实用户身份及数据级权限。

**源码定位**　app/api/routers/conversation_router.py owner_for/create；conversation_repository.py；docker/mysql/olist.sql；scoped_olist_query.py；export_router.py。

**技术原理**　认证与授权、最小权限。

**继续追问**　能通过 Prompt 强制用户只能看自己部门吗？

**深度回答**　软 Prompt 不能保障授权。用户条件与租户约束应区分，最终 SQL 和历史结果读取都应用可信服务端策略，数据库权限提供纵深防御。

### 116　为何不允许安全校验失败后直接换另一个引擎？

**参考答案**　安全、权限和成本拒绝有明确意义。另一个引擎必须经过同等校验，不能借切换跳过业务条件和 SQL 规则。当前 RAG 只对允许修复的语法/schema/业务类进行有限修复，连接失败独立重试，结构化异常分类返回。

**口述版**　双引擎不是绕过治理的兜底，恢复需按错误类型并保持原计划。

**源码定位**　app/agent/query_router.py；sql_governance.py SqlRepairState；app/services/sql_execution_service.py；conversation_graph.py governance_error_outcome。

**技术原理**　fail-closed、错误分类与受限恢复。

**继续追问**　什么时候可以合理降级引擎？

**深度回答**　若两方能表达一致的业务计划及授权，故障类别允许且后续完整校验通过，可设计明确降级，记录原因与实际引擎。目前没有任意自动切换通道。

### 117　两期同比结果达到行数上限会有什么问题？

**参考答案**　compare_data 需将完整同粒度两期数据对齐后计算同比及 Top-K。新版 run_plan 有行数限制，基期截断状态未充分传播，若两期先截断会丢失可能同比最高的分组。比较正确性需要完整集合或在 SQL 中先关联排行再限制结果。

**口述版**　截断后再算同比会改变分组集合，可能错排名，因此必须保留完整性。

**源码定位**　app/tools/business_tools.py compare_data；app/agent/conversation_graph.py:372 run_plan。

**技术原理**　跨期关系对齐、Top-K 顺序与结果完整性。

**继续追问**　能否自动缩短日期窗口以减少行数？

**深度回答**　时间是业务意图，不能擅改。可提示用户确认较窄窗口，或实现数据库端完整对比与分页；若结果无法完整获得，应说明边界。

### 118　项目最有价值的下一步优化是什么？

**参考答案**　可优先完善指标语义契约：显式 source grain、distinct key、过滤、分母、可加性、允许维度，对最终执行 AST 校验；补上大基数比较完整性、最新真实 E2E 对账和评测。进一步扩展权限和任务调度，依据业务需求与实测瓶颈选择。

**口述版**　当前工程覆盖多轮与治理，下一步应加强最终业务数值的可验证性，而非仅增加技术栈。

**源码定位**　app/agent/sql_governance.py；app/repositories/mysql/dw/scoped_olist_query.py；conversation_graph.py；tests/evaluations/olist_reference.py。

**技术原理**　风险优先排序、业务正确性和独立证据。

**继续追问**　如何解释目前的局限而不夸大项目？

**深度回答**　说明实际能力和原因：标准指标确定性编译、有限动态探索；AST 能阻拦许多错误但不证明任意 SQL 语义；历史评测真实但当前版本未重跑。提出可测试的下一步目标。

