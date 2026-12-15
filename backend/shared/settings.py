"""Application settings, read from environment variables (or a local .env file).

Every Azure service is reached with Microsoft Entra ID (managed identity in Azure,
`az login` locally). There are no API keys for OpenAI, AI Search or Cosmos DB.
Secrets that still exist (legacy JWT secret, PIS credentials) should be App Service
Key Vault references, so the code only sees plain environment variables.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

CsvList = Annotated[list[str], NoDecode]  # "a,b,c" in the environment

BASE_DIR = Path(__file__).resolve().parent.parent.parent


class McpServerConfig(BaseModel):
    """One MCP server the agents may call. Only tools listed in allowed_tools are exposed."""

    name: str
    url: str
    kind: Literal["internal", "external"] = "external"
    allowed_tools: list[str] = Field(default_factory=list)
    description: str = ""
    token_scope: str | None = None  # Entra scope for APIM validate-jwt, e.g. api://<apim-app-id>/.default
    headers: dict[str, str] = Field(default_factory=dict)
    timeout_seconds: float = 30.0


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=BASE_DIR / ".env", env_file_encoding="utf-8", extra="ignore")

    # Application
    app_env: str = "dev"
    uc_code: str = "UC-01"  # one backend (BFF) is deployed per UC
    app_uc: str = "uc01_chat"  # code folder that runs: uc01_chat, uc02_report or uc03_validator
    log_level: str = "INFO"
    cors_origins: CsvList = Field(default_factory=list)
    dev_ui_enabled: bool = False  # serves devui/index.html at /dev (never in production)
    # Read-only Q&A test results (scripts/qa_eval, qa_results) at /qa behind this shared password.
    # Temporary, for PM and business readers; empty = off, never in production.
    qa_dashboard_password: SecretStr | None = None
    # Verify TLS with the operating system's certificate store (truststore). Needed on networks
    # whose TLS-inspecting proxy certificates fail Python 3.13+ strict checks. Local use only.
    use_system_truststore: bool = False

    # Authentication: entra = Entra ID bearer token forwarded by the UC front end,
    # easyauth = App Service built-in auth headers on this app,
    # jwt = legacy HS256 Access_Token header, none = local development only
    auth_mode: Literal["entra", "easyauth", "jwt", "none"] = "entra"
    entra_tenant_id: str | None = None
    entra_audiences: CsvList = Field(default_factory=list)  # api://<bff-app-id>, <bff-app-id>
    jwt_secret: str | None = None
    dev_user_id: str = "dev-user"
    dev_user_email: str = "dev.user@example.com"
    dev_user_name: str = "Dev User"
    dev_department_code: str | None = None

    # PIS (department code of the user)
    pis_endpoint: str | None = None
    pis_employee_endpoint: str | None = None
    pis_client_id: str | None = None
    pis_client_secret: str | None = None
    pis_grant_type: str = "client_credentials"
    pis_timeout_seconds: float = 10.0
    department_cache_seconds: int = 900

    # Azure OpenAI / Foundry model deployments
    azure_openai_endpoint: str = ""
    azure_openai_api_version: str = "2025-04-01-preview"
    # Optional. Empty = Microsoft Entra ID (managed identity / az login), which is preferred.
    azure_openai_api_key: SecretStr | None = None
    main_deployment: str = ""  # e.g. gpt-61-sol-uc1 (main model)
    router_deployment: str = ""  # e.g. gpt-61-terra-uc1 (router / intent)
    embedding_deployment: str = ""  # e.g. emb-3-large
    main_max_tokens: int = 2000
    main_reasoning_effort: str | None = None
    # Agents that call tools (external websites, MCP). gpt-6.1-sol cannot call function tools on chat
    # completions, gpt-6.1-terra can with reasoning effort "none". Empty effort sends no value.
    tool_service: Literal["main", "router"] = "router"
    tool_reasoning_effort: str | None = "none"

    # AG-00 Answer Composer: router = gpt-6.1-terra (the orchestrator writes the answer), main = gpt-6.1-sol.
    # Empty effort = the model's default. The token limit covers reasoning and the answer JSON.
    composer_service: Literal["main", "router"] = "router"
    composer_reasoning_effort: str | None = None
    composer_max_tokens: int = 4000

    # AG-01 knowledge agent: the model reads the search results of the planner's query, may search again
    # in its own words (the ACL filter is still built in code) and picks the documents that answer.
    # Off = plain hybrid search as before. Runs on the Responses API (store=False).
    knowledge_agent_enabled: bool = True
    knowledge_agent_service: Literal["main", "router"] = "main"  # main = gpt-6.1-sol
    knowledge_agent_reasoning_effort: str | None = "low"  # gpt-6.1-sol accepts low, medium, high, xhigh
    knowledge_agent_max_searches: int = Field(2, ge=0)  # searches the model may add after the first one
    knowledge_agent_doc_max_chars: int = 12000  # characters of each document shown to the model
    knowledge_agent_keep_seed_top: int = Field(1, ge=1)  # best results of the first search always kept
    knowledge_agent_max_output_tokens: int = 4000  # per model call, reasoning included
    # Time for the model, counted from the start of the skill and always ending before SKILL_TIMEOUT_SECONDS,
    # so the first search results can still be returned when the model is slow
    knowledge_agent_timeout_seconds: float = 25.0
    knowledge_agent_breaker_failures: int = 3  # service failures in a row that pause the agent; 0 = never
    knowledge_agent_breaker_seconds: float = 120.0  # pause, during which the plain search answers

    # Azure AI Search
    search_endpoint: str = ""
    search_index_documents: str = ""  # e.g. idx-uc1
    search_semantic_config: str | None = "default"
    search_top_k: int = 6
    search_vector_field: str = "vector"
    search_use_vector: bool = True
    search_acl_enabled: bool = True
    search_field_id: str = "id"
    search_field_content: str = "content"
    search_field_title: str = "title"
    search_field_filepath: str = "filepath"
    search_field_url: str = "url"
    search_field_page: str | None = "page"
    search_field_sheet: str | None = "sheet"
    search_field_cell: str | None = "cell"
    search_field_knowledge_group: str = "knowledge_group"
    search_field_knowledge_group_is_collection: bool = True
    search_field_share_uc: str = "share_uc"
    search_field_share_with: str = "share_with"
    search_field_share_with_is_collection: bool = True
    search_field_status: str | None = "document_status"
    search_active_status: str = "active"
    # Documents not shared with All (department-kb) are for users of this department only; empty = off
    search_field_owner_department: str | None = "owner_department"
    # Parent-child index (as in the QSHE RAG): children are searched, and each hit is answered with its
    # parent (the page or the topic group) plus the next pages of the same file.
    search_parent_child: bool = True
    search_field_is_parent: str = "is_parent"
    search_field_parent_id: str = "parent_id"
    search_field_document_id: str = "document_id"
    search_field_chunk_type: str = "chunk_type"
    search_field_chunk_no: str = "chunk_no"
    search_field_page_end: str = "page_end"
    search_field_context_header: str = "context_header"
    search_expand_pages: int = 2  # next pages added after each page hit; 0 turns it off
    search_max_parents: int = 8  # pages, topic groups and blocks given to the answer per skill

    # Cited files: processed store of this UC (Blob container docs-ucN)
    content_account_url: str = ""  # e.g. https://staxistantdev.blob.core.windows.net
    content_container: str = ""  # e.g. docs-uc1
    content_path_prefix: str = ""  # removed from the index filepath to get the blob name
    # Short-lived signed links to cited files, for a document viewer server (ONLYOFFICE Document Server)
    # that downloads the file itself and cannot send the user's token. Empty secret = no links.
    content_link_secret: SecretStr | None = None
    content_link_seconds: int = Field(300, ge=30, le=3600)
    content_link_base_url: str = ""  # address of this app as the viewer server reaches it; empty = request host
    onlyoffice_url: str = ""  # Document Server address for the browser (loads web-apps/apps/api/documents/api.js)
    onlyoffice_jwt_secret: SecretStr | None = None  # JWT secret of the Document Server; empty = no config is signed

    # Cosmos DB (chat history and ACL configuration)
    cosmos_endpoint: str = ""
    cosmos_database: str = ""  # chat history of this UC, e.g. db-uc01
    cosmos_conversations_container: str = "conversations"
    cosmos_config_database: str = ""  # shared ACL configuration, e.g. db-app; empty = cosmos_database
    cosmos_config_container: str = "config"
    chat_history_enabled: bool = True
    acl_static_config_path: str | None = None  # JSON file instead of Cosmos, for local development and tests

    # AG-02 analytical_qa: "sql" = Azure SQL Database, "tables" = Parquet tables of the ingestion
    # queried with DuckDB, "mcp" = internal MCP servers
    analytical_backend: Literal["sql", "tables", "mcp"] = "sql"

    # Azure SQL Database
    sql_server: str | None = None
    sql_database: str | None = None
    sql_authentication: str = "ActiveDirectoryDefault"
    sql_max_rows: int = 200
    sql_timeout_seconds: int = 30
    sql_schema_doc_path: str | None = None  # Markdown schema and relationships given to the SQL writer
    sql_writer_max_tokens: int = 8000  # reasoning tokens count too: MAIN_MAX_TOKENS leaves complex SQL empty
    sql_allowed_schemas: CsvList = Field(default_factory=lambda: ["dbo"])

    # Tables of the ingestion (<report path>.tables/<table>.parquet) for analytical_backend "tables".
    # SQL_MAX_ROWS and SQL_TIMEOUT_SECONDS apply as well.
    tables_local_dir: str | None = None  # local folder laid out like the processed store; empty = the store
    tables_cache_dir: str | None = None  # local copies of the store's tables; empty = <temp>/axistant-tables
    tables_refresh_seconds: int = Field(300, ge=10)  # how often the store is listed for new tables
    tables_schema_doc_path: str = str(BASE_DIR / "backend" / "uc01_chat" / "config" / "tables_schema.md")
    tables_memory_limit: str = "512MB"  # per query

    # MCP servers (internal and external whitelist), JSON list of McpServerConfig
    mcp_servers: list[McpServerConfig] = Field(default_factory=list)

    # Whitelisted websites of the external skill: JSON file {"websites": [{"url", "name", "scope_code"}]}
    external_websites_path: str | None = None
    external_max_fetches: int = 8  # pages the model may open per question: list pages, then the news itself
    external_fetch_timeout_seconds: float = 15.0
    external_page_max_chars: int = 6000
    # Foundry Web Search (Bing) for whitelisted sites that refuse our requests, e.g. Cloudflare 403 to Azure.
    # The skill's query then goes to Bing, outside the Azure compliance boundary (web_search.py).
    external_web_search: bool = True

    # Orchestrator
    skills_config_path: str = str(BASE_DIR / "backend" / "uc01_chat" / "config" / "skills.json")
    max_skills: int = 2
    max_replans: int = 1
    history_turns: int = 6
    fallback_contact: str = "ติดต่อผู้รับผิดชอบข้อมูลของหน่วยงาน"
    skill_timeout_seconds: float = 60.0
    # Characters of one piece of evidence given to the answer model (a page or a topic group of the index
    # is up to about 12000 characters, see AXISTANT_GROUP_MAX_CHARS of the ingestion)
    answer_evidence_max_chars: int = 12000

    # Scheduled tasks (งานตั้งเวลา), kept with the chat history in COSMOS_CONVERSATIONS_CONTAINER
    tasks_enabled: bool = True
    scheduler_enabled: bool = True  # the app checks for due tasks while it runs
    scheduler_interval_seconds: int = Field(60, ge=10, le=3600)
    # POST /tasks/tick with header X-Scheduler-Key starts due tasks, for an external timer. Empty = off.
    scheduler_tick_key: SecretStr | None = None
    task_run_timeout_seconds: float = Field(300, ge=30, le=1800)
    task_max_concurrent_runs: int = Field(2, ge=1, le=10)  # per worker process
    task_max_per_user: int = Field(20, ge=1, le=200)
    task_retention_days: int = Field(90, ge=1)  # a deleted task and its runs are kept this long
    # JSON list of holidays ("YYYY-MM-DD") that the holiday "skip" option avoids besides weekends
    task_holidays_path: str | None = None
    export_author: str = "Metro Systems"  # Author and Last Modified By of exported Word and Excel files

    # Files attached to the chat (POST /attachments), kept as text with the chat history in Cosmos DB
    attachment_max_bytes: int = Field(10_000_000, ge=100_000, le=15_000_000)
    # Text kept per file; a Cosmos item holds at most 2 MB and Thai text may take 6 bytes a character there
    attachment_max_chars: int = Field(200_000, ge=10_000, le=300_000)
    # Text of the conversation's attachments given to the answer model per question; a longer file gives
    # the parts closest to the question
    attachment_context_chars: int = Field(40_000, ge=5_000, le=200_000)
    attachment_max_per_message: int = Field(5, ge=1, le=20)
    attachment_orphan_hours: int = Field(24, ge=1)  # a file never used in a saved chat is deleted after this

    @field_validator("cors_origins", "entra_audiences", "sql_allowed_schemas", mode="before")
    @classmethod
    def _split_csv(cls, value):
        if isinstance(value, str):
            return [v.strip() for v in value.split(",") if v.strip()]
        return value

    @field_validator("mcp_servers", mode="before")
    @classmethod
    def _parse_mcp(cls, value):
        if isinstance(value, str):
            return json.loads(value) if value.strip() else []
        return value

    def deployment(self, service: str) -> str:
        """Deployment behind a chat service; "router" falls back to the main deployment."""
        if service == "router":
            return self.router_deployment or self.main_deployment
        return self.main_deployment

    @property
    def sql_enabled(self) -> bool:
        return bool(self.sql_server and self.sql_database)

    @property
    def is_production(self) -> bool:
        return self.app_env.lower() in ("prod", "production")


@lru_cache
def get_settings() -> Settings:
    return Settings()
