"""Clients every UC backend needs (credential, LLM, search, history, ACL, PIS, cited files)."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from azure.identity.aio import DefaultAzureCredential, get_bearer_token_provider

from backend.shared.acl import AclConfigStore, CosmosAclConfigStore, StaticAclConfigStore
from backend.shared.auth.pis import PisClient
from backend.shared.content import ContentService
from backend.shared.history.cosmosdbservice import CosmosConversationClient
from backend.shared.llm import COGNITIVE_SCOPE, SemanticKernelLlm
from backend.shared.settings import Settings

logger = logging.getLogger(__name__)


@dataclass
class Services:
    """What a request handler can reach. `orchestrator` is the entry point of the running UC."""

    settings: Settings
    acl_store: AclConfigStore
    pis: PisClient
    orchestrator: Any = None
    history: CosmosConversationClient | None = None
    content: ContentService | None = None
    tasks: Any = None  # TaskRunner of the scheduled tasks; set at startup when the chat history is configured
    closers: list = field(default_factory=list)

    async def close(self) -> None:
        for close in reversed(self.closers):
            try:
                await close()
            except Exception:  # closing must not hide the real shutdown reason
                logger.exception("Error while closing a client")


@dataclass
class SharedResources:
    settings: Settings
    credential: DefaultAzureCredential
    llm: SemanticKernelLlm
    acl_store: AclConfigStore
    pis: PisClient
    search_client: Any = None
    history: CosmosConversationClient | None = None
    content: ContentService | None = None
    closers: list = field(default_factory=list)

    def services(self, orchestrator: Any) -> Services:
        return Services(
            settings=self.settings,
            orchestrator=orchestrator,
            acl_store=self.acl_store,
            pis=self.pis,
            history=self.history,
            content=self.content,
            closers=self.closers,
        )


async def build_shared(settings: Settings) -> SharedResources:
    credential = DefaultAzureCredential()
    closers = [credential.close]
    llm = SemanticKernelLlm(settings, get_bearer_token_provider(credential, COGNITIVE_SCOPE))

    search_client = None
    content = None
    if settings.search_endpoint and settings.search_index_documents:
        from azure.search.documents.aio import SearchClient

        search_client = SearchClient(settings.search_endpoint, settings.search_index_documents, credential)
        closers.append(search_client.close)
        if settings.content_account_url and settings.content_container:
            from azure.storage.blob.aio import BlobServiceClient, ContainerClient

            container = ContainerClient(settings.content_account_url, settings.content_container, credential=credential)
            closers.append(container.close)
            # Asks for the user delegation key that signs the links of POST /content
            blob_service = BlobServiceClient(settings.content_account_url, credential=credential)
            closers.append(blob_service.close)
            content = ContentService(settings, search_client, container, blob_service_client=blob_service)

    history = None
    acl_store: AclConfigStore | None = None
    config_database = settings.cosmos_config_database or settings.cosmos_database
    if settings.cosmos_endpoint and (settings.cosmos_database or config_database):
        from azure.cosmos.aio import CosmosClient

        cosmos = CosmosClient(settings.cosmos_endpoint, credential=credential)
        closers.append(cosmos.close)
        if settings.cosmos_database and settings.chat_history_enabled:
            database = cosmos.get_database_client(settings.cosmos_database)
            history = CosmosConversationClient(database.get_container_client(settings.cosmos_conversations_container))
        if config_database:
            config = cosmos.get_database_client(config_database).get_container_client(settings.cosmos_config_container)
            acl_store = CosmosAclConfigStore(config)
    if settings.acl_static_config_path:
        acl_store = StaticAclConfigStore.from_file(settings.acl_static_config_path)
    if acl_store is None:
        raise RuntimeError("Configure COSMOS_ENDPOINT/COSMOS_DATABASE or ACL_STATIC_CONFIG_PATH for access control")

    pis = PisClient(settings)
    if not pis.enabled:
        logger.warning(
            "PIS is not configured: %s",
            "only user_override rows give access"
            if settings.is_production or not settings.dev_department_code
            else f"every user gets department code {settings.dev_department_code}",
        )
    return SharedResources(
        settings=settings,
        credential=credential,
        llm=llm,
        acl_store=acl_store,
        pis=pis,
        search_client=search_client,
        history=history,
        content=content,
        closers=closers,
    )
