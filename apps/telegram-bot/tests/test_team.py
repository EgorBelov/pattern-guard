from unittest.mock import patch, AsyncMock

from ui_support import CHANNEL, OTHER, OWNER, UIFlow


class Team(UIFlow):
    async def test_roles(self):
        await self.connect()
        for revision, op, field, target in [(1, 'add_mod', 'moderators', OTHER), (2, 'add_rev', 'reviewers', 44444444)]:
            await self.click(f'c:{CHANNEL}:{revision}:{op}')
            pick = self.sent[-1]['reply_markup']['keyboard'][0][0]['request_users']
            data = {'request_id': pick['request_id'], 'users': [{'user_id': target}]}
            with patch.object(self.telegram, 'get_me', AsyncMock(return_value={'username': 'synthetic_bot'})):
                await self.receive({'message': {'chat': {'id': OWNER, 'type': 'private'}, 'from': {'id': OWNER},
                                                'message_id': self.uid, 'users_shared': data}})
            token = self.sent[-1]['text'].split('team_')[1]
            await self.say('/start team_' + token, 88999)
            self.assertEqual(await self.scalar('SELECT stage FROM team_requests'), 'link')
            await self.say('/start team_' + token, target)
            await self.click('t:accept:' + token, target)
            self.assertNotIn(target, await self.scalar('SELECT ' + field + ' FROM sources'))
            await self.click('t:check:' + token)
            self.assertIn('Назначить', str(self.edits[-1]))
            await self.click('t:approve:' + token)
            await self.click('t:approve:' + token)
            self.assertIn(target, await self.scalar('SELECT ' + field + ' FROM sources'))
            self.assertEqual(await self.scalar('SELECT revision FROM sources'), revision + 1)
