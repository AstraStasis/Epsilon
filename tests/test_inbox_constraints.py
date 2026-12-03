import unittest
from epsilon.agent import constrain_inbox_args


class InboxConstraintsTests(unittest.TestCase):
    def test_logged_correction_overrides_planner_defaults(self):
        result = constrain_inbox_args({'max_results': 5, 'query': 'is:unread in:inbox'},
                                     'Only one. Just tell me only one email The latest one.')
        self.assertEqual(result, {'max_results': 1, 'query': 'in:inbox'})

    def test_explicit_unread_and_count_preserved(self):
        result = constrain_inbox_args({'max_results': 5, 'query': 'is:unread in:inbox'},
                                     'Tell me the latest three unread emails')
        self.assertEqual(result['max_results'], 3)
        self.assertIn('is:unread', result['query'])

    def test_no_constraint_keeps_existing_behavior(self):
        args = {'max_results': 5, 'query': 'is:unread in:inbox'}
        self.assertEqual(constrain_inbox_args(args, 'Check my email'), args)
