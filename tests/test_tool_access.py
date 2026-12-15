import unittest

from veil.autonomy import long_tasks
from veil.tools.subagents import SUBAGENT_READONLY_NAMES
from veil.tools.tool_access import TOOL_ACCESS, tools_with


class ToolAccessTests(unittest.TestCase):
    def test_the_three_old_lists_come_from_the_one_table(self):
        self.assertEqual(long_tasks.READ_ONLY_TOOLS, tools_with('r'))
        self.assertEqual(long_tasks.SIDE_EFFECT_TOOLS, tools_with('w'))
        self.assertTrue(SUBAGENT_READONLY_NAMES.isdisjoint(tools_with('w')))

    def test_no_tool_is_both_read_only_and_a_side_effect(self):
        self.assertEqual(tools_with('r') & tools_with('w'), frozenset())

    def test_readonly_subagents_never_get_side_effect_tools(self):
        self.assertEqual(tools_with('d') & tools_with('w'), frozenset())
        self.assertNotIn('run_command', SUBAGENT_READONLY_NAMES)

    def test_flags_are_known(self):
        self.assertTrue(all(set(flags) <= set('rwd') for flags in TOOL_ACCESS.values()))


if __name__ == '__main__':
    unittest.main()
