import unittest

from age_new.domain import (
    ContextId,
    ContextIdentity,
    ConversationId,
    ModelId,
    PageId,
    TabId,
    TaskId,
)


class IdentifierAndContextTests(unittest.TestCase):
    def test_identifier_types_are_distinct(self):
        self.assertNotEqual(TaskId("same"), TabId("same"))
        with self.assertRaises(ValueError):
            TaskId("contains spaces")

    def test_model_change_does_not_change_context_identity(self):
        original = ContextIdentity(
            ContextId.new(),
            tab_id=TabId("tab-1"),
            page_id=PageId("page-1"),
            conversation_id=ConversationId("conversation-1"),
            model_id=ModelId("model-a"),
        )
        changed = original.with_model(ModelId("model-b"))
        self.assertEqual(changed.context_id, original.context_id)
        self.assertEqual(changed.conversation_id, original.conversation_id)
        self.assertNotEqual(changed.model_id, original.model_id)

    def test_context_rejects_cross_domain_identifier(self):
        with self.assertRaises(TypeError):
            ContextIdentity(context_id=TaskId("wrong-type"))


if __name__ == "__main__":
    unittest.main()
