"""Run targeted fault injections against one application's isolated test environment."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


CASES = {
    'core': [
        ('moderation/preview.py', 'v.registry_digest != REGISTRY.digest', 'False',
         'test_rule_editor.Management.test_preview_on_same_valid_rows', 'invalid preview sample included'),
        ('moderation/attention.py', 'score >= rule.from_level', 'score > rule.from_level',
         'test_rule_editor.Boundaries.test_all_thresholds', 'wrong threshold boundary'),
        ('api/signatures.py', 'not hmac.compare_digest(expected.encode(), x_rules_signature.encode())', 'False',
         'test_rule_editor.Management.test_access', 'wrong rules access or response'),
        ('storage/rules.py', 'source_key IS NOT DISTINCT FROM %s', '%s::uuid IS NOT NULL',
         'test_rule_versions.RuleVersionTests.test_scope_and_immutability', 'accepted foreign rule version'),
        ('worker/runner.py', 'if job.get("rule_id"):', 'if False:',
         'test_rule_versions.RuleVersionTests.test_template_snapshot_not_worker_configuration',
         'worker ignored pinned template'),
        ('llm/response.py', 'choice.get("finish_reason") != "stop" or ', '',
         'test_gigachat.CloudTests.test_filtered_completion_never_allows', 'filtered completion accepted'),
        ('storage/postgres.py', 'row["version"] != item.version or ', '',
         'test_queue.QueueTests.test_feedback_requires_matching_job_and_decision', 'accepted feedback for wrong version'),
    ],
    'bot': [
        ('pguard_tg/db/sources/rules.py', 'm.expires_at>%s', '%s::timestamptz IS NOT NULL',
         'test_rule_tools.Tools.test_preview_scope_and_retention', 'preview included forbidden message'),
        ('pguard_tg/ui/editor/rules.py', "elif not item['used']:", 'elif False:',
         'test_rule_tools.Tools.test_unactivated_history_cannot_be_applied', 'orphan offered for rollback'),
        ('pguard_tg/ui/editor/rules.py', "expected_request and result.get('request_id') != str(expected_request)", 'False',
         'test_rule_editor.Editor.test_wrong_version_and_rights_lost_after_creation', 'activated substituted version'),
        ('pguard_tg/ui/sources/connections.py', "pairs[0]['owner_id'] != user or ", '',
         'test_rule_editor.Editor.test_owner_and_revocation', 'editor exposed to moderator'),
        ('pguard_tg/intake/ingest.py', 'build_event(row, context, scope.profile_source_key)',
         'build_event(dict(row, intake_version_id=scope.profile_version_id), context, scope.profile_source_key)',
         'test_intake_routes.TestRoutes.test_profile_version_sticks_to_delayed_reply', 'delayed reply changed rules'),
        ('pguard_tg/app/diagnostics.py', ' or not _can_delete(admin):', ':',
         'test_source_moderation.TestSourceModeration.test_actor_permission_and_disable_before_execution',
         'missing actor deletion permission'),
        ('pguard_tg/app/diagnostics.py', 'in {channel, chat} if cid', 'in {channel} if cid',
         'test_source_moderation.TestSourceModeration.test_linked_group_no_inherited_delete_or_channel_only_access',
         'exposed group to channel admin'),
        ('pguard_tg/db/delivery/inbox.py', "if row['message_thread_id'] != message['message_thread_id']:", 'if False:',
         'test_intake_routes.TestRoutes.test_forum_parent_general_and_topic_start', 'cross-topic context'),
        ('pguard_tg/intake/ingest.py', 'if not (scope.comments and scope.chat):', 'if False:',
         'test_intake_routes.TestRoutes.test_unproven_reply_has_no_text_under_partial_consent', 'retained ambiguous text'),
        ('pguard_tg/app/diagnostics.py', 'if expected:', 'if False:',
         'test_onboarding.TestOnboarding.test_unlinked_channel_and_new_link', 'scope expanded at confirmation'),
        ('pguard_tg/ui/sources/connections.py', "if fields.get('moderate_chat') and", 'if False and',
         'test_onboarding.TestOnboarding.test_expired_cancelled_and_forged_chat_consent', 'enabled chat without consent'),
        ('pguard_tg/ui/review/decisions.py', "job.version != row['version'] or ", '',
         'test_delete.TestDelete.test_wrong_version_at_execution', 'deleted wrong version'),
        ('pguard_tg/ui/review/decisions.py', " or job.verdict.recommendation != 'review'", '',
         'test_delete.TestDelete.test_withdrawn_review_at_execution', 'deleted without review'),
    ],
}


def run(test, src, expected=None):
    env = dict(os.environ, PYTHONPATH=f'{src}:tests', PYTHON_DOTENV_DISABLED='1', LLM_PROVIDER='mock')
    result = subprocess.run([sys.executable, '-m', 'unittest', test], env=env, timeout=45,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    output = result.stdout
    if expected is None:
        ok = result.returncode == 0 and output.rstrip().endswith('OK')
    else:
        ok = (result.returncode == 1 and 'FAILED (failures=' in output and 'errors=' not in output
              and any(line.startswith('AssertionError:') and expected in line for line in output.splitlines()))
    if not ok:
        raise SystemExit(f'Unexpected result for {test} (mutation: {expected}):\n{output}')


def main(component):
    for file, before, after, test, expected in CASES[component]:
        run(test, 'src')
        with tempfile.TemporaryDirectory() as tmp:
            src = shutil.copytree('src', Path(tmp) / 'src', ignore=shutil.ignore_patterns('__pycache__'))
            if component == 'bot':
                shutil.copy('config.example.toml', tmp)
                shutil.copytree('migrations', Path(tmp) / 'migrations')
            target = src / file
            code = target.read_text()
            if code.count(before) != 1:
                raise SystemExit(f'Update mutation for {file}: expected one matching site')
            target.write_text(code.replace(before, after))
            run(test, src, expected)
            print(f'Detected: {expected} ({test})')


if __name__ == '__main__':
    main(sys.argv[1])
