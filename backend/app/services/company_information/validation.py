"""Budgeted requirement validity, answer coverage, and full-source recheck."""

import json
import re
import time


class BudgetExceeded(ValueError):
    pass


def object_schema(fields):
    return {
        "type": "object",
        "required": list(fields),
        "additionalProperties": False,
        "properties": fields,
    }


def requirement_schema(ids):
    return object_schema(
        {
            "valid": {"type": "boolean"},
            "question": {"type": "string"},
            "reason": {"type": "string"},
            "required_parts": {
                "type": "array",
                "maxItems": 6,
                "items": {"type": "string", "enum": ids},
            },
        }
    )


def coverage_schema(ids, parts):
    return object_schema(
        {
            "answers": {
                "type": "array",
                "minItems": 1,
                "maxItems": len(parts),
                "items": object_schema(
                    {
                        "part": {"type": "string", "enum": parts},
                        "status": {
                            "type": "string",
                            "enum": ["supported", "partial", "not_found"],
                        },
                        "source_id": {"type": "string", "enum": ["", *ids]},
                        "quote": {"type": "string"},
                        "reason": {"type": "string"},
                    }
                ),
            }
        }
    )


def text_key(value):
    return " ".join(value.split())


def validate_requirements(
    requirements, notices, corpus, owner, args, generate, *, candidates=None
):
    from app.services.company_information.builder import bounded_batches, validate_shape

    start = time.monotonic()
    calls = 0
    maximum = getattr(args, "validation_max_calls", 6)
    seconds = getattr(args, "validation_seconds", 90.0)
    args.validation_deadline = start + seconds

    def request(stage, payload, schema):
        nonlocal calls
        remaining = seconds - (time.monotonic() - start)
        if calls >= maximum or remaining <= 0:
            raise BudgetExceeded("Validation call/time budget exhausted")
        calls += 1
        args.request_timeout_seconds = min(30.0, remaining)
        answer = generate(stage, payload, schema)
        validate_shape(answer, schema)
        return answer

    unique = {}
    duplicates = []
    for row in corpus:
        if str(row["owner_id"]) != str(owner):
            continue
        key = (str(row["document_id"]), text_key(row["content"]))
        if key in unique:
            duplicates.append(str(row["paragraph_id"]))
            continue
        unique[key] = row
    sources = {str(r["paragraph_id"]): r for r in unique.values()}
    notice_map = {str(r["id"]): r["text"] for r in notices}
    outcomes = []
    for item in requirements:
        record = {
            "requirement": item,
            "status": "validation_incomplete",
            "parts": [],
            "scanned_source_ids": [],
            "total_unique_sources": len(sources),
            "scan_complete": False,
        }
        outcomes.append(record)
        quote = item.get("requirement_quote", "")
        cited = [notice_map[i] for i in item.get("notice_ids", []) if i in notice_map]
        if not quote.strip() or not any(quote in text for text in cited):
            record.update(
                status="invalid_requirement",
                reason="Requirement quotation is not in the cited notice",
            )
            continue
        if not any(character.isalpha() for character in quote):
            record.update(
                status="invalid_requirement",
                reason="Quotation contains only numbering/punctuation",
            )
            continue
        try:
            clauses = list(
                dict.fromkeys(
                    line.strip()
                    for text in cited
                    for line in text.splitlines()
                    if any(c.isalpha() for c in line)
                )
            )
            options = {f"P{i+1}": line for i, line in enumerate(clauses)}
            verdict = request(
                "requirement_check",
                {
                    "requirement": item,
                    "notice_context": cited,
                    "criteria": [
                        {"id": key, "text": value} for key, value in options.items()
                    ],
                },
                requirement_schema(list(options)),
            )
            parts = list(
                dict.fromkeys(options[key] for key in verdict["required_parts"])
            )
            if not verdict["valid"]:
                record.update(status="invalid_requirement", reason=verdict["reason"])
                continue
            if (
                not verdict["question"].strip()
                or not parts
                or any(not any(p in t for t in cited) for p in parts)
            ):
                record.update(
                    status="validation_incomplete",
                    reason="Requirement checker did not return grounded criteria",
                )
                continue
            record.update(question=verdict["question"], required_parts=parts)
            best = {
                p: {
                    "part": p,
                    "status": "not_found",
                    "source_id": "",
                    "quote": "",
                    "reason": "Not yet checked",
                }
                for p in parts
            }
            # Check initial candidates first, then recheck every remaining original paragraph.
            ordered_ids = []
            for pid in (candidates or {}).get(item["title"], []):
                if pid in sources and pid not in ordered_ids:
                    ordered_ids.append(pid)
            ordered_ids.extend(pid for pid in sources if pid not in ordered_ids)
            rows = [
                {
                    "id": pid,
                    "document": sources[pid]["name"],
                    "text": sources[pid]["embedding_text"],
                }
                for pid in ordered_ids
            ]
            batches, oversized = bounded_batches(
                rows,
                max(
                    300,
                    args.generation_context
                    - 5000
                    - len(json.dumps(parts, ensure_ascii=False).encode()),
                ),
            )
            record["unscannable_source_ids"] = oversized
            for batch in batches:
                payload = {
                    "question": verdict["question"],
                    "required_parts": parts,
                    "company_sources": batch,
                }
                answer = request(
                    "coverage_check",
                    payload,
                    coverage_schema([r["id"] for r in batch], parts),
                )
                by_part = {
                    p: [a for a in answer["answers"] if a["part"] == p] for p in parts
                }
                if any(len(a) != 1 for a in by_part.values()):
                    raise ValueError(
                        "Coverage response must assess each requested part exactly once"
                    )
                for part, entries in by_part.items():
                    candidate = entries[0]
                    if candidate["status"] != "not_found":
                        source = next(
                            (r for r in batch if r["id"] == candidate["source_id"]),
                            None,
                        )
                        if (
                            source is None
                            or not candidate["quote"].strip()
                            or candidate["quote"] not in source["text"]
                        ):
                            raise ValueError(
                                "Answer quotation is not in the selected original source"
                            )
                        # Numeric/page-only quotations cannot establish company information.
                        if not any(c.isalpha() for c in candidate["quote"]):
                            raise ValueError(
                                "Answer is numbering, not company evidence"
                            )
                    priority = {"not_found": 0, "partial": 1, "supported": 2}
                    if priority[candidate["status"]] > priority[
                        best[part]["status"]
                    ] or (
                        candidate["status"] == "not_found"
                        and best[part]["status"] == "not_found"
                    ):
                        best[part] = candidate
                record["scanned_source_ids"].extend(r["id"] for r in batch)
                record["parts"] = list(best.values())
                if all(v["status"] == "supported" for v in best.values()):
                    break
            record["scan_complete"] = (
                bool(sources)
                and not oversized
                and len(record["scanned_source_ids"]) == len(sources)
            )
            statuses = [v["status"] for v in best.values()]
            if all(s == "supported" for s in statuses):
                record["status"] = "supported"
            elif any(s in ("supported", "partial") for s in statuses):
                record["status"] = "partial"
            else:
                record["status"] = (
                    "not_found_in_uploaded_sources"
                    if record["scan_complete"]
                    else "validation_incomplete"
                )
        except Exception as error:
            record["reason"] = str(error)
            # Any unvisited/failed source prevents an absence conclusion.
            if record.get("parts") and any(
                p["status"] != "not_found" for p in record["parts"]
            ):
                record["status"] = "partial"
    valid = [r for r in outcomes if r["status"] != "invalid_requirement"]
    ready = bool(valid) and all(r["status"] == "supported" for r in outcomes)
    return {
        "requirements": outcomes,
        "ready_for_draft": ready,
        "model_calls": calls,
        "elapsed_seconds": time.monotonic() - start,
        "max_calls": maximum,
        "time_budget_seconds": seconds,
        "duplicate_source_ids": duplicates,
        "judgment_limit": "Model coverage judgment with exact quotes; not independent fact validation.",
    }


def audit_snapshot(path, args):
    from app.services.company_information.builder import model_request, save

    outlines = json.loads((path / "outline.json").read_text(encoding="utf-8"))
    notices = json.loads((path / "notice_corpus.json").read_text(encoding="utf-8"))
    corpus = json.loads((path / "paragraph_corpus.json").read_text(encoding="utf-8"))
    args.output.mkdir(parents=True, exist_ok=True)
    result = []
    for outline in outlines[:1]:
        requirements = outline["sections"][: args.audit_limit]
        result.append(
            validate_requirements(
                requirements,
                notices,
                corpus,
                outline["owner_id"],
                args,
                lambda stage, payload, schema: model_request(
                    stage, payload, schema, args
                ),
            )
        )
    save(
        args.output / "coverage_audit.json",
        {
            "scope": "limited_requirement_audit",
            "entire_A_approved": False,
            "audits": result,
        },
    )
    print(f'짧은 검증 결과: {args.output / "coverage_audit.json"}', flush=True)
