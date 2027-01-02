import unittest
from unittest.mock import patch
import test_groups


class GroupRepliesTest(unittest.TestCase):
    setUp = test_groups.GroupsTest.setUp
    call = test_groups.GroupsTest.call

    def test_replies_are_private_ordered_and_acknowledged_individually(self):
        for uid in (1, 2, 3):
            self.call('join', uid)
        self.call('send')
        parent = self.call('read')['messages'][0]['id']
        for uid in (2, 3):
            self.call('send', uid, post=parent, text='reply')
        first = self.call('mention')['message']
        self.assertEqual(first['parent'], parent)
        self.assertEqual(first['uid'], 2)
        self.assertNotIn('unread', first)
        self.assertIsNone(self.call('mention', 2)['message'])
        self.call('seen', 2, post=first['id'])
        self.assertEqual(self.call('read')['mentions'], 2)
        self.assertEqual(self.call('list', personal=True)['groups'][0]['mentions'], 2)
        for _ in range(2):
            self.assertEqual(self.call('seen', post=first['id'])['mentions'], 1)
        last = self.call('mention')['message']
        self.assertEqual(last['uid'], 3)
        self.call('remove', 99, post=last['id'])
        self.assertIsNone(self.call('mention')['message'])
        self.assertEqual(self.call('read')['mentions'], 0)

    def test_bad_targets_and_self_replies(self):
        self.call('join')
        self.call('send')
        parent = self.call('read')['messages'][0]['id']
        self.assertIn('error', self.call('send', post='bad'))
        self.assertIn('error', self.call('mention', 2))
        other = self.call('create', 2)['id']
        self.assertIn('error', self.call('send', 2, room=other, post=parent))
        with patch('groups.time.time', return_value=2200000000):
            self.assertEqual(self.call('send', post=parent, text='follow up'), {})
        self.assertEqual(self.call('read')['mentions'], 0)
