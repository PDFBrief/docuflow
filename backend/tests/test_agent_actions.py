"""Follow-up actions: chosen from tool results, never invented, runnable as offered."""
import re
import unittest

from app.services.llm.actions import Action, ToolCall, default_catalog, for_user, suggest
from app.services.llm.yhs.registry import TOOL_MODELS

UNIT = "6f1c2a9e-0b4d-4c41-9a7e-2d3f5b8c1e00"
CATALOG = default_catalog()


def search(*statuses):
    return {"ok": True, "results": [{"unit_id": f"{UNIT[:-1]}{i}", "verification_status": s}
                                    for i, s in enumerate(statuses)]}


class CompanyActionTests(unittest.TestCase):
    def labels(self, tool, payload, **kw):
        return [a.label for a in suggest(tool, payload, CATALOG, **kw)]

    def test_found_evidence_offers_its_originals(self):
        actions = suggest("search_company_information", search("verified", "pending", "rejected", "verified", "verified"), CATALOG)
        self.assertEqual([a.label for a in actions], ["근거 원문 보기 (3건)"])
        # Rejected evidence is never offered; at most three originals open at once.
        self.assertEqual(len(actions[0].calls), 3)
        self.assertTrue(all(c.tool == "get_evidence_detail" for c in actions[0].calls))

    def test_nothing_found_offers_the_missing_list(self):
        self.assertEqual(self.labels("search_company_information", {"ok": True, "results": []}), ["부족한 자료 확인"])

    def test_status_offers_unanswered_requirements_only_when_there_are_some(self):
        status = {"ok": True, "status": {"requirement_summary": {"missing_evidence": 2}}}
        self.assertEqual(self.labels("get_company_information_status", status), ["근거 없는 항목 보기 (2개)"])
        status["status"]["requirement_summary"]["missing_evidence"] = 0
        self.assertEqual(self.labels("get_company_information_status", status), [])

    def test_paging_continues_where_the_result_stopped(self):
        page = {"ok": True, "has_more": True, "next_offset": 5}
        [action] = suggest("get_missing_company_information", page, CATALOG)
        self.assertEqual(action.calls[0].arguments, {"offset": 5})
        detail = {"ok": True, "unit_id": UNIT, "section": "content", "has_more": True, "next_offset": 2000, "reference_count": 1}
        self.assertEqual(self.labels("get_evidence_detail", detail), ["이어서 보기", "출처 문서 보기"])

    def test_failed_or_malformed_results_offer_nothing(self):
        for tool in CATALOG:
            self.assertEqual(suggest(tool, {"ok": False, "error": "unit_not_found"}, CATALOG), [])
            self.assertEqual(suggest(tool, {"ok": True, "results": "broken", "status": 3}, CATALOG), [])
        self.assertEqual(suggest("unknown_tool", search("verified"), CATALOG), [])

    def test_actions_needing_a_missing_tool_are_not_offered(self):
        self.assertEqual(self.labels("search_company_information", search("verified"),
                                     available_tools={"search_company_information"}), [])

    def test_every_offered_call_is_valid_input_for_its_tool(self):
        payloads = {
            "search_company_information": [search("verified"), {"ok": True, "results": []}],
            "get_company_information_status": [{"ok": True, "status": {"requirement_summary": {"missing_evidence": 1}}}],
            "get_missing_company_information": [{"ok": True, "has_more": True, "next_offset": 5}],
            "get_evidence_detail": [{"ok": True, "unit_id": UNIT, "section": "content", "has_more": True,
                                     "next_offset": 10, "reference_count": 2}],
        }
        seen = 0
        for tool, cases in payloads.items():
            for payload in cases:
                for action in suggest(tool, payload, CATALOG):
                    for call in action.calls:
                        TOOL_MODELS[call.tool].model_validate(call.arguments)
                        seen += 1
        self.assertGreaterEqual(seen, 6)

    def test_the_user_sees_labels_without_internal_values(self):
        actions = suggest("search_company_information", search("verified"), CATALOG)
        shown = for_user(actions)
        self.assertEqual(set(shown[0]), {"id", "label"})
        for item in shown:
            self.assertNotIn(UNIT[:8], item["label"])
            self.assertIsNone(re.search(r"[a-z_]+_[a-z_]+|[0-9a-f]{8}-", item["label"]))

    def test_suggest_limits_and_deduplicates(self):
        same = lambda payload: Action("x", "같은 행동", (ToolCall("t"),))
        catalog = {"t": (same, same, lambda p: Action("y", "다른 행동", (ToolCall("t"),)),
                         lambda p: Action("z", "세 번째", (ToolCall("t"),)), lambda p: Action("w", "네 번째", (ToolCall("t"),)))}
        self.assertEqual([a.id for a in suggest("t", {}, catalog)], ["x", "y", "z"])


class PromptTests(unittest.TestCase):
    def test_answers_do_not_end_with_offers_that_cannot_be_followed(self):
        from app.services.llm.agent import SYSTEM_PROMPT
        self.assertIn("후속 제안", SYSTEM_PROMPT)
        # Quoting the phrase to avoid makes a small model copy it.
        self.assertNotIn("알려 주세요", SYSTEM_PROMPT)
        self.assertNotIn("추가 정보를 요청", SYSTEM_PROMPT)
