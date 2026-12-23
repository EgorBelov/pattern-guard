import unittest
from unittest.mock import patch

from pguard_tg.clients.common import ApiError
from pguard_tg.db.review import actions, automatic
from pydantic import SecretStr
from pguard_tg.queue import feedback
from test_delete import DeleteFlow
from ui_support import CHANNEL, GROUP, OWNER, SCORES_ONLY, SECOND

CERTAIN = dict(schema_version='7', prompt_version='26', model='GigaChat/GigaChat-4-708B-A41', provider='gigachat', model_calls=1,
               reason='moderation_signal', recommendation='review', confidence='certain',
               matched_signals=['spam'], signals=dict(SCORES_ONLY['signals'], needs_context=False,
               evidence=[dict(signal='spam', quote='тест')]))
ACTION_DELETE = dict(CERTAIN, action='delete')


class LegacyPromptTests(unittest.TestCase):
    def test_partial_delete_requires_evaluated_matches(self):
        partial = dict(ACTION_DELETE, schema_version='11', prompt_version='42',
                       signals=dict(spam=1, politics=None, needs_context=False))
        self.assertTrue(automatic.eligible(partial))
        for change in (dict(matched_signals=[]), dict(matched_signals=['politics']), dict(model_calls=0),
                       dict(provider='mock'), dict(schema_version='12'), dict(schema_version='13')):
            self.assertFalse(automatic.eligible({**partial, **change}))

    def test_only_known_single_pass_prompts(self):
        for version in ('26', '27', '42'):
            self.assertTrue(automatic.eligible(dict(CERTAIN, prompt_version=version)))
            self.assertFalse(automatic.eligible(dict(CERTAIN, prompt_version=version, confidence='uncertain')))
        self.assertFalse(automatic.eligible(dict(CERTAIN, prompt_version='unknown')))

    def test_per_class_uncertainty_uses_action_from_core(self):
        verdict = dict(
            ACTION_DELETE, schema_version='11', prompt_version='42', model='deepseek-flash',
            provider='deepseek', confidence='uncertain', uncertain_signals=['harassment'],
            signals=dict(ACTION_DELETE['signals'], needs_context=True),
        )
        self.assertTrue(automatic.eligible(verdict))
        self.assertTrue(automatic.eligible(dict(
            verdict, confidence='certain', signals=dict(verdict['signals'], needs_context=False),
        )))
        for change in (
            dict(action='review'), dict(reason='stop_word'), dict(confidence=None),
            dict(uncertain_signals=None), dict(uncertain_signals='harassment'),
        ):
            with self.subTest(change=change):
                self.assertFalse(automatic.eligible(dict(verdict, **change)))


class PostAutomationTests(DeleteFlow):
    async def enable_posts(self, channel):
        await self.click(f'c:{channel}:1:delete_posts')
        await self.click(self.rule_button('Да, разрешить'))
        await self.click(self.rule_button('Автоудаление'))
        await self.click(self.rule_button('Автоудаление постов'))
        self.assertFalse(await self.rows('SELECT 1 FROM sources WHERE auto_posts IS NOT NULL'))
        await self.click(self.rule_button('Да, включить автоудаление'))
        self.assertEqual(await self.rows('SELECT channel_id FROM sources WHERE auto_posts IS NOT NULL'), [(channel,)])

    async def test_standalone_channel(self):
        self.links[SECOND] = None
        await self.connect(SECOND)
        self.settings.behavior.moderate_comments = False
        await self.enable_posts(SECOND)
        await self.review(post=True, channel=SECOND, verdict=ACTION_DELETE)
        self.assertFalse(await self.execute())
        await self.conn.execute("UPDATE sources SET auto_posts=auto_posts-interval '1 hour'")
        await self.review(post=True, channel=SECOND, mid=43, verdict=ACTION_DELETE)
        self.job = await self.scalar('SELECT result FROM submissions WHERE message_id=43')
        await self.execute()
        self.assertEqual(self.deletes, [{'chat_id': SECOND, 'message_id': 43}])

    async def test_pair_revoke_before_execution(self):
        self.denied.add((GROUP, OWNER))
        await self.enable_posts(CHANNEL)
        await self.conn.execute("UPDATE sources SET auto_posts=auto_posts-interval '1 hour'")
        await self.review(post=True, verdict=ACTION_DELETE)
        self.assertTrue(await self.scalar("SELECT automatic FROM moderation_actions WHERE status='pending'"))
        await self.click(f'c:{CHANNEL}:3:moderate_posts')
        self.assertIsNone(await self.scalar('SELECT auto_posts FROM sources'))
        await self.execute()
        self.assertFalse(self.deletes)
        self.assertEqual(await self.scalar('SELECT status FROM review_cases'), 'open')


class AutomaticTests(DeleteFlow):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.click(f'c:{CHANNEL}:1:delete_comments')
        await self.click(self.rule_button('Да, разрешить'))
        await self.click(self.rule_button('Автоудаление'))
        await self.click(self.rule_button('Автоудаление комментариев'))
        self.assertIsNone(await self.scalar('SELECT auto_comments FROM sources'))
        await self.click(self.rule_button('Да, включить автоудаление'))
        self.assertTrue(await self.scalar('SELECT auto_comments FROM sources'))

    async def schedule(self):
        await self.conn.execute("UPDATE sources SET auto_comments=auto_comments-interval '1 hour'")
        self.cid = await self.review(verdict=CERTAIN)
        self.job = await self.scalar('SELECT result FROM submissions')
        self.assertTrue(await self.scalar("SELECT automatic FROM moderation_actions WHERE status='pending'"))
        self.assertFalse(await self.rows('SELECT 1 FROM notifications'))

    async def test_auto(self):
        await self.schedule()
        await self.execute()
        self.assertEqual(len(self.deletes), 1)
        self.assertFalse(await self.execute())
        await self.say('/last')
        self.assertIn('Удалено автоматически', self.sent[-1]['text'])
        self.assertFalse(await feedback.finalize_once(self.pool, self.clock))
        self.assertEqual(await self.scalar('SELECT status FROM moderation_actions'), 'success')

    async def test_action_delete_policy(self):
        self.assertTrue(automatic.eligible(ACTION_DELETE))
        self.assertTrue(automatic.eligible(dict(ACTION_DELETE, model_calls=2)))
        for override in [dict(confidence=None), dict(confidence='uncertain'), dict(action='review'),
                         dict(provider='mock'), dict(model_calls=0), dict(reason='stop_word'),
                         dict(schema_version='8')]:
            self.assertFalse(automatic.eligible(dict(ACTION_DELETE, **override)))
        await self.conn.execute("UPDATE sources SET auto_comments=auto_comments-interval '1 hour'")
        await self.review(verdict=ACTION_DELETE)
        self.job = await self.scalar('SELECT result FROM submissions')
        self.assertTrue(await self.scalar("SELECT automatic FROM moderation_actions WHERE status='pending'"))
        await self.execute()
        self.assertEqual(len(self.deletes), 1)

    async def test_action_without_auto_consent_is_manual(self):
        await self.click(self.rule_button('Автоудаление комментариев'))
        self.assertIsNone(await self.scalar('SELECT auto_comments FROM sources'))
        await self.review(verdict=ACTION_DELETE)
        self.assertFalse(await self.rows('SELECT 1 FROM moderation_actions'))
        self.assertEqual(await self.scalar("SELECT status FROM review_cases WHERE status='open'"), 'open')

    async def test_before_consent_and_uncertain(self):
        await self.review(verdict=CERTAIN)
        await self.conn.execute("UPDATE sources SET auto_comments=auto_comments-interval '1 hour'")
        await self.review(mid=988, verdict=dict(CERTAIN, confidence='uncertain'))
        self.assertFalse(await self.execute())
        self.assertEqual(await self.scalar("SELECT count(*) FROM review_cases WHERE status='open'"), 2)
        for override in [dict(confidence=None), dict(provider='mock'), dict(schema_version='9'),
                         dict(reason='stop_word'), dict(matched_signals=['profanity']),
                         dict(signals=dict(CERTAIN['signals'], needs_context=True))]:
            self.assertFalse(automatic.eligible(dict(CERTAIN, **override)))

    async def test_disabled(self):
        await self.schedule()
        self.guard.rules_key = SecretStr('synthetic-' * 4)
        with patch.object(self.guard, 'rules', side_effect=ApiError('api_timeout')):
            await self.click(self.rule_button('Автоудаление комментариев'))
        self.assertIn('Не удалось загрузить правила', self.edits[-1]['text'])
        self.assertIsNone(await self.scalar('SELECT auto_comments FROM sources'))
        await self.execute()
        self.assertFalse(self.deletes)
        self.assertEqual(await self.scalar("SELECT status FROM review_cases"), 'open')
        self.assertTrue(await self.rows('SELECT 1 FROM notifications'))

    async def test_lost_rights(self):
        await self.schedule()
        self.allowed = False
        await self.execute()
        self.assertFalse(self.deletes)
        self.assertEqual(await self.scalar("SELECT status FROM review_cases"), 'open')

    async def test_timeout_not_repeated(self):
        await self.schedule()
        self.result = 'timeout'
        await self.execute()
        await actions.recover(self.conn, self.now)
        self.assertFalse(await self.execute())
        self.assertEqual(len(self.deletes), 1)
        self.assertEqual(await self.scalar('SELECT status FROM moderation_actions'), 'unknown')

    async def test_stale_job(self):
        await self.schedule()
        self.job['verdict']['confidence'] = 'uncertain'
        await self.execute()
        self.assertFalse(self.deletes)
        self.assertEqual(await self.scalar("SELECT status FROM review_cases"), 'open')

    async def test_edit_cancels_pending(self):
        from support import SCENARIO
        await self.schedule()
        msg = dict(SCENARIO['updates'][3]['message'], text='Исправленный текст')
        await self.receive({'edited_message': msg})
        self.assertFalse(await self.execute())
        self.assertFalse(self.deletes)

    async def test_restart_before_send(self):
        await self.schedule()
        await actions.recover(self.conn, self.now)
        self.assertFalse(await self.execute())
        self.assertEqual(await self.scalar("SELECT status FROM review_cases"), 'open')
        self.assertTrue(await self.rows('SELECT 1 FROM notifications'))
