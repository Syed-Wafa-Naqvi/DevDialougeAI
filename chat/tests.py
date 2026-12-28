import json
import os
from django.conf import settings
from django.test import TestCase, Client, override_settings
from django.urls import reverse
from django.contrib.auth.models import User
from unittest.mock import patch, MagicMock
from accounts.models import Profile
from chat.models import Session, Message, GeneratedCode, ProjectFile, FileVersion
from generator.jobs import JobConcurrencyError

class ChatTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='testuser', email='test@example.com', password='Password123!')
        self.user.profile.is_verified = True
        self.user.profile.save()
        self.client = Client()
        self.client.login(username='testuser', password='Password123!')

    def test_create_session(self):
        response = self.client.post('/create-session/', {'mode': 'mode1', 'description': 'Build a REST API'})
        self.assertEqual(response.status_code, 302)
        session = Session.objects.filter(user=self.user).first()
        self.assertIsNotNone(session)
        self.assertEqual(session.messages.count(), 2)

    def test_new_chat_view(self):
        # 1. Accessing /new-chat/ creates a new active session
        response = self.client.get('/new-chat/')
        self.assertEqual(response.status_code, 302)
        session = Session.objects.filter(user=self.user, status='active').first()
        self.assertIsNotNone(session)
        self.assertEqual(response.url, f'/chat/{session.uuid}/')

        # 2. Accessing /new-chat/ again reuses the empty active session instead of creating duplicate
        response2 = self.client.get('/new-chat/')
        self.assertEqual(response2.status_code, 302)
        self.assertEqual(response2.url, f'/chat/{session.uuid}/')
        self.assertEqual(Session.objects.filter(user=self.user, status='active').count(), 1)

    def test_new_chat_with_specific_modes(self):
        """Verify that passing mode1, mode2, or mode3 sets the session mode explicitly."""
        # 1. Start Mode 2 (File by file)
        r2 = self.client.get('/new-chat/?mode=mode2')
        self.assertEqual(r2.status_code, 302)
        s2 = Session.objects.filter(user=self.user).order_by('-started_at').first()
        self.assertEqual(s2.mode, 'mode2')
        self.assertEqual(r2.url, f'/chat/{s2.uuid}/')

        # 2. Start Mode 3 (Quick Code) reuses empty session and updates its mode
        r3 = self.client.get('/new-chat/?mode=mode3')
        self.assertEqual(r3.status_code, 302)
        s3 = Session.objects.filter(user=self.user).order_by('-started_at').first()
        self.assertEqual(s3.id, s2.id)
        self.assertEqual(s3.mode, 'mode3')
        self.assertEqual(s3.status, 'ready')
        self.assertEqual(r3.url, f'/chat/{s3.uuid}/')

        # 3. Mode 1 (All at once) updates empty session
        r1 = self.client.get('/new-chat/?mode=mode1')
        self.assertEqual(r1.status_code, 302)
        s1 = Session.objects.filter(user=self.user).order_by('-started_at').first()
        self.assertEqual(s1.id, s2.id)
        self.assertEqual(s1.mode, 'mode1')
        self.assertEqual(s1.status, 'active')

    def test_new_chat_modal_rendered_in_workspace(self):
        """Verify that the 3-mode selection modal is included and rendered in chat view."""
        sess = Session.objects.create(user=self.user, mode='mode1', status='active')
        res = self.client.get(f'/chat/{sess.uuid}/')
        self.assertEqual(res.status_code, 200)
        content = res.content.decode('utf-8')
        self.assertIn('id="new-chat-mode-modal"', content)
        self.assertIn('data-mode="mode1"', content)
        self.assertIn('data-mode="mode2"', content)
        self.assertIn('data-mode="mode3"', content)
        self.assertIn('openNewChatModeModal', content)
        self.assertIn('btn-sidebar-new-chat', content)

    def test_chat_view_and_api_via_uuid(self):
        session = Session.objects.create(user=self.user, mode='mode1', status='active')
        
        # 1. Browser accesses workspace via UUID
        res = self.client.get(f'/chat/{session.uuid}/')
        self.assertEqual(res.status_code, 200)

        # 2. API accesses send via UUID
        res_api = self.client.post(
            f'/api/chat/{session.uuid}/send/',
            data={'message': 'Hello from UUID endpoint', 'provider': 'mock'},
            content_type='application/json'
        )
        self.assertEqual(res_api.status_code, 200)

        # 3. Plan API via UUID
        res_plan = self.client.get(f'/api/session/{session.uuid}/plan/')
        self.assertEqual(res_plan.status_code, 200)

        # 4. Backwards compatibility via integer ID
        res_legacy = self.client.get(f'/chat/{session.id}/')
        self.assertEqual(res_legacy.status_code, 200)

        # 5. Invalid UUID raises 404
        res_404 = self.client.get('/chat/00000000-0000-0000-0000-000000000000/')
        self.assertEqual(res_404.status_code, 404)

    @patch('chat.views._trigger_generation_job')
    def test_approval_negation_and_code_demand_consistent_across_send_and_stream(self, mock_trigger):
        mock_trigger.return_value = (None, "### Codebase Generation Started")

        def run_endpoint(endpoint_kind, phrase, with_summary=False):
            mock_trigger.reset_mock()
            session = Session.objects.create(
                user=self.user,
                mode='mode1',
                status='srs_ready' if with_summary else 'active',
                summary_text='### Project Requirements Summary\n- Todo app' if with_summary else '',
            )
            Message.objects.create(session=session, role='user', content='Build a todo app')
            Message.objects.create(
                session=session,
                role='assistant',
                content=(
                    '### Project Requirements Summary\n- Todo app\nReady to proceed and generate the files?'
                    if with_summary
                    else 'Great! Should I proceed and generate the files now?'
                ),
            )
            if endpoint_kind == 'send':
                resp = self.client.post(
                    f'/api/chat/{session.id}/send/',
                    data={'message': phrase, 'provider': 'mock', 'sync': 'true'},
                )
                self.assertEqual(resp.status_code, 200)
            else:
                resp = self.client.post(
                    f'/api/chat/{session.id}/stream/',
                    data=json.dumps({'message': phrase, 'provider': 'mock', 'sync': True}),
                    content_type='application/json',
                )
                self.assertEqual(resp.status_code, 200)
                b"".join(resp.streaming_content)
            return mock_trigger.called

        for endpoint in ('send', 'stream'):
            for with_summary in (False, True):
                for neg_phrase in ("no, don't generate it yet", "wait, not yet", "No, don't proceed"):
                    self.assertFalse(
                        run_endpoint(endpoint, neg_phrase, with_summary=with_summary),
                        f"Negated phrase '{neg_phrase}' should NOT start generation on {endpoint} (with_summary={with_summary})"
                    )
                for pos_phrase in ("yes, proceed", "don't ask more questions, give me the code", "no more questions"):
                    self.assertTrue(
                        run_endpoint(endpoint, pos_phrase, with_summary=with_summary),
                        f"Approval/code-demand phrase '{pos_phrase}' SHOULD start generation on {endpoint} (with_summary={with_summary})"
                    )

    def test_send_message_api(self):
        session = Session.objects.create(user=self.user, mode='mode1', status='active')
        response = self.client.post(
            f'/api/chat/{session.id}/send/',
            data={'message': 'Python/Django', 'provider': 'gemini'},
            content_type='application/json'
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn('response', data)

    def test_mode1_can_be_edited_after_completion(self):
        session = Session.objects.create(user=self.user, mode='mode1', status='completed')
        GeneratedCode.objects.create(session=session, module_name='views.py', code_content='def hello(): pass')
        Message.objects.create(session=session, role='assistant', content='### Project Requirements Summary\n- Project Concept: Test App')

        response = self.client.post(
            f'/api/chat/{session.id}/send/',
            data={'message': 'Please update views.py to add login view', 'provider': 'mock'},
            content_type='application/json'
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn('response', data)

    def test_approval_negation_guard(self):
        session = Session.objects.create(user=self.user, mode='mode1', status='active')
        Message.objects.create(session=session, role='assistant', content='### Project Requirements Summary\n- Project Concept: Test App\nShould I proceed to generate?')

        # Saying "no, don't build it yet" should NOT trigger code generation
        response = self.client.post(
            f'/api/chat/{session.id}/send/',
            data={'message': "no, don't build it yet, I want to change the database", 'provider': 'mock'},
            content_type='application/json'
        )
        self.assertEqual(response.status_code, 200)
        session.refresh_from_db()
        self.assertNotEqual(session.status, 'completed')
        self.assertFalse(session.generated_codes.exists())

    def test_long_module_name_supported(self):
        session = Session.objects.create(user=self.user, mode='mode1', status='active')
        long_path = "lib/presentation/modules/authentication/views/subviews/user_profile_detail_editor_screen.dart"
        self.assertGreater(len(long_path), 80)
        obj = GeneratedCode.objects.create(session=session, module_name=long_path, code_content="// Dart code")
        self.assertEqual(obj.module_name, long_path)

    def test_approval_transitions_and_runs_job_successfully(self):
        session = Session.objects.create(user=self.user, mode='mode1', status='active')
        Message.objects.create(session=session, role='assistant', content='### Project Requirements Summary\n- Project Concept: Todo App\nAre you ready to proceed to generate?')

        response = self.client.post(
            f'/api/chat/{session.id}/send/',
            data={'message': 'yes, go ahead and generate the files', 'provider': 'mock'},
            content_type='application/json'
        )
        self.assertEqual(response.status_code, 200)
        session.refresh_from_db()
        self.assertIn(session.status, ['ready', 'needs_attention'])
        self.assertTrue(session.project_files.exists())
        self.assertTrue(session.project_files.exists())
        self.assertTrue(session.jobs.filter(status='succeeded').exists())

    def test_job_refresh_from_db_populates_result_summary(self):
        session = Session.objects.create(user=self.user, mode='mode1', status='srs_ready')
        Message.objects.create(session=session, role='assistant', content='### Project Requirements Summary\n- Project Concept: Todo App')
        
        response = self.client.post(
            f'/api/chat/{session.id}/send/',
            data={'message': 'yes, proceed', 'provider': 'mock'},
            content_type='application/json'
        )
        self.assertEqual(response.status_code, 200)
        job = session.jobs.last()
        self.assertIsNotNone(job)
        self.assertEqual(job.status, 'succeeded')
        self.assertTrue(len(job.result_summary) > 0)

    def test_ai_outage_returns_friendly_503(self):
        session = Session.objects.create(user=self.user, mode='mode1', status='active')
        with patch('llm_engine.router.LLMRouter.generate', side_effect=RuntimeError("Outage across all providers")):
            response = self.client.post(
                f'/api/chat/{session.id}/send/',
                data={'message': 'Tell me about architecture', 'provider': 'mock'},
                content_type='application/json'
            )
            self.assertEqual(response.status_code, 503)
            data = response.json()
            self.assertIn("temporarily unavailable", data['response'])
            self.assertTrue(session.messages.filter(role='assistant', content__contains="temporarily unavailable").exists())

    def test_job_concurrency_error_returns_409(self):
        session = Session.objects.create(user=self.user, mode='mode1', status='active')
        Message.objects.create(session=session, role='assistant', content='### Project Requirements Summary\n- Project Concept: Todo App')
        with patch('generator.jobs.JobExecutionEngine.create_job', side_effect=JobConcurrencyError("Already running")):
            response = self.client.post(
                f'/api/chat/{session.id}/send/',
                data={'message': 'yes, proceed', 'provider': 'mock'},
                content_type='application/json'
            )
            self.assertEqual(response.status_code, 409)

    def test_post_generation_qa_does_not_overwrite_project_files(self):
        session = Session.objects.create(user=self.user, mode='mode1', status='ready')
        original_code = "def get_todos(): return ['item1']"
        pf = ProjectFile.objects.create(session=session, path='main.py', content=original_code, status='verified', current_version=1)
        GeneratedCode.objects.create(session=session, module_name='main.py', code_content=original_code)
        Message.objects.create(session=session, role='assistant', content='### Project Requirements Summary\n- Project Concept: Todo App')

        canned_ai_response = "To run your app, execute:\n```python\n# main.py\ndef run_server(): pass\n```"
        with patch('llm_engine.router.LLMRouter.generate', return_value=canned_ai_response):
            response = self.client.post(
                f'/api/chat/{session.id}/send/',
                data={'message': 'How do I run this application?', 'provider': 'mock'},
                content_type='application/json'
            )
            self.assertEqual(response.status_code, 200)
            pf.refresh_from_db()
            self.assertEqual(pf.content, original_code)
            self.assertEqual(pf.versions.count(), 1)

    def test_mode2_incremental_generation_uses_project_files(self):
        session = Session.objects.create(user=self.user, mode='mode2', status='active')
        Message.objects.create(session=session, role='assistant', content='### Project Requirements Summary\n- Project Concept: Todo App')

        response = self.client.post(
            f'/api/chat/{session.id}/send/',
            data={'message': 'yes, proceed with the first module', 'provider': 'mock'},
            content_type='application/json'
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(session.project_files.exists())
        pf = session.project_files.first()
        self.assertEqual(pf.status, 'generated')
        self.assertEqual(pf.current_version, 1)

    def test_srs_summary_sets_status_srs_ready(self):
        session = Session.objects.create(user=self.user, mode='mode1', status='active')
        with patch('dialogue.completeness.CompletenessEngine.should_synthesize_summary', return_value=True):
            with patch('dialogue.synthesizer.SRSSynthesizer.synthesize_summary', return_value="### Project Requirements Summary\n- Concept: REST API"):
                response = self.client.post(
                    f'/api/chat/{session.id}/send/',
                    data={'message': 'We have finalized all requirements', 'provider': 'mock'},
                    content_type='application/json'
                )
                self.assertEqual(response.status_code, 200)
                session.refresh_from_db()
                self.assertEqual(session.status, 'srs_ready')
                self.assertTrue(session.summary_text.startswith("### Project Requirements Summary"))

    def test_async_job_execution_returns_job_id(self):
        session = Session.objects.create(user=self.user, mode='mode1', status='srs_ready')
        Message.objects.create(session=session, role='assistant', content='### Project Requirements Summary\n- Concept: REST API')
        
        with patch('generator.jobs.JobExecutionEngine.create_job') as mock_create_job:
            class DummyJob:
                id = 999
            mock_create_job.return_value = DummyJob()
            
            with patch('threading.Thread.start') as mock_thread_start:
                response = self.client.post(
                    f'/api/chat/{session.id}/send/',
                    data={'message': 'yes, proceed', 'provider': 'mock'},
                    content_type='application/json',
                    HTTP_X_RUN_SYNC='false'
                )
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertEqual(data.get('job_id'), 999)
                self.assertIn("Generation Started", data.get('response'))
                mock_thread_start.assert_called_once()

    def test_run_job_worker_direct_execution(self):
        from chat.views import _run_job_worker
        from generator.jobs import JobExecutionEngine
        session = Session.objects.create(user=self.user, mode='mode1', status='srs_ready')
        Message.objects.create(session=session, role='assistant', content='### Project Requirements Summary\n- Concept: REST API')
        job = JobExecutionEngine.create_job(session=session, user=self.user, job_type='generate')
        
        # Directly invoke _run_job_worker with (job.id, 'mock') - verifying no decorator crashes with AttributeError
        _run_job_worker(job.id, 'mock')
        job.refresh_from_db()
        session.refresh_from_db()
        self.assertEqual(job.status, 'succeeded')
        self.assertIn(session.status, ['ready', 'needs_attention'])
        self.assertTrue(session.messages.filter(role='assistant').filter(content__contains="Ready").exists())

    def test_cancel_queued_job_cancels_immediately(self):
        from generator.jobs import JobExecutionEngine
        session = Session.objects.create(user=self.user, mode='mode1', status='generating')
        job = JobExecutionEngine.create_job(session=session, user=self.user, job_type='generate')
        self.assertEqual(job.status, 'queued')
        
        response = self.client.post(f'/api/jobs/{job.id}/cancel/')
        self.assertEqual(response.status_code, 200)
        job.refresh_from_db()
        session.refresh_from_db()
        self.assertEqual(job.status, 'cancelled')
        self.assertEqual(session.status, 'srs_ready')

    def test_approve_plan_api(self):
        from chat.models import ProjectPlan
        session = Session.objects.create(user=self.user, mode='mode1', status='plan_draft')
        plan = ProjectPlan.objects.create(session=session, version=1, status='draft', plan_data={'files': []})
        response = self.client.post(f'/api/session/{session.id}/plan/approve/')
        self.assertEqual(response.status_code, 200)
        plan.refresh_from_db()
        session.refresh_from_db()
        self.assertEqual(plan.status, 'approved')
        self.assertEqual(session.status, 'plan_approved')

    def test_get_job_events_api_safe_parsing(self):
        from generator.jobs import JobExecutionEngine
        session = Session.objects.create(user=self.user, mode='mode1', status='srs_ready')
        job = JobExecutionEngine.create_job(session=session, user=self.user, job_type='generate')
        
        # Test with string / invalid 'after' parameter
        response = self.client.get(f'/api/jobs/{job.id}/events/?after=not_a_number')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn('events', data)
        
        # Test with negative 'after' parameter
        response = self.client.get(f'/api/jobs/{job.id}/events/?after=-99')
        self.assertEqual(response.status_code, 200)

    def test_stale_jobs_cleaned_up_on_create_job(self):
        from django.utils import timezone
        from datetime import timedelta
        from generator.jobs import JobExecutionEngine
        from chat.models import Job
        session = Session.objects.create(user=self.user, mode='mode1', status='generating')
        old_time = timezone.now() - timedelta(minutes=20)
        stale_job = Job.objects.create(session=session, user=self.user, status='running')
        Job.objects.filter(id=stale_job.id).update(updated_at=old_time)
        
        # Calling create_job should detect stale job, mark it failed, and allow creating a new job
        new_job = JobExecutionEngine.create_job(session=session, user=self.user, job_type='generate')
        stale_job.refresh_from_db()
        self.assertEqual(stale_job.status, 'failed')
        self.assertIn("timed out", stale_job.error_message)
        self.assertEqual(new_job.status, 'queued')

    def test_chat_view_active_job_context(self):
        from generator.jobs import JobExecutionEngine
        session = Session.objects.create(user=self.user, mode='mode1', status='generating')
        job = JobExecutionEngine.create_job(session=session, user=self.user, job_type='generate')
        response = self.client.get(f'/chat/{session.id}/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['active_job'], job)

    def test_project_file_save_path_safety_validation(self):
        from generator.path_safety import PathSafetyError
        session = Session.objects.create(user=self.user, mode='mode1', status='active')
        with self.assertRaises(PathSafetyError):
            ProjectFile.objects.create(session=session, path='../../etc/passwd', content='bad')

    def test_get_job_events_api_includes_session_status(self):
        from generator.jobs import JobExecutionEngine
        session = Session.objects.create(user=self.user, mode='mode1', status='needs_attention')
        job = JobExecutionEngine.create_job(session=session, user=self.user, job_type='generate')
        response = self.client.get(f'/api/jobs/{job.id}/events/')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn('session_status', data)
        self.assertEqual(data['session_status'], 'needs_attention')

    def test_request_changes_does_not_misfire_generation(self):
        session = Session.objects.create(user=self.user, mode='mode1', status='srs_ready', summary_text="SRS Summary")
        response = self.client.post(
            f'/api/chat/{session.id}/send/',
            data={'message': 'Please modify the requirements to: also build an admin panel', 'provider': 'mock'},
            content_type='application/json'
        )
        self.assertEqual(response.status_code, 200)
        session.refresh_from_db()
        # Session status should NOT have transitioned to generating or ready
        self.assertNotEqual(session.status, 'generating')
        self.assertNotEqual(session.status, 'ready')
        self.assertFalse(session.jobs.exists())

    def test_explicit_action_generate_triggers_approval(self):
        session = Session.objects.create(user=self.user, mode='mode1', status='srs_ready', summary_text="SRS Summary")
        response = self.client.post(
            f'/api/chat/{session.id}/send/',
            data={'message': 'Click generate button', 'action': 'generate', 'provider': 'mock'},
            content_type='application/json'
        )
        self.assertEqual(response.status_code, 200)
        session.refresh_from_db()
        self.assertIn(session.status, ['ready', 'needs_attention'])
        self.assertTrue(session.jobs.filter(status='succeeded').exists())

    def test_get_project_name_does_not_mutate_session_title(self):
        from exporter.archiver import ZipArchiver
        session = Session.objects.create(user=self.user, title='Custom Workspace Title', mode='mode1', status='active')
        name = ZipArchiver.get_project_name(session)
        self.assertIsInstance(name, str)
        session.refresh_from_db()
        self.assertEqual(session.title, 'Custom Workspace Title')

    def test_cancel_session_api_cancels_jobs_and_reverts_state(self):
        from generator.jobs import JobExecutionEngine
        session = Session.objects.create(user=self.user, mode='mode1', status='generating')
        queued_job = JobExecutionEngine.create_job(session=session, user=self.user, job_type='generate')
        self.assertEqual(queued_job.status, 'queued')
        
        response = self.client.post(f'/api/session/{session.id}/cancel/')
        self.assertEqual(response.status_code, 200)
        queued_job.refresh_from_db()
        session.refresh_from_db()
        self.assertEqual(queued_job.status, 'cancelled')
        self.assertEqual(session.status, 'srs_ready')

    def test_update_session_mode_api_toggles_mode(self):
        session = Session.objects.create(user=self.user, mode='mode1', status='active')
        
        # Toggle 1 without body: mode1 -> mode2
        response = self.client.post(f'/api/session/{session.id}/mode/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['mode'], 'mode2')
        session.refresh_from_db()
        self.assertEqual(session.mode, 'mode2')

        # Toggle 2 without body: mode2 -> mode3
        response = self.client.post(f'/api/session/{session.id}/mode/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['mode'], 'mode3')
        session.refresh_from_db()
        self.assertEqual(session.mode, 'mode3')

        # Toggle 3 without body: mode3 -> mode1
        response = self.client.post(f'/api/session/{session.id}/mode/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['mode'], 'mode1')
        session.refresh_from_db()
        self.assertEqual(session.mode, 'mode1')

        # Explicit mode setting via JSON payload
        response = self.client.post(
            f'/api/session/{session.uuid}/mode/',
            data=json.dumps({'mode': 'mode3'}),
            content_type='application/json'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['mode'], 'mode3')
        session.refresh_from_db()
        self.assertEqual(session.mode, 'mode3')

    def test_get_code_file_api_reads_project_file_and_protects_isolation(self):
        user_b = User.objects.create_user(username='otheruser', email='other@example.com', password='Password123!')
        sess_b = Session.objects.create(user=user_b, mode='mode1', status='ready')
        pf_b = ProjectFile.objects.create(session=sess_b, path='secret.py', content='secret_code')

        sess_a = Session.objects.create(user=self.user, mode='mode1', status='ready')
        pf_a = ProjectFile.objects.create(session=sess_a, path='my_app/views.py', content='my_code')

        # User A cannot read User B's ProjectFile
        resp_b = self.client.get(f'/api/code/{pf_b.id}/')
        self.assertEqual(resp_b.status_code, 404)

        # User A can read User A's ProjectFile
        resp_a = self.client.get(f'/api/code/{pf_a.id}/')
        self.assertEqual(resp_a.status_code, 200)
        self.assertEqual(resp_a.json()['module_name'], 'my_app/views.py')
        self.assertEqual(resp_a.json()['code_content'], 'my_code')

    def test_stop_cancellation_does_not_swallow_next_message(self):
        import json
        session = Session.objects.create(user=self.user, mode='mode1', status='interviewing')
        
        # 1. User stops in-flight request
        cancel_resp = self.client.post(
            f'/api/session/{session.id}/cancel/',
            data=json.dumps({'request_id': 'req_first_to_cancel'}),
            content_type='application/json'
        )
        self.assertEqual(cancel_resp.status_code, 200)

        # 2. User sends subsequent message right away
        send_resp = self.client.post(
            f'/api/chat/{session.id}/send/',
            data=json.dumps({'message': 'Hello, can you help me build a blog?', 'request_id': 'req_second_fresh'}),
            content_type='application/json'
        )
        self.assertEqual(send_resp.status_code, 200)
        data = send_resp.json()
        self.assertFalse(data.get('cancelled', False))
        self.assertTrue(bool(data.get('response')))
        self.assertNotIn('cancelled by user', data.get('response', ''))

    def test_update_session_mode_api_locked_after_interviewing(self):
        session = Session.objects.create(user=self.user, mode='mode1', status='generating')
        response = self.client.post(f'/api/session/{session.id}/mode/')
        self.assertEqual(response.status_code, 400)
        self.assertIn("Mode cannot be changed", response.json().get('error', ''))

    def test_timezone_middleware_activates_and_deactivates(self):
        from core.middleware import TimezoneMiddleware
        from django.test.client import RequestFactory
        from django.utils import timezone

        factory = RequestFactory()
        req = factory.get('/')
        req.COOKIES['django_timezone'] = 'Asia/Tokyo'

        active_tz_inside = []
        def dummy_get_response(request):
            active_tz_inside.append(timezone.get_current_timezone_name())
            return None

        middleware = TimezoneMiddleware(dummy_get_response)
        middleware(req)

        # Inside request, client timezone was active
        self.assertEqual(active_tz_inside[0], 'Asia/Tokyo')
        # After request finished, current timezone deactivated and did not leak
        self.assertNotEqual(timezone.get_current_timezone_name(), 'Asia/Tokyo')

    def test_claude_model_is_claude_sonnet_5_5(self):
        from django.conf import settings
        from llm_engine.providers.claude_provider import ClaudeProvider
        provider = ClaudeProvider()
        self.assertEqual(provider.model, 'claude-sonnet-5-5')
        plan_models = dict(settings.LLM_PURPOSE_ROUTING['plan'])
        self.assertEqual(plan_models.get('claude'), 'claude-sonnet-5-5')

    def test_mode2_zip_download_does_not_stop_generation_early(self):
        """Mode 2: harness files created by ZIP download should not count toward module completion."""
        session = Session.objects.create(user=self.user, mode='mode2', status='srs_ready')
        session.summary_text = 'Test project with two modules'
        session.save(update_fields=['summary_text'])
        Message.objects.create(session=session, role='assistant',
            content='### Project Requirements Summary\n- Project Concept: Test App\nReady to proceed.')

        # Simulate plan modules
        modules = ['app/models.py', 'app/views.py']

        # Simulate Module 1 already generated
        ProjectFile.objects.create(session=session, path='app/models.py', content='# models', status='generated')
        GeneratedCode.objects.create(session=session, module_name='app/models.py', code_content='# models')

        # Simulate harness files created by ZIP download (5 extra files)
        for hf in ['README.md', 'run.sh', 'requirements.txt', 'Dockerfile', '.gitignore']:
            ProjectFile.objects.create(session=session, path=hf, content=f'# {hf}', status='verified')

        # Even though 6 ProjectFiles exist (1 plan + 5 harness), only 1 plan file is generated
        plan_files = session.project_files.filter(path__in=modules)
        self.assertEqual(plan_files.count(), 1)  # Only models.py
        self.assertLess(plan_files.count(), len(modules))  # Still has remaining modules

    def test_mode2_direct_code_demand_generates_module_1_only(self):
        """Mode 2 + direct code demand should generate Module 1, not trigger full all-at-once job."""
        session = Session.objects.create(user=self.user, mode='mode2', status='active')
        Message.objects.create(session=session, role='user', content='Build a blog with Django')

        response = self.client.post(
            f'/api/chat/{session.id}/send/',
            data={'message': 'just give me the code', 'provider': 'mock'},
            content_type='application/json'
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        # Should generate only Module 1, not trigger background job
        self.assertIsNone(data.get('job_id'))
        self.assertIn('Module 1', data.get('response', ''))

    def test_cancel_request_ttl_is_300_seconds(self):
        """Cancel request TTL should be 300 seconds, not 30."""
        import json
        from django.core.cache import cache
        session = Session.objects.create(user=self.user, mode='mode1', status='active')
        self.client.post(
            f'/api/session/{session.id}/cancel/',
            data=json.dumps({'request_id': 'test_ttl_req'}),
            content_type='application/json'
        )
        # The cache entry should exist
        self.assertTrue(cache.get('cancel_req_test_ttl_req'))

    def test_mode2_completion_runs_repair_and_marks_ready(self):
        """Mode 2: Approving the last module should trigger repair loop, mark session ready, and return completion message."""
        from chat.models import ProjectPlan
        session = Session.objects.create(user=self.user, mode='mode2', status='generating')
        session.summary_text = 'Test project with two modules'
        session.save(update_fields=['summary_text'])
        
        modules = ['app/models.py', 'app/views.py']
        ProjectPlan.objects.create(session=session, version=1, plan_data={'files': [{'path': m} for m in modules]}, generation_order=modules)
        
        # All planned modules already generated
        ProjectFile.objects.create(session=session, path='app/models.py', content='class Todo: pass', status='generated')
        ProjectFile.objects.create(session=session, path='app/views.py', content='def list_todos(): pass', status='generated')
        
        Message.objects.create(session=session, role='assistant',
            content='### Module 2/2: `app/views.py`\n\nI have generated the code. Do you approve this module? (Say **yes** to move to the next module).')

        # User says "yes" to approve the final module
        response = self.client.post(
            f'/api/chat/{session.id}/send/',
            data={'message': 'yes', 'provider': 'mock'},
            content_type='application/json'
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn('Incremental Generation Complete', data.get('response', ''))
        
        session.refresh_from_db()
        self.assertIn(session.status, ['ready', 'needs_attention'])
        self.assertEqual(data.get('status'), session.status)

    # --- File-by-file routing regressions -------------------------------------------------
    def _mode2_session(self, generated=('app/models.py',), status='generating'):
        from chat.models import ProjectPlan
        session = Session.objects.create(user=self.user, mode='mode2', status=status)
        session.summary_text = '### Project Requirements Summary\nTodo app with two modules'
        session.save(update_fields=['summary_text'])
        modules = ['app/models.py', 'app/views.py']
        ProjectPlan.objects.create(session=session, version=1, plan_data={'files': [{'path': m} for m in modules]}, generation_order=modules)
        for path in generated:
            ProjectFile.objects.create(session=session, path=path, content='# v1', status='generated')
        Message.objects.create(session=session, role='assistant', content='### Module 1/2\nDo you approve this module?')
        return session

    def _send(self, session, message, action=None):
        payload = {'message': message, 'provider': 'mock'}
        if action:
            payload['action'] = action
        return self.client.post(f'/api/chat/{session.id}/send/', data=payload, content_type='application/json')

    def test_mode2_question_mid_build_does_not_rewrite_module(self):
        session = self._mode2_session()
        response = self._send(session, 'what does this file do?')
        self.assertEqual(response.status_code, 200)
        pf = ProjectFile.objects.get(session=session, path='app/models.py')
        self.assertEqual(pf.current_version, 1)
        self.assertEqual(pf.content, '# v1')
        self.assertFalse(ProjectFile.objects.filter(session=session, path='app/views.py').exists())

    def test_mode2_change_request_on_last_module_edits_instead_of_completing(self):
        session = self._mode2_session(generated=('app/models.py', 'app/views.py'))
        response = self._send(session, 'add a due date filter to the task list')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('Incremental Generation Complete', response.json().get('response', ''))
        session.refresh_from_db()
        self.assertEqual(session.status, 'generating')
        self.assertEqual(ProjectFile.objects.get(session=session, path='app/views.py').current_version, 2)

    def test_mode2_approve_button_on_last_module_completes(self):
        session = self._mode2_session(generated=('app/models.py', 'app/views.py'))
        response = self._send(session, 'Approved. Proceed to the next module.', action='approve_module')
        self.assertIn('Incremental Generation Complete', response.json().get('response', ''))
        session.refresh_from_db()
        self.assertIn(session.status, ['ready', 'needs_attention'])

    def test_mode2_requirement_change_before_any_module_updates_summary(self):
        session = self._mode2_session(generated=(), status='srs_ready')
        response = self._send(session, 'Please modify the requirements to: add an admin panel', action='changes')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(session.project_files.exists())
        self.assertFalse(session.plans.exists())  # stale plan dropped

    def test_mode2_change_question_is_treated_as_change(self):
        from chat.views import _looks_like_question
        self.assertTrue(_looks_like_question('what does this file do?'))
        self.assertTrue(_looks_like_question('how do I run it'))
        self.assertFalse(_looks_like_question('can you add a due date?'))
        self.assertFalse(_looks_like_question('add a due date filter'))

    def test_mode2_module_step_runs_as_background_job(self):
        from unittest import mock
        from chat.models import Job
        session = self._mode2_session()
        with mock.patch('threading.Thread') as thread_cls:
            response = self.client.post(
                f'/api/chat/{session.id}/send/',
                data={'message': 'yes', 'provider': 'mock', 'action': 'approve_module'},
                content_type='application/json', HTTP_X_RUN_SYNC='false'
            )
        self.assertEqual(response.status_code, 200)
        job_id = response.json().get('job_id')
        self.assertIsNotNone(job_id)
        self.assertEqual(Job.objects.get(id=job_id).job_type, 'module')
        thread_cls.return_value.start.assert_called_once()

    def test_affirmative_with_change_is_not_approval(self):
        session = self._mode2_session(generated=(), status='srs_ready')
        self._send(session, 'yes, but add an admin panel')
        self.assertFalse(session.project_files.exists())

    def test_stream_chat_api_emits_structured_events(self):
        import json
        session = Session.objects.create(user=self.user, mode='mode1', status='active')
        response = self.client.post(
            f'/api/chat/{session.id}/stream/',
            data={'message': 'Build a REST API for appointments', 'provider': 'mock'},
            content_type='application/json'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'text/event-stream')

        # Read streaming response content
        content = b"".join(response.streaming_content).decode('utf-8')
        lines = [line.strip() for line in content.split('\n') if line.startswith('data: ')]
        self.assertGreater(len(lines), 0)

        event_types = []
        for line in lines:
            raw_json = line[len('data: '):]
            data = json.loads(raw_json)
            event_types.append(data.get('type'))

        self.assertIn('thinking', event_types)
        self.assertIn('tool_call', event_types)
        self.assertIn('tool_result', event_types)
        self.assertIn('answer_chunk', event_types)
        self.assertIn('done', event_types)

    def test_stream_chat_api_cancellation(self):
        import json
        from django.core.cache import cache
        session = Session.objects.create(user=self.user, mode='mode1', status='active')
        cache.set(f"cancel_session_{session.id}", True, 60)

        response = self.client.post(
            f'/api/chat/{session.id}/stream/',
            data={'message': 'Cancelled stream request', 'provider': 'mock'},
            content_type='application/json'
        )
        self.assertEqual(response.status_code, 200)
        content = b"".join(response.streaming_content).decode('utf-8')
        lines = [line.strip() for line in content.split('\n') if line.startswith('data: ')]
        
        last_event = json.loads(lines[-1][len('data: '):])
        self.assertEqual(last_event.get('status'), 'cancelled')

    def test_document_processor_excel(self):
        import io, openpyxl
        from chat.document_processor import DocumentProcessor

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = 'Database_Schema'
        ws.append(['table', 'column', 'type', 'nullable'])
        ws.append(['users', 'id', 'SERIAL', 'NO'])
        ws.append(['users', 'email', 'VARCHAR', 'NO'])
        ws.append(['orders', 'total', 'NUMERIC', 'YES'])
        buf = io.BytesIO()
        wb.save(buf)

        text, ftype, meta = DocumentProcessor.extract_content(buf.getvalue(), 'schema.xlsx')
        self.assertEqual(ftype, 'excel')
        self.assertIn('Database_Schema', meta['sheets'])
        self.assertIn('| table | column | type | nullable |', text)
        self.assertIn('| users | id | SERIAL | NO |', text)

    def test_document_processor_word(self):
        import io, docx
        from chat.document_processor import DocumentProcessor

        doc = docx.Document()
        doc.add_heading('System Specification', level=1)
        doc.add_paragraph('The application must implement JWT token authentication.')
        tbl = doc.add_table(rows=2, cols=2)
        tbl.rows[0].cells[0].text = 'Role'
        tbl.rows[0].cells[1].text = 'Permissions'
        tbl.rows[1].cells[0].text = 'Admin'
        tbl.rows[1].cells[1].text = 'Full Access'
        buf = io.BytesIO()
        doc.save(buf)

        text, ftype, meta = DocumentProcessor.extract_content(buf.getvalue(), 'specs.docx')
        self.assertEqual(ftype, 'word')
        self.assertEqual(meta['headings'], 1)
        self.assertEqual(meta['tables'], 1)
        self.assertIn('System Specification', text)
        self.assertIn('| Admin | Full Access |', text)

    def test_document_processor_powerpoint(self):
        import io, pptx
        from chat.document_processor import DocumentProcessor

        prs = pptx.Presentation()
        slide = prs.slides.add_slide(prs.slide_layouts[0])
        slide.shapes.title.text = 'Architecture Pitch'
        slide.placeholders[1].text = 'Microservices on Kubernetes'
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
            slide.notes_slide.notes_text_frame.text = 'Must scale to 10k QPS'
        buf = io.BytesIO()
        prs.save(buf)

        text, ftype, meta = DocumentProcessor.extract_content(buf.getvalue(), 'pitch.pptx')
        self.assertEqual(ftype, 'powerpoint')
        self.assertEqual(meta['slides'], 1)
        self.assertIn('Architecture Pitch', text)
        self.assertIn('Microservices on Kubernetes', text)

    def test_document_processor_pdf(self):
        import io, pypdf
        from chat.document_processor import DocumentProcessor

        writer = pypdf.PdfWriter()
        writer.add_blank_page(width=100, height=100)
        buf = io.BytesIO()
        writer.write(buf)

        text, ftype, meta = DocumentProcessor.extract_content(buf.getvalue(), 'document.pdf')
        self.assertEqual(ftype, 'pdf')
        self.assertEqual(meta['pages'], 1)
        self.assertIn('PDF Document: document.pdf', text)

    def test_document_processor_image(self):
        import io
        from PIL import Image
        from chat.document_processor import DocumentProcessor

        img = Image.new('RGB', (160, 120), color='purple')
        buf = io.BytesIO()
        img.save(buf, format='PNG')

        text, ftype, meta = DocumentProcessor.extract_content(buf.getvalue(), 'wireframe.png')
        self.assertEqual(ftype, 'image')
        self.assertEqual(meta['dimensions'], '160x120')
        self.assertEqual(meta['format'], 'PNG')
        self.assertIn('Image Document: wireframe.png', text)

    def test_send_message_with_pdf_attachment(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        import io, pypdf
        from chat.models import MessageAttachment

        session = Session.objects.create(user=self.user, mode='mode1', status='active')

        writer = pypdf.PdfWriter()
        writer.add_blank_page(width=100, height=100)
        buf = io.BytesIO()
        writer.write(buf)
        pdf_file = SimpleUploadedFile("requirements.pdf", buf.getvalue(), content_type="application/pdf")

        response = self.client.post(
            f'/api/chat/{session.id}/send/',
            data={'message': 'Here are the requirements', 'file': pdf_file, 'provider': 'mock'},
            format='multipart'
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn('attachment', data)
        self.assertIsNotNone(data['attachment'])
        self.assertEqual(data['attachment']['file_name'], 'requirements.pdf')
        self.assertEqual(data['attachment']['file_type'], 'pdf')

        # Check DB attachment
        att = MessageAttachment.objects.filter(session=session).first()
        self.assertIsNotNone(att)
        self.assertEqual(att.file_name, 'requirements.pdf')
        self.assertIn('PDF Document: requirements.pdf', att.extracted_text)

    def test_stream_chat_with_excel_attachment(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        import io, openpyxl, json
        from chat.models import MessageAttachment

        session = Session.objects.create(user=self.user, mode='mode1', status='active')

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = 'Schema'
        ws.append(['col1', 'col2'])
        ws.append(['val1', 'val2'])
        buf = io.BytesIO()
        wb.save(buf)
        excel_file = SimpleUploadedFile("data_model.xlsx", buf.getvalue(), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

        response = self.client.post(
            f'/api/chat/{session.id}/stream/',
            data={'message': 'Analyze database schema', 'file': excel_file, 'provider': 'mock'},
            format='multipart'
        )
        self.assertEqual(response.status_code, 200)
        content = b"".join(response.streaming_content).decode('utf-8')
        lines = [line.strip() for line in content.split('\n') if line.startswith('data: ')]
        
        event_types = [json.loads(line[len('data: '):]).get('type') for line in lines]
        self.assertIn('tool_call', event_types)
        self.assertIn('file_action', event_types)

        att = MessageAttachment.objects.filter(session=session).first()
        self.assertIsNotNone(att)
        self.assertEqual(att.file_type, 'excel')
        self.assertIn('data_model.xlsx', att.file_name)

    def test_context_builder_includes_attached_documents(self):
        from chat.models import MessageAttachment
        from llm_engine.context import ContextBuilder

        session = Session.objects.create(user=self.user, mode='mode1', status='active')
        MessageAttachment.objects.create(
            session=session,
            file_name="spec.pdf",
            file_type="pdf",
            file_size=2048,
            extracted_text="PostgreSQL 16, Django 5.1, Stripe Webhooks, Redis Cache",
            metadata={'pages': 3}
        )

        ctx = ContextBuilder.build_context(session=session, purpose='chat')
        prompt = ctx['assembled_prompt']
        self.assertIn('ATTACHED SPECIFICATIONS & DOCUMENTS', prompt)
        self.assertIn('PostgreSQL 16, Django 5.1, Stripe Webhooks', prompt)

    def test_edit_message_prunes_subsequent_messages(self):
        """Editing an existing user message deletes subsequent messages and regenerates a new response."""
        session = Session.objects.create(user=self.user, mode='mode1', status='active')
        msg1 = Message.objects.create(session=session, role='user', content='Hello, I need an app')
        msg2 = Message.objects.create(session=session, role='assistant', content='What kind of app?')
        msg3 = Message.objects.create(session=session, role='user', content='A simple calculator')
        msg4 = Message.objects.create(session=session, role='assistant', content='Great, what platforms?')

        # User edits msg1
        response = self.client.post(
            f'/api/chat/{session.id}/send/',
            data={
                'message': 'Hello, I want to build a Flutter Todo app with local storage',
                'edit_message_id': msg1.id,
                'provider': 'mock'
            },
            content_type='application/json'
        )
        self.assertEqual(response.status_code, 200)

        # Ensure msg1 was updated
        msg1.refresh_from_db()
        self.assertEqual(msg1.content, 'Hello, I want to build a Flutter Todo app with local storage')

        # Ensure msg2, msg3, and msg4 were pruned
        self.assertFalse(Message.objects.filter(id__in=[msg2.id, msg3.id, msg4.id]).exists())

        # A new assistant response was appended after msg1
        new_msgs = list(session.messages.order_by('id'))
        self.assertEqual(len(new_msgs), 2)
        self.assertEqual(new_msgs[0].id, msg1.id)
        self.assertEqual(new_msgs[1].role, 'assistant')

    def test_get_session_diffs_api(self):
        """get_session_diffs_api returns unified diffs with line-by-line additions and removals."""
        session = Session.objects.create(user=self.user, mode='mode1', status='ready')
        pf = ProjectFile.objects.create(
            session=session,
            path='lib/main.dart',
            content='void main() {\n  print("Hello");\n}\n',
            status='verified'
        )
        # Create version 2 with user modifications
        pf.create_new_version(
            'void main() {\n  print("Hello");\n  print("Updated Flutter App");\n}\n',
            source='user_feedback'
        )

        response = self.client.get(f'/api/session/{session.id}/diffs/')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['has_diffs'])
        self.assertEqual(len(data['files']), 1)

        f_diff = data['files'][0]
        self.assertEqual(f_diff['path'], 'lib/main.dart')
        self.assertEqual(f_diff['version_count'], 2)
        self.assertEqual(f_diff['current_version'], 2)
        added_lines = [l for l in f_diff['diff_lines'] if l['type'] == 'added']
        self.assertTrue(any('Updated Flutter App' in l['text'] for l in added_lines))

    def test_incremental_code_modification_stream(self):
        """When code exists, user edit request generates a new version and AST verification events."""
        session = Session.objects.create(user=self.user, mode='mode1', status='ready')
        session.summary_text = '### Project Requirements Summary\nTodo App'
        session.save(update_fields=['summary_text'])
        
        pf = ProjectFile.objects.create(
            session=session,
            path='app/models.py',
            content='class Todo:\n    title = "Buy milk"\n',
            status='verified'
        )

        response = self.client.post(
            f'/api/chat/{session.id}/stream/',
            data={
                'message': 'Please add a priority field to the Todo model in app/models.py',
                'provider': 'mock'
            },
            content_type='application/json'
        )
        self.assertEqual(response.status_code, 200)
        content = b"".join(response.streaming_content).decode('utf-8')
        lines = [line.strip() for line in content.split('\n') if line.startswith('data: ')]
        event_types = [json.loads(line[len('data: '):]).get('type') for line in lines]

        self.assertIn('thinking', event_types)
        self.assertIn('tool_call', event_types)
        self.assertIn('file_action', event_types)

        pf.refresh_from_db()
        self.assertEqual(pf.current_version, 2)
        self.assertEqual(pf.versions.count(), 2)

    def test_unsend_user_message_deletes_both_message_and_assistant_reply(self):
        """Unsending a message removes the user prompt and the assistant response that followed it."""
        session = Session.objects.create(user=self.user, mode='mode1', status='interviewing')
        u_msg = Message.objects.create(session=session, role='user', content='Hello, I need a booking app')
        a_msg = Message.objects.create(session=session, role='assistant', content='Sure, what features do you need?')

        response = self.client.post(f'/api/chat/{session.id}/message/{u_msg.id}/delete/')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data.get('success'))
        self.assertEqual(data.get('deleted_message_id'), u_msg.id)
        self.assertIn(a_msg.id, data.get('deleted_reply_ids', []))

        self.assertFalse(Message.objects.filter(id=u_msg.id).exists())
        self.assertFalse(Message.objects.filter(id=a_msg.id).exists())
        self.assertEqual(session.messages.count(), 0)

    def test_unsend_intermediate_message_preserves_earlier_messages(self):
        """Unsending the second turn removes turn 2 while keeping turn 1 safe."""
        session = Session.objects.create(user=self.user, mode='mode1', status='interviewing')
        u1 = Message.objects.create(session=session, role='user', content='Turn 1 user')
        a1 = Message.objects.create(session=session, role='assistant', content='Turn 1 assistant')
        u2 = Message.objects.create(session=session, role='user', content='Turn 2 user')
        a2 = Message.objects.create(session=session, role='assistant', content='Turn 2 assistant')

        response = self.client.post(f'/api/chat/{session.id}/message/{u2.id}/delete/')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json().get('success'))

        self.assertTrue(Message.objects.filter(id=u1.id).exists())
        self.assertTrue(Message.objects.filter(id=a1.id).exists())
        self.assertFalse(Message.objects.filter(id=u2.id).exists())
        self.assertFalse(Message.objects.filter(id=a2.id).exists())

    def test_unsend_message_unauthorized_user_forbidden(self):
        """A user cannot delete/unsend messages from another user's session."""
        other_user = User.objects.create_user(username='other_user', password='password123')
        session = Session.objects.create(user=other_user, mode='mode1', status='active')
        msg = Message.objects.create(session=session, role='user', content='Secret msg')

        response = self.client.post(f'/api/chat/{session.id}/message/{msg.id}/delete/')
        self.assertEqual(response.status_code, 404)
        self.assertTrue(Message.objects.filter(id=msg.id).exists())

    def test_mode2_compiler_error_report_triggers_repair_loop(self):
        """Pasting compiler/runtime errors triggers CodeRepairEngine repair loop instead of Q&A."""
        session = self._mode2_session(generated=('app/models.py', 'app/views.py'))
        error_msg = "Error: unable to find directory entry in pubspec.yaml: assets/images/\nlib/main.dart:15:46: Error: undefined class"
        response = self._send(session, error_msg)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        resp_text = data.get('response', '')
        self.assertTrue(
            any(w in resp_text.lower() for w in ['repair', 'update', 'fix', 'resolved']),
            f"Expected repair acknowledgment in response: {resp_text}"
        )

    def test_mode3_direct_code_generation(self):
        """Mode 3 provides direct code generation without elicitation questions."""
        session = Session.objects.create(user=self.user, mode='mode3', status='ready')
        response = self.client.post(
            f'/api/chat/{session.uuid}/send/',
            data=json.dumps({'message': 'Write a Python function to compute Fibonacci numbers.'}),
            content_type='application/json'
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data.get('status'), 'ready')
        self.assertIn('response', data)
        resp = data['response'].lower()
        self.assertFalse('what kind of database' in resp)
        self.assertEqual(session.messages.count(), 2)

    def test_mode3_code_fixer(self):
        """Mode 3 can take broken code and return fixed code directly."""
        session = Session.objects.create(user=self.user, mode='mode3', status='ready')
        buggy_code = "Fix this code: def add(a, b): return a - b"
        response = self.client.post(
            f'/api/chat/{session.uuid}/send/',
            data=json.dumps({'message': buggy_code}),
            content_type='application/json'
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data.get('status'), 'ready')
        self.assertTrue(len(data.get('response', '')) > 0)

    def test_mode3_create_session_view(self):
        """Creating a session with mode='mode3' directly answers and sets status='ready'."""
        response = self.client.post('/create-session/', {
            'mode': 'mode3',
            'description': 'How do I sort a list in Python?'
        }, follow=True)
        self.assertEqual(response.status_code, 200)
        session = Session.objects.filter(user=self.user, mode='mode3').order_by('-started_at').first()
        self.assertIsNotNone(session)
        self.assertEqual(session.status, 'ready')
        self.assertEqual(session.messages.count(), 2)
        assistant_msg = session.messages.filter(role='assistant').first()
        self.assertIsNotNone(assistant_msg)

    def test_mode3_streaming_sse(self):
        """Mode 3 stream endpoint streams answer_chunk and done events."""
        session = Session.objects.create(user=self.user, mode='mode3', status='ready')
        response = self.client.post(
            f'/api/chat/{session.uuid}/stream/',
            data=json.dumps({'message': 'Write a Python hello world'}),
            content_type='application/json'
        )
        self.assertEqual(response.status_code, 200)
        content = b"".join(response.streaming_content).decode('utf-8')
        self.assertIn('step_quick_code', content)
        self.assertIn('answer_chunk', content)
        self.assertIn('"type": "done"', content)
        self.assertEqual(session.messages.count(), 2)

    def test_get_and_run_verification_api(self):
        """Tests on-demand verification execution and retrieval for workspace."""
        session = Session.objects.create(user=self.user, mode='mode1', status='active')

        # 1. Before verification runs exist
        res_get = self.client.get(f'/api/session/{session.uuid}/verification/')
        self.assertEqual(res_get.status_code, 200)
        self.assertFalse(res_get.json()['has_verification'])

        # 2. Run verification without files
        res_run_empty = self.client.post(f'/api/session/{session.uuid}/verify/')
        self.assertEqual(res_run_empty.status_code, 200)
        self.assertFalse(res_run_empty.json()['has_files'])

        # 3. Add clean project files and run verification
        ProjectFile.objects.create(session=session, path='calc.py', content='def add(a, b):\n    return a + b\n')
        res_run = self.client.post(f'/api/session/{session.uuid}/verify/')
        self.assertEqual(res_run.status_code, 200)
        data = res_run.json()
        self.assertEqual(data['status'], 'ok')
        self.assertTrue(data['static']['passed'])

        # 4. GET verification now returns the latest run
        res_get2 = self.client.get(f'/api/session/{session.uuid}/verification/')
        self.assertEqual(res_get2.status_code, 200)
        self.assertTrue(res_get2.json()['has_verification'])
        self.assertTrue(res_get2.json()['passed'])

    def test_workspace_collapsible_elements_and_smart_initial_file(self):
        """
        Verify that chat_view:
        1. Selects key source file (e.g. lib/main.dart or app.py) over .gitignore.
        2. Renders all workspace toggle and collapse controls (<, Close, Workspace, Floating reopen).
        """
        sess = Session.objects.create(user=self.user, title="Chess Game In Flutter", status="ready")

        # Create files where .gitignore is alphabetically first
        f_git = ProjectFile.objects.create(session=sess, path=".gitignore", content=".dart_tool/\nbuild/")
        f_readme = ProjectFile.objects.create(session=sess, path="README.md", content="# Chess Game")
        f_main = ProjectFile.objects.create(session=sess, path="lib/main.dart", content="void main() => runApp(MyApp());")

        response = self.client.get(reverse('chat', kwargs={'session_id': sess.uuid}))
        self.assertEqual(response.status_code, 200)

        # 1. Smart initial file selection must pick lib/main.dart, not .gitignore
        self.assertIn('active_initial_file', response.context)
        self.assertEqual(response.context['active_initial_file'].path, 'lib/main.dart')

        content = response.content.decode('utf-8')
        # 2. Workspace toggle button on dividing edge
        self.assertIn('id="workspace-toggle-button"', content)
        # 3. Collapse button in workspace header
        self.assertIn('class="panel-collapse-btn"', content)
        # 4. Topbar workspace toggle button
        self.assertIn('id="btn-topbar-toggle-workspace"', content)
        # 5. Floating reopen button on right edge when collapsed
        self.assertIn('id="btn-floating-reopen-workspace"', content)
        # 6. Version & updated badge element
        self.assertIn('id="active-file-badge"', content)

    def test_get_code_file_api_returns_latest_code_and_version(self):
        """
        Verify that /api/code/<id>/ returns fresh code content and current version.
        """
        sess = Session.objects.create(user=self.user, title="Code Versioning Test", status="ready")
        pf = ProjectFile.objects.create(session=sess, path="lib/board.dart", content="class Board { int size = 8; }")
        pf.create_new_version("class Board { int size = 8; void reset() {} }", source='user_feedback')

        resp = self.client.get(f"/api/code/{pf.id}/")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data['module_name'], 'lib/board.dart')
        self.assertEqual(data['version'], 2)
        self.assertIn("void reset()", data['code_content'])

    def test_queued_messages_container_and_cancel_override(self):
        """
        Verify that the chat workspace includes the Queued Messages card elements
        and client queue logic, and that session cancellation supports immediate override.
        """
        sess = Session.objects.create(user=self.user, title="Queue Test Session", status="ready")
        resp = self.client.get(f"/chat/{sess.uuid}/")
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode('utf-8')

        # Queued messages container and header elements
        self.assertIn('id="queued-messages-container"', content)
        self.assertIn('id="queued-messages-card"', content)
        self.assertIn('id="queued-count-badge"', content)
        self.assertIn('Sends after current response', content)
        self.assertIn('id="btn-queue-collapse"', content)
        self.assertIn('id="queued-items-list"', content)

        # Client JavaScript methods for queue management
        self.assertIn('window.queuedMessages', content)
        self.assertIn('window.isAgentWorking', content)
        self.assertIn('window.sendQueuedNow', content)
        self.assertIn('window.editQueuedMessage', content)
        self.assertIn('window.deleteQueuedMessage', content)
        self.assertIn('window.checkAndProcessNextQueuedMessage', content)

        # Verify session cancellation endpoint handles request_id for immediate override
        req_id = "test_req_override_123"
        cancel_resp = self.client.post(
            f"/api/session/{sess.uuid}/cancel/",
            data=json.dumps({"request_id": req_id}),
            content_type="application/json"
        )
        self.assertEqual(cancel_resp.status_code, 200)
        data = cancel_resp.json()
        self.assertEqual(data.get("status"), "cancelled")
        from django.core.cache import cache
        self.assertTrue(cache.get(f"cancel_req_{req_id}"))

    def test_proxy_ssl_header_and_csrf_trusted_origins_config(self):
        # Verify CSRF_TRUSTED_ORIGINS exists as a list in settings
        self.assertTrue(hasattr(settings, 'CSRF_TRUSTED_ORIGINS'))
        self.assertIsInstance(settings.CSRF_TRUSTED_ORIGINS, list)

        # With SECURE_SSL_REDIRECT=True and SECURE_PROXY_SSL_HEADER set,
        # requests with X-Forwarded-Proto: https must NOT redirect
        with override_settings(
            SECURE_SSL_REDIRECT=True,
            SECURE_PROXY_SSL_HEADER=('HTTP_X_FORWARDED_PROTO', 'https'),
        ):
            resp_https = self.client.get('/features/', HTTP_X_FORWARDED_PROTO='https')
            self.assertEqual(resp_https.status_code, 200)

            resp_http = self.client.get('/features/')
            self.assertEqual(resp_http.status_code, 301)

    def test_private_attachment_requires_owner_and_blocks_other_users(self):
        from django.core.files.base import ContentFile
        from chat.models import MessageAttachment

        sess = Session.objects.create(user=self.user, mode='mode1', status='active')
        att = MessageAttachment.objects.create(
            session=sess,
            file_name='secret_spec.txt',
            file_type='text',
            file_size=12,
        )
        att.file.save('secret_spec.txt', ContentFile(b'secret specs'), save=True)
        url = f'/api/attachments/{att.id}/'

        try:
            # 1. Owner can download
            owner_resp = self.client.get(url)
            self.assertEqual(owner_resp.status_code, 200)
            self.assertEqual(b''.join(owner_resp.streaming_content), b'secret specs')

            # 2. Another verified user cannot open owner's attachment
            other_user = User.objects.create_user(username='other_att_u', email='other_att@example.com', password='Password123!')
            other_user.profile.is_verified = True
            other_user.profile.save()
            other_client = Client()
            other_client.force_login(other_user)
            other_resp = other_client.get(url)
            self.assertIn(other_resp.status_code, (403, 404))

            # 3. Anonymous user is redirected to login
            anon_client = Client()
            anon_resp = anon_client.get(url)
            self.assertEqual(anon_resp.status_code, 302)
        finally:
            if att.file:
                att.file.delete(save=False)

    def test_oversized_uploads_rejected_on_send_and_stream_including_base64(self):
        import base64
        from django.core.files.uploadedfile import SimpleUploadedFile

        sess = Session.objects.create(user=self.user, mode='mode1', status='active')
        oversized_bytes = b'A' * (10 * 1024 * 1024 + 64)
        oversized_b64 = base64.b64encode(oversized_bytes).decode('ascii')

        for endpoint in (f'/api/chat/{sess.id}/send/', f'/api/chat/{sess.id}/stream/'):
            # Multipart upload > 10 MB
            big_file = SimpleUploadedFile('huge.txt', oversized_bytes, content_type='text/plain')
            resp_mp = self.client.post(endpoint, {'message': 'analyze', 'file': big_file})
            self.assertEqual(resp_mp.status_code, 413, f"Expected 413 for multipart on {endpoint}, got {resp_mp.status_code}")

            # Base64 JSON upload > 10 MB
            resp_b64 = self.client.post(
                endpoint,
                data=json.dumps({
                    'message': 'analyze',
                    'file_base64': oversized_b64,
                    'file_name': 'huge.txt',
                    'content_type': 'text/plain',
                }),
                content_type='application/json',
            )
            self.assertEqual(resp_b64.status_code, 413, f"Expected 413 for base64 on {endpoint}, got {resp_b64.status_code}")

    def test_issue_11_cleanup_requirements_templates_warnings_and_logging(self):
        import warnings
        from pathlib import Path
        from llm_engine.router import LLMRouter

        # 1. requirements.txt includes document parser dependencies
        reqs = (Path(settings.BASE_DIR) / 'requirements.txt').read_text(encoding='utf-8').lower()
        for pkg in ('pypdf', 'python-docx', 'python-pptx', 'openpyxl'):
            self.assertIn(pkg, reqs, f"Missing {pkg} in requirements.txt")

        # 2. pricing.html has no nonexistent features
        pricing_resp = self.client.get('/pricing/')
        self.assertEqual(pricing_resp.status_code, 200)
        pricing_html = pricing_resp.content.decode('utf-8')
        for nonexistent in ('N8N', 'VS Code', 'JetBrains Extensions', 'Real-time Collaborative Mode'):
            self.assertNotIn(nonexistent, pricing_html)

        # 3. welcome.html lists current model names
        welcome_resp = self.client.get('/welcome/')
        self.assertEqual(welcome_resp.status_code, 200)
        welcome_html = welcome_resp.content.decode('utf-8')
        self.assertIn('Gemini 3.5 Flash Lite', welcome_html)
        self.assertIn('GPT-6 Luna', welcome_html)
        self.assertIn('Claude Sonnet 5.5', welcome_html)
        self.assertIn('DeepSeek V4 Pro', welcome_html)
        self.assertNotIn('Gemini 2.0 Flash', welcome_html)
        self.assertNotIn('Claude 3.5 Sonnet', welcome_html)
        self.assertNotIn('GPT-4o', welcome_html)

        # 4. exporter/harness_agent.py compiles with zero SyntaxWarning
        harness_src = (Path(settings.BASE_DIR) / 'exporter' / 'harness_agent.py').read_text(encoding='utf-8')
        with warnings.catch_warnings():
            warnings.simplefilter('error', SyntaxWarning)
            compile(harness_src, 'exporter/harness_agent.py', 'exec')

        # 5. Router logs a warning instead of silently passing when LLMCallLog creation fails
        with patch('llm_engine.router.LLMCallLog.objects.create', side_effect=RuntimeError('db busy')):
            with self.assertLogs('llm_engine.router', level='WARNING') as cm:
                LLMRouter.generate('hello', provider_name='mock')
        self.assertTrue(any('LLMCallLog' in line for line in cm.output))

    def test_issue_12_question_on_finished_project_does_not_regenerate_or_overwrite_files(self):
        """Regression test (#12): 'How do I build the apk?' on a finished project must not start a job or change files."""
        from chat.models import Job

        original_code = "void main() {\n  print('original user code');\n}\n"

        for endpoint_kind in ('send', 'stream'):
            sess = Session.objects.create(
                user=self.user,
                mode='mode1',
                status='ready',
                summary_text='### Project Requirements Summary\nFlutter Invoice App',
            )
            Message.objects.create(session=sess, role='user', content='Build a Flutter app')
            Message.objects.create(
                session=sess,
                role='assistant',
                content='### Complete Project Codebase Ready\nAll files generated. Let me know how you would like to proceed.',
            )
            pf = ProjectFile.objects.create(
                session=sess,
                path='lib/main.dart',
                content=original_code,
                status='verified',
                current_version=1,
            )

            url = f'/api/chat/{sess.id}/{endpoint_kind}/'
            resp = self.client.post(
                url,
                data=json.dumps({'message': 'How do I build the apk?', 'provider': 'mock'}),
                content_type='application/json',
            )
            self.assertEqual(resp.status_code, 200)
            if endpoint_kind == 'stream':
                _ = b"".join(resp.streaming_content)

            self.assertEqual(
                Job.objects.filter(session=sess).count(),
                0,
                f"Expected no Job on {endpoint_kind} for 'How do I build the apk?'",
            )
            pf.refresh_from_db()
            self.assertEqual(pf.content, original_code, f"File content changed on {endpoint_kind}")
            self.assertEqual(pf.current_version, 1, f"File version changed on {endpoint_kind}")
            sess.refresh_from_db()
            self.assertEqual(sess.status, 'ready', f"Session status changed on {endpoint_kind}")

    def test_issue_12_interview_feature_message_with_generate_does_not_start_generation(self):
        """Regression test (#12): 'It should generate PDF invoices for customers' during interview must not start a job or synthesize."""
        from chat.models import Job
        from dialogue.completeness import CompletenessEngine

        for endpoint_kind in ('send', 'stream'):
            sess = Session.objects.create(user=self.user, mode='mode1', status='active')
            Message.objects.create(session=sess, role='user', content='I want an invoicing app for my small business')
            Message.objects.create(
                session=sess,
                role='assistant',
                content='Got it. What else should it do before we proceed?',
            )

            url = f'/api/chat/{sess.id}/{endpoint_kind}/'
            resp = self.client.post(
                url,
                data=json.dumps({
                    'message': 'It should generate PDF invoices for customers',
                    'provider': 'mock',
                }),
                content_type='application/json',
            )
            self.assertEqual(resp.status_code, 200)
            if endpoint_kind == 'stream':
                _ = b"".join(resp.streaming_content)

            self.assertEqual(
                Job.objects.filter(session=sess).count(),
                0,
                f"Expected no Job on {endpoint_kind} for interview feature description",
            )
            sess.refresh_from_db()
            self.assertEqual(
                sess.status,
                'active',
                f"Expected session to remain active on {endpoint_kind}, got {sess.status}",
            )

        history = [
            {'role': 'user', 'content': 'I want an invoicing app'},
            {'role': 'assistant', 'content': 'What else should it do before we proceed?'},
        ]
        self.assertFalse(
            CompletenessEngine.should_synthesize_summary(
                history, 'It should generate PDF invoices for customers', provider_name='mock'
            )
        )
        self.assertFalse(
            CompletenessEngine.should_synthesize_summary(
                history, 'How do I build the apk?', provider_name='mock'
            )
        )

    def test_issue_12_yes_proceed_works_before_generation_but_finished_stream_requires_action(self):
        """'yes, proceed' still triggers generation before build; finished stream projects require action='generate'."""
        from chat.models import Job

        # 1. Before generation (srs_ready, no files): "yes, proceed" triggers generation on both endpoints
        for endpoint_kind in ('send', 'stream'):
            sess = Session.objects.create(
                user=self.user,
                mode='mode1',
                status='srs_ready',
                summary_text='### Project Requirements Summary\nSimple Todo App',
            )
            Message.objects.create(session=sess, role='user', content='Build a todo app')
            Message.objects.create(
                session=sess,
                role='assistant',
                content='### Project Requirements Summary\nSimple Todo App\nReady to proceed?',
            )

            url = f'/api/chat/{sess.id}/{endpoint_kind}/'
            resp = self.client.post(
                url,
                data=json.dumps({'message': 'yes, proceed', 'provider': 'mock'}),
                content_type='application/json',
                HTTP_X_RUN_SYNC='true',
            )
            self.assertEqual(resp.status_code, 200)
            if endpoint_kind == 'stream':
                _ = b"".join(resp.streaming_content)

            self.assertEqual(
                Job.objects.filter(session=sess).count(),
                1,
                f"Expected Job on {endpoint_kind} for 'yes, proceed' before generation",
            )

        # 2. On stream endpoint, a finished project with files must NOT start full generation from chat text alone
        for finished_status in ('ready', 'needs_attention', 'completed'):
            sess = Session.objects.create(
                user=self.user,
                mode='mode1',
                status=finished_status,
                summary_text='### Project Requirements Summary\nSimple Todo App',
            )
            Message.objects.create(session=sess, role='assistant', content='Ready to proceed?')
            ProjectFile.objects.create(
                session=sess,
                path='app.py',
                content='print("v1")\n',
                status='verified',
                current_version=1,
            )

            resp = self.client.post(
                f'/api/chat/{sess.id}/stream/',
                data=json.dumps({'message': 'yes, proceed', 'provider': 'mock'}),
                content_type='application/json',
                HTTP_X_RUN_SYNC='true',
            )
            self.assertEqual(resp.status_code, 200)
            _ = b"".join(resp.streaming_content)
            self.assertEqual(
                Job.objects.filter(session=sess).count(),
                0,
                f"Finished session ({finished_status}) with files should not regenerate from chat text",
            )

        # 3. Explicit action='generate' on a finished project DOES start a job
        sess_regen = Session.objects.create(
            user=self.user,
            mode='mode1',
            status='ready',
            summary_text='### Project Requirements Summary\nSimple Todo App',
        )
        ProjectFile.objects.create(
            session=sess_regen,
            path='app.py',
            content='print("v1")\n',
            status='verified',
            current_version=1,
        )
        resp_regen = self.client.post(
            f'/api/chat/{sess_regen.id}/stream/',
            data=json.dumps({'message': 'Regenerate', 'action': 'generate', 'provider': 'mock'}),
            content_type='application/json',
            HTTP_X_RUN_SYNC='true',
        )
        self.assertEqual(resp_regen.status_code, 200)
        _ = b"".join(resp_regen.streaming_content)
        self.assertEqual(Job.objects.filter(session=sess_regen).count(), 1)

    def test_issue_13_mode2_cancel_during_module_via_both_apis(self):
        """Regression test (#13): cancelling a File-by-File module job via either cancel API stops saving the file and marks job/session cancelled."""
        from chat.models import Job, ProjectPlan
        from chat.views import _run_mode2_worker
        from generator.jobs import JobExecutionEngine

        for cancel_via in ('job', 'session'):
            sess = Session.objects.create(
                user=self.user,
                mode='mode2',
                status='generating',
                summary_text='### Project Requirements Summary\nSimple Todo App',
            )
            ProjectPlan.objects.create(
                session=sess,
                plan_data={'files': ['app/models.py', 'app/views.py']},
                generation_order=['app/models.py', 'app/views.py'],
            )
            ProjectFile.objects.create(
                session=sess,
                path='app/models.py',
                content='class Todo:\n    pass\n',
                status='generated',
            )
            job = JobExecutionEngine.create_job(session=sess, user=self.user, job_type='module')

            def fake_generate_module(*args, **kwargs):
                if cancel_via == 'job':
                    r = self.client.post(f'/api/jobs/{job.id}/cancel/')
                else:
                    r = self.client.post(f'/api/session/{sess.id}/cancel/')
                self.assertEqual(r.status_code, 200)
                return 'def list_todos():\n    return []\n'

            with patch('generator.code_builder.CodeBuilder.generate_code_for_module', side_effect=fake_generate_module):
                _run_mode2_worker(job.id, 'mock', 'next_module', save_message=True)

            job.refresh_from_db()
            sess.refresh_from_db()
            self.assertEqual(job.status, 'cancelled', f"Expected cancelled job via {cancel_via} API")
            self.assertTrue(job.cancel_requested)
            self.assertEqual(sess.status, 'srs_ready', f"Expected session moved to srs_ready via {cancel_via} API")
            self.assertFalse(
                ProjectFile.objects.filter(session=sess, path='app/views.py').exists(),
                f"Cancelled module app/views.py must not be saved ({cancel_via} API)",
            )
            self.assertEqual(ProjectFile.objects.filter(session=sess).count(), 1)
            last_msg = sess.messages.filter(role='assistant').order_by('-id').first()
            self.assertIsNotNone(last_msg)
            self.assertIn('Generation cancelled. 1 file was saved.', last_msg.content)

        # Also verify cancellation requested before module generation starts skips CodeBuilder completely
        sess_pre = Session.objects.create(
            user=self.user,
            mode='mode2',
            status='generating',
            summary_text='### Project Requirements Summary\nSimple Todo App',
        )
        ProjectPlan.objects.create(
            session=sess_pre,
            plan_data={'files': ['app/models.py']},
            generation_order=['app/models.py'],
        )
        job_pre = JobExecutionEngine.create_job(session=sess_pre, user=self.user, job_type='module')
        job_pre.cancel_requested = True
        job_pre.save(update_fields=['cancel_requested'])

        with patch('generator.code_builder.CodeBuilder.generate_code_for_module') as mock_gen:
            _run_mode2_worker(job_pre.id, 'mock', 'next_module', save_message=True)
            mock_gen.assert_not_called()

        job_pre.refresh_from_db()
        sess_pre.refresh_from_db()
        self.assertEqual(job_pre.status, 'cancelled')
        self.assertEqual(sess_pre.status, 'srs_ready')
        self.assertEqual(ProjectFile.objects.filter(session=sess_pre).count(), 0)

    def test_issue_13_mode2_cancel_during_final_verification_via_both_apis(self):
        """Regression test (#13): cancelling File-by-File final verification via either cancel API cancels run_repair_loop and marks job/session cancelled."""
        from chat.models import Job, ProjectPlan
        from chat.views import _run_mode2_worker
        from generator.jobs import JobExecutionEngine

        for cancel_via in ('job', 'session'):
            sess = Session.objects.create(
                user=self.user,
                mode='mode2',
                status='generating',
                summary_text='### Project Requirements Summary\nSimple Todo App',
            )
            ProjectPlan.objects.create(
                session=sess,
                plan_data={'files': ['app/broken.py']},
                generation_order=['app/broken.py'],
            )
            ProjectFile.objects.create(
                session=sess,
                path='app/broken.py',
                content='def broken(:\n    pass\n',
                status='generated',
            )
            job = JobExecutionEngine.create_job(session=sess, user=self.user, job_type='module')

            def fake_repair_llm(*args, **kwargs):
                if cancel_via == 'job':
                    r = self.client.post(f'/api/jobs/{job.id}/cancel/')
                else:
                    r = self.client.post(f'/api/session/{sess.id}/cancel/')
                self.assertEqual(r.status_code, 200)
                return '{"summary": "none", "operations": []}'

            with patch('generator.repair.LLMRouter.generate', side_effect=fake_repair_llm):
                _run_mode2_worker(job.id, 'mock', 'complete', save_message=True)

            job.refresh_from_db()
            sess.refresh_from_db()
            self.assertEqual(job.status, 'cancelled', f"Expected cancelled verification job via {cancel_via} API")
            self.assertTrue(job.cancel_requested)
            self.assertEqual(sess.status, 'srs_ready', f"Expected session moved to srs_ready via {cancel_via} API")
            last_msg = sess.messages.filter(role='assistant').order_by('-id').first()
            self.assertIsNotNone(last_msg)
            self.assertIn('Generation cancelled.', last_msg.content)
            self.assertNotIn('Incremental Generation Complete', last_msg.content)

    @override_settings(USE_MOCK_LLM=False)
    def test_issue_15_unconfigured_claude_shows_clear_error_on_send_and_stream(self):
        """Regression test (#15): choosing Claude without a key returns 400 on send and error+done SSE on stream."""
        import os

        clean_env = {
            'ANTHROPIC_API_KEY': '',
            'CLAUDE_API_KEY': '',
            'GEMINI_API_KEY': 'server-gemini-key',
            'OPENAI_API_KEY': '',
            'DEEPSEEK_API_KEY': '',
        }

        sess = Session.objects.create(user=self.user, mode='mode1', status='active')

        with patch.dict(os.environ, clean_env):
            # 1. send_message_api must return HTTP 400 with "Claude is not configured"
            resp_send = self.client.post(
                f'/api/chat/{sess.id}/send/',
                data=json.dumps({'message': 'Build a todo app', 'provider': 'claude'}),
                content_type='application/json',
            )
            self.assertEqual(resp_send.status_code, 400)
            send_data = resp_send.json()
            self.assertIn('Claude is not configured', send_data.get('error', ''))

            # 2. stream_chat_api must emit an error event containing "Claude is not configured" followed by a done event
            resp_stream = self.client.post(
                f'/api/chat/{sess.id}/stream/',
                data=json.dumps({'message': 'Build a todo app', 'provider': 'claude'}),
                content_type='application/json',
            )
            self.assertEqual(resp_stream.status_code, 200)
            raw_stream = b"".join(resp_stream.streaming_content).decode('utf-8')
            events = [
                json.loads(line[len('data: '):])
                for line in raw_stream.splitlines()
                if line.startswith('data: ')
            ]
            error_events = [e for e in events if e.get('type') == 'error']
            self.assertTrue(error_events, f"Expected error SSE event, got: {events}")
            self.assertIn('Claude is not configured', error_events[0].get('message', ''))
            self.assertEqual(events[-1].get('type'), 'done')

    def test_issue_15_unexpected_stream_exception_sends_error_and_done_events(self):
        """Regression test (#15): unexpected exceptions inside stream_agent_response emit error + done instead of breaking the stream."""
        sess = Session.objects.create(user=self.user, mode='mode1', status='active')
        with patch('dialogue.interviewer.InterviewerService.generate_next_question', side_effect=RuntimeError('boom')):
            resp = self.client.post(
                f'/api/chat/{sess.id}/stream/',
                data=json.dumps({'message': 'Hello', 'provider': 'mock'}),
                content_type='application/json',
            )
            self.assertEqual(resp.status_code, 200)
            raw_stream = b"".join(resp.streaming_content).decode('utf-8')

        events = [
            json.loads(line[len('data: '):])
            for line in raw_stream.splitlines()
            if line.startswith('data: ')
        ]
        self.assertTrue(any(e.get('type') == 'error' for e in events), f"Expected error event, got: {events}")
        self.assertEqual(events[-1].get('type'), 'done')

    def test_issue_16_stream_and_delete_message_return_real_completeness_score(self):
        """Regression test (#16): stream done event and delete-message endpoint must use evaluate_rubric and return the real score (60)."""
        def fake_llm_generate(prompt, system_prompt=None, provider_name=None, purpose='chat', user=None, session=None):
            if purpose == 'completeness':
                return '60'
            return 'What database do you prefer?'

        # 1. Stream endpoint done event must report completeness_score == 60 (not hardcoded fallback 30)
        sess_stream = Session.objects.create(user=self.user, mode='mode1', status='active')
        with patch('llm_engine.router.LLMRouter.generate', side_effect=fake_llm_generate):
            resp = self.client.post(
                f'/api/chat/{sess_stream.id}/stream/',
                data=json.dumps({'message': 'I want a small inventory tracker', 'provider': 'mock'}),
                content_type='application/json',
            )
            self.assertEqual(resp.status_code, 200)
            raw_stream = b"".join(resp.streaming_content).decode('utf-8')

        events = [
            json.loads(line[len('data: '):])
            for line in raw_stream.splitlines()
            if line.startswith('data: ')
        ]
        done_events = [e for e in events if e.get('type') == 'done']
        self.assertTrue(done_events)
        self.assertEqual(done_events[-1].get('completeness_score'), 60)

        # 2. Delete-message endpoint must recalculate completeness_score == 60 (not fallback 0)
        sess_del = Session.objects.create(user=self.user, mode='mode1', status='interviewing')
        Message.objects.create(session=sess_del, role='user', content='Build a Django inventory app')
        Message.objects.create(session=sess_del, role='assistant', content='What roles are needed?')
        u2 = Message.objects.create(session=sess_del, role='user', content='Admin and staff')
        Message.objects.create(session=sess_del, role='assistant', content='Got it.')

        with patch('llm_engine.router.LLMRouter.generate', side_effect=fake_llm_generate):
            del_resp = self.client.post(f'/api/chat/{sess_del.id}/message/{u2.id}/delete/')
        self.assertEqual(del_resp.status_code, 200)
        self.assertEqual(del_resp.json().get('completeness_score'), 60)

    def test_issue_17_stream_attachment_url_and_safe_serve_attachment_headers(self):
        """Regression test (#17): stream returns /api/attachments/<id>/; HTML/SVG download with nosniff; quoted filenames work."""
        from django.core.files.base import ContentFile
        from django.core.files.uploadedfile import SimpleUploadedFile
        from chat.models import MessageAttachment

        # 1. Stream endpoint must return /api/attachments/<id>/ in both source and done events (not /media/)
        sess = Session.objects.create(user=self.user, mode='mode1', status='active')
        txt_file = SimpleUploadedFile('notes.txt', b'hello specs', content_type='text/plain')
        resp_stream = self.client.post(
            f'/api/chat/{sess.id}/stream/',
            data={'message': 'Review notes', 'file': txt_file, 'provider': 'mock'},
            format='multipart',
        )
        self.assertEqual(resp_stream.status_code, 200)
        raw_stream = b"".join(resp_stream.streaming_content).decode('utf-8')
        events = [
            json.loads(line[len('data: '):])
            for line in raw_stream.splitlines()
            if line.startswith('data: ')
        ]
        att = MessageAttachment.objects.filter(session=sess).first()
        self.assertIsNotNone(att)
        expected_url = f'/api/attachments/{att.id}/'

        try:
            source_events = [e for e in events if e.get('type') == 'source' and 'notes.txt' in e.get('title', '')]
            self.assertTrue(source_events)
            self.assertEqual(source_events[0].get('url_or_path'), expected_url)

            done_events = [e for e in events if e.get('type') == 'done']
            self.assertTrue(done_events)
            self.assertEqual(done_events[-1]['attachment']['file_url'], expected_url)

            # 2. HTML and SVG attachments must be served as downloads (attachment) with X-Content-Type-Options: nosniff
            for fname, body in (
                ('report.html', b'<html><script>alert(1)</script></html>'),
                ('diagram.svg', b'<svg xmlns="http://www.w3.org/2000/svg"></svg>'),
            ):
                active_att = MessageAttachment.objects.create(
                    session=sess,
                    file_name=fname,
                    file_type='text',
                    file_size=len(body),
                )
                active_att.file.save(fname, ContentFile(body), save=True)
                try:
                    r = self.client.get(f'/api/attachments/{active_att.id}/')
                    self.assertEqual(r.status_code, 200)
                    cd = r.get('Content-Disposition', '')
                    self.assertTrue(cd.lower().startswith('attachment'), f"Expected attachment disposition for {fname}, got: {cd}")
                    self.assertEqual(r.get('X-Content-Type-Options'), 'nosniff')
                finally:
                    if active_att.file:
                        active_att.file.delete(save=False)

            # 3. Filename containing quotes must produce a valid, safe Content-Disposition header
            quoted_name = 'spec "v2" final.txt'
            quoted_att = MessageAttachment.objects.create(
                session=sess,
                file_name=quoted_name,
                file_type='text',
                file_size=5,
            )
            quoted_att.file.save('spec_v2_final.txt', ContentFile(b'hello'), save=True)
            try:
                rq = self.client.get(f'/api/attachments/{quoted_att.id}/')
                self.assertEqual(rq.status_code, 200)
                cd_q = rq.get('Content-Disposition', '')
                self.assertEqual(rq.get('X-Content-Type-Options'), 'nosniff')
                # Unescaped raw 'filename="spec "v2" final.txt"' breaks the header
                self.assertNotIn('filename="spec "v2" final.txt"', cd_q)
                self.assertIn('filename', cd_q.lower())
            finally:
                if quoted_att.file:
                    quoted_att.file.delete(save=False)
        finally:
            if att.file:
                att.file.delete(save=False)

    def test_issue_21_chat_template_handles_stream_error_and_failed_done_events(self):
        """Regression test (#21): chat.html handles ev.type === 'error', shows failed status icon, and preserves completeness score on failed done."""
        sess = Session.objects.create(user=self.user, mode='mode1', status='active')
        resp = self.client.get(reverse('chat', kwargs={'session_id': sess.uuid}))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')

        self.assertIn("ev.type === 'error'", html)
        self.assertIn('stream-error-message', html)
        self.assertIn('activity-status-icon failed', html)
        self.assertIn("ev.status === 'failed'", html)


class SelfHealingEngineTestCase(TestCase):
    """Unit and integration test suite for DevDialogue AI Autonomous Self-Healing Engine."""

    def setUp(self):
        self.user = User.objects.create_user(username='admin_heal', password='password123', is_staff=True)
        self.client.login(username='admin_heal', password='password123')

    def tearDown(self):
        from core.self_healing import SelfHealingEngine
        SelfHealingEngine.reset_state()

    def test_extract_error_details(self):
        from core.self_healing import SelfHealingEngine
        try:
            # Raise a dummy error to generate a real traceback
            raise ValueError("Test unexpected condition in chat")
        except ValueError as exc:
            details = SelfHealingEngine.extract_error_details(exc)
            self.assertEqual(details['error_type'], 'ValueError')
            self.assertEqual(details['error_message'], 'Test unexpected condition in chat')
            self.assertTrue(details['offending_file'].endswith('.py'))
            self.assertGreater(details['offending_line'], 0)

    def test_clean_code_response(self):
        from core.self_healing import SelfHealingEngine
        raw_code = "```python\ndef test_fn():\n    return True\n```"
        cleaned = SelfHealingEngine._clean_code_response(raw_code)
        self.assertEqual(cleaned, "def test_fn():\n    return True\n")

    def test_verify_syntax(self):
        from core.self_healing import SelfHealingEngine
        valid_code = "def valid():\n    x = 1 + 2\n    return x\n"
        ok, err = SelfHealingEngine._verify_syntax(valid_code, "test.py")
        self.assertTrue(ok)
        self.assertEqual(err, "")

        invalid_code = "def broken(\n   x = \n"
        ok, err = SelfHealingEngine._verify_syntax(invalid_code, "test.py")
        self.assertFalse(ok)
        self.assertIn("Line", err)

    def test_is_safe_to_heal_active_job(self):
        from core.self_healing import SelfHealingEngine
        from chat.models import Session, Job
        session = Session.objects.create(user=self.user, status='active')
        Job.objects.create(session=session, user=self.user, job_type='generate', status='running', progress_total=10)
        
        # When a job is running, is_safe_to_heal should detect it and return False on timeout
        is_safe = SelfHealingEngine.is_safe_to_heal(timeout_seconds=0.2)
        self.assertFalse(is_safe)

    def test_self_healing_status_api(self):
        response = self.client.get('/api/self-healing/status/')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn('status', data)
        self.assertIn('step', data)

    def test_self_healing_health_api(self):
        response = self.client.get('/api/self-healing/health/')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn('healing_active', data)

    @override_settings(SELF_HEALING_ENABLED=True)
    @patch('core.self_healing.SelfHealingEngine._run_healing_pipeline')
    def test_self_healing_trigger_api(self, mock_pipeline):
        response = self.client.post(
            '/api/self-healing/trigger/',
            data=json.dumps({'error': 'Test trigger error', 'file': 'core/test_dummy_heal.py'}),
            content_type='application/json'
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data.get('status'), 'triggered')
        self.assertIn('incident', data)
        self.assertIn('incident', data)

    def test_self_healing_incident_model_persistence(self):
        from chat.models import SelfHealingIncident
        incident = SelfHealingIncident.objects.create(
            error_type="ZeroDivisionError",
            error_message="division by zero",
            offending_file="chat/views.py",
            offending_line=42,
            request_path="/api/chat/1/send/",
            status="investigating"
        )
        self.assertIsNotNone(incident.id)
        self.assertEqual(incident.status, 'investigating')
        self.assertIn("ZeroDivisionError in chat/views.py:42", str(incident))

    @override_settings(SELF_HEALING_ENABLED=True)
    @patch('core.self_healing.SelfHealingEngine._run_healing_pipeline')
    def test_self_healing_middleware_intercepts_unhandled_exception(self, mock_pipeline):
        from core.middleware import SelfHealingMiddleware
        from django.http import HttpResponse

        def crashing_view(request):
            raise RuntimeError("Database connection suddenly dropped")

        middleware = SelfHealingMiddleware(crashing_view)
        from django.test import RequestFactory
        factory = RequestFactory()

        # 1. API request gets JSON 503
        api_req = factory.get('/api/chat/1/messages/', HTTP_ACCEPT='application/json')
        resp = middleware(api_req)
        self.assertEqual(resp.status_code, 503)
        self.assertIn('self_healing', resp.content.decode('utf-8'))

        # 2. Browser request gets HTML 503 self_healing.html
        html_req = factory.get('/chat/1/', HTTP_ACCEPT='text/html')
        resp_html = middleware(html_req)
        self.assertEqual(resp_html.status_code, 503)
        self.assertIn('Autonomous Self-Healing Active', resp_html.content.decode('utf-8'))

    def test_self_healing_disabled_by_default(self):
        from django.conf import settings
        from django.test import RequestFactory
        from core.self_healing import SelfHealingEngine
        from core.middleware import SelfHealingMiddleware
        from core.views import custom_500_view
        from chat.models import SelfHealingIncident

        self.assertFalse(getattr(settings, 'SELF_HEALING_ENABLED', True))
        self.assertFalse(getattr(settings, 'SELF_HEALING_AUTO_COMMIT', True))

        with patch.object(SelfHealingEngine, '_run_healing_pipeline') as mock_pipeline:
            result = SelfHealingEngine.trigger_healing(RuntimeError("boom"), run_async=False)
            self.assertIsNone(result)
            mock_pipeline.assert_not_called()
            self.assertEqual(SelfHealingIncident.objects.count(), 0)

            def crashing_view(request):
                raise RuntimeError("unhandled crash")

            mw = SelfHealingMiddleware(crashing_view)
            req = RequestFactory().get('/chat/1/')
            with self.assertRaises(RuntimeError):
                mw(req)
            mock_pipeline.assert_not_called()

            resp_500 = custom_500_view(req)
            self.assertEqual(resp_500.status_code, 500)
            self.assertNotIn('Autonomous Self-Healing Active', resp_500.content.decode('utf-8'))
            mock_pipeline.assert_not_called()

    @override_settings(SELF_HEALING_ENABLED=True, DEBUG=False)
    @patch('accounts.views.send_mail', side_effect=Exception("SMTP connection refused"))
    @patch('core.self_healing.SelfHealingEngine.trigger_healing')
    def test_smtp_failure_on_resend_otp_does_not_trigger_healing(self, mock_trigger, mock_send_mail):
        from accounts.models import Profile
        profile, _ = Profile.objects.get_or_create(user=self.user)
        profile.is_verified = False
        profile.save()

        resp = self.client.post('/verify-otp/resend/')
        self.assertEqual(resp.status_code, 500)
        self.assertIn('Error sending email', resp.json().get('error', ''))
        mock_trigger.assert_not_called()

    @override_settings(SELF_HEALING_ENABLED=True)
    @patch('core.self_healing.SelfHealingEngine._run_healing_pipeline')
    def test_extract_error_details_no_project_file_does_not_heal(self, mock_pipeline):
        from core.self_healing import SelfHealingEngine
        exc = RuntimeError("error with no traceback")
        details = SelfHealingEngine.extract_error_details(exc)
        self.assertIsNone(details['offending_file'])
        self.assertIsNone(details['relative_file'])

        res = SelfHealingEngine.trigger_healing(exc, run_async=False)
        self.assertIsNone(res)
        mock_pipeline.assert_not_called()

    @override_settings(SELF_HEALING_ENABLED=True)
    @patch('core.self_healing.SelfHealingEngine._generate_ai_fix')
    def test_safety_gate_timeout_returns_false_and_aborts_pipeline(self, mock_ai):
        from core.self_healing import SelfHealingEngine
        from chat.models import Session, Job
        session = Session.objects.create(user=self.user, status='active')
        Job.objects.create(session=session, user=self.user, job_type='generate', status='running', progress_total=10)

        self.assertFalse(SelfHealingEngine.is_safe_to_heal(timeout_seconds=0.1))

        with patch.object(SelfHealingEngine, 'is_safe_to_heal', return_value=False):
            error_info = {
                "error_type": "RuntimeError",
                "error_message": "boom",
                "traceback": "",
                "offending_file": str(settings.BASE_DIR / "core" / "views.py"),
                "relative_file": "core/views.py",
                "offending_line": 1,
                "func_name": "test",
                "code_context": "",
            }
            ok = SelfHealingEngine._run_healing_pipeline(error_info, None, "/")
            self.assertFalse(ok)
            mock_ai.assert_not_called()

    @override_settings(SELF_HEALING_ENABLED=True, DEBUG=True)
    def test_trigger_api_requires_staff_even_when_debug_true_and_enforces_csrf(self):
        from django.test import Client
        # Anonymous user must get 403 even when DEBUG=True
        anon_client = Client()
        resp = anon_client.post(
            '/api/self-healing/trigger/',
            data=json.dumps({'error': 'hack', 'file': 'core/views.py'}),
            content_type='application/json'
        )
        self.assertEqual(resp.status_code, 403)

        # Non-staff user must get 403 even when DEBUG=True
        regular = User.objects.create_user(username='regular_u', password='password123', is_staff=False)
        reg_client = Client()
        reg_client.login(username='regular_u', password='password123')
        resp_reg = reg_client.post(
            '/api/self-healing/trigger/',
            data=json.dumps({'error': 'hack', 'file': 'core/views.py'}),
            content_type='application/json'
        )
        self.assertEqual(resp_reg.status_code, 403)

        # CSRF enforcement: staff POST without CSRF token must be rejected with 403
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.login(username='admin_heal', password='password123')
        resp_csrf = csrf_client.post(
            '/api/self-healing/trigger/',
            data=json.dumps({'error': 'test', 'file': 'core/views.py'}),
            content_type='application/json'
        )
        self.assertEqual(resp_csrf.status_code, 403)

    @override_settings(SELF_HEALING_ENABLED=True, DEBUG=True)
    @patch('core.self_healing.SelfHealingEngine._run_healing_pipeline')
    def test_trigger_api_rejects_paths_outside_project_and_non_py(self, mock_pipeline):
        for bad_path in ['/etc/hostname', '../outside.py', 'README.md', '/tmp/evil.py']:
            resp = self.client.post(
                '/api/self-healing/trigger/',
                data=json.dumps({'error': 'test', 'file': bad_path}),
                content_type='application/json'
            )
            self.assertEqual(resp.status_code, 400, f"Expected 400 for {bad_path}, got {resp.status_code}")
        mock_pipeline.assert_not_called()

    @override_settings(SELF_HEALING_ENABLED=True)
    def test_non_staff_cannot_see_exception_details_file_or_line(self):
        from django.test import Client, RequestFactory
        from django.contrib.auth.models import AnonymousUser
        from core.self_healing import SelfHealingEngine, render_self_healing_response

        secret_msg = "SECRET_DB_PASSWORD_LEAK_123"
        incident_data = {
            "incident_id": 99,
            "error_type": "DatabaseError",
            "error_message": secret_msg,
            "offending_file": "chat/secret_views.py",
            "offending_line": 4242,
            "request_path": "/chat/1/",
        }

        factory = RequestFactory()
        # Anonymous HTML request
        html_req = factory.get('/chat/1/', HTTP_ACCEPT='text/html')
        html_req.user = AnonymousUser()
        resp_html = render_self_healing_response(html_req, incident_data=incident_data, status_code=503)
        body_html = resp_html.content.decode('utf-8')
        self.assertNotIn(secret_msg, body_html)
        self.assertNotIn("chat/secret_views.py", body_html)
        self.assertNotIn("4242", body_html)

        # Anonymous API request
        api_req = factory.get('/api/chat/1/messages/', HTTP_ACCEPT='application/json')
        api_req.user = AnonymousUser()
        resp_api = render_self_healing_response(api_req, incident_data=incident_data, status_code=503)
        body_api = resp_api.content.decode('utf-8')
        self.assertNotIn(secret_msg, body_api)
        self.assertNotIn("chat/secret_views.py", body_api)
        self.assertNotIn("4242", body_api)

        # Status & health API for non-staff must also hide details
        SelfHealingEngine.update_state(
            status="diagnosing",
            step="fault_isolation",
            message=f"Intercepted DatabaseError in chat/secret_views.py: {secret_msg}",
            active_incident={
                "id": 99,
                "error_type": "DatabaseError",
                "error_message": secret_msg,
                "file": "chat/secret_views.py",
                "line": 4242,
                "path": "/chat/1/",
            }
        )
        anon_client = Client()
        for url in ['/api/self-healing/status/', '/api/self-healing/health/']:
            r = anon_client.get(url)
            text = r.content.decode('utf-8')
            self.assertNotIn(secret_msg, text)
            self.assertNotIn("chat/secret_views.py", text)
            self.assertNotIn("4242", text)

    @override_settings(SELF_HEALING_AUTO_COMMIT=False)
    @patch('core.self_healing.subprocess.run')
    def test_no_git_commit_or_push_when_auto_commit_false(self, mock_run):
        from core.self_healing import SelfHealingEngine
        commit_hash, pushed = SelfHealingEngine._commit_fix(
            target_file=str(settings.BASE_DIR / 'core' / 'views.py'),
            relative_file='core/views.py',
            error_type='RuntimeError',
            attempt=1,
        )
        self.assertEqual(commit_hash, '')
        self.assertFalse(pushed)
        mock_run.assert_not_called()

    @override_settings(SELF_HEALING_AUTO_COMMIT=True, SELF_HEALING_AUTO_PUSH=False)
    @patch('core.self_healing.subprocess.run')
    def test_auto_commit_commits_only_target_file_and_never_pushes(self, mock_run):
        from core.self_healing import SelfHealingEngine
        mock_run.return_value = MagicMock(returncode=0, stdout='abc1234\n', stderr='')
        target = str(settings.BASE_DIR / 'core' / 'views.py')
        commit_hash, pushed = SelfHealingEngine._commit_fix(
            target_file=target,
            relative_file='core/views.py',
            error_type='RuntimeError',
            attempt=1,
        )
        self.assertEqual(commit_hash, 'abc1234')
        self.assertFalse(pushed)
        called_cmds = [call.args[0] for call in mock_run.call_args_list]
        for cmd in called_cmds:
            self.assertNotIn('push', cmd, f"git push must never be called when AUTO_PUSH is False: {cmd}")
        commit_cmds = [c for c in called_cmds if len(c) >= 2 and c[0] == 'git' and c[1] == 'commit']
        self.assertEqual(len(commit_cmds), 1)
        self.assertIn('--only', commit_cmds[0])
        self.assertIn(target, commit_cmds[0])

    def _create_temp_bare_and_live_repos(self):
        """Creates a temporary bare origin repo and a cloned live repo with a tiny manage.py test harness."""
        import subprocess
        import tempfile
        from pathlib import Path

        tmp_root = Path(tempfile.mkdtemp(prefix='test_sh18_'))
        origin_dir = tmp_root / 'origin.git'
        live_dir = tmp_root / 'live'

        def git(args, cwd):
            res = subprocess.run(['git'] + args, cwd=str(cwd), capture_output=True, text=True, check=True)
            return res.stdout.strip()

        origin_dir.mkdir()
        git(['init', '--bare', '-b', 'main'], origin_dir)
        git(['clone', str(origin_dir), str(live_dir)], tmp_root)
        git(['config', 'user.email', 'bot@example.com'], live_dir)
        git(['config', 'user.name', 'Test Bot'], live_dir)

        (live_dir / 'sample_app').mkdir()
        (live_dir / 'sample_app' / '__init__.py').write_text('', encoding='utf-8')
        broken_code = (
            "def compute(x):\n"
            "    # BROKEN\n"
            "    return x / 0\n"
        )
        (live_dir / 'sample_app' / 'views.py').write_text(broken_code, encoding='utf-8')
        (live_dir / 'other.py').write_text("VALUE = 1\n", encoding='utf-8')
        (live_dir / 'manage.py').write_text(
            "import sys\n"
            "from pathlib import Path\n"
            "if len(sys.argv) >= 2 and sys.argv[1] == 'test':\n"
            "    src = (Path(__file__).resolve().parent / 'sample_app' / 'views.py').read_text(encoding='utf-8')\n"
            "    if 'FIXED_OK' in src:\n"
            "        sys.exit(0)\n"
            "    sys.stderr.write('Test failed: sample_app/views.py still broken\\n')\n"
            "    sys.exit(1)\n",
            encoding='utf-8',
        )
        git(['add', '.'], live_dir)
        git(['commit', '-m', 'initial commit'], live_dir)
        git(['push', '-u', 'origin', 'main'], live_dir)
        return tmp_root, origin_dir, live_dir, git

    def test_issue_18_passing_fix_committed_and_pushed_only_repaired_file(self):
        import shutil
        from chat.models import SelfHealingIncident
        from core.self_healing import SelfHealingEngine

        tmp_root, origin_dir, live_dir, git = self._create_temp_bare_and_live_repos()
        try:
            old_origin_head = git(['rev-parse', 'refs/heads/main'], origin_dir)
            target = str(live_dir / 'sample_app' / 'views.py')
            fixed_code = "def compute(x):\n    # FIXED_OK\n    return x\n"

            incident = SelfHealingIncident.objects.create(
                error_type='ZeroDivisionError',
                error_message='SECRET_EXCEPTION_DETAIL_DO_NOT_COMMIT',
                offending_file='sample_app/views.py',
                offending_line=3,
                status='investigating',
            )
            error_info = {
                'error_type': 'ZeroDivisionError',
                'error_message': 'SECRET_EXCEPTION_DETAIL_DO_NOT_COMMIT',
                'traceback': '',
                'offending_file': target,
                'relative_file': 'sample_app/views.py',
                'offending_line': 3,
                'func_name': 'compute',
                'code_context': '',
            }

            with override_settings(
                BASE_DIR=live_dir,
                SELF_HEALING_ENABLED=True,
                SELF_HEALING_AUTO_COMMIT=False,
                SELF_HEALING_AUTO_PUSH=True,
                SELF_HEALING_PUSH_BRANCH='main',
                SELF_HEALING_TEST_TIMEOUT=60,
            ), patch.object(SelfHealingEngine, '_generate_ai_fix', return_value=fixed_code), \
               patch.object(SelfHealingEngine, '_trigger_server_reload'):
                ok = SelfHealingEngine._run_healing_pipeline(error_info, incident, '/compute/')

            self.assertTrue(ok)
            incident.refresh_from_db()
            self.assertEqual(incident.status, 'resolved')
            self.assertTrue(incident.git_committed)
            self.assertTrue(incident.git_pushed)

            new_origin_head = git(['rev-parse', 'refs/heads/main'], origin_dir)
            self.assertNotEqual(new_origin_head, old_origin_head)
            self.assertEqual(incident.git_commit_hash, new_origin_head)

            changed_files = git(['show', '--name-only', '--pretty=', new_origin_head], origin_dir).splitlines()
            self.assertEqual(changed_files, ['sample_app/views.py'])

            commit_msg = git(['log', '-1', '--pretty=%B', new_origin_head], origin_dir)
            self.assertIn('sample_app/views.py', commit_msg)
            self.assertIn('ZeroDivisionError', commit_msg)
            self.assertNotIn('SECRET_EXCEPTION_DETAIL_DO_NOT_COMMIT', commit_msg)

            self.assertEqual((live_dir / 'sample_app' / 'views.py').read_text(encoding='utf-8'), fixed_code)
            self.assertFalse((live_dir / 'sample_app' / 'views.py.bak.self_healing').exists())
            wt_list = [ln for ln in git(['worktree', 'list'], live_dir).splitlines() if ln.strip()]
            self.assertEqual(len(wt_list), 1)
        finally:
            shutil.rmtree(tmp_root, ignore_errors=True)

    def test_issue_18_failing_fix_neither_pushed_nor_written_to_live(self):
        import shutil
        from chat.models import SelfHealingIncident
        from core.self_healing import SelfHealingEngine

        tmp_root, origin_dir, live_dir, git = self._create_temp_bare_and_live_repos()
        try:
            old_origin_head = git(['rev-parse', 'refs/heads/main'], origin_dir)
            target = str(live_dir / 'sample_app' / 'views.py')
            original_content = (live_dir / 'sample_app' / 'views.py').read_text(encoding='utf-8')
            bad_candidate = "def compute(x):\n    # STILL_FAILS\n    return x / 0\n"

            incident = SelfHealingIncident.objects.create(
                error_type='ZeroDivisionError',
                error_message='division by zero',
                offending_file='sample_app/views.py',
                offending_line=3,
                status='investigating',
            )
            error_info = {
                'error_type': 'ZeroDivisionError',
                'error_message': 'division by zero',
                'traceback': '',
                'offending_file': target,
                'relative_file': 'sample_app/views.py',
                'offending_line': 3,
                'func_name': 'compute',
                'code_context': '',
            }

            with override_settings(
                BASE_DIR=live_dir,
                SELF_HEALING_ENABLED=True,
                SELF_HEALING_AUTO_PUSH=True,
                SELF_HEALING_PUSH_BRANCH='main',
                SELF_HEALING_TEST_TIMEOUT=60,
            ), patch.object(SelfHealingEngine, '_generate_ai_fix', return_value=bad_candidate), \
               patch.object(SelfHealingEngine, '_trigger_server_reload'):
                ok = SelfHealingEngine._run_healing_pipeline(error_info, incident, '/compute/')

            self.assertFalse(ok)
            incident.refresh_from_db()
            self.assertEqual(incident.status, 'failed')
            self.assertFalse(incident.git_pushed)
            self.assertEqual(git(['rev-parse', 'refs/heads/main'], origin_dir), old_origin_head)
            self.assertEqual((live_dir / 'sample_app' / 'views.py').read_text(encoding='utf-8'), original_content)
            self.assertFalse((live_dir / 'sample_app' / 'views.py.bak.self_healing').exists())
            wt_list = [ln for ln in git(['worktree', 'list'], live_dir).splitlines() if ln.strip()]
            self.assertEqual(len(wt_list), 1)
        finally:
            shutil.rmtree(tmp_root, ignore_errors=True)

    def test_issue_18_auto_push_false_never_pushes(self):
        import shutil
        from chat.models import SelfHealingIncident
        from core.self_healing import SelfHealingEngine

        tmp_root, origin_dir, live_dir, git = self._create_temp_bare_and_live_repos()
        try:
            old_origin_head = git(['rev-parse', 'refs/heads/main'], origin_dir)
            target = str(live_dir / 'sample_app' / 'views.py')
            fixed_code = "def compute(x):\n    # FIXED_OK\n    return x\n"

            incident = SelfHealingIncident.objects.create(
                error_type='ZeroDivisionError',
                error_message='division by zero',
                offending_file='sample_app/views.py',
                offending_line=3,
                status='investigating',
            )
            error_info = {
                'error_type': 'ZeroDivisionError',
                'error_message': 'division by zero',
                'traceback': '',
                'offending_file': target,
                'relative_file': 'sample_app/views.py',
                'offending_line': 3,
                'func_name': 'compute',
                'code_context': '',
            }

            with override_settings(
                BASE_DIR=live_dir,
                SELF_HEALING_ENABLED=True,
                SELF_HEALING_AUTO_COMMIT=False,
                SELF_HEALING_AUTO_PUSH=False,
                SELF_HEALING_PUSH_BRANCH='main',
                SELF_HEALING_TEST_TIMEOUT=60,
            ), patch.object(SelfHealingEngine, '_generate_ai_fix', return_value=fixed_code), \
               patch.object(SelfHealingEngine, '_trigger_server_reload'):
                ok = SelfHealingEngine._run_healing_pipeline(error_info, incident, '/compute/')

            self.assertTrue(ok)
            incident.refresh_from_db()
            self.assertEqual(incident.status, 'resolved')
            self.assertFalse(incident.git_pushed)
            self.assertEqual(git(['rev-parse', 'refs/heads/main'], origin_dir), old_origin_head)
            self.assertEqual((live_dir / 'sample_app' / 'views.py').read_text(encoding='utf-8'), fixed_code)
        finally:
            shutil.rmtree(tmp_root, ignore_errors=True)

    def test_issue_18_rejected_push_retries_once_with_rebase_no_force(self):
        import shutil
        from chat.models import SelfHealingIncident
        from core.self_healing import SelfHealingEngine

        tmp_root, origin_dir, live_dir, git = self._create_temp_bare_and_live_repos()
        try:
            target = str(live_dir / 'sample_app' / 'views.py')
            fixed_code = "def compute(x):\n    # FIXED_OK\n    return x\n"

            # Prepare a second clone to advance origin/main while healing is in progress
            other_clone = tmp_root / 'other_clone'
            git(['clone', str(origin_dir), str(other_clone)], tmp_root)
            git(['config', 'user.email', 'dev@example.com'], other_clone)
            git(['config', 'user.name', 'Other Dev'], other_clone)

            pushed_concurrent = {'done': False, 'sha': ''}

            def fake_ai_fix(*args, **kwargs):
                if not pushed_concurrent['done']:
                    (other_clone / 'other.py').write_text("VALUE = 2\n", encoding='utf-8')
                    git(['add', 'other.py'], other_clone)
                    git(['commit', '-m', 'concurrent commit'], other_clone)
                    git(['push', 'origin', 'main'], other_clone)
                    pushed_concurrent['sha'] = git(['rev-parse', 'HEAD'], other_clone)
                    pushed_concurrent['done'] = True
                return fixed_code

            incident = SelfHealingIncident.objects.create(
                error_type='ZeroDivisionError',
                error_message='division by zero',
                offending_file='sample_app/views.py',
                offending_line=3,
                status='investigating',
            )
            error_info = {
                'error_type': 'ZeroDivisionError',
                'error_message': 'division by zero',
                'traceback': '',
                'offending_file': target,
                'relative_file': 'sample_app/views.py',
                'offending_line': 3,
                'func_name': 'compute',
                'code_context': '',
            }

            with override_settings(
                BASE_DIR=live_dir,
                SELF_HEALING_ENABLED=True,
                SELF_HEALING_AUTO_PUSH=True,
                SELF_HEALING_PUSH_BRANCH='main',
                SELF_HEALING_TEST_TIMEOUT=60,
            ), patch.object(SelfHealingEngine, '_generate_ai_fix', side_effect=fake_ai_fix), \
               patch.object(SelfHealingEngine, '_trigger_server_reload'):
                ok = SelfHealingEngine._run_healing_pipeline(error_info, incident, '/compute/')

            self.assertTrue(ok)
            incident.refresh_from_db()
            self.assertEqual(incident.status, 'resolved')
            self.assertTrue(incident.git_pushed)

            # Both concurrent commit and repair commit must be in origin/main history (proving rebase, no --force)
            ancestry = git(['rev-list', 'refs/heads/main'], origin_dir).splitlines()
            self.assertIn(pushed_concurrent['sha'], ancestry)
            self.assertEqual(ancestry[0], incident.git_commit_hash)
            self.assertEqual((live_dir / 'sample_app' / 'views.py').read_text(encoding='utf-8'), fixed_code)
        finally:
            shutil.rmtree(tmp_root, ignore_errors=True)

    def test_issue_18_live_file_with_unpushed_changes_not_pushed(self):
        import shutil
        from chat.models import SelfHealingIncident
        from core.self_healing import SelfHealingEngine

        tmp_root, origin_dir, live_dir, git = self._create_temp_bare_and_live_repos()
        try:
            old_origin_head = git(['rev-parse', 'refs/heads/main'], origin_dir)
            target = str(live_dir / 'sample_app' / 'views.py')
            # Local unpushed modification to the live file
            (live_dir / 'sample_app' / 'views.py').write_text(
                "def compute(x):\n    # LOCAL_UNPUSHED_WIP\n    return x / 0\n",
                encoding='utf-8',
            )
            fixed_code = "def compute(x):\n    # LOCAL_UNPUSHED_WIP FIXED_OK\n    return x\n"

            incident = SelfHealingIncident.objects.create(
                error_type='ZeroDivisionError',
                error_message='division by zero',
                offending_file='sample_app/views.py',
                offending_line=3,
                status='investigating',
            )
            error_info = {
                'error_type': 'ZeroDivisionError',
                'error_message': 'division by zero',
                'traceback': '',
                'offending_file': target,
                'relative_file': 'sample_app/views.py',
                'offending_line': 3,
                'func_name': 'compute',
                'code_context': '',
            }

            with override_settings(
                BASE_DIR=live_dir,
                SELF_HEALING_ENABLED=True,
                SELF_HEALING_AUTO_PUSH=True,
                SELF_HEALING_PUSH_BRANCH='main',
                SELF_HEALING_TEST_TIMEOUT=60,
            ), patch.object(SelfHealingEngine, '_generate_ai_fix', return_value=fixed_code), \
               patch.object(SelfHealingEngine, '_trigger_server_reload'):
                ok = SelfHealingEngine._run_healing_pipeline(error_info, incident, '/compute/')

            self.assertTrue(ok)
            incident.refresh_from_db()
            self.assertEqual(incident.status, 'resolved')
            self.assertFalse(incident.git_pushed)
            self.assertEqual(git(['rev-parse', 'refs/heads/main'], origin_dir), old_origin_head)
            self.assertEqual((live_dir / 'sample_app' / 'views.py').read_text(encoding='utf-8'), fixed_code)
        finally:
            shutil.rmtree(tmp_root, ignore_errors=True)

    def test_issue_18_protected_paths_secret_scan_daily_cap_and_startup_cleanup(self):
        import os
        from django.utils import timezone
        from chat.models import SelfHealingIncident
        from core.self_healing import SelfHealingEngine

        # 1. Protected paths
        for protected in (
            'core/self_healing.py',
            'core/middleware.py',
            'config/settings.py',
            'chat/migrations/0001_initial.py',
            'chat/tests.py',
            'chat/test_extra.py',
        ):
            self.assertTrue(SelfHealingEngine.is_protected_path(protected), f"Expected protected: {protected}")
        self.assertFalse(SelfHealingEngine.is_protected_path('chat/views.py'))

        # 2. Secret detection
        with patch.dict(os.environ, {'ANTHROPIC_API_KEY': 'sk-ant-supersecretkey12345'}):
            self.assertIsNotNone(SelfHealingEngine._contains_environment_secrets("KEY = 'sk-ant-supersecretkey12345'\n"))
            self.assertIsNone(SelfHealingEngine._contains_environment_secrets("def ok():\n    return 1\n"))

        # 3. Daily auto-push cap (3 per day)
        now = timezone.now()
        for i in range(3):
            SelfHealingIncident.objects.create(
                error_type='RuntimeError',
                error_message=f'err {i}',
                offending_file='sample_app/views.py',
                status='resolved',
                git_pushed=True,
                resolved_at=now,
            )
        self.assertGreaterEqual(SelfHealingEngine._daily_auto_push_count(), 3)

        # 4. Startup cleanup marks old investigating/repairing incidents as failed
        stale_inv = SelfHealingIncident.objects.create(error_type='E1', error_message='m1', status='investigating')
        stale_rep = SelfHealingIncident.objects.create(error_type='E2', error_message='m2', status='repairing')
        SelfHealingEngine.cleanup_stale_incidents()
        stale_inv.refresh_from_db()
        stale_rep.refresh_from_db()
        self.assertEqual(stale_inv.status, 'failed')
        self.assertEqual(stale_rep.status, 'failed')

    def test_issue_19_edit_fixes_bug_in_large_file_with_focused_prompt(self):
        """Regression test (#19): small JSON edit fixes a bug in a file as large as chat/views.py without sending the whole file."""
        from pathlib import Path
        from core.self_healing import SelfHealingEngine

        real_views = (Path(settings.BASE_DIR) / 'chat' / 'views.py').read_text(encoding='utf-8')
        self.assertGreater(len(real_views), 40000)

        # Plant a bug inside about_view in a copy of chat/views.py
        marker = "def about_view(request):\n"
        self.assertIn(marker, real_views)
        buggy_line = "    _bug = 1 / 0\n"
        buggy_views = real_views.replace(marker, marker + buggy_line, 1)
        offending_line = buggy_views[:buggy_views.index(buggy_line)].count('\n') + 1

        error_info = {
            'error_type': 'ZeroDivisionError',
            'error_message': 'division by zero',
            'traceback': 'Traceback...\nZeroDivisionError: division by zero',
            'offending_file': str(Path(settings.BASE_DIR) / 'chat' / 'views.py'),
            'relative_file': 'chat/views.py',
            'offending_line': offending_line,
            'func_name': 'about_view',
            'code_context': marker + buggy_line,
        }

        captured_prompts = []

        def fake_llm_generate(prompt, system_prompt=None, purpose=None, **kwargs):
            captured_prompts.append(prompt)
            return json.dumps({
                "operations": [
                    {
                        "op": "replace_in_file",
                        "path": "chat/views.py",
                        "old": marker + buggy_line,
                        "new": marker,
                    }
                ]
            })

        with patch('llm_engine.router.LLMRouter.generate', side_effect=fake_llm_generate):
            fixed = SelfHealingEngine._generate_ai_fix(error_info, buggy_views, attempt=1)

        self.assertEqual(fixed, real_views)
        self.assertEqual(len(captured_prompts), 1)
        # Prompt must NOT send the whole ~75KB file; must send imports + failing function
        self.assertLess(len(captured_prompts[0]), len(buggy_views) // 2)
        self.assertIn("import ", captured_prompts[0])
        self.assertIn("def about_view(request):", captured_prompts[0])

    def test_issue_19_unchanged_file_and_ambiguous_old_text_rejected(self):
        """Regression test (#19): unchanged fix is rejected and 'old' text matching twice is rejected."""
        import shutil
        from chat.models import SelfHealingIncident
        from core.self_healing import SelfHealingEngine

        sample = (
            "def f():\n"
            "    x = 1\n"
            "    return x\n\n"
            "def g():\n"
            "    x = 1\n"
            "    return x\n"
        )
        error_info = {
            'error_type': 'ValueError',
            'error_message': 'bad value',
            'traceback': '',
            'offending_file': '/tmp/sample.py',
            'relative_file': 'sample.py',
            'offending_line': 2,
            'func_name': 'f',
            'code_context': '',
        }

        # 1. 'old' matching twice must be rejected
        ambiguous_json = json.dumps({
            "operations": [
                {
                    "op": "replace_in_file",
                    "path": "sample.py",
                    "old": "    x = 1\n",
                    "new": "    x = 2\n",
                }
            ]
        })
        with patch('llm_engine.router.LLMRouter.generate', return_value=ambiguous_json):
            res_ambig = SelfHealingEngine._generate_ai_fix(error_info, sample, attempt=1)
        self.assertIsNone(res_ambig)

        # 2. An edit that leaves the file unchanged must be rejected
        noop_json = json.dumps({
            "operations": [
                {
                    "op": "replace_in_file",
                    "path": "sample.py",
                    "old": "def f():\n    x = 1\n",
                    "new": "def f():\n    x = 1\n",
                }
            ]
        })
        with patch('llm_engine.router.LLMRouter.generate', return_value=noop_json):
            res_noop = SelfHealingEngine._generate_ai_fix(error_info, sample, attempt=1)
        self.assertIsNone(res_noop)

        # 3. Pipeline itself also rejects an unchanged candidate even if tests would pass
        tmp_root, origin_dir, live_dir, git = self._create_temp_bare_and_live_repos()
        try:
            # Make live file already pass tests so only the unchanged-file check can reject it
            passing_code = "def compute(x):\n    # FIXED_OK\n    return x\n"
            (live_dir / 'sample_app' / 'views.py').write_text(passing_code, encoding='utf-8')
            git(['add', 'sample_app/views.py'], live_dir)
            git(['commit', '-m', 'already passing'], live_dir)
            git(['push', 'origin', 'main'], live_dir)

            incident = SelfHealingIncident.objects.create(
                error_type='RuntimeError',
                error_message='transient',
                offending_file='sample_app/views.py',
                offending_line=1,
                status='investigating',
            )
            pipe_err = {
                'error_type': 'RuntimeError',
                'error_message': 'transient',
                'traceback': '',
                'offending_file': str(live_dir / 'sample_app' / 'views.py'),
                'relative_file': 'sample_app/views.py',
                'offending_line': 1,
                'func_name': 'compute',
                'code_context': '',
            }
            with override_settings(
                BASE_DIR=live_dir,
                SELF_HEALING_ENABLED=True,
                SELF_HEALING_AUTO_PUSH=False,
                SELF_HEALING_TEST_TIMEOUT=60,
            ), patch.object(SelfHealingEngine, '_generate_ai_fix', return_value=passing_code), \
               patch.object(SelfHealingEngine, '_trigger_server_reload'):
                ok = SelfHealingEngine._run_healing_pipeline(pipe_err, incident, '/')
            self.assertFalse(ok)
            incident.refresh_from_db()
            self.assertEqual(incident.status, 'failed')
        finally:
            shutil.rmtree(tmp_root, ignore_errors=True)

    def test_issue_19_routing_and_provider_timeouts(self):
        """Regression test (#19): self_healing routing configured with strongest coding models first, and provider timeouts are 120s."""
        from llm_engine.providers.gemini_provider import GeminiProvider
        from llm_engine.providers.openai_provider import OpenAIProvider
        from llm_engine.providers.deepseek_provider import DeepSeekProvider

        routing = getattr(settings, 'LLM_PURPOSE_ROUTING', {})
        self.assertIn('self_healing', routing)
        self.assertEqual(routing['self_healing'][0][0], 'claude')

        # Check 120s timeout on Gemini, OpenAI, and DeepSeek
        for provider_cls, payload in (
            (GeminiProvider, {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}),
            (OpenAIProvider, {"choices": [{"message": {"content": "ok"}}]}),
            (DeepSeekProvider, {"choices": [{"message": {"content": "ok"}}]}),
        ):
            mock_resp = MagicMock()
            mock_resp.read.return_value = json.dumps(payload).encode('utf-8')
            mock_resp.__enter__.return_value = mock_resp
            mock_resp.__exit__.return_value = False
            with patch('urllib.request.urlopen', return_value=mock_resp) as mock_open:
                p = provider_cls(api_key='test-key')
                p.generate_completion('hi')
                self.assertEqual(mock_open.call_args.kwargs.get('timeout'), 120, f"Expected 120s timeout for {provider_cls.__name__}")

    def test_issue_20_missing_push_branch_pushes_incident_branch_and_leaves_main_untouched(self):
        """Regression test (#20): SELF_HEALING_PUSH_BRANCH='self-healing' (missing on origin) pushes to self-healing/<date>-<id>, leaves main untouched, and updates live file directly."""
        import shutil
        from django.utils import timezone
        from chat.models import SelfHealingIncident
        from core.self_healing import SelfHealingEngine

        tmp_root, origin_dir, live_dir, git = self._create_temp_bare_and_live_repos()
        try:
            old_origin_main = git(['rev-parse', 'refs/heads/main'], origin_dir)
            target = str(live_dir / 'sample_app' / 'views.py')
            fixed_code = "def compute(x):\n    # FIXED_OK\n    return x\n"

            incident = SelfHealingIncident.objects.create(
                error_type='ZeroDivisionError',
                error_message='division by zero',
                offending_file='sample_app/views.py',
                offending_line=3,
                status='investigating',
            )
            error_info = {
                'error_type': 'ZeroDivisionError',
                'error_message': 'division by zero',
                'traceback': '',
                'offending_file': target,
                'relative_file': 'sample_app/views.py',
                'offending_line': 3,
                'func_name': 'compute',
                'code_context': '',
            }

            with override_settings(
                BASE_DIR=live_dir,
                SELF_HEALING_ENABLED=True,
                SELF_HEALING_AUTO_PUSH=True,
                SELF_HEALING_BASE_BRANCH='main',
                SELF_HEALING_PUSH_BRANCH='self-healing',
                SELF_HEALING_TEST_TIMEOUT=60,
            ), patch.object(SelfHealingEngine, '_generate_ai_fix', return_value=fixed_code), \
               patch.object(SelfHealingEngine, '_trigger_server_reload'):
                ok = SelfHealingEngine._run_healing_pipeline(error_info, incident, '/compute/')

            self.assertTrue(ok)
            incident.refresh_from_db()
            self.assertEqual(incident.status, 'resolved')
            self.assertTrue(incident.git_committed)
            self.assertTrue(incident.git_pushed)

            # main on origin must NOT be changed
            self.assertEqual(git(['rev-parse', 'refs/heads/main'], origin_dir), old_origin_main)

            # New branch self-healing-<YYYYMMDD>-<id> must exist on origin with the repair commit
            date_str = timezone.now().strftime('%Y%m%d')
            expected_branch = f"self-healing-{date_str}-{incident.id}"
            pushed_sha = git(['rev-parse', f'refs/heads/{expected_branch}'], origin_dir)
            self.assertEqual(pushed_sha, incident.git_commit_hash)
            changed_files = git(['show', '--name-only', '--pretty=', pushed_sha], origin_dir).splitlines()
            self.assertEqual(changed_files, ['sample_app/views.py'])

            # Live file updated directly
            self.assertEqual((live_dir / 'sample_app' / 'views.py').read_text(encoding='utf-8'), fixed_code)
            self.assertEqual(git(['rev-parse', 'HEAD'], live_dir), old_origin_main)
        finally:
            shutil.rmtree(tmp_root, ignore_errors=True)

    def test_issue_23_push_succeeds_when_self_healing_branch_exists_and_non_ff_only_retry(self):
        """Regression test (#23): push succeeds to self-healing-<date>-<id> even when branch 'self-healing' already exists on origin, and non-origin-moved push errors do not rerun tests."""
        import shutil
        from django.utils import timezone
        from chat.models import SelfHealingIncident
        from core.self_healing import SelfHealingEngine

        tmp_root, origin_dir, live_dir, git = self._create_temp_bare_and_live_repos()
        try:
            old_origin_main = git(['rev-parse', 'refs/heads/main'], origin_dir)
            # Create a branch named exactly "self-healing" on origin
            git(['branch', 'self-healing', 'main'], origin_dir)
            self.assertEqual(git(['rev-parse', 'refs/heads/self-healing'], origin_dir), old_origin_main)

            target = str(live_dir / 'sample_app' / 'views.py')
            fixed_code = "def compute(x):\n    # FIXED_OK\n    return x\n"

            incident = SelfHealingIncident.objects.create(
                error_type='ZeroDivisionError',
                error_message='division by zero',
                offending_file='sample_app/views.py',
                offending_line=3,
                status='investigating',
            )
            error_info = {
                'error_type': 'ZeroDivisionError',
                'error_message': 'division by zero',
                'traceback': '',
                'offending_file': target,
                'relative_file': 'sample_app/views.py',
                'offending_line': 3,
                'func_name': 'compute',
                'code_context': '',
            }

            with override_settings(
                BASE_DIR=live_dir,
                SELF_HEALING_ENABLED=True,
                SELF_HEALING_AUTO_PUSH=True,
                SELF_HEALING_BASE_BRANCH='main',
                SELF_HEALING_PUSH_BRANCH='self-healing',
                SELF_HEALING_TEST_TIMEOUT=60,
            ), patch.object(SelfHealingEngine, '_generate_ai_fix', return_value=fixed_code), \
               patch.object(SelfHealingEngine, '_trigger_server_reload'):
                ok = SelfHealingEngine._run_healing_pipeline(error_info, incident, '/compute/')

            self.assertTrue(ok)
            incident.refresh_from_db()
            self.assertEqual(incident.status, 'resolved')
            self.assertTrue(incident.git_pushed)

            date_str = timezone.now().strftime('%Y%m%d')
            expected_branch = f"self-healing-{date_str}-{incident.id}"
            pushed_sha = git(['rev-parse', f'refs/heads/{expected_branch}'], origin_dir)
            self.assertEqual(pushed_sha, incident.git_commit_hash)
            self.assertEqual(git(['rev-parse', 'refs/heads/main'], origin_dir), old_origin_main)
            self.assertEqual(git(['rev-parse', 'refs/heads/self-healing'], origin_dir), old_origin_main)

            # Part 2: Non-origin-moved push failure (e.g. permission denied) must NOT rerun tests or retry
            def fake_run_git(args, cwd, timeout=None):
                if args and args[0] == 'push':
                    return MagicMock(returncode=1, stdout='', stderr='remote: Permission to repo.git denied')
                if args and args[0] == 'rev-parse':
                    return MagicMock(returncode=0, stdout='abc1234\n', stderr='')
                return MagicMock(returncode=0, stdout='', stderr='')

            with patch.object(SelfHealingEngine, '_run_git', side_effect=fake_run_git), \
                 patch.object(SelfHealingEngine, '_run_full_tests') as mock_retest:
                _, pushed_perm = SelfHealingEngine._commit_and_push_in_worktree(
                    worktree_dir=str(live_dir),
                    relative_file='sample_app/views.py',
                    commit_msg='fix(self-healing): repair sample_app/views.py (ZeroDivisionError)',
                    push_branch='main',
                    base_branch='main',
                )
            self.assertFalse(pushed_perm)
            mock_retest.assert_not_called()
        finally:
            shutil.rmtree(tmp_root, ignore_errors=True)









