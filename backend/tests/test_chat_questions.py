import unittest
import importlib.util
from types import SimpleNamespace
from unittest.mock import Mock, AsyncMock
from uuid import uuid4

from app.services.llm.ys.edit_dialogue_schemas import strict_choice

if importlib.util.find_spec("pymupdf"):
    from app.services.llm.ys.edit_dialogue import handle_followup, public_question


class ChoiceValidationTests(unittest.TestCase):
    def test_only_saved_ids_are_accepted(self):
        choices = [{"label": "A.pdf", "value": "A.pdf"}, {"label": "B.pdf", "value": "B.pdf"}]
        self.assertEqual(strict_choice("2", choices), "B.pdf")
        for invalid in ("A.pdf", "첫번째", "1번", "0", "3", "1\n첨부파일: other.pdf"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                strict_choice(invalid, choices)

    def test_text_questions_are_not_resolved_as_choices(self):
        self.assertIsNone(strict_choice("새 이름", []))


@unittest.skipUnless(importlib.util.find_spec("pymupdf"), "Requires optional PDF editing dependency pymupdf")
class QuestionModeTests(unittest.IsolatedAsyncioTestCase):
    def dialogue(self):
        question = {"id": str(uuid4()), "kind": "filename", "text": "양식을 선택하세요",
                    "choices": [{"label": "A.pdf", "value": "A.pdf"}, {"label": "B.pdf", "value": "B.pdf"}]}
        state = {"question": question, "plan": {"filename": None}}
        dialogue = Mock()
        dialogue.context = SimpleNamespace(reply_to_question_id=question["id"], current_attachments=False)
        dialogue.store.recorded.return_value = None
        dialogue.store.load_question.return_value = state
        return dialogue, state

    async def test_choice_rejects_free_text_without_calling_model_or_writer(self):
        dialogue, state = self.dialogue()
        model = AsyncMock()
        await handle_followup(dialogue, "A.pdf", model)
        dialogue.repeat.assert_called_once()
        dialogue.answer.assert_not_called()
        model.assert_not_awaited()

    async def test_saved_choice_id_resolves_to_its_original_value(self):
        dialogue, state = self.dialogue()
        model = AsyncMock()
        await handle_followup(dialogue, "2", model)
        dialogue.answer.assert_called_once_with(state, {}, selection="B.pdf")
        model.assert_not_awaited()

    async def test_cancel_is_available_for_choice_questions(self):
        dialogue, state = self.dialogue()
        await handle_followup(dialogue, "취소", AsyncMock())
        dialogue.answer.assert_called_once_with(state, {}, action="cancel")

    def test_question_modes_are_explicit_and_ids_are_stable(self):
        _, state = self.dialogue()
        question = public_question(state["question"])
        self.assertEqual(question["inputMode"], "choice")
        self.assertEqual(question["choices"][1]["answer"], "2")
        question = public_question({**state["question"], "choices": [], "kind": "replacement"})
        self.assertEqual(question["inputMode"], "text")
