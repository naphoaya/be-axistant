"""AG-00 Orchestrator (gpt-6.1-terra: the router plans, and the composer writes the answer).

L0 Workspace + ACL (user context is resolved before this class is called)
L1 Intent + L2 Skill routing (at most MAX_SKILLS skills, run in parallel; AG-01 knowledge runs the
gpt-6.1-sol knowledge agent)
Answer Composer + Citation, re-plan at most MAX_REPLANS times when evidence is not enough,
then L3 Fallback (ask back or point to the responsible person).
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import unicodedata
from typing import Protocol

from backend.uc01_chat.composer import (
    COMPOSE_FAILED,
    OUT_OF_SCOPE_TEXT,
    Composer,
    compose_failed_text,
    fallback_text,
    renumber_citations,
)
from backend.shared.fencing import visible_fold
from backend.shared.models import (
    AgentKind,
    Evidence,
    OrchestratorResult,
    RoutePlan,
    SkillCall,
    SkillDefinition,
    SkillResult,
    UserContext,
)
from backend.shared.llm import LlmError
from backend.uc01_chat.router import Router
from backend.uc01_chat.skills import SkillRegistry

logger = logging.getLogger(__name__)

PLAN_TRACE_EXCLUDE = {"skills": {"__all__": {"question"}}}  # the question is logged once already

MAX_CLARIFICATION_CHARS = 200
# A re-plan's question back may carry text from documents, so it must not send the user elsewhere
# or ask for secrets. These match the text after normalize_for_check().
UNSAFE_MARKS = ("/", "\\", "@", "://")
UNSAFE_ADDRESS = re.compile(
    r"(?<![0-9])[0-9]{1,3}(?:\.[0-9]{1,3}){3}(?![0-9])"  # IPv4
    r"|[a-z0-9-]+\.[a-z]{2,}"  # a host name such as evil.ai or hr-portal.cc
)
# Matched after spaces and punctuation are removed too, so "pass word", "pass-word" and "รหัส ผ่าน" are caught
SECRET_WORDS = ("รหัสผ่าน", "password", "passcode", "passwd", "pincode", "รหัสotp")
# OTP is matched only when no ASCII letter comes before it, so "footprint" is kept but "OTPs" is not
SHORT_SECRET_WORDS = re.compile(r"(?<![a-z])t?otp")
DOTS = str.maketrans({"\u3002": ".", "\uff61": "."})  # ideographic full stops NFKC keeps
NOT_LETTERS = re.compile(r"[\W_]+")


def normalize_for_check(text: str) -> str:
    """NFKC, invisible characters removed, look-alike letters mapped to ASCII, case folded."""
    text = unicodedata.normalize("NFKC", text).translate(DOTS)
    return "".join(visible_fold(c) or "" for c in text)


def compact(text: str) -> str:
    return NOT_LETTERS.sub("", text)


SECRET_WORDS_NORMALIZED = tuple(compact(normalize_for_check(w)) for w in SECRET_WORDS)


def unsafe_clarification(line: str) -> bool:
    text = normalize_for_check(line)
    if any(m in text for m in UNSAFE_MARKS) or UNSAFE_ADDRESS.search(text):
        return True
    joined = compact(text)
    if any(w in joined for w in SECRET_WORDS_NORMALIZED):
        return True
    return bool(SHORT_SECRET_WORDS.search(text) or SHORT_SECRET_WORDS.search(joined))


def safe_clarification(text: str | None) -> str | None:
    """The first line of a re-plan's question back, at most MAX_CLARIFICATION_CHARS, or None when it
    holds a link, a path, an address or asks for a password or OTP. The whole line is checked before it
    is cut, so a word split by the cut is still seen."""
    lines = (text or "").strip().splitlines()
    line = lines[0].strip() if lines else ""
    if not line or unsafe_clarification(line):
        return None
    return line[:MAX_CLARIFICATION_CHARS].strip()


class Skill(Protocol):
    """An agent may also define `async def available_for(user) -> bool` when it has data for some users only."""

    async def run(self, call: SkillCall, skill: SkillDefinition, user: UserContext) -> SkillResult: ...


class Orchestrator:
    def __init__(
        self,
        *,
        registry: SkillRegistry,
        router: Router,
        composer: Composer,
        agents: dict[AgentKind, Skill],
        max_replans: int = 1,
        skill_timeout_seconds: float = 60.0,
        fallback_contact: str = "",
    ):
        self.registry = registry
        self.router = router
        self.composer = composer
        self.agents = agents
        self.max_replans = max_replans
        self.skill_timeout_seconds = skill_timeout_seconds
        self.fallback_contact = fallback_contact

    @property
    def available_agents(self) -> set[AgentKind]:
        return set(self.agents)

    async def agents_for(self, user: UserContext) -> set[AgentKind]:
        """Agents the router may use for this user. An agent with no data for the user's scopes (the
        analytical tables exist for some scopes only) is left out, so its skills are not picked over the
        documents that do answer."""
        kinds: set[AgentKind] = set()
        for kind, agent in self.agents.items():
            check = getattr(agent, "available_for", None)
            try:
                if check is None or await check(user):
                    kinds.add(kind)
            except Exception:  # an agent that cannot tell would fail when run as well
                logger.warning("Availability of agent %s failed; it is not offered", kind, exc_info=True)
        return kinds

    async def _run_skill(self, call: SkillCall, user: UserContext) -> SkillResult:
        skill = self.registry.get(call.skill_id)
        if skill is None or skill.agent not in self.agents:
            return SkillResult(skill_id=call.skill_id, error="Skill is not available")
        try:
            return await asyncio.wait_for(
                self.agents[skill.agent].run(call, skill, user), timeout=self.skill_timeout_seconds
            )
        except TimeoutError:
            return SkillResult(skill_id=skill.id, error="Skill timed out")
        except Exception as exc:  # one failing skill must not fail the whole answer
            logger.exception("Skill %s failed", skill.id)
            return SkillResult(skill_id=skill.id, error=f"{type(exc).__name__}: {exc}")

    async def _run_plan(self, plan: RoutePlan, question: str, user: UserContext) -> list[SkillResult]:
        calls = [c.model_copy(update={"question": question}) for c in plan.skills]
        return list(await asyncio.gather(*(self._run_skill(c, user) for c in calls)))

    async def answer(
        self,
        question: str,
        history: list[dict[str, str]],
        user: UserContext,
        attachments: list[Evidence] | None = None,
        attachment_notes: list[str] | None = None,
        file_format: str | None = None,
    ) -> OrchestratorResult:
        """attachments: parts of the files the user attached to the conversation (attachments.py). They are
        evidence from the start, and a question the router would not send to a skill is answered from them.
        file_format: the UI asked for a Word (docx) or Excel (xlsx) file; otherwise the router tells whether
        the question asks for one. The composer then writes the answer as the file's content, and a
        answer comes back with `file` set so the UI offers the download, also a partial answer that cites
        evidence (the file then says what is missing, without the chat hint)."""
        started = time.perf_counter()
        trace: dict = {"plans": [], "skills": [], "composer": getattr(self.composer, "service", None)}

        available = await self.agents_for(user)
        route_question = question
        if attachments:
            names = ", ".join(dict.fromkeys(ev.title for ev in attachments))
            route_question = f"{question}\n\n(ผู้ใช้แนบไฟล์: {names})"
            trace["attachments"] = len(attachments)
        has_files = bool(attachments)
        plan = await self.router.plan(
            route_question, history, uc_code=user.uc_code, available_agents=available, attachments=has_files
        )
        trace["plans"].append(plan.model_dump(exclude=PLAN_TRACE_EXCLUDE))
        if has_files and plan.intent in ("chitchat", "out_of_scope", "unclear"):
            # "สรุปไฟล์นี้" is about the attached file: answer from it without running a skill
            plan = plan.model_copy(update={"intent": "general", "skills": [], "clarification": None})
        if has_files and not plan.skills:
            # The files alone answer it. If the composer finds them not enough, the re-plan may still search.
            trace["files_only"] = True
        wanted = file_format or (plan.file if plan.file != "none" else None)
        if wanted:
            trace["file"] = wanted

        if plan.intent == "chitchat":
            text = await self.composer.chitchat(question, history)
            return OrchestratorResult(answer=text, intent="chitchat", trace=self._done(trace, started))
        if plan.intent == "out_of_scope":
            return OrchestratorResult(answer=OUT_OF_SCOPE_TEXT, intent="out_of_scope", trace=self._done(trace, started))
        if plan.intent == "unclear" and plan.clarification:
            return OrchestratorResult(
                answer=plan.clarification, intent="unclear", fallback=True, trace=self._done(trace, started)
            )

        evidence: list[Evidence] = list(attachments or [])
        notes: list[str] = list(attachment_notes or [])
        documents: set[str] = set()
        skills_used: list[str] = []
        composed = None
        best = None  # the last composer output that did not fail
        ask: str | None = None
        for attempt in range(self.max_replans + 1):
            results = await self._run_plan(plan, question, user)
            not_found: list[str] = []  # only this round: a re-plan may have found what an earlier round missed
            for r in results:
                entry: dict = {"skill": r.skill_id, "hits": len(r.evidence), "error": r.error}
                if r.trace:
                    entry["agent"] = r.trace
                trace["skills"].append(entry)
                if r.evidence:
                    skills_used.append(r.skill_id)
                    # A page found by two skills or again after the re-plan is given to the composer once.
                    # Only documents: ids of SQL and external results restart in every run.
                    for ev in r.evidence:
                        if ev.source_type == "document":
                            if ev.id in documents:
                                continue
                            documents.add(ev.id)
                        evidence.append(ev)
                if r.notes:
                    notes.append(r.notes)
                if r.missing:
                    not_found.append(f"ยังไม่พบ: {r.missing}")
            composed = await self.composer.compose(
                question,
                history,
                evidence,
                [*notes, *not_found],
                guidelines=self.registry.guidelines(skills_used),
                glossary=self.registry.glossary,
                file_format=wanted,
            )
            if composed.missing == COMPOSE_FAILED:
                trace["composer_failed"] = True
            else:
                best = composed
            if composed.sufficient or attempt == self.max_replans:
                break
            if composed.missing == COMPOSE_FAILED:
                # The answer model failed, not the evidence: running every skill again would not help
                trace["replan_skipped"] = "composer failed"
                break
            try:
                replan = await self.router.plan(
                    route_question,
                    history,
                    uc_code=user.uc_code,
                    available_agents=available,
                    previous=plan,
                    missing=composed.missing,
                    attachments=has_files,
                )
            except LlmError as exc:
                # Keep the last plan's intent and answer rather than running the fallback skill again
                logger.warning("Re-plan failed, keeping the last answer: %s", exc)
                trace["replan_failed"] = type(exc).__name__
                break
            trace["plans"].append(replan.model_dump(exclude=PLAN_TRACE_EXCLUDE))
            if not replan.skills:
                # The answer stays with the last plan that ran skills; a question back is passed on
                if replan.intent == "unclear":
                    ask = safe_clarification(replan.clarification)
                break
            plan = replan

        skills_used = list(dict.fromkeys(skills_used))
        if composed is not None and composed.missing == COMPOSE_FAILED:
            if best is None:
                return OrchestratorResult(
                    answer=compose_failed_text(self.fallback_contact),
                    intent=plan.intent,
                    skills_used=skills_used,
                    fallback=True,
                    trace=self._done(trace, started),
                )
            # Evidence is only appended, so the earlier answer's [docN] numbers still hold
            composed = best
        answer, citations = renumber_citations(composed.answer if composed else "", evidence)
        trace["cited"] = [c.chunk_id for c in citations]
        if composed is None or not composed.sufficient:
            answer = fallback_text(answer, composed.missing if composed else "", self.fallback_contact)
            if ask:
                answer = f"{answer}\n\n{ask}"
            partial = bool(composed and composed.answer.strip() and citations)
            return OrchestratorResult(
                answer=answer,
                citations=citations,
                intent=plan.intent,
                skills_used=skills_used,
                fallback=True,
                trace=self._done(trace, started),
                file=wanted if partial else None,
            )
        return OrchestratorResult(
            answer=answer,
            citations=citations,
            intent=plan.intent,
            skills_used=skills_used,
            trace=self._done(trace, started),
            file=wanted,
        )

    @staticmethod
    def _done(trace: dict, started: float) -> dict:
        trace["elapsed_ms"] = round((time.perf_counter() - started) * 1000)
        return trace
