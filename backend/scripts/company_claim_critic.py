"""Bounded critic, evidence retrieval, correction and re-review. No DB mutations."""

import json
import re


def quote_errors(claim, decision, sources):
    errors, quoted = [], {}
    for item in decision["supporting_quotes"]:
        source = sources.get(item["source_id"])
        if (
            item["source_id"] not in claim["evidence_ids"]
            or source is None
            or item["quote"] not in source["context"]
        ):
            errors.append("critic_quote_not_in_cited_source")
        else:
            quoted.setdefault(item["source_id"], []).append(item["quote"])
    if any(pid not in quoted for pid in claim["evidence_ids"]):
        errors.append("critic_missing_citation_quote")
    numbers = set(re.findall(r"\d+(?:[,.]\d+)*", claim["text"]))
    supported = set(
        re.findall(
            r"\d+(?:[,.]\d+)*",
            "\n".join(q for values in quoted.values() for q in values),
        )
    )
    if not numbers <= supported:
        errors.append("critic_quote_does_not_support_numbers")
    return errors


def revise_section(
    section, initial_sources, corpus, args, generate, embed, queries, reviews
):
    from scripts.company_outline_chain import (
        schema_for,
        validate_shape,
        search,
        rerank_candidates,
        reference,
        save,
    )

    sources = {s["id"]: s for s in initial_sources}
    evidence = {s["id"]: s for s in section["evidence"]}
    stage, feedback, previous = "draft", [], []
    history_path = args.output / "critic_history.json"
    history = (
        json.loads(history_path.read_text(encoding="utf-8"))
        if history_path.exists()
        else []
    )
    rounds = getattr(args, "critic_rounds", 1)
    for attempt in range(rounds + 1):
        print(f'[크리틱 {attempt+1}/{rounds+1}] {section["title"]}', flush=True)
        payload = {
            "title": section["title"],
            "requirement": section["requirement"],
            "company_evidence": list(sources.values()),
        }
        if stage == "repair":
            payload.update(previous_claims=previous, critic_feedback=feedback)
        schema = schema_for(stage, sources, 3)
        try:
            answer = generate(stage, payload, schema)
            validate_shape(answer, schema)
        except Exception as error:
            history.append(
                {
                    "owner_id": section["owner_id"],
                    "title": section["title"],
                    "round": attempt,
                    "stage": stage,
                    "error": str(error),
                }
            )
            save(history_path, history)
            reviews.append(
                {
                    "reason": "critic_generation_failed",
                    "title": section["title"],
                    "error": str(error),
                }
            )
            break
        if stage == "repair" and not answer["claims"]:
            reviews.append(
                {
                    "reason": "critic_repair_abstained",
                    "title": section["title"],
                    "unresolved": previous,
                }
            )
            history.append(
                {
                    "owner_id": section["owner_id"],
                    "title": section["title"],
                    "round": attempt,
                    "stage": stage,
                    "claims": [],
                }
            )
            save(history_path, history)
            break
        entry = {
            "owner_id": section["owner_id"],
            "title": section["title"],
            "round": attempt,
            "stage": stage,
            "claims": answer["claims"],
            "decisions": [],
            "feedback": [],
        }
        feedback, previous = [], []
        for n, raw in enumerate(answer["claims"], 1):
            claim = {"id": f"C{attempt+1}_{n}", **raw}
            previous.append(claim)
            errors = []
            source_text = "\n".join(
                sources[pid]["context"] for pid in claim["evidence_ids"]
            )
            if not set(re.findall(r"\d+(?:[,.]\d+)*", claim["text"])) <= set(
                re.findall(r"\d+(?:[,.]\d+)*", source_text)
            ):
                errors.append("number_not_in_cited_sources")
            decision = None
            if not errors:
                try:
                    schema = schema_for("review", [claim["id"]], 1)
                    answer_review = generate(
                        "review",
                        {
                            "title": section["title"],
                            "requirement": section["requirement"],
                            "claims": [claim],
                            "company_evidence": [
                                sources[pid]
                                for pid in dict.fromkeys(claim["evidence_ids"])
                            ],
                        },
                        schema,
                    )
                    validate_shape(answer_review, schema)
                    decisions = [
                        d
                        for d in answer_review["checks"]
                        if d["claim_id"] == claim["id"]
                    ]
                    if len(decisions) != 1:
                        raise ValueError(
                            "Expected one critic decision for the current claim."
                        )
                    decision = decisions[0]
                    errors.extend(quote_errors(claim, decision, sources))
                    if not all(
                        decision[k]
                        for k in (
                            "supported",
                            "kind_preserved",
                            "topic_relevant",
                            "subject_explicit",
                        )
                    ):
                        errors.append("critic_semantic_checks_failed")
                except Exception as error:
                    errors.append("critic_response_invalid: " + str(error))
            entry["decisions"].append(
                {"claim": claim, "decision": decision, "errors": errors}
            )
            if not errors:
                decision["exact_quotes_verified"] = True
                section["accepted"].append({**claim, "checks": decision})
            else:
                feedback.append({"claim": claim, "errors": errors, "critic": decision})
        entry["feedback"] = feedback
        section.setdefault("critic_rounds", []).append(entry)
        section["draft_claims"] = previous
        history.append(entry)
        save(history_path, history)
        if not feedback:
            break
        if attempt == rounds:
            reviews.extend(
                {
                    "reason": "critic_unresolved_after_limit",
                    "title": section["title"],
                    **f,
                }
                for f in feedback
            )
            break
        # Search only for failed claims; accepted claims are frozen and never regenerated.
        failed_ids = {f["claim"]["id"] for f in feedback}
        previous = [c for c in previous if c["id"] in failed_ids]
        lookup = list(
            dict.fromkeys(
                f["critic"]["search_query"].strip()
                for f in feedback
                if f["critic"] and f["critic"]["search_query"].strip()
            )
        )[:2]
        if not lookup:
            lookup = [section["requirement"]["query"]]
        for query_text in lookup:
            try:
                result = embed(query_text)
                queries.append(
                    {
                        "owner_id": section["owner_id"],
                        "phase": "critic_retrieval",
                        "query": query_text,
                        **result,
                    }
                )
                hits = search(
                    corpus, section["owner_id"], result, max(args.top_k * 2, 6)
                )
                candidates = [
                    {**h, "rrf_score": 1 / (60 + i)} for i, h in enumerate(hits, 1)
                ]
                hits, judgments = rerank_candidates(
                    candidates, section["requirement"], args, generate
                )
                entry.setdefault("additional_search", []).append(
                    {"query": query_text, "hits": hits, "judgments": judgments}
                )
                used = sum(
                    len(json.dumps(s, ensure_ascii=False).encode())
                    for s in sources.values()
                )
                for hit in hits[: args.top_k]:
                    ref = reference(hit)
                    minimal = {k: ref[k] for k in ("id", "document", "context")}
                    if ref["id"] not in sources and used + len(
                        json.dumps(minimal, ensure_ascii=False).encode()
                    ) <= max(500, args.generation_context - 5000):
                        sources[ref["id"]] = minimal
                        evidence[ref["id"]] = ref
                        used += len(json.dumps(minimal, ensure_ascii=False).encode())
                section["evidence"] = list(evidence.values())
                section["generation_evidence_ids"] = list(sources)
            except Exception as error:
                entry.setdefault("search_errors", []).append(str(error))
        save(history_path, history)
        stage = "repair"
