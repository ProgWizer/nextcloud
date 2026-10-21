"""Regression checks: prompt compaction must preserve all owner criteria."""
from pathlib import Path
import unittest

from moderation import _system_prompt, _policy_categories


class PolicyPromptTests(unittest.TestCase):
    def setUp(self):
        self.policy = (Path(__file__).with_name('moderation_policy.md')).read_text(encoding='utf-8').strip()

    def test_default_keeps_verbatim_criteria_for_every_category(self):
        prompt = _system_prompt(self.policy)
        for line in self.policy.splitlines():
            if line.startswith('- **'):
                self.assertIn(line, prompt)
        self.assertEqual(_policy_categories(self.policy), _policy_categories(prompt))

    def test_owner_rule_outside_category_section_is_not_lost(self):
        edited = self.policy + '\n\nВсегда помечать код проекта PRIVATE-BENCH-42.'
        self.assertIn(edited, _system_prompt(edited))

    def test_changed_criteria_and_new_category_use_full_policy(self):
        edited = self.policy.replace('домашние адреса', 'все адреса')
        edited += '\n\n- **Внутренние метки** — значения REL-PRIVATE-*.\n'
        self.assertIn(edited, _system_prompt(edited))
        self.assertIn('внутренние метки', _policy_categories(_system_prompt(edited)))

    def test_edited_policy_has_no_app_marker_exception_appended_after_owner_rules(self):
        edited = self.policy + "\n\nСам маркер [СКРЫТО: Денежные суммы] запрещён к передаче."
        self.assertTrue(_system_prompt(edited).endswith(edited))


if __name__ == '__main__':
    unittest.main()
