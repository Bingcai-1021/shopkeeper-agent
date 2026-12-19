"""
应用主配置

定义 conf/app_config.yaml 在程序中的结构化配置对象
项目启动后会在这里一次性完成配置文件加载和类型化转换，其他模块只需要导入 app_config
就可以按属性方式读取日志 MySQL Qdrant Embedding Elasticsearch 和 LLM 配置
"""

from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv
from omegaconf import OmegaConf


@dataclass
class File:
    """文件日志配置"""

    enable: bool
    level: str
    path: str
    rotation: str
    retention: str


@dataclass
class Console:
    """控制台日志配置"""

    enable: bool
    level: str


@dataclass
class LoggingConfig:
    """日志总配置"""

    file: File
    console: Console


@dataclass
class DBConfig:
    """MySQL 连接配置"""

    host: str
    port: int
    user: str
    password: str
    database: str


@dataclass
class QdrantConfig:
    """Qdrant 连接与向量维度配置"""

    host: str
    port: int
    embedding_size: int
    column_collection: str
    metric_collection: str


@dataclass
class EmbeddingConfig:
    """Embedding 服务配置"""

    host: str
    port: int
    model: str


@dataclass
class ESConfig:
    """Elasticsearch 配置"""

    host: str
    port: int
    index_name: str


@dataclass
class LLMConfig:
    """大模型调用配置"""

    model_name: str
    api_key: str
    base_url: str


@dataclass
class ModelBudget:
    """Estimated input target, input cap and reserved output tokens."""

    target: int
    hard_limit: int
    output_reserve: int


@dataclass
class ContextConfig:
    budgets: dict[str, ModelBudget] = field(default_factory=lambda: {
        "intent": ModelBudget(6000, 10000, 1024),
        "chat": ModelBudget(2000, 4000, 512),
        "summary": ModelBudget(3000, 6000, 768),
        "history": ModelBudget(2000, 4000, 512),
        "recall": ModelBudget(2000, 4000, 512),
        "filter": ModelBudget(5000, 9000, 1024),
        "generate_sql": ModelBudget(8000, 12000, 1024),
        "correct_sql": ModelBudget(10000, 16000, 1536),
    })


@dataclass
class SqlGovernanceConfig:
    """Shared SQL validation, repair, and execution limits."""

    enabled: bool = True
    max_repair_attempts: int = 1
    max_schema_refreshes: int = 1
    max_metric_refreshes: int = 1
    max_sql_seconds: float = 30.0
    max_execution_seconds: float = 12.0
    max_sql_chars: int = 20000
    max_join_tables: int = 7
    max_estimated_rows: int = 5_000_000
    max_result_rows: int = 200
    explain_timeout: float = 5.0


@dataclass
class RagConfig:
    """Retrieval limits and evaluation modes. Cross-encoder service is optional."""

    mode: str = "cases"
    keyword_limit: int = 4
    bm25_limit: int = 20
    vector_limit: int = 20
    fusion_limit: int = 15
    rerank_limit: int = 15
    column_limit: int = 15
    metric_limit: int = 8
    value_limit: int = 12
    rrf_k: int = 60
    timeout: float = 5.0
    rerank_timeout: float = 2.0
    vector_threshold: float = 0.6
    enable_reranker: bool = False
    reranker_url: str = ""
    case_limit: int = 3
    case_token_budget: int = 1500
    case_timeout: float = 3.0


@dataclass
class AppConfig:
    """项目级总配置入口"""

    logging: LoggingConfig
    db_meta: DBConfig
    db_dw: DBConfig
    qdrant: QdrantConfig
    embedding: EmbeddingConfig
    es: ESConfig
    llm: LLMConfig
    context: ContextConfig = field(default_factory=ContextConfig)
    rag: RagConfig = field(default_factory=RagConfig)
    sql: SqlGovernanceConfig = field(default_factory=SqlGovernanceConfig)


# 从当前文件位置回到项目根目录，再定位到 conf/app_config.yaml
project_root = Path(__file__).parents[2]
config_file = project_root / "conf" / "app_config.yaml"

# 先读取本地 .env，让 YAML 中的 ${oc.env:...} 可以解析到敏感配置
load_dotenv(project_root / ".env")


def load_app_config() -> AppConfig:
    context = OmegaConf.load(config_file)
    schema = OmegaConf.structured(AppConfig)
    return OmegaConf.to_object(OmegaConf.merge(schema, context))


app_config = load_app_config()
if __name__ == "__main__":
    # 简单测试：验证配置是否能正常读取
    print(app_config.es.host)
