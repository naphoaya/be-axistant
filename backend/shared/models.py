"""Data passed between the orchestrator, skills and the answer composer."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field
from pydantic.json_schema import SkipJsonSchema

AgentKind = Literal["knowledge", "analytical", "external"]
SourceType = Literal["document", "sql", "external", "attachment"]  # attachment: a file the user attached to the chat
Intent = Literal["knowledge", "analytical", "external", "general", "chitchat", "unclear", "out_of_scope"]
FileFormat = Literal["docx", "xlsx", "pptx"]  # a file the user asked the chat to make from its answer


class UserContext(BaseModel):
    """Who is asking and what they may see (L0 Workspace + ACL)."""

    user_id: str
    email: str = ""
    display_name: str = ""
    department_code: str | None = None  # raw code from PIS, e.g. 20101234
    department: str | None = None  # mapped department, e.g. บบญ
    uc_code: str  # workspace = the UC this backend serves
    visible_scopes: list[str] = Field(default_factory=list)  # e.g. ["UC-02-9", "UC-02-12"]
    scope_roles: dict[str, list[str]] = Field(default_factory=dict)  # scope_code -> role codes
    # A scheduled task limited to chosen documents: index filepaths the knowledge search may return
    # (on top of the ACL filter). Empty = every document the user may see.
    document_paths: list[str] = Field(default_factory=list)


class SkillDefinition(BaseModel):
    id: str
    agent: AgentKind
    name: str
    description: str
    knowledge_groups: list[str] = Field(default_factory=list)
    examples: list[str] = Field(default_factory=list)
    is_fallback: bool = False
    # How the composer should write answers that use this skill, e.g. the outline of a summary
    answer_guidelines: str = ""
    # What else the knowledge agent should look for in this skill, e.g. the principle behind a precedent
    search_guidelines: str = ""


class SkillCall(BaseModel):
    skill_id: str
    query: str = Field(description="Standalone search query or task for this skill, in the user's language")
    # The user's question as asked, filled in by the orchestrator (not part of the router's schema)
    question: SkipJsonSchema[str] = ""


class RoutePlan(BaseModel):
    """L1 intent + L2 skill routing, produced by the router model."""

    intent: Intent
    skills: list[SkillCall] = Field(default_factory=list)
    clarification: str | None = Field(
        default=None, description="Question to ask back when the request is unclear"
    )
    file: Literal["none", "docx", "xlsx", "pptx"] = Field(
        default="none", description="ไฟล์ที่ผู้ใช้ขอให้ทำจากคำตอบ docx = Word, xlsx = Excel, pptx = PowerPoint, none = ไม่ได้ขอไฟล์"
    )


class Evidence(BaseModel):
    id: str
    skill_id: str
    source_type: SourceType
    title: str = ""
    content: str = ""
    filepath: str = ""
    url: str = ""
    page: str | None = None
    sheet: str | None = None
    cell: str | None = None
    score: float | None = None
    extra: dict[str, Any] = Field(default_factory=dict)

    def location(self) -> str:
        parts = [p for p in (self.filepath or self.url or self.title,) if p]
        if self.page:
            parts.append(f"หน้า {self.page}")
        if self.sheet:
            parts.append(f"ชีต {self.sheet}")
        if self.cell:
            parts.append(f"เซลล์ {self.cell}")
        return ", ".join(parts)


class SkillResult(BaseModel):
    skill_id: str
    evidence: list[Evidence] = Field(default_factory=list)
    error: str | None = None
    # Facts the knowledge agent found, written by the model. References are [ev:<evidence id>]; the
    # composer turns them into [docN]. A hint for the answer, never a citation.
    notes: str = ""
    missing: str = ""  # what the knowledge agent did not find; shown to the composer only in its own round
    trace: dict[str, Any] = Field(default_factory=dict)  # logged only, never sent to the client


class ComposerOutput(BaseModel):
    """Structured output of the answer composer."""

    answer: str = Field(description="Answer in Thai, citing evidence as [doc1], [doc2], ...")
    sufficient: bool = Field(description="True when the evidence fully answers the question")
    missing: str = Field(default="", description="What information is missing when sufficient is false")


class Citation(BaseModel):
    content: str = ""
    title: str = ""
    url: str = ""
    filepath: str = ""
    chunk_id: str = ""
    page: str | None = None
    sheet: str | None = None
    cell: str | None = None
    source_type: SourceType = "document"


class OrchestratorResult(BaseModel):
    answer: str
    citations: list[Citation] = Field(default_factory=list)
    intent: Intent = "general"
    skills_used: list[str] = Field(default_factory=list)
    fallback: bool = False
    trace: dict[str, Any] = Field(default_factory=dict)
    file: FileFormat | None = None  # the answer is written to be downloaded as this file
