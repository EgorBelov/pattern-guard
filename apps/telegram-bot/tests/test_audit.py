import io
import json
from contextlib import redirect_stdout
from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import httpx
from pguard_tg.app.cli import export_audit
from pguard_tg.db.delivery import jobs
from pguard_tg.db.review import audit
from pguard_tg.queue import delivery, feedback
from pguard_tg.ui.dialog import DENIED
from support import SCENARIO, job
from ui_support import CHANNEL, OTHER, OWNER, SECOND, UIFlow

REVIEWER, BACKUP = 444444444, 555555555


class TestAudit(UIFlow):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.connect()
        self.settings.behavior.audit_allow_fraction = self.settings.behavior.audit_review_fraction = 1.0

    def api(self, req):
        if req.url.path == '/v1/jobs/batch':
            return httpx.Response(200, json=[self.result])
        if req.url.path == '/v1/feedback':
            self.posted = json.loads(req.content)
            return httpx.Response(200, json={'feedback_id': self.posted['feedback_id']})
        return super().api(req)

    async def seed(self, group, mid=42, comment=False):
        update = deepcopy(SCENARIO['updates'][3 if comment else 0])
        update.pop('update_id')
        if not comment:
            update['channel_post'].update(message_id=mid, text='Синтетический <пост>')
        await self.receive(update)
        submission, = await jobs.claim(self.conn, self.now, submit=True)
        key = uuid4()
        await jobs.finish(self.conn, submission, self.now, status='submitted', job_id=key)
        self.result = job(submission['payload'], key, recommendation=group)
        await delivery.poll_once(self.pool, self.guard, self.settings, clock=self.clock)
        return submission['id']

    async def register(self, user=REVIEWER):
        await self.say(f'/reviewer {CHANNEL} {user}')
        await self.say('/start', user)
        self.assertIn('/audit', self.sent[-1]['text'])

    async def issue(self, user=REVIEWER):
        await self.say('/audit', user)
        card = self.sent[-1]
        self.assertEqual(card['chat_id'], user)
        buttons, = card['reply_markup']['inline_keyboard']
        self.assertEqual([b['text'] for b in buttons], ['Проверить', 'Допустить', 'Не уверен'])
        return len(self.sent), [b['callback_data'] for b in buttons]

    async def test_sampling_once_and_export(self):
        await self.register()
        behavior = self.settings.behavior
        behavior.audit_allow_fraction, behavior.audit_review_fraction = 0.25, 0.75
        with patch('pguard_tg.db.review.audit.random.random', return_value=0.5):
            first = await self.seed('allow')
            await self.seed('review', 43)
        behavior.audit_allow_fraction = 1.0
        await audit.sample(self.conn, first, 'allow', behavior)
        await self.seed('allow', 44)
        self.assertEqual(await self.rows('SELECT sample_class,probability::float8,selected FROM audit_samples '
                                         'ORDER BY submission_id'),
                         [('allow', 0.25, False), ('review', 0.75, True), ('allow', 1.0, True)])
        mid, buttons = await self.issue()
        await self.click(buttons[2], REVIEWER, mid)
        out = io.StringIO()
        with redirect_stdout(out):
            await export_audit(self.url)
        self.assertEqual([json.loads(line) for line in out.getvalue().splitlines()], [
            dict(example_id=1, probability=0.75, sample_class='review', answer='unsure'),
            dict(example_id=2, probability=1.0, sample_class='allow', answer=None),
        ])

    async def test_blind_card_current_binding_and_feedback(self):
        await self.register()
        await self.register(BACKUP)
        self.settings.behavior.audit_allow_fraction = 0.0
        await self.seed('allow')
        await self.seed('review', comment=True)
        mid, buttons = await self.issue()
        text = self.sent[-1]['text']
        self.assertIn('Контекст: Синтетический &lt;пост&gt;', text)
        self.assertNotIn('Рекомендация', text)
        self.assertNotIn('review', text)
        await self.say('/audit', BACKUP)
        self.assertNotIn('reply_markup', self.sent[-1])
        await self.click(buttons[1], BACKUP, mid)
        await self.click(buttons[1], REVIEWER, mid + 1)
        await self.say(buttons[1], REVIEWER)
        new_mid, replacement = await self.issue()
        await self.click(buttons[0], REVIEWER, mid)
        self.assertFalse(await self.rows('SELECT 1 FROM feedback_outbox'))
        await self.click(replacement[1], REVIEWER, new_mid)
        self.assertIn('Рекомендация сервиса: Проверить', self.sent[-1]['text'])
        await self.click(replacement[0], REVIEWER, new_mid)
        self.assertEqual(await self.rows('SELECT answer FROM audit_samples WHERE selected'), [('allow',)])
        self.assertEqual(await self.rows('SELECT status,decision FROM review_cases'), [('open', None)])
        self.assertFalse(await self.rows('SELECT 1 FROM moderation_actions'))
        self.assertEqual(await self.scalar('SELECT count(*) FROM feedback_outbox'), 1)
        self.assertTrue(await feedback.send_once(self.pool, self.guard, self.clock))
        self.assertEqual(self.posted, dict(feedback_id=self.posted['feedback_id'], source='control',
                         job_id=self.result['job_id'], version=1, decision='allow', action_status='not_required'))

    async def test_owner_only_roles_and_revocation(self):
        await self.connect(SECOND, OTHER)
        await self.say(f'/reviewer {CHANNEL} {REVIEWER}', OTHER)
        self.revoked.add((CHANNEL, OWNER))
        await self.say(f'/reviewer {CHANNEL} {REVIEWER}')
        self.revoked.clear()
        for target in [OWNER, OTHER, self.settings.telegram.bot_id]:
            await self.say(f'/reviewer {CHANNEL} {target}')
        self.assertFalse(await self.rows('SELECT 1 FROM connections WHERE cardinality(reviewers)>0'))
        await self.register()
        await self.say(f'/add {CHANNEL} {REVIEWER}')
        await self.say(f'/add {SECOND} {REVIEWER}', OTHER)
        self.assertFalse(await self.rows(f'SELECT 1 FROM connections WHERE {REVIEWER}=ANY(moderators)'))
        await self.seed('allow')
        for command in ['/case 1', '/pending', '/last 1', '/stream', '/stats', '/connections']:
            await self.say(command, REVIEWER)
            self.assertEqual(self.sent[-1]['text'], DENIED)
        mid, buttons = await self.issue()
        await self.say(f'/unreviewer {CHANNEL} {REVIEWER}')
        await self.click(buttons[1], REVIEWER, mid)
        self.assertIsNone(await self.scalar('SELECT reviewer_id FROM audit_samples'))
        await self.register(BACKUP)
        mid, buttons = await self.issue(BACKUP)
        await self.click(buttons[0], BACKUP, mid)
        self.assertEqual(await self.scalar('SELECT answer FROM audit_samples'), 'review')
        self.assertFalse(await self.rows('SELECT 1 FROM review_cases'))

    async def test_failed_send_edit_and_expiry(self):
        await self.register()
        await self.seed('review')
        await self.seed('allow', 43)
        self.error = 'timeout'
        await self.say('/audit', REVIEWER)
        self.error = None
        self.assertFalse(await self.rows('SELECT 1 FROM audit_samples WHERE card_message_id IS NOT NULL'))
        mid, buttons = await self.issue()
        await self.receive({'edited_channel_post': SCENARIO['updates'][0]['channel_post']})
        await self.click(buttons[0], REVIEWER, mid)
        mid, buttons = await self.issue()
        self.now += timedelta(days=8)
        await self.click(buttons[1], REVIEWER, mid)
        await self.say('/audit', REVIEWER)
        self.assertNotIn('reply_markup', self.sent[-1])
        self.assertFalse(await self.rows('SELECT 1 FROM feedback_outbox'))
