from unittest import TestCase
from unittest.mock import patch

from prompt.base_prompt import ScenarioPrompt
from server import engine, subagent


class SubagentImageTest(TestCase):
    def test_work_image_generation_depends_on_role_and_child_model(self):
        for enabled in (False, True):
            for main in (False, True):
                parent = ScenarioPrompt()
                parent.enable_image_generation = enabled
                parent.enable_subagent = False
                with patch.object(engine, 'model_config', return_value={'supports_image_generation': main}):
                    engine.prepare_prompt(parent, 'parent')
                for kind in ('work', 'read'):
                    for child in (False, True):
                        with self.subTest(enabled=enabled, main=main, kind=kind, child=child):
                            with patch.object(subagent, 'model_config', return_value={'supports_image_generation': child}):
                                prompt = subagent.make_subagent_prompt(parent, 'test', agent_type=kind, model='child')
                            expected = enabled and child and kind == 'work'
                            names = [tool.name for tool in prompt._effective_tools()]
                            self.assertEqual(names.count('generate_image'), int(expected))
                            self.assertEqual('generate_image' in prompt.build(), expected)
                            self.assertEqual(bool(parent.get_tool_by_name('generate_image')), enabled and main)


class SubagentModelsTest(TestCase):
    def load(self, *rows):
        configs = {mid: dict(provider=provider, api_model=slug, display_name=mid)
                   for mid, provider, slug in rows}
        raw = [dict(model=mid, effort='high') for mid in configs]
        with patch.object(subagent, 'model_config', side_effect=configs.__getitem__):
            self.models = subagent.load_subagent_models(raw)
        self.assertTrue(all('alias' not in item for item in raw))
        return subagent.render_subagent_guide(self.models)

    def resolve(self, name, parent='parent', kind='read'):
        return subagent.resolve_subagent_call(
            dict(type=kind, task='test', model=name), parent_model=parent,
            models=tuple(self.models), parent_effort='low')

    def test_slug_and_legacy_id(self):
        mid = 'chatgpt:dev:abc123'
        guide = self.load((mid, 'chatgpt:dev:account', 'gpt-x'))
        self.assertIn('`gpt-x`', guide)
        self.assertNotIn(mid, guide)
        self.assertEqual(self.resolve(mid), self.resolve('gpt-x'))
        self.assertEqual(self.resolve('gpt-x', kind='work')['model'], mid)
        self.assertEqual(self.resolve('gpt-x')['effort'], 'high')
        self.assertEqual(self.resolve('gpt-x', kind='fork')['model'], 'parent')
        with self.assertRaises(subagent.SubagentCallError) as error:
            self.resolve('unknown')
        self.assertIn('`gpt-x`', str(error.exception))
        self.assertNotIn(mid, str(error.exception))

    def test_profile_and_same_profile_collision(self):
        self.load(('one', 'chatgpt:a:x', 'gpt'), ('two', 'chatgpt:b:y', 'gpt'),
                  ('three', 'chatgpt:a:x', 'gpt'))
        self.assertEqual(self.resolve('b:gpt')['model'], 'two')
        self.assertEqual(self.resolve('one')['model'], 'one')
        for name in ('gpt', 'a:gpt'):
            with self.assertRaises(subagent.SubagentCallError):
                self.resolve(name)

    def test_reserved_ids_and_non_oauth(self):
        rows = [('one', 'chatgpt:a:x', 'gpt'), ('gpt', 'custom', 'other')]
        self.load(*rows)
        self.assertEqual(self.resolve('a:gpt')['model'], 'one')
        self.assertEqual(self.resolve('gpt')['model'], 'gpt')
        with self.assertRaises(subagent.SubagentCallError):
            self.resolve('other')
        guide = self.load(('a:gpt', 'custom', 'gpt'), *rows)
        self.assertIn('`one`', guide)
        self.assertEqual(self.resolve('a:gpt')['model'], 'a:gpt')

    def test_unlisted_parent_collision(self):
        self.load(('one', 'chatgpt:a:x', 'gpt'))
        with self.assertRaises(subagent.SubagentCallError):
            self.resolve('gpt', parent='gpt')
        self.assertEqual(self.resolve('', parent='gpt')['model'], 'gpt')
        self.assertEqual(self.resolve('one', parent='gpt')['model'], 'one')
