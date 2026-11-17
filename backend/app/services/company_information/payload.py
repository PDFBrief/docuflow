"""Build storage-ready company-information records; never writes to a database."""

import hashlib
import json
import math
import re
import uuid
import unicodedata


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def stable_id(kind, value):
    return str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            kind + ":" + json.dumps(value, sort_keys=True, ensure_ascii=False),
        )
    )


def valid_embedding(result, expected):
    vector = result.get("embedding")
    if (
        not isinstance(vector, list)
        or not vector
        or len(vector) > 16000
        or type(result.get("dimensions")) is not int
        or result["dimensions"] != len(vector)
        or not isinstance(result.get("model"), str)
        or not result["model"]
        or any(type(x) not in (int, float) or not math.isfinite(x) for x in vector)
        or not any(vector)
    ):
        raise ValueError("Invalid company-information embedding.")
    if expected and (result["model"], len(vector)) != (
        expected["model"],
        expected["dimensions"],
    ):
        raise ValueError(
            "Company-information embedding model/dimensions differ from retrieval model."
        )


def build_payload(sections, corpus, reports, embed, *, expected=None):
    """Only reviewed, cited, successfully embedded units become searchable A data."""
    canonical = {(str(r["owner_id"]), str(r["paragraph_id"])): r for r in corpus}
    documents, units, evidence, reviews, seen = {}, [], {}, [], set()
    for section in sections:
        owner = str(section["owner_id"])
        announcement_ids = sorted(
            {
                str(d["announcement_id"])
                for d in reports
                if d.get("announcement_id")
                and (
                    str(d.get("document_id"))
                    in {
                        str(r["document_id"])
                        for r in corpus
                        if str(r["owner_id"]) == owner
                    }
                    or any(
                        str(row["owner_id"]) == owner
                        for row in d.get("paragraph_matches", [])
                    )
                )
            }
        )
        scope_versions = sorted(
            {str(r["version_id"]) for r in corpus if str(r["owner_id"]) == owner}
        )
        document_id = stable_id(
            "company-information", [owner, announcement_ids, scope_versions]
        )
        for claim in section.get("accepted", []):
            refs = []
            try:
                checks = claim.get("checks", {})
                if any(
                    checks.get(key) is not True
                    for key in (
                        "supported",
                        "kind_preserved",
                        "topic_relevant",
                        "subject_explicit",
                        "exact_quotes_verified",
                    )
                ):
                    raise ValueError("Claim lacks a passing source review.")
                if not claim["text"].strip() or not claim["evidence_ids"]:
                    raise ValueError("Empty body or citations.")
                source_ids = []
                for pid in dict.fromkeys(claim["evidence_ids"]):
                    source = canonical.get((owner, str(pid)))
                    if source is None:
                        raise ValueError(
                            "Unknown source, wrong owner, or source absent from corpus snapshot."
                        )
                    sid = stable_id(
                        "company-information-source",
                        [owner, source["version_id"], str(pid)],
                    )
                    refs.append(
                        {
                            "id": sid,
                            "owner_id": owner,
                            "document_id": str(source["document_id"]),
                            "version_id": str(source["version_id"]),
                            "paragraph_id": str(pid),
                            "document_name": source["name"],
                            "page_number": source["page_number"],
                            "paragraph_index": source["paragraph_index"],
                            "text": source["content"],
                            "context": source["embedding_text"],
                            "source_start": 0,
                            "source_end": len(source["content"]),
                            "context_hash": digest(source["embedding_text"]),
                        }
                    )
                    source_ids.append(sid)
                text = section["title"].strip() + "\n" + claim["text"].strip()
                normalized_body = " ".join(
                    unicodedata.normalize("NFKC", claim["text"]).split()
                )
                unit_id = stable_id(
                    "company-information-unit-v2", [document_id, normalized_body]
                )
                if unit_id in seen:
                    existing = next(u for u in units if u["id"] == unit_id)
                    existing["related_topics"] = sorted(
                        set(existing["related_topics"] + [section["title"]])
                    )
                    existing["source_ids"] = sorted(
                        set(existing["source_ids"] + source_ids)
                    )
                    evidence.update({r["id"]: r for r in refs})
                    continue
                print(
                    f'[A 검색 단위 임베딩] 사용자 {owner} / 항목 {section["title"]}',
                    flush=True,
                )
                vector = embed(text)
                valid_embedding(vector, expected)
                if expected is None:
                    expected = {
                        "model": vector["model"],
                        "dimensions": vector["dimensions"],
                    }
                unit = {
                    "id": unit_id,
                    "document_id": document_id,
                    "owner_id": owner,
                    "announcement_ids": announcement_ids,
                    "topic": section["title"],
                    "related_topics": [section["title"]],
                    "body": claim["text"],
                    "status": "model_review_passed",
                    "source_ids": source_ids,
                    "context_policy": "Preserve subject/time/units/actual-versus-plan in body and linked original context.",
                    "verification": {
                        "source_review": checks,
                        "real_world_verified": False,
                    },
                    "embedding_text": text,
                    "input_hash": digest(text),
                    "embedding_model": vector["model"],
                    "dimensions": vector["dimensions"],
                    "embedding": vector["embedding"],
                }
                units.append(unit)
                seen.add(unit_id)
                evidence.update({r["id"]: r for r in refs})
                documents.setdefault(
                    document_id,
                    {
                        "id": document_id,
                        "owner_id": owner,
                        "announcement_ids": announcement_ids,
                        "source_version_ids": scope_versions,
                        "unit_ids": [],
                    },
                )["unit_ids"].append(unit_id)
            except Exception as error:
                reviews.append(
                    {
                        "reason": "information_unit_not_exported",
                        "owner_id": owner,
                        "topic": section["title"],
                        "claim": claim,
                        "error": str(error),
                    }
                )
    for document in documents.values():
        owned = [u for u in units if u["document_id"] == document["id"]]
        document["content_hash"] = digest(
            json.dumps(owned, sort_keys=True, ensure_ascii=False)
        )
        document["version_id"] = stable_id(
            "company-information-version", [document["id"], document["content_hash"]]
        )
        for unit in owned:
            unit["version_id"] = document["version_id"]
    return (
        {
            "schema_version": "company-information-v1",
            "documents": list(documents.values()),
            "units": units,
        },
        evidence,
        reviews,
    )


SENTENCE_END = re.compile(r"(?:다\.|[.!?])(?=\s|$)|\n\s*\n")
SPAN_LIMIT = 600
SPAN_LINES = 3   # prose wraps over a few lines; more lines without a sentence end is a table


def evidence_spans(content, quote, limit=SPAN_LIMIT):
    """Exact (start, end) ranges of `content` that carry a cited line.

    The model cites one extracted line; PDF lines wrap mid-sentence, so the range is
    widened to the surrounding sentence. A table row keeps its table's first row so
    the values stay readable. Nothing is rewritten: every range is original text.
    Returns None when the quote cannot be located (the whole paragraph is kept).
    """
    quote = (quote or "").strip()
    start = content.find(quote) if quote else -1
    if start < 0:
        return None
    end = start + len(quote)
    line_start = content.rfind("\n", 0, start) + 1
    line_end = content.find("\n", end)
    line_end = len(content) if line_end < 0 else line_end
    if "|" in content[line_start:line_end]:
        # First line of the contiguous table block that contains this row.
        header_start = line_start
        while header_start > 0:
            previous = content.rfind("\n", 0, header_start - 1) + 1
            if "|" not in content[previous:header_start - 1]:
                break
            header_start = previous
        header_end = content.find("\n", header_start)
        header_end = len(content) if header_end < 0 else header_end
        if header_start < line_start:
            return [(header_start, header_end), (line_start, line_end)]
        return [(line_start, line_end)]
    stops = [m.end() for m in SENTENCE_END.finditer(content)]
    left = max([e for e in stops if e <= start], default=0)
    right = min([e for e in stops if e >= end], default=len(content))
    if right - left > limit or content.count("\n", left, right) >= SPAN_LINES:
        # No sentence end nearby: a table or list flattened into lines. Keep the line.
        left, right = line_start, line_end
    while left < right and content[left].isspace():
        left += 1
    while right > left and content[right - 1].isspace():
        right -= 1
    return [(left, right)]


def span_text(content, spans):
    return "\n".join(content[s:e] for s, e in spans)


def span_embedding_text(content, context, spans):
    """Vector input of a unit: the whole paragraph's input, or the cited ranges."""
    if spans is None:
        return context if content in context else content + "\n" + context
    return span_text(content, spans)


def _merge_span_groups(groups):
    """Join cited ranges that overlap or touch (only whitespace between them)."""
    merged = []
    for group in sorted(groups, key=lambda g: g["spans"][0][0]):
        if merged:
            last = merged[-1]
            gap = group["content"][last["spans"][-1][1]:group["spans"][0][0]]
            if group["spans"][0][0] <= last["spans"][-1][1] or not gap.strip():
                ranges = sorted(set(last["spans"]) | set(group["spans"]))
                joined = [ranges[0]]
                for s, e in ranges[1:]:
                    ps, pe = joined[-1]
                    between = group["content"][pe:s]
                    if s <= pe or not between.strip():
                        joined[-1] = (ps, max(pe, e))
                    else:
                        joined.append((s, e))
                last["spans"] = joined
                last["links"] += [l for l in group["links"] if l not in last["links"]]
                last["titles"] |= group["titles"]
                continue
        merged.append({**group, "links": list(group["links"]), "titles": set(group["titles"])})
    return merged


def build_source_payload(sections, corpus, reports, embed, *, expected=None):
    """Select canonical original text; AI headings are metadata, never source facts.

    A hit carrying the cited line (`relevance_review.answer_quote`) is stored as the
    exact sentence(s)/table row around that line, so A holds only notice-relevant
    text. Without a locatable quote the whole original paragraph is kept.
    """
    documents, units, evidence, reviews = {}, [], {}, []
    pending = {}
    for section in sections:
        owner = str(section["owner_id"])
        owned_documents = {str(r["document_id"]) for r in corpus if str(r["owner_id"]) == owner}
        announcements = sorted(
            {
                str(d["announcement_id"])
                for d in reports
                if d.get("announcement_id")
                and (
                    str(d.get("document_id")) in owned_documents
                    or any(str(r["owner_id"]) == owner for r in d.get("paragraph_matches", []))
                )
            }
        )
        versions = sorted({str(r["version_id"]) for r in corpus if str(r["owner_id"]) == owner})
        did = stable_id("source-company-information", [owner, announcements, versions])
        for hit in section.get("source_hits", []):
            try:
                decision = hit.get("relevance_review", {})
                if decision.get("relevance") not in ("direct", "partial"):
                    raise ValueError("Source lacks a relevance selection.")
                matches = [
                    r
                    for r in corpus
                    if str(r["owner_id"]) == owner
                    and str(r["paragraph_id"]) == str(hit["paragraph_id"])
                    and r["model_name"] == hit["model_name"]
                    and r["dimensions"] == hit["dimensions"]
                ]
                if len(matches) != 1:
                    raise ValueError("Source not uniquely resolved within owner/model scope.")
                source = matches[0]
                if not source["content"].strip():
                    raise ValueError("Empty source paragraph.")
                link = {
                    "topic": section["title"],
                    "requirement": section["requirement"],
                    "relevance_review": decision,
                    "verification_status": "verified",
                }
                spans = evidence_spans(source["content"], decision.get("answer_quote"))
                if spans and span_text(source["content"], spans) == source["content"].strip():
                    spans = None  # the citation is the whole paragraph: keep it and its vector
                entry = pending.setdefault((owner, str(source["paragraph_id"])), {
                    "owner": owner, "source": source, "did": did,
                    "announcements": announcements, "versions": versions, "groups": []})
                entry["groups"].append({"content": source["content"], "links": [link], "titles": {section["title"]},
                                        "spans": spans or [(0, len(source["content"]))], "whole": spans is None})
            except Exception as error:
                reviews.append(
                    {
                        "reason": "source_unit_not_exported",
                        "owner_id": owner,
                        "topic": section["title"],
                        "paragraph_id": str(hit.get("paragraph_id")),
                        "error": str(error),
                    }
                )
    for (owner, pid), entry in pending.items():
        source, did = entry["source"], entry["did"]
        groups = entry["groups"]
        if any(g["whole"] for g in groups):
            # One citation without a locatable line keeps the whole paragraph once.
            whole = {**groups[0], "spans": [(0, len(source["content"]))], "whole": True,
                     "links": [], "titles": set()}
            for g in groups:
                whole["links"] += [l for l in g["links"] if l not in whole["links"]]
                whole["titles"] |= g["titles"]
            groups = [whole]
        else:
            groups = _merge_span_groups(groups)
        for group in groups:
            try:
                spans = None if group["whole"] else group["spans"]
                context = source["embedding_text"]
                stored = {"model": source["model_name"], "dimensions": source["dimensions"],
                          "embedding": source["vector"]}
                embedding_text = span_embedding_text(source["content"], context, spans)
                if embedding_text == source["embedding_text"]:
                    result, reused = stored, True
                else:
                    try:
                        result, reused = embed(embedding_text), False
                        valid_embedding(result, expected)
                    except Exception:
                        if spans is None:
                            raise
                        # No embedding available (e.g. a failed run): keep the verified
                        # original paragraph with its stored vector instead of losing it.
                        spans = None
                        embedding_text = span_embedding_text(source["content"], context, None)
                        result, reused = stored, embedding_text == source["embedding_text"]
                        if not reused:
                            raise
                valid_embedding(result, expected)
                body = source["content"] if spans is None else span_text(source["content"], spans)
                span_key = None if spans is None else [list(s) for s in spans]
                sid = stable_id("company-information-source",
                                [owner, source["version_id"], pid] + ([] if spans is None else [span_key]))
                uid = stable_id("source-company-information-unit", [did, sid])
                ref = {
                    "id": sid,
                    "owner_id": owner,
                    "document_id": str(source["document_id"]),
                    "version_id": str(source["version_id"]),
                    "paragraph_id": pid,
                    "document_name": source["name"],
                    "page_number": source["page_number"],
                    "paragraph_index": source["paragraph_index"],
                    "text": body,
                    "context": context,
                    "source_start": 0 if spans is None else spans[0][0],
                    "source_end": len(body) if spans is None else spans[-1][1],
                    "context_hash": digest(context),
                }
                if spans is not None:
                    ref["source_spans"] = span_key
                titles = sorted(group["titles"])
                unit = {
                    "id": uid,
                    "document_id": did,
                    "owner_id": owner,
                    "announcement_ids": entry["announcements"],
                    "topic": titles[0],
                    "related_topics": titles,
                    "requirement_links": group["links"],
                    "body": body,
                    "context": context,
                    "status": "source_relevance_selected",
                    "source_ids": [sid],
                    "verification": {
                        "verbatim_source": True,
                        "relevance_is_model_judgment": True,
                        "real_world_verified": False,
                    },
                    "embedding_text": embedding_text,
                    "input_hash": digest(embedding_text),
                    "embedding_model": result["model"],
                    "dimensions": result["dimensions"],
                    "embedding": result["embedding"],
                    "embedding_reused": reused,
                }
                units.append(unit)
                evidence[sid] = ref
                documents.setdefault(
                    did,
                    {
                        "id": did,
                        "owner_id": owner,
                        "announcement_ids": entry["announcements"],
                        "source_version_ids": entry["versions"],
                        "unit_ids": [],
                    },
                )["unit_ids"].append(uid)
            except Exception as error:
                reviews.append(
                    {
                        "reason": "source_unit_not_exported",
                        "owner_id": owner,
                        "topic": sorted(group["titles"])[0] if group["titles"] else "",
                        "paragraph_id": pid,
                        "error": str(error),
                    }
                )
    for document in documents.values():
        owned = [u for u in units if u["document_id"] == document["id"]]
        document["content_hash"] = digest(
            json.dumps(owned, ensure_ascii=False, sort_keys=True)
        )
        document["version_id"] = stable_id(
            "company-information-version", [document["id"], document["content_hash"]]
        )
        for unit in owned:
            unit["version_id"] = document["version_id"]
    return (
        {
            "schema_version": "source-company-information-v1",
            "mode": "outline_guided_original_sources",
            "documents": list(documents.values()),
            "units": units,
        },
        evidence,
        reviews,
    )


def is_statement(unit_or_links):
    links = unit_or_links.get("requirement_links", []) if isinstance(unit_or_links, dict) else unit_or_links
    return any(isinstance(link, dict) and link.get("unit_kind") == "statement" for link in links or [])


def build_statement_units(sections, payload, evidence, embed, *, expected=None):
    """Searchable units for statements the critic agent accepted.

    A statement unit's sources are the evidence units of the same A that hold the cited
    sentences; it never cites anything outside them. Returns review items for
    statements that could not be stored (missing evidence unit, no embedding).
    """
    reviews = []
    evidence_units = [u for u in payload["units"] if not is_statement(u)]
    for section in sections:
        statements = section.get("statements") or []
        if not statements:
            continue
        parts = {p["part"]: p for p in (section.get("coverage") or {}).get("parts", [])}
        sentences, source_ids = [], []
        try:
            for statement in statements:
                sids = []
                for name in statement["parts"]:
                    part = parts.get(name)
                    unit = next((u for u in evidence_units if part
                                 and evidence[u["source_ids"][0]]["paragraph_id"] == str(part["source_id"])
                                 and part["quote"].strip() in evidence[u["source_ids"][0]]["text"]), None)
                    if unit is None:
                        raise ValueError("Statement cites evidence that was not stored.")
                    sids.append(unit["source_ids"][0])
                sentences.append({"text": statement["text"], "source_ids": sids})
                source_ids += [sid for sid in sids if sid not in source_ids]
            body = " ".join(s["text"].strip() for s in sentences)
            first = next(u for u in evidence_units if u["source_ids"][0] == source_ids[0])
            result = embed(body)
            valid_embedding(result, expected)
            link = {"topic": section["title"], "requirement": section["requirement"], "verification_status": "verified",
                    "unit_kind": "statement", "sentences": sentences,
                    "critic": (section.get("coverage") or {}).get("critic_review")}
            unit = {
                "id": stable_id("company-information-statement", [first["document_id"], section["title"], body]),
                "document_id": first["document_id"],
                "owner_id": first["owner_id"],
                "announcement_ids": first["announcement_ids"],
                "topic": section["title"],
                "related_topics": [section["title"]],
                "requirement_links": [link],
                "body": body,
                "context": "\n".join(evidence[sid]["text"] for sid in source_ids),
                "status": "critic_passed",
                "kind": "statement",
                "source_ids": source_ids,
                "verification": {"verbatim_source": False, "critic_passed": True, "real_world_verified": False},
                "embedding_text": body,
                "input_hash": digest(body),
                "embedding_model": result["model"],
                "dimensions": result["dimensions"],
                "embedding": result["embedding"],
                "embedding_reused": False,
                "version_id": first.get("version_id"),
            }
            payload["units"].append(unit)
            document = next((d for d in payload["documents"] if d["id"] == unit["document_id"]), None)
            if document is not None:
                document["unit_ids"].append(unit["id"])
        except Exception as error:
            reviews.append({"reason": "statement_not_exported", "topic": section.get("title"), "error": str(error)})
    return reviews


def export_payload(output, payload, evidence, reviews, *, state, preview=False):
    # A running/failed chain must never advertise a finished searchable result.
    ready = bool(payload["units"]) and state in (
        "completed",
        "completed_with_review_items",
    )
    assessment = payload.get("selection_validation")
    if assessment and any(
        r["status"] in ("invalid_requirement", "validation_incomplete")
        for r in assessment["requirements"]
    ):
        ready = False
    status = (
        ("ready_with_review_items" if reviews else "ready")
        if ready
        else ("building" if state == "running" else "not_ready")
    )
    if payload.get('generation_failure'):
        status='failed'
    if ready and assessment and not assessment["ready_for_draft"]:
        status = "partial_information"
    payload = {
        **payload,
        "status": status,
        "ready_for_search": ready,
        "primary_output": "company_information.json",
        "preview_generated": preview,
        "unit_count": len(payload["units"]),
        "review_count": len(reviews),
        "ready_for_draft": bool(assessment and ready and assessment["ready_for_draft"]),
    }
    for name, value in [
        ("company_information.json", payload),
        ("evidence.json", {"sources": evidence}),
        ("review_needed.json", {"items": reviews}),
    ]:
        (output / name).write_text(
            json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    if preview:
        lines = [
            "# 회사정보 A — 저장 데이터 미리보기",
            f'상태: {status} / 검색 단위: {len(payload["units"])}',
        ]
        if payload.get('incomplete'):
            lines += ['\n> '+payload['warning']]
        if assessment:
            lines += [
                "정보 충족 검증: "
                + (
                    "검사한 요구사항 충족"
                    if payload["ready_for_draft"]
                    else "부족·미완료 항목 있음"
                )
            ]
            for record in assessment["requirements"]:
                lines += [
                    "- " + record["requirement"]["title"] + ": " + record["status"]
                ]
        for unit in payload["units"]:
            if payload.get("mode") == "outline_guided_original_sources":
                ref = evidence[unit["source_ids"][0]]
                lines += [
                    "\n## "
                    + ref["document_name"]
                    + " — "
                    + str(ref["page_number"])
                    + "쪽",
                    "연결된 개요 항목: " + ", ".join(unit["related_topics"]),
                    "출처 단락: " + ref["paragraph_id"],
                    unit["body"],
                ]
                if payload.get('incomplete'):
                    lines += ['검증 상태: '+('검증된 근거' if any(link.get('verification_status')=='verified' for link in unit.get('requirement_links',[])) else '미검증 후보')]
                if unit["context"] != unit["body"]:
                    lines += ["문맥 원문:", unit["context"]]
            else:
                lines += ["\n## " + unit["topic"], unit["body"]]
        seen={ref.get('paragraph_id') for ref in evidence.values()}
        for ref in payload.get('unfinished_sources',[]):
            if ref['paragraph_id'] not in seen:
                lines += ['\n## 미검증 후보 — '+ref['document_name'],ref['text']]
        if not payload["units"]:
            lines += [
                "검색 가능한 정보 단위가 없습니다. review_needed.json을 확인하세요."
            ]
        (output / "company_information.md").write_text(
            "\n\n".join(lines) + "\n", encoding="utf-8"
        )
    return payload
