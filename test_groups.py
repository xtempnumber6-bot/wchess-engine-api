"""Run with python -m unittest test_groups after installing mongomock."""
import unittest
import mongomock
import groups


class GroupsTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().test
        groups._initialized = False
        self.room = 'main'

    def call(self, action, uid=1, **kwargs):
        payload = dict(uid=uid, action=action, room=self.room, name=str(uid), avatar='', photo='',
                       admin=99, bots=[dict(id=-1, name='Bot')], offset=0, title='Club', about='',
                       cursor='', older=False, text='hello', post='')
        return groups.dispatch(self.db, {**payload, **kwargs})

    def test_ownership(self):
        self.room = self.call('create')['id']
        self.assertIn('error', self.call('create'))
        self.assertIn('error', self.call('delete', 2))
        self.call('send')
        self.call('delete')
        self.assertIn('error', self.call('read'))
        self.assertEqual(self.db.group_posts.count_documents({}), 1)
        self.assertNotEqual(self.room, self.call('create')['id'])

    def test_membership(self):
        first = self.call('create')['id']
        self.room = self.call('create', 2)['id']
        self.assertIn('error', self.call('send'))
        self.call('join')
        self.call('join')
        rows = self.call('list')['groups']
        self.assertEqual([g['id'] for g in rows], ['main', self.room, first])
        self.assertEqual(rows[1]['count'], 2)
        self.call('leave')
        self.assertIn('error', self.call('send'))

    def test_moderation(self):
        self.assertIn(-1, [m['id'] for m in self.call('info')['members']])
        self.call('join')
        self.call('join', 2)
        self.call('send', game={'id':'chess'})
        post = self.call('read')['messages'][0]
        self.assertEqual(post['game']['id'], 'chess')
        self.assertFalse(self.call('read', cursor=post['id'])['messages'])
        self.assertEqual(self.call('report', 2, post=post['id'])['notify'], 99)
        self.assertIn('error', self.call('report', 2, post=post['id']))
        self.assertIn('error', self.call('remove', 2, post=post['id']))
        self.assertEqual(len(self.call('reports', 99)['reports']), 1)
        self.call('remove', 99, post=post['id'])
        self.assertFalse(self.call('read')['messages'])

    def test_folders_counts_and_abuse(self):
        self.assertFalse(self.call('list')['hasJoined'])
        self.call('join')
        self.call('create', 2)
        self.assertEqual(len(self.call('list', personal=True)['groups']), 1)
        self.assertIn('error', self.call('send', text='kIlL yourSelf'))
        self.assertIn('error', self.call('send', text='a'*1001))
        self.assertIn('error', self.call('create', title='A'*49))
        self.assertIn('error', self.call('create', about='x'*401))
        self.call('send')
        self.assertIn('error', self.call('send', text='more'))
        self.db.group_profiles.update_one({'_id': 1}, {'$set': {'sent': 0}})
        self.assertIn('error', self.call('send', text=' HELLO '))
        self.assertEqual(self.call('list')['groups'][0]['messages'], 1)

    def test_stickers(self):
        from io import BytesIO
        from PIL import Image
        import base64
        out = BytesIO()
        Image.new('RGB', (10, 10)).save(out, 'PNG')
        image = 'data:image/png;base64,' + base64.b64encode(out.getvalue()).decode()
        self.call('join')
        self.assertIn('error', self.call('send', sticker=image))
        self.assertEqual(self.call('send', 99, sticker=image), {})
        self.assertTrue(self.call('read')['messages'][0]['sticker'].startswith('data:image/webp;'))
