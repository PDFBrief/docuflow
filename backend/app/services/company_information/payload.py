"""Build storage-ready company-information records; never writes to a database."""

import hashlib
import json
import math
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


def build_source_payload(sections, corpus, reports, embed, *, expected=None, allow_candidates=False):
    """Select canonical original paragraphs; AI headings are metadata, never source facts."""
    documents, units, evidence, reviews, by_id = {}, [], {}, [], {}
    for section in sections:
        owner = str(section["owner_id"])
        announcements = sorted(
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
                        str(r["owner_id"]) == owner
                        for r in d.get("paragraph_matches", [])
                    )
                )
            }
        )
        versions = sorted(
            {str(r["version_id"]) for r in corpus if str(r["owner_id"]) == owner}
        )
        did = stable_id("source-company-information", [owner, announcements, versions])
        for hit in section.get("source_hits", []):
            try:
                decision = hit.get("relevance_review", {})
                if decision.get("relevance") not in ("direct", "partial") and not (allow_candidates and decision.get("relevance")=="candidate"):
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
                    raise ValueError(
                        "Source not uniquely resolved within owner/model scope."
                    )
                source = matches[0]
                if not source["content"].strip():
                    raise ValueError("Empty source paragraph.")
                sid = stable_id(
                    "company-information-source",
                    [owner, source["version_id"], str(source["paragraph_id"])],
                )
                uid = stable_id("source-company-information-unit", [did, sid])
                link = {
                    "topic": section["title"],
                    "requirement": section["requirement"],
                    "relevance_review": decision,
                    **({"verification_status":hit.get("verification_status","pending"),"similarity":hit.get("cosine")} if allow_candidates else {}),
                }
                if uid in by_id:
                    unit = by_id[uid]
                    if link not in unit["requirement_links"]:
                        unit["requirement_links"].append(link)
                    unit["related_topics"] = sorted(
                        {*unit["related_topics"], section["title"]}
                    )
                    continue
                body, context = source["content"], source["embedding_text"]
                embedding_text = context if body in context else body + "\n" + context
                if embedding_text == source["embedding_text"]:
                    result = {
                        "model": source["model_name"],
                        "dimensions": source["dimensions"],
                        "embedding": source["vector"],
                    }
                    reused = True
                else:
                    result = embed(embedding_text)
                    reused = False
                valid_embedding(result, expected)
                ref = {
                    "id": sid,
                    "owner_id": owner,
                    "document_id": str(source["document_id"]),
                    "version_id": str(source["version_id"]),
                    "paragraph_id": str(source["paragraph_id"]),
                    "document_name": source["name"],
                    "page_number": source["page_number"],
                    "paragraph_index": source["paragraph_index"],
                    "text": body,
                    "context": context,
                    "source_start": 0,
                    "source_end": len(body),
                    "context_hash": digest(context),
                }
                unit = {
                    "id": uid,
                    "document_id": did,
                    "owner_id": owner,
                    "announcement_ids": announcements,
                    "topic": section["title"],
                    "related_topics": [section["title"]],
                    "requirement_links": [link],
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
                by_id[uid] = unit
                units.append(unit)
                evidence[sid] = ref
                documents.setdefault(
                    did,
                    {
                        "id": did,
                        "owner_id": owner,
                        "announcement_ids": announcements,
                        "source_version_ids": versions,
                        "unit_ids": [],
                    },
                )["unit_ids"].append(uid)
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
    if allow_candidates:
        for unit in units:
            states={link.get('verification_status','pending') for link in unit['requirement_links']}
            unit['status']='verified' if 'verified' in states else 'pending' if 'pending' in states else 'rejected'
            unit['verification']['relevance_is_model_judgment']=unit['status']=='verified'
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


def export_payload(output, payload, evidence, reviews, *, state, preview=False):
    # A candidate is stored data, not implicitly approved evidence.
    completed=state in ('completed','completed_with_review_items')
    assessment=payload.get('selection_validation')
    bounded=payload.get('selection_policy')=='bounded_candidates_v1'
    searchable_ids=[unit['id'] for unit in payload['units'] if any(
        link.get('verification_status')=='verified' for link in unit.get('requirement_links',[]))] if bounded else []
    if bounded:
        ready=completed and bool(searchable_ids)
    else:
        ready=bool(payload['units']) and completed
        if assessment and any(r['status'] in ('invalid_requirement','validation_incomplete') for r in assessment['requirements']):
            ready=False
    status = (
        ("ready_with_review_items" if reviews else "ready")
        if ready
        else ("building" if state == "running" else "not_ready")
    )
    if bounded and completed and payload['units'] and not ready:
        status='candidates_saved'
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
    if bounded:
        payload['searchable_unit_ids']=searchable_ids if ready else []
        payload['pending_unit_ids']=[u['id'] for u in payload['units'] if u.get('status')=='pending']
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
                    "검증 상태: "+unit.get("status","unknown"),
                    unit["body"],
                ]
                if unit["context"] != unit["body"]:
                    lines += ["문맥 원문:", unit["context"]]
            else:
                lines += ["\n## " + unit["topic"], unit["body"]]
        if not payload["units"]:
            lines += [
                "검색 가능한 정보 단위가 없습니다. review_needed.json을 확인하세요."
            ]
        (output / "company_information.md").write_text(
            "\n\n".join(lines) + "\n", encoding="utf-8"
        )
    return payload
