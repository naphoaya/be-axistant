"""AG-01 knowledge_qa: hybrid search (keyword + vector + semantic ranker) on Azure AI Search,
filtered by the user's scopes, active documents and the skill's knowledge groups.

Parent-child index (as in the QSHE RAG): the search runs on the children, small chunks that carry
a context prefix. Each hit is then replaced by its parent, the whole page or topic group, and the
next pages of the same file are added, so the answer sees the full context. Hits without a parent
(Excel blocks, documents indexed before the parent-child layout) are used as they are. Copies of one
report for different months, told apart by the period in the file name, come with the period the
query names, or else the newest, first.

With KNOWLEDGE_AGENT_ENABLED, the knowledge agent (knowledge_agent.py) uses retrieve() for the
planner's query and for every query the model writes; without it, this class is the skill itself.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from azure.search.documents.models import VectorizedQuery

from backend.shared.settings import Settings
from backend.shared.acl import _odata_literal, build_search_filter
from backend.shared.llm import LlmClient
from backend.shared.models import Evidence, SkillCall, SkillDefinition, SkillResult, UserContext
from backend.uc01_chat.periods import by_period

logger = logging.getLogger(__name__)

KEY = re.compile(r"^[A-Za-z0-9_=-]+$")  # characters of an AI Search document key
PAGE_PARENT = "parent"
TOPIC_GROUP = "topic_group"
NO_PAGE = 10**9


def _text(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, list):
        return ", ".join(str(v) for v in value)
    return str(value)


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _page_or_last(value: Any) -> int:
    page = _int(value)
    return NO_PAGE if page is None else page


class KnowledgeSkill:
    def __init__(self, settings: Settings, search_client, llm: LlmClient):
        self.settings = settings
        self.search_client = search_client
        self.llm = llm

    def _select_fields(self) -> list[str]:
        s = self.settings
        fields = [s.search_field_id, s.search_field_content, s.search_field_title, s.search_field_filepath, s.search_field_url]
        fields += [f for f in (s.search_field_page, s.search_field_sheet, s.search_field_cell) if f]
        if s.search_parent_child:
            fields += [
                s.search_field_parent_id,
                s.search_field_document_id,
                s.search_field_chunk_type,
                s.search_field_page_end,
                s.search_field_context_header,
                s.search_field_chunk_no,
            ]
        return list(dict.fromkeys(fields))

    def build_filter(self, user: UserContext, skill: SkillDefinition) -> str | None:
        s = self.settings
        return build_search_filter(
            user,
            # The fallback skill searches every knowledge group the user may see, so a document tagged
            # with another topic is still found when the router is unsure. ACL filters still apply.
            knowledge_groups=None if skill.is_fallback else skill.knowledge_groups,
            share_uc_field=s.search_field_share_uc,
            share_with_field=s.search_field_share_with,
            share_with_is_collection=s.search_field_share_with_is_collection,
            knowledge_group_field=s.search_field_knowledge_group,
            knowledge_group_is_collection=s.search_field_knowledge_group_is_collection,
            status_field=s.search_field_status,
            active_status=s.search_active_status,
            acl_enabled=s.search_acl_enabled,
            owner_department_field=s.search_field_owner_department,
            filepath_field=s.search_field_filepath,
        )

    async def run(self, call: SkillCall, skill: SkillDefinition, user: UserContext) -> SkillResult:
        return SkillResult(skill_id=skill.id, evidence=await self.retrieve(call.query, skill, user))

    async def retrieve(self, query: str, skill: SkillDefinition, user: UserContext) -> list[Evidence]:
        """One search. The filter is built here from the user and the skill on every call, so a query
        written by a model can never widen what the user may see."""
        s = self.settings
        acl_filter = self.build_filter(user, skill)
        search_filter = acl_filter
        if s.search_parent_child:  # parents have no vector and are never ranked themselves
            children = f"{s.search_field_is_parent} ne true"
            search_filter = f"({acl_filter}) and {children}" if acl_filter else children
        kwargs: dict[str, Any] = dict(
            search_text=query,
            filter=search_filter,
            select=self._select_fields(),
            top=s.search_top_k,
        )
        if s.search_use_vector:
            vector = await self.llm.embed(query)
            kwargs["vector_queries"] = [
                VectorizedQuery(vector=vector, k_nearest_neighbors=s.search_top_k * 2, fields=s.search_vector_field)
            ]
        if s.search_semantic_config:
            kwargs["query_type"] = "semantic"
            kwargs["semantic_configuration_name"] = s.search_semantic_config

        results = await self.search_client.search(**kwargs)
        hits = [doc async for doc in results]
        if s.search_parent_child and hits:
            evidence = await self._with_parents(hits, acl_filter, skill)
        else:
            evidence = [self._evidence(doc, skill, self._score(doc)) for doc in hits]
        # Monthly copies of one report rank in no useful order: the period asked, or the newest, first
        evidence = by_period(evidence, query)
        logger.info("knowledge skill=%s hits=%d evidence=%d", skill.id, len(hits), len(evidence))
        return evidence

    # Parent-child -------------------------------------------------------------------------------

    @staticmethod
    def _score(doc: dict) -> float | None:
        return doc.get("@search.reranker_score") or doc.get("@search.score")

    def _file_of(self, doc: dict) -> str:
        s = self.settings
        return str(doc.get(s.search_field_document_id) or doc.get(s.search_field_filepath) or doc.get(s.search_field_id))

    async def _with_parents(self, hits: list[dict], acl_filter: str | None, skill: SkillDefinition) -> list[Evidence]:
        s = self.settings
        # One unit per parent, in rank order. The best child gives the score of its parent.
        units: dict[str, dict] = {}
        for doc in hits:
            parent_id = _text(doc.get(s.search_field_parent_id))
            key = parent_id if parent_id and KEY.match(parent_id) else f"hit:{doc.get(s.search_field_id)}"
            units.setdefault(key, doc)
        parent_ids = [k for k in units if not k.startswith("hit:")]

        # The next pages of every page hit; a topic group already spans its pages.
        expansions: dict[tuple[str, int], None] = {}
        if s.search_expand_pages > 0:
            for key in parent_ids:
                doc = units[key]
                page, end = _int(doc.get(s.search_field_page)), _int(doc.get(s.search_field_page_end))
                document_id = _text(doc.get(s.search_field_document_id))
                if page is not None and end in (None, page) and document_id and KEY.match(document_id):
                    expansions[(document_id, page)] = None

        parents = await self._fetch_parents(parent_ids, list(expansions), acl_filter) if parent_ids else {}

        chosen: list[tuple[dict, float | None]] = []
        for key, hit in units.items():
            # A missing parent (deleted, or not visible) leaves the child itself as the evidence.
            chosen.append((parents.get(key, hit), self._score(hit)))
        by_page = {
            (str(d.get(s.search_field_document_id)), _int(d.get(s.search_field_page))): d
            for d in parents.values()
            if d.get(s.search_field_chunk_type) == PAGE_PARENT
        }
        for document_id, page in expansions:
            for number in range(page + 1, page + s.search_expand_pages + 1):
                doc = by_page.get((document_id, number))
                if doc is not None:
                    chosen.append((doc, None))

        chosen = self._drop_covered(self._unique(chosen))[: s.search_max_parents]
        rank: dict[str, int] = {}
        for doc in hits:
            rank.setdefault(self._file_of(doc), len(rank))
        chosen.sort(
            key=lambda item: (
                rank.get(self._file_of(item[0]), len(rank)),
                _page_or_last(item[0].get(s.search_field_page)),
                _int(item[0].get(s.search_field_chunk_no)) or 0,
            )
        )
        return [self._evidence(doc, skill, score) for doc, score in chosen]

    async def _fetch_parents(
        self, parent_ids: list[str], expansions: list[tuple[str, int]], acl_filter: str | None
    ) -> dict[str, dict]:
        s = self.settings
        clauses = [f"search.in({s.search_field_id}, '{','.join(parent_ids)}', ',')"]
        for document_id, page in expansions:
            clauses.append(
                f"({s.search_field_document_id} eq {_odata_literal(document_id)}"
                f" and {s.search_field_chunk_type} eq '{PAGE_PARENT}'"
                f" and {s.search_field_page} ge {page + 1} and {s.search_field_page} le {page + s.search_expand_pages})"
            )
        wanted = " or ".join(clauses)
        search_filter = f"({acl_filter}) and ({wanted})" if acl_filter else wanted
        try:
            results = await self.search_client.search(
                search_text="*",
                filter=search_filter,
                select=self._select_fields(),
                top=len(parent_ids) + len(expansions) * s.search_expand_pages,
            )
            return {str(doc.get(s.search_field_id)): doc async for doc in results}
        except Exception:  # the children still answer, with less context
            logger.exception("knowledge parent lookup failed")
            return {}

    def _unique(self, chosen: list[tuple[dict, float | None]]) -> list[tuple[dict, float | None]]:
        seen: set[str] = set()
        unique = []
        for doc, score in chosen:
            doc_id = str(doc.get(self.settings.search_field_id))
            if doc_id not in seen:
                seen.add(doc_id)
                unique.append((doc, score))
        return unique

    def _drop_covered(self, chosen: list[tuple[dict, float | None]]) -> list[tuple[dict, float | None]]:
        """A page parent inside a topic group that is already in the evidence repeats its text."""
        s = self.settings
        spans = [
            (str(doc.get(s.search_field_document_id)), _int(doc.get(s.search_field_page)), _int(doc.get(s.search_field_page_end)))
            for doc, _ in chosen
            if doc.get(s.search_field_chunk_type) == TOPIC_GROUP
        ]

        def covered(doc: dict) -> bool:
            if doc.get(s.search_field_chunk_type) != PAGE_PARENT:
                return False
            page = _int(doc.get(s.search_field_page))
            document_id = str(doc.get(s.search_field_document_id))
            return page is not None and any(
                d == document_id and start is not None and end is not None and start <= page <= end
                for d, start, end in spans
            )

        return [(doc, score) for doc, score in chosen if not covered(doc)]

    def _evidence(self, doc: dict, skill: SkillDefinition, score: float | None) -> Evidence:
        s = self.settings
        page = _int(doc.get(s.search_field_page)) if s.search_field_page else None
        end = _int(doc.get(s.search_field_page_end)) if s.search_parent_child else None
        if page is not None and end is not None and end != page:
            page_text: str | None = f"{page}-{end}"
        else:
            page_text = _text(doc.get(s.search_field_page)) if s.search_field_page else None
        content = _text(doc.get(s.search_field_content)) or ""
        header = _text(doc.get(s.search_field_context_header)) if s.search_parent_child else None
        if header and doc.get(s.search_field_chunk_type) == PAGE_PARENT:
            content = f"[{header}]\n{content}"
        return Evidence(
            id=str(doc.get(s.search_field_id, "")),
            skill_id=skill.id,
            source_type="document",
            title=_text(doc.get(s.search_field_title)) or "",
            content=content,
            filepath=_text(doc.get(s.search_field_filepath)) or "",
            url=_text(doc.get(s.search_field_url)) or "",
            page=page_text,
            sheet=_text(doc.get(s.search_field_sheet)) if s.search_field_sheet else None,
            cell=_text(doc.get(s.search_field_cell)) if s.search_field_cell else None,
            score=score,
        )
