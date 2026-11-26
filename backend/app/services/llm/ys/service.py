"""Scoped edits with optimistic concurrency and transactional revision history."""
import hashlib
import json
import re
import unicodedata
from functools import cache
from typing import Literal
from uuid import uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update, func

from app.database import get_session_factory
from app.models.agents import AgentConversationMessage
from app.models.announcements import Preparation
from app.models.drafts import Draft, DraftSection, DraftRevision
from app.models.documents import DocumentVersion
from app.services.llm.contracts import AgentContext, ToolFailure, ToolResult
from .prompts import REWRITE_SYSTEM_PROMPT
from .schemas import DraftFieldValues, EditDraftInput, GetDraftInput, SelectedDraftFields
from .draft_inline_fields import template_inline_sections
from .draft_semantic_search import lexical_confident, semantic_candidates
from .draft_source_headings import resolve_source_headings


class RewriteResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["success", "needs_input"]
    text: str = Field(max_length=8000)
    reason: str = Field(max_length=1000)


def rewrite_text(arguments, section):
    # Import lazily: agent -> registry -> editing must not form an import cycle.
    from app.services.llm.agent import get_agent_llm

    llm = get_agent_llm()
    offset = resolve_offset(section.content, arguments.target)
    if offset is None:
        raise ToolFailure("revision_conflict", "수정 대상 원문을 다시 확인해주세요.")
    payload = json.dumps({
        "original_text": arguments.target.original_text,
        "instruction": arguments.instruction,
        "section_context": section.content[max(0, offset - 400):offset + len(arguments.target.original_text) + 400],
        "writing_rules": section.writing_rules,
    }, ensure_ascii=False)
    # TODO: UTF-8 바이트 수와 llm.context(토큰 수)는 서로 다른 단위다.
    # 한글 원문·주변 문맥·지침의 바이트 수가 커지면 모델이 처리 가능한 요청도
    # 여기서 잘못 거부할 수 있다. 또한 스키마와 응답 토큰 예산도 반영하지 않는다.
    # 모델별 토크나이저로 전체 입력과 응답 예산을 계산하는 검사로 교체해야 한다.
    if len((REWRITE_SYSTEM_PROMPT + payload).encode("utf-8")) > llm.context:
        raise ToolFailure("invalid_arguments", "수정 범위가 모델 문맥보다 큽니다. 더 짧은 문구를 선택해주세요.")
    try:
        with httpx.Client(base_url=llm.base_url, timeout=llm.timeout, trust_env=False) as client:
            response = client.post("/api/chat", json={
                "model": llm.model,
                "messages": [
                    {"role": "system", "content": REWRITE_SYSTEM_PROMPT},
                    {"role": "user", "content": payload},
                ],
                "format": RewriteResult.model_json_schema(),
                "stream": False, "think": False, "keep_alive": 0,
                "options": {"num_ctx": llm.context, "num_gpu": llm.gpu_layers,
                            "num_predict": llm.max_output_tokens, "temperature": 0.2},
            })
            response.raise_for_status()
            body = response.json()
        if (not isinstance(body, dict) or body.get("error") or body.get("done") is not True
                or body.get("done_reason") == "length"):
            raise ValueError("Incomplete rewrite")
        message = body.get("message")
        if not isinstance(message, dict) or message.get("role") != "assistant" or message.get("tool_calls"):
            raise ValueError("Invalid rewrite message")
        result = RewriteResult.model_validate_json(message.get("content", ""))
    except (httpx.HTTPError, ValueError, TypeError) as error:
        raise ToolFailure("unavailable", "수정안을 완성하지 못했습니다. 다시 시도해주세요.", retryable=True) from error
    if result.status == "needs_input":
        return ToolResult(status="needs_input", missing_information=[result.reason or "수정에 필요한 정보를 알려주세요."])
    if not result.text.strip():
        raise ToolFailure("unavailable", "빈 수정안은 저장할 수 없습니다.", retryable=True)
    return result.text


def resolve_offset(content, target):
    """Resolve exact text only; an explicit offset disambiguates repeated text."""
    if target.start_offset is not None:
        start = target.start_offset
        if content[start:start + len(target.original_text)] == target.original_text:
            return start
        return None
    start = content.find(target.original_text)
    if start < 0 or content.find(target.original_text, start + 1) >= 0:
        return None
    return start


def scoped_draft(db, context, draft_id):
    draft = db.scalar(select(Draft).join(Preparation, Preparation.id == Draft.preparation_id).where(
        Draft.id == draft_id, Draft.owner_id == context.user_id,
        Preparation.owner_id == context.user_id,
        Preparation.announcement_id == context.announcement_id,
        Preparation.status != "archived",
    ))
    if draft is None:
        raise ToolFailure("not_found", "현재 공고에서 수정 가능한 초안을 찾지 못했습니다.")
    return draft


def compact_field_label(label: str) -> str:
    return "".join(unicodedata.normalize("NFKC", label).casefold().split())


def matches_exact_field_label(field_label, requested):
    return requested in (compact_field_label(field_label), compact_field_label(field_label.rsplit(" > ", 1)[-1]))


def matches_short_field_label(field_label, requested):
    """Match a leaf and an ordered abbreviation of its actual heading."""
    heading, _, leaf = field_label.rpartition(" > ")
    leaf = compact_field_label(leaf)
    # A standalone Korean year/month/day placeholder is a date field.
    names = (leaf, "날짜", "일자", "작성일") if leaf == "년월일" else (leaf,)
    for name in names:
        if not name or not requested.endswith(name):
            continue
        qualifier = "".join(re.findall(r"[^\W_]+", requested[:-len(name)]))
        if not qualifier:
            if requested == name:
                return True
            continue
        words = re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", heading).casefold())
        # A heading can omit words in its short form. Every character of
        # the supplied qualifier must still be accounted for by whole words.
        offsets = {0}
        for word in words:
            offsets.update({i + len(word) for i in offsets if qualifier.startswith(word, i)})
        if len(qualifier) in offsets or (qualifier.endswith("의") and len(qualifier) > 1
                                         and len(qualifier) - 1 in offsets):
            return True
    return False


def _edit_distance(left, right, limit):
    """Levenshtein distance, stopping once a match within the limit is impossible."""
    if abs(len(left) - len(right)) > limit:
        return limit + 1
    previous = list(range(len(right) + 1))
    for row, char in enumerate(left, 1):
        current = [row]
        for col, other in enumerate(right, 1):
            current.append(min(current[-1] + 1, previous[col] + 1, previous[col - 1] + (char != other)))
        if min(current) > limit:
            return limit + 1
        previous = current
    return previous[-1]


def _lcs_length(left, right):
    """Count matching characters in order, allowing gaps in either string."""
    previous = [0] * (len(right) + 1)
    for char in left:
        current = [0]
        for index, other in enumerate(right):
            current.append(previous[index] + 1 if char == other else max(previous[index + 1], current[-1]))
        previous = current
    return previous[-1]


def _label_similarity(requested, actual):
    """Score a close spelling or an ordered abbreviation for the confirmation card."""
    left = "".join(c for c in compact_field_label(requested) if c.isalnum())
    right = "".join(c for c in compact_field_label(actual) if c.isalnum())
    if not left or not right:
        return 0
    if left == right:
        return 1
    size = len(left)
    typo_limit = 2 if size >= 6 else 1
    extra = len(right) - size
    if min(size, len(right)) < 2 or extra < -typo_limit or len(right) > 3 * size:
        return 0

    # Extra characters in the form can be omitted by the user. Only allow
    # additional misspellings in an abbreviation when enough characters agree.
    limit = max(typo_limit, extra + min(2, size // 5))
    distance = _edit_distance(left, right, limit)
    if distance > limit:
        return 0
    common = _lcs_length(left, right)
    if distance > typo_limit and (common < 3 or common * 5 < size * 4):
        return 0
    spelling = 1 - distance / max(size, len(right))
    if distance <= typo_limit:
        left_parts, right_parts = unicodedata.normalize("NFD", left), unicodedata.normalize("NFD", right)
        parts = _edit_distance(left_parts, right_parts, 3 * typo_limit)
        if size == 2 and parts > 1:
            return 0
        spelling = (spelling + 1 - parts / max(len(left_parts), len(right_parts))) / 2
    overlap = 2 * common / (size + len(right))
    return (spelling + overlap) / 2


def _scored_typo_candidates(sections, field_label):
    heading, _, leaf = field_label.rpartition(" > ")
    selectors = [(heading, leaf)]
    if not heading:
        # The model can return "section title field name" as one label. Try
        # the word boundaries against actual heading/field pairs in this draft.
        for boundary in re.finditer(r"\s+", leaf):
            selectors.append((leaf[:boundary.start()], leaf[boundary.end():]))
    # Real forms repeat headings and field names across many rows.
    similarity = cache(_label_similarity)
    ranked = []
    for section in sections:
        actual_heading, _, actual_leaf = section.field_label.rpartition(" > ")
        best = 0
        for qualifier, field in selectors:
            field_score = similarity(field, actual_leaf)
            if not field_score:
                continue
            heading_score = 1
            if qualifier and not matches_short_field_label(section.field_label, compact_field_label(qualifier + actual_leaf)):
                heading_score = max(similarity(qualifier, part) for part in actual_heading.split(" > "))
            best = max(best, field_score * heading_score)
        if best:
            ranked.append(((-best, section.position, section.id), section))
    return [(-rank[0], section) for rank, section in sorted(ranked, key=lambda item: item[0])]


def _retain_lexical_matches(semantic, lexical, *, exact_only=False):
    """Keep explicit label matches selectable even when cosine ranks them low."""
    lexical_ids = {section.id for section in lexical}
    choices = [section for section in semantic if not exact_only or section.id in lexical_ids]
    shown = {section.id for section in choices}
    return choices + [section for section in lexical if section.id not in shown]


def _hybrid_candidates(draft_id, eligible, field_label, short_matches):
    short_ids = {section.id for section in short_matches}
    scored = [(1.0, section) for section in short_matches]
    scored.extend((score, section) for score, section in _scored_typo_candidates(eligible, field_label)
                  if section.id not in short_ids)
    if lexical_confident([score for score, _ in scored]):
        return [section for _, section in scored]

    semantic = semantic_candidates(draft_id, eligible, field_label)
    if semantic is None:
        # A model failure must not erase the existing user-confirmed spelling suggestions.
        return [section for _, section in scored]
    return _retain_lexical_matches(semantic, short_matches)


def matching_sections(db, draft, arguments, context, *, suggest_typos=False):
    query = select(DraftSection).where(DraftSection.draft_id == draft.id)
    if arguments.section_id is not None:
        query = query.where(DraftSection.id == arguments.section_id)
    stored = list(db.scalars(query.order_by(DraftSection.position, DraftSection.id)))
    if arguments.field_label:
        resolve_source_headings(db, draft, context, stored)
    wanted = compact_field_label(arguments.field_label)
    def matches_label(section):
        return not wanted or matches_exact_field_label(section.field_label, wanted)

    eligible = stored
    sections = [s for s in stored if matches_label(s)]
    if (wanted and all(s.field_key.startswith(("hwpx_inline:", "hwp_date:", "pdf_date:", "hancom_guide:")) for s in sections)
            or arguments.section_id and not sections):
        known = {s.id for s in stored}
        discovered = [s for s in template_inline_sections(db, draft, context, wanted)
                      if s.id not in known and (not arguments.section_id or arguments.section_id == s.id)]
        eligible = [*stored, *discovered]
        sections.extend(s for s in discovered if matches_label(s))
        if wanted and not sections:
            sections = [s for s in eligible if matches_short_field_label(s.field_label, wanted)]
            if suggest_typos and arguments.section_id is None and not arguments.text:
                return _hybrid_candidates(draft.id, eligible, arguments.field_label, sections)
        sections.sort(key=lambda s: (s.position, s.id))
    if suggest_typos and wanted and len(sections) > 1 and arguments.section_id is None and not arguments.text:
        # Exact duplicates are undecided, but their explicit choices (including “all”) stay intact.
        semantic = semantic_candidates(draft.id, eligible, arguments.field_label)
        return _retain_lexical_matches(semantic or [], sections, exact_only=True)
    return [s for s in sections if not arguments.text or arguments.text in s.content
            or (not wanted and arguments.text in s.field_label)]


def get_draft(context: AgentContext, arguments: GetDraftInput, *, session_factory=None):
    factory = session_factory or get_session_factory()
    with factory() as db:
        if arguments.draft_id is not None:
            draft = scoped_draft(db, context, arguments.draft_id)
        else:
            query = select(Draft).join(Preparation, Preparation.id == Draft.preparation_id).where(
                Draft.owner_id == context.user_id,
                Preparation.owner_id == context.user_id,
                Preparation.announcement_id == context.announcement_id,
                Preparation.status != "archived",
            )
            if arguments.draft_title:
                query = query.where(*(Draft.title.icontains(word, autoescape=True)
                                      for word in arguments.draft_title.split()))
            if arguments.latest_created:
                sent_at = select(AgentConversationMessage.created_at).where(
                    AgentConversationMessage.conversation_id == context.conversation_id,
                    AgentConversationMessage.client_message_id == context.request_id,
                    AgentConversationMessage.role == "user",
                ).scalar_subquery()
                query = query.where(Draft.created_at <= func.coalesce(sent_at, func.now()))
                drafts = list(db.scalars(query.order_by(Draft.created_at.desc(), Draft.id).limit(1)))
            else:
                drafts = list(db.scalars(query.order_by(Draft.updated_at.desc(), Draft.id).limit(21)))
            if not drafts:
                raise ToolFailure("not_found", "현재 공고에서 조회할 초안을 찾지 못했습니다. 초안을 먼저 생성해 주세요.")
            if len(drafts) != 1:
                return ToolResult(status="needs_input", data={
                    "drafts": [{"draft_id": str(d.id), "title": d.title[:500],
                                "revision": d.revision, "status": d.status} for d in drafts[:20]],
                    "has_more": len(drafts) > 20,
                }, missing_information=["수정할 초안을 제목으로 지정해 주세요."])
            draft = drafts[0]

        sections = matching_sections(db, draft, arguments, context, suggest_typos=arguments._suggest_typos)
        if not sections:
            return ToolResult(status="needs_input", data={"draft_id": str(draft.id), "revision": draft.revision,
                                                         "title": draft.title[:500]},
                              missing_information=["해당 항목이나 문구를 찾지 못했습니다. 수정할 항목명 또는 원문을 확인해 주세요."])

        entries = []
        for section in sections[:20]:
            detailed = len(sections) == 1
            first = section.content.find(arguments.text) if arguments.text else 0
            start = max(0, first - 500) if detailed else 0
            limit = 8000 if detailed else 160
            end = min(len(section.content), start + limit)
            entry = {"section_id": str(section.id), "field_key": section.field_key,
                     "field_label": section.field_label[:300], "revision": section.revision,
                     "position": section.position, "status": section.status,
                     "content": section.content[start:end], "content_start_offset": start,
                     "content_truncated": start != 0 or end != len(section.content)}
            if detailed and arguments.text:
                matches = []
                offset = section.content.find(arguments.text)
                while offset >= 0 and len(matches) < 20:
                    matches.append({"start_offset": offset,
                                    "context": section.content[max(0, offset - 80):offset + len(arguments.text) + 80][:300]})
                    offset = section.content.find(arguments.text, offset + 1)
                entry["matches"] = matches
                entry["has_more_matches"] = offset >= 0
            entries.append(entry)
        result = ToolResult(status="success", data={
            "draft_id": str(draft.id), "title": draft.title[:500], "revision": draft.revision,
            "status": draft.status, "editable": draft.status in ("editing", "review"),
            "sections": entries, "matched_sections": len(sections), "has_more_sections": len(sections) > 20,
        })
        # The registry rejects oversized JSON rather than truncating it. Reduce
        # previews while keeping canonical IDs and absolute offsets usable.
        while len(result.model_dump_json()) > 20000:
            if len(entries) > 1:
                entries.pop()
                result.data["has_more_sections"] = True
            else:
                entry = entries[0]
                if len(entry.get("matches", [])) > 1:
                    entry["matches"].pop()
                    entry["has_more_matches"] = True
                else:
                    entry["content"] = entry["content"][:len(entry["content"]) // 2]
                    entry["content_truncated"] = True
        return result


def snapshot(draft, sections):
    return {"draft_id": str(draft.id), "title": draft.title, "status": draft.status,
            "revision": draft.revision, "sections": [
                {"section_id": str(s.id), "field_key": s.field_key,
                 "field_label": s.field_label, "position": s.position,
                 "content": s.content, "status": s.status, "revision": s.revision,
                 "writing_rules": s.writing_rules, "missing_information": s.missing_information}
                for s in sections]}


def edit_draft(context: AgentContext, arguments: EditDraftInput | SelectedDraftFields | DraftFieldValues, *, session_factory=None, rewrite=None):
    factory = session_factory or get_session_factory()
    fingerprint = hashlib.sha256(arguments.model_dump_json().encode()).hexdigest()
    # Do not hold a DB transaction or row lock while waiting for model inference.
    with factory() as db:
        draft = scoped_draft(db, context, arguments.draft_id)
        revisions = select(DraftRevision).where(DraftRevision.draft_id == draft.id)
        if arguments._single_edit_per_request:
            applied = db.scalar(revisions.where(
                DraftRevision.snapshot["edit"]["request_id"].astext == str(context.request_id),
            ).order_by(DraftRevision.revision.desc()).limit(1))
            if applied:
                return ToolResult.model_validate(applied.snapshot["edit"]["result"])
        previous = db.scalar(revisions.where(
            DraftRevision.revision == arguments.expected_revision + 1,
        ))
        if previous:
            metadata = previous.snapshot.get("edit", {})
            if (metadata.get("request_id") == str(context.request_id)
                    and metadata.get("input_hash") == fingerprint):
                return ToolResult.model_validate(metadata["result"])
        if draft.revision != arguments.expected_revision:
            raise ToolFailure("revision_conflict", "초안이 변경되었습니다. 최신 버전을 확인한 뒤 다시 요청해주세요.")
        if draft.status not in ("editing", "review"):
            raise ToolFailure("permission_denied", "승인 또는 내보내기가 완료된 초안은 편집 상태로 전환한 뒤 수정해주세요.")
        if isinstance(arguments, (SelectedDraftFields, DraftFieldValues)):
            values = (arguments.values if isinstance(arguments, DraftFieldValues)
                      else dict.fromkeys(arguments.section_ids, arguments.replacement))
            selected = list(db.scalars(select(DraftSection).where(
                DraftSection.draft_id == draft.id, DraftSection.id.in_(list(values)))))
            missing_ids = values.keys() - {s.id for s in selected}
            if missing_ids:
                selected.extend(s for s in template_inline_sections(db, draft, context) if s.id in missing_ids)
            changes = {}
            found = set()
            for item in selected:
                found.add(item.id)
                replacement = values[item.id]
                limit = item.writing_rules.get("max_characters")
                if isinstance(limit, int) and len(replacement) > limit:
                    return ToolResult(status="needs_input", missing_information=[
                        f"‘{item.field_label}’ 항목에 {limit}자까지 입력할 수 있습니다."])
                if item.content != replacement or item.status != "user_edited":
                    changes[item.id] = (item.content, item.revision, replacement)
            if found != values.keys():
                raise ToolFailure("revision_conflict", "선택한 항목이 변경되었습니다. 다시 요청해 주세요.")
        else:
            section = db.scalar(select(DraftSection).where(
                DraftSection.id == arguments.target.section_id, DraftSection.draft_id == draft.id))
            if section is None:
                section = next((s for s in template_inline_sections(db, draft, context)
                                if s.id == arguments.target.section_id), None)
                if section is None:
                    raise ToolFailure("not_found", "이 초안에서 수정할 항목을 찾지 못했습니다.")
            if arguments.action == "set_value":
                offset = 0 if section.content == arguments.target.original_text else None
            else:
                offset = resolve_offset(section.content, arguments.target)
            if offset is None:
                return ToolResult(status="needs_input", missing_information=[
                    "대상 문구가 없거나 여러 곳에 있습니다. 최신 항목에서 수정할 문구와 정확한 위치를 선택해주세요."],
                    data={"draft_id": str(draft.id), "revision": draft.revision,
                          "section_id": str(section.id)})
            original_content = section.content
            section_revision = section.revision
            if section in db:
                db.expunge(section)

    if isinstance(arguments, (SelectedDraftFields, DraftFieldValues)):
        return commit_edits(factory, context, arguments, fingerprint, changes, {"changed_count": len(changes)})
    if arguments.action == "rewrite":
        replacement = (rewrite or rewrite_text)(arguments, section)
        if isinstance(replacement, ToolResult):
            return replacement
        if not isinstance(replacement, str) or not replacement.strip() or len(replacement) > 8000:
            raise ToolFailure("unavailable", "유효한 수정안을 생성하지 못했습니다.")
    else:
        replacement = arguments.replacement if arguments.action != "delete" else ""
    old = arguments.target.original_text
    inserted = old + replacement if arguments.action == "insert_after" else replacement
    new_content = original_content[:offset] + inserted + original_content[offset + len(old):]
    limit = section.writing_rules.get("max_characters")
    if isinstance(limit, int) and limit > 0 and len(new_content) > limit:
        return ToolResult(status="needs_input", missing_information=[
            f"수정 결과가 항목의 {limit}자 제한을 초과합니다. 내용을 줄여주세요."])
    if new_content == original_content and (arguments.action != "set_value" or section.status == "user_edited"):
        return ToolResult(status="success", data={"operation": "edit_draft", "changed": False,
            "draft_id": str(arguments.draft_id), "revision": arguments.expected_revision})

    return commit_edits(factory, context, arguments, fingerprint,
                        {section.id: (original_content, section_revision, new_content)},
                        {"changes": [{"section_id": str(section.id), "action": arguments.action,
                                      "before": old, "after": inserted}]})


def commit_edits(factory, context, arguments, fingerprint, changes, details):
    if not changes:
        return ToolResult(status="success", data={"operation": "edit_draft", "changed": False,
            "draft_id": str(arguments.draft_id), "revision": arguments.expected_revision, **details})
    with factory() as db, db.begin():
        draft = scoped_draft(db, context, arguments.draft_id)
        # CAS protects against concurrent writers, even if they do not use row locks.
        changed = db.execute(update(Draft).where(
            Draft.id == draft.id, Draft.revision == arguments.expected_revision,
            Draft.status.in_(("editing", "review")),
        ).values(revision=arguments.expected_revision + 1, status="editing", updated_at=func.now())
            .execution_options(synchronize_session=False))
        if changed.rowcount != 1:
            raise ToolFailure("revision_conflict", "편집 중 초안이 변경되었습니다. 최신 버전으로 다시 요청해주세요.")
        sections = list(db.scalars(select(DraftSection).where(
            DraftSection.draft_id == draft.id).order_by(DraftSection.position, DraftSection.id).with_for_update()))
        before = snapshot(draft, sections)
        missing_ids = changes.keys() - {s.id for s in sections}
        if missing_ids:
            added = [s for s in template_inline_sections(db, draft, context) if s.id in missing_ids]
            db.add_all(added)
            sections.extend(added)
        affected = [s for s in sections if s.id in changes]
        if len(affected) != len(changes) or any((s.content, s.revision) != changes[s.id][:2] for s in affected):
            raise ToolFailure("revision_conflict", "편집 중 항목이 변경되었습니다. 최신 내용을 확인해주세요.")
        old_snapshot = db.scalar(select(DraftRevision).where(
            DraftRevision.draft_id == draft.id, DraftRevision.revision == arguments.expected_revision))
        if old_snapshot is None:
            db.add(DraftRevision(id=uuid4(), draft_id=draft.id, revision=arguments.expected_revision,
                                edited_by=context.user_id, snapshot=before))
        for current in affected:
            current.content = changes[current.id][2]
            current.revision += 1
            current.status = "user_edited"
            current.updated_at = func.now()
        if draft.output_document_id is not None:
            db.execute(update(DocumentVersion).where(
                DocumentVersion.document_id == draft.output_document_id,
                DocumentVersion.is_current.is_(True),
            ).values(is_current=False))
        db.refresh(draft)
        result = ToolResult(status="success", data={
            "operation": "edit_draft", "changed": True, "draft_id": str(draft.id),
            "previous_revision": arguments.expected_revision, "revision": draft.revision,
            **details,
        })
        if len(result.model_dump_json()) > 20000:
            raise ToolFailure("result_too_large", "수정 결과가 너무 큽니다. 더 짧은 문구를 선택해주세요.")
        after = snapshot(draft, sections)
        after["edit"] = {"request_id": str(context.request_id), "input_hash": fingerprint,
                         "result": result.model_dump(mode="json")}
        db.add(DraftRevision(id=uuid4(), draft_id=draft.id, revision=draft.revision,
                            edited_by=context.user_id, snapshot=after))
    return result
