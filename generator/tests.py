from django.test import TestCase, override_settings
from generator.path_safety import PathSafetyManager, PathSafetyError
from generator.protocol import EditProtocolEngine, ProtocolValidationError
from generator.planner import PlanValidator, PlanGenerator, PlanValidationError
from generator.diffing import DiffEngine
from generator.runtime_verifier import RuntimeVerifier
from chat.models import Session, ProjectFile, FileVersion, ProjectPlan
from django.contrib.auth import get_user_model

User = get_user_model()

class Phase1ProtocolAndWorkspaceTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='testuser', email='test@example.com', password='Password123!')
        self.session = Session.objects.create(user=self.user, title="Test Session")

    def test_path_safety_valid(self):
        self.assertEqual(PathSafetyManager.validate_path("todo/models.py"), "todo/models.py")
        self.assertEqual(PathSafetyManager.validate_path("static/css/style.css"), "static/css/style.css")
        self.assertEqual(PathSafetyManager.validate_path("Dockerfile"), "Dockerfile")

    def test_path_safety_prohibited_paths(self):
        # Path traversal
        with self.assertRaises(PathSafetyError):
            PathSafetyManager.validate_path("../etc/passwd")

        with self.assertRaises(PathSafetyError):
            PathSafetyManager.validate_path("todo/../../secret.txt")

        # Absolute paths
        with self.assertRaises(PathSafetyError):
            PathSafetyManager.validate_path("/etc/passwd")

        # Disallowed extensions
        with self.assertRaises(PathSafetyError):
            PathSafetyManager.validate_path("executable.exe")

        # Null bytes
        with self.assertRaises(PathSafetyError):
            PathSafetyManager.validate_path("test.py\x00.exe")

    def test_path_safety_file_size_and_count_limits(self):
        oversized = "a" * (201 * 1024)
        with self.assertRaises(PathSafetyError):
            PathSafetyManager.validate_file_content(oversized)

        with self.assertRaises(PathSafetyError):
            PathSafetyManager.validate_project_file_count(PathSafetyManager.get_max_files_per_project())

    def test_edit_protocol_json_strip_fences(self):
        raw_json = "```json\n{\"summary\": \"Created models\", \"operations\": []}\n```"
        data = EditProtocolEngine.parse_payload(raw_json)
        self.assertEqual(data["summary"], "Created models")

    def test_replace_in_file_exact_matches(self):
        files = {"todo/views.py": "def foo():\n    pass\n"}

        # 1 match (valid)
        payload = {
            "summary": "Updated view",
            "operations": [
                {"op": "replace_in_file", "path": "todo/views.py", "old": "pass", "new": "return True"}
            ]
        }
        validated = EditProtocolEngine.validate_operations(payload, files)
        updated = EditProtocolEngine.apply_operations_atomically(validated, files)
        self.assertEqual(updated["todo/views.py"], "def foo():\n    return True\n")

        # 0 matches (invalid)
        payload_0 = {
            "summary": "Update missing text",
            "operations": [
                {"op": "replace_in_file", "path": "todo/views.py", "old": "nonexistent_text", "new": "bar"}
            ]
        }
        with self.assertRaises(ProtocolValidationError):
            EditProtocolEngine.validate_operations(payload_0, files)

        # 2 matches (invalid)
        files_multi = {"todo/views.py": "pass\npass\n"}
        payload_2 = {
            "summary": "Update ambiguous text",
            "operations": [
                {"op": "replace_in_file", "path": "todo/views.py", "old": "pass", "new": "bar"}
            ]
        }
        with self.assertRaises(ProtocolValidationError):
            EditProtocolEngine.validate_operations(payload_2, files_multi)

    def test_atomic_apply_rollback_on_failure(self):
        files = {"todo/models.py": "class Task:\n    pass\n"}
        payload = {
            "summary": "Batch ops with one failure",
            "operations": [
                {"op": "create_file", "path": "todo/forms.py", "content": "# forms"},
                {"op": "replace_in_file", "path": "todo/models.py", "old": "INVALID_OLD_TEXT", "new": "# new"}
            ]
        }

        # Should fail atomically without applying any operations
        with self.assertRaises(ProtocolValidationError):
            EditProtocolEngine.validate_operations(payload, files)

        # Confirm original files dict remains untouched
        self.assertNotIn("todo/forms.py", files)
        self.assertEqual(files["todo/models.py"], "class Task:\n    pass\n")

    def test_versioned_project_file_workspace(self):
        pf = ProjectFile.objects.create(session=self.session, path="todo/models.py", content="class Task: pass", current_version=1)
        self.assertEqual(pf.versions.count(), 1)
        fv1 = pf.versions.first()
        self.assertEqual(fv1.version_number, 1)
        self.assertEqual(fv1.content, "class Task: pass")

        v2 = pf.create_new_version("class Task:\n    title = models.CharField(max_length=100)", source='user_feedback')
        self.assertEqual(pf.current_version, 2)
        self.assertEqual(pf.content, "class Task:\n    title = models.CharField(max_length=100)")
        self.assertEqual(pf.versions.count(), 2)

    def test_diff_engine(self):
        old_text = "line 1\nline 2\n"
        new_text = "line 1\nline 2 updated\n"
        diff = DiffEngine.generate_unified_diff(old_text, new_text, from_label="v1", to_label="v2")
        self.assertIn("-line 2", diff)
        self.assertIn("+line 2 updated", diff)


class Phase2PlannerTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='planner_user', email='planner@example.com', password='Password123!')
        self.session = Session.objects.create(user=self.user, title="Planner Session", status='interviewing')

    def test_valid_plan_topological_sort(self):
        valid_plan = {
            "project_name": "task_manager",
            "files": [
                {"path": "todo/views.py", "purpose": "Views", "depends_on": ["todo/models.py"], "exports": [{"name": "views_fn"}]},
                {"path": "todo/models.py", "purpose": "Models", "depends_on": [], "exports": [{"name": "Task"}]}
            ],
            "check_commands": ["python manage.py check", "malicious_command"],
            "test_commands": ["python manage.py test"]
        }
        res = PlanValidator.validate_and_sort_plan(valid_plan)
        order = res['generation_order']
        self.assertEqual(order, ["todo/models.py", "todo/views.py"])
        # Disallowed command must be dropped
        self.assertEqual(res['clean_plan']['check_commands'], ["python manage.py check"])

    def test_plan_dependency_cycle_detection(self):
        cycle_plan = {
            "project_name": "cycle_app",
            "files": [
                {"path": "a.py", "purpose": "A", "depends_on": ["b.py"]},
                {"path": "b.py", "purpose": "B", "depends_on": ["a.py"]}
            ]
        }
        from generator.planner import PlanValidationError
        with self.assertRaises(PlanValidationError):
            PlanValidator.validate_and_sort_plan(cycle_plan)

    def test_plan_missing_dependency(self):
        missing_dep_plan = {
            "project_name": "missing_app",
            "files": [
                {"path": "views.py", "purpose": "Views", "depends_on": ["nonexistent_models.py"]}
            ]
        }
        from generator.planner import PlanValidationError
        with self.assertRaises(PlanValidationError):
            PlanValidator.validate_and_sort_plan(missing_dep_plan)

    def test_plan_generator_mock(self):
        from generator.planner import PlanGenerator
        plan_obj = PlanGenerator.generate_plan("Build a todo app in Django", self.session, provider_name='free')
        self.assertIsNotNone(plan_obj)
        self.assertEqual(plan_obj.status, 'draft')
        self.assertIn("todo/models.py", plan_obj.generation_order)

    def test_state_machine_transitions(self):
        from chat.state_machine import SessionStateMachine, InvalidStateTransitionError
        
        # Valid transition: interviewing -> srs_ready
        SessionStateMachine.transition_to(self.session, 'srs_ready')
        self.assertEqual(self.session.status, 'srs_ready')

        # Valid transition: srs_ready -> plan_draft
        SessionStateMachine.transition_to(self.session, 'plan_draft')
        self.assertEqual(self.session.status, 'plan_draft')

        # Invalid transition: plan_draft -> completed
        with self.assertRaises(InvalidStateTransitionError):
            SessionStateMachine.transition_to(self.session, 'completed')


class Phase3VerifierTestCase(TestCase):
    def test_clean_project_zero_errors(self):
        from generator.verifier import StaticVerifier
        clean_files = {
            "todo/models.py": "from django.db import models\nclass Task(models.Model):\n    title = models.CharField(max_length=100)\n",
            "todo/views.py": "from django.shortcuts import render\nfrom .models import Task\ndef task_list(request):\n    tasks = Task.objects.all()\n    return render(request, 'todo/list.html', {'tasks': tasks})\n",
            "todo/templates/todo/list.html": "<h1>Task List</h1>",
            "requirements.txt": "django>=5.0\n"
        }
        res = StaticVerifier.verify_project(clean_files)
        self.assertTrue(res['passed'])
        self.assertEqual(res['error_count'], 0)

    def test_broken_syntax_fixture(self):
        from generator.verifier import StaticVerifier
        broken_files = {
            "bad_syntax.py": "def foo(:\n    pass\n"
        }
        res = StaticVerifier.verify_project(broken_files)
        self.assertFalse(res['passed'])
        self.assertGreaterEqual(res['error_count'], 1)
        self.assertEqual(res['issues'][0]['check'], 'syntax')

    def test_broken_import_and_missing_template(self):
        from generator.verifier import StaticVerifier
        broken_files = {
            "views.py": "from django.shortcuts import render\nfrom .models import NonExistentModel\ndef my_view(request):\n    return render(request, 'missing_template.html', {})\n",
            "models.py": "class ExistingModel:\n    pass\n"
        }
        res = StaticVerifier.verify_project(broken_files)
        self.assertFalse(res['passed'])
        checks = [i['check'] for i in res['issues']]
        self.assertIn('local_import_resolution', checks)
        self.assertIn('missing_template', checks)

    def test_broken_contract_export(self):
        from generator.verifier import StaticVerifier
        files = {
            "todo/models.py": "class Task:\n    pass\n"
        }
        plan_data = {
            "files": [
                {"path": "todo/models.py", "exports": [{"name": "MissingClass"}]}
            ]
        }
        res = StaticVerifier.verify_project(files, plan_data)
        self.assertFalse(res['passed'])
        self.assertIn('contract', [i['check'] for i in res['issues']])

    def test_unresolved_url_view(self):
        from generator.verifier import StaticVerifier
        files = {
            "urls.py": "from django.urls import path\nurlpatterns = [path('items/', nonexistent_view_func)]\n"
        }
        res = StaticVerifier.verify_project(files)
        self.assertFalse(res['passed'])
        self.assertIn('unresolved_url_view', [i['check'] for i in res['issues']])


class Phase4RepairLoopTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='repair_user', email='repair@example.com', password='Password123!')
        self.session = Session.objects.create(user=self.user, title="Repair Session", status='verifying')

    def test_repair_loop_one_attempt_success(self):
        from generator.repair import CodeRepairEngine
        broken_files = {
            "bad_syntax.py": "def foo(:\n    pass\n"
        }
        res = CodeRepairEngine.run_repair_loop(self.session, broken_files, max_attempts=3, provider_name='free')
        self.assertEqual(res['status'], 'verified')
        self.assertEqual(res['attempts'], 1)
        self.assertIn("Static verification passed after 1 repair loop", res['honest_message'])
        self.assertEqual(res['files']['bad_syntax.py'], "def foo():\n    pass\n")

    def test_repair_loop_no_progress_stop(self):
        from generator.repair import CodeRepairEngine
        
        # Unfixable file (mock returns invalid payload for this path)
        broken_files = {
            "unfixable.py": "def unfixable_fn(:\n    pass\n"
        }
        res = CodeRepairEngine.run_repair_loop(self.session, broken_files, max_attempts=3, provider_name='free')
        self.assertEqual(res['status'], 'needs_attention')
        self.assertIn("remain", res['honest_message'].lower())

    def test_repair_loop_honest_message_formatting(self):
        from generator.repair import CodeRepairEngine
        files = {"ok.py": "x = 1\n"}
        res = CodeRepairEngine.run_repair_loop(self.session, files, max_attempts=3, provider_name='free')
        self.assertEqual(res['status'], 'verified')
        self.assertIn("Runtime checks were not run", res['honest_message'])


class Phase5JobsEngineTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='job_user', email='job@example.com', password='Password123!')
        self.session = Session.objects.create(user=self.user, title="Job Session", status='srs_ready')

    def test_job_concurrency_guard(self):
        from generator.jobs import JobExecutionEngine, JobConcurrencyError
        job1 = JobExecutionEngine.create_job(self.session, self.user, 'plan')
        self.assertEqual(job1.status, 'queued')

        # Creating 2nd active job for same session must raise JobConcurrencyError
        with self.assertRaises(JobConcurrencyError):
            JobExecutionEngine.create_job(self.session, self.user, 'generate')

    def test_job_event_sequence_numbers(self):
        from generator.jobs import JobExecutionEngine
        job = JobExecutionEngine.create_job(self.session, self.user, 'plan')
        e1 = job.log_event('info', 'First event')
        e2 = job.log_event('file_started', 'Second event')
        self.assertEqual(e1.sequence_number, 1)
        self.assertEqual(e2.sequence_number, 2)

    def test_job_cancellation(self):
        from generator.jobs import JobExecutionEngine
        job = JobExecutionEngine.create_job(self.session, self.user, 'generate')
        job.cancel_requested = True
        job.save()

        executed = JobExecutionEngine.run_job(job.id, provider_name='free')
        self.assertEqual(executed.status, 'cancelled')

    def test_plan_job_eager_execution(self):
        from generator.jobs import JobExecutionEngine
        job = JobExecutionEngine.create_job(self.session, self.user, 'plan')
        executed = JobExecutionEngine.run_job(job.id, provider_name='free')
        self.assertEqual(executed.status, 'succeeded')
        self.assertEqual(executed.events.count(), 3)

    def test_flutter_assets_gitkeep_allowed_while_other_dotfiles_blocked_and_zip_includes_gitkeep(self):
        import io
        import zipfile
        from unittest.mock import patch
        from generator.jobs import JobExecutionEngine
        from exporter.archiver import ZipArchiver
        from chat.models import ProjectPlan

        # .env and .git/config must remain rejected
        for blocked in ('.env', '.git/config', 'sub/.env', '.secret'):
            with self.assertRaises(PathSafetyError, msg=f"Expected PathSafetyError for {blocked}"):
                PathSafetyManager.validate_path(blocked)

        # Create a Flutter plan whose pubspec.yaml lists '- assets/images/'
        plan_data = {
            "project_name": "flutter_asset_app",
            "tech_stack": "Flutter",
            "files": [
                {"path": "pubspec.yaml", "role": "Manifest", "dependencies": [], "exports": []},
                {"path": "lib/main.dart", "role": "Entrypoint", "dependencies": [], "exports": ["main"]},
            ],
        }
        ProjectPlan.objects.create(
            session=self.session,
            plan_data=plan_data,
            generation_order=['pubspec.yaml', 'lib/main.dart'],
            status='approved',
        )
        self.session.status = 'plan_approved'
        self.session.save()

        pubspec_content = (
            "name: flutter_asset_app\n"
            "description: Test app\n"
            "environment:\n"
            "  sdk: '>=3.0.0 <4.0.0'\n"
            "dependencies:\n"
            "  flutter:\n"
            "    sdk: flutter\n"
            "flutter:\n"
            "  uses-material-design: true\n"
            "  assets:\n"
            "    - assets/images/\n"
        )
        main_dart_content = (
            "import 'package:flutter/material.dart';\n"
            "void main() => runApp(const MaterialApp(home: Scaffold(body: Text('Hi'))));\n"
        )

        def fake_gen_file(module_name, **kwargs):
            if module_name == 'pubspec.yaml':
                return pubspec_content
            return main_dart_content

        with patch('generator.code_builder.CodeBuilder.generate_code_for_module', side_effect=fake_gen_file):
            job = JobExecutionEngine.create_job(self.session, self.user, 'generate')
            executed = JobExecutionEngine.run_job(job.id, provider_name='mock')

        self.assertEqual(executed.status, 'succeeded', f"Job failed with: {executed.error_message}")
        self.assertTrue(
            ProjectFile.objects.filter(session=self.session, path='assets/images/.gitkeep').exists()
        )

        # Exported ZIP must contain assets/images/.gitkeep
        zip_bytes = ZipArchiver.create_project_zip(self.session)
        with zipfile.ZipFile(io.BytesIO(zip_bytes), 'r') as zf:
            names = zf.namelist()
            self.assertTrue(
                any(n.endswith('assets/images/.gitkeep') for n in names),
                f"Expected assets/images/.gitkeep in ZIP, got: {names}"
            )

    def test_cancel_mid_generation_via_job_api_and_worker(self):
        from unittest.mock import patch
        from django.test import Client
        from chat.models import ProjectPlan, Message
        from chat.views import _run_job_worker
        from generator.jobs import JobExecutionEngine

        self.user.profile.is_verified = True
        self.user.profile.save()
        client = Client()
        client.force_login(self.user)

        plan_data = {
            "project_name": "cancel_job_app",
            "tech_stack": "Python",
            "files": [
                {"path": "app/a.py", "role": "Module A", "dependencies": [], "exports": ["a"]},
                {"path": "app/b.py", "role": "Module B", "dependencies": [], "exports": ["b"]},
            ],
        }
        ProjectPlan.objects.create(
            session=self.session,
            plan_data=plan_data,
            generation_order=['app/a.py', 'app/b.py'],
            status='approved',
        )
        self.session.status = 'plan_approved'
        self.session.save()

        job = JobExecutionEngine.create_job(self.session, self.user, 'generate')

        def fake_gen(module_name, **kwargs):
            if module_name == 'app/a.py':
                # User cancels mid-generation via /api/jobs/<id>/cancel/
                resp = client.post(f'/api/jobs/{job.id}/cancel/')
                self.assertEqual(resp.status_code, 200)
                return "def a():\n    return 1\n"
            return "def b():\n    return 2\n"

        with patch('generator.code_builder.CodeBuilder.generate_code_for_module', side_effect=fake_gen):
            _run_job_worker(job.id, 'mock')

        job.refresh_from_db()
        self.session.refresh_from_db()
        self.assertEqual(job.status, 'cancelled')
        self.assertEqual(self.session.status, 'srs_ready')
        self.assertTrue(ProjectFile.objects.filter(session=self.session, path='app/a.py').exists())
        self.assertFalse(ProjectFile.objects.filter(session=self.session, path='app/b.py').exists())

        last_msg = Message.objects.filter(session=self.session, role='assistant').last()
        self.assertIsNotNone(last_msg)
        self.assertIn('Generation cancelled', last_msg.content)
        self.assertNotIn('Codebase Ready', last_msg.content)

    def test_cancel_mid_generation_via_session_api_and_sync_trigger(self):
        from unittest.mock import patch
        from django.test import Client
        from chat.models import ProjectPlan
        from chat.views import _trigger_generation_job

        self.user.profile.is_verified = True
        self.user.profile.save()
        client = Client()
        client.force_login(self.user)

        plan_data = {
            "project_name": "cancel_sess_app",
            "tech_stack": "Python",
            "files": [
                {"path": "app/a.py", "role": "Module A", "dependencies": [], "exports": ["a"]},
                {"path": "app/b.py", "role": "Module B", "dependencies": [], "exports": ["b"]},
            ],
        }
        ProjectPlan.objects.create(
            session=self.session,
            plan_data=plan_data,
            generation_order=['app/a.py', 'app/b.py'],
            status='approved',
        )
        self.session.status = 'plan_approved'
        self.session.save()

        def fake_gen(module_name, **kwargs):
            if module_name == 'app/a.py':
                resp = client.post(f'/api/session/{self.session.uuid}/cancel/')
                self.assertEqual(resp.status_code, 200)
                return "def a():\n    return 1\n"
            return "def b():\n    return 2\n"

        with patch('generator.code_builder.CodeBuilder.generate_code_for_module', side_effect=fake_gen):
            job, response_text = _trigger_generation_job(self.session, self.user, 'mock', run_async=False)

        job.refresh_from_db()
        self.session.refresh_from_db()
        self.assertEqual(job.status, 'cancelled')
        self.assertEqual(self.session.status, 'srs_ready')
        self.assertIn('Generation cancelled', response_text)
        self.assertNotIn('Codebase Ready', response_text)

    def test_cancel_before_verification_and_repair_loop_cancellation_and_heartbeat(self):
        from datetime import timedelta
        from unittest.mock import patch
        from django.utils import timezone
        from chat.models import ProjectPlan, Job
        from generator.jobs import JobExecutionEngine
        from generator.repair import CodeRepairEngine

        # Part A: cancel requested right after last file, before verification
        plan_data = {
            "project_name": "cancel_verif_app",
            "tech_stack": "Python",
            "files": [{"path": "app/only.py", "role": "Only", "dependencies": [], "exports": ["only"]}],
        }
        ProjectPlan.objects.create(
            session=self.session,
            plan_data=plan_data,
            generation_order=['app/only.py'],
            status='approved',
        )
        self.session.status = 'plan_approved'
        self.session.save()

        job = JobExecutionEngine.create_job(self.session, self.user, 'generate')

        def fake_gen_cancel_last(module_name, **kwargs):
            Job.objects.filter(id=job.id).update(cancel_requested=True)
            return "def only():\n    return 1\n"

        with patch('generator.code_builder.CodeBuilder.generate_code_for_module', side_effect=fake_gen_cancel_last), \
             patch('generator.repair.CodeRepairEngine.run_repair_loop') as mock_repair:
            executed = JobExecutionEngine.run_job(job.id, provider_name='mock')

        self.session.refresh_from_db()
        self.assertEqual(executed.status, 'cancelled')
        self.assertEqual(self.session.status, 'srs_ready')
        mock_repair.assert_not_called()

        # Part B: repair loop updates job.updated_at and stops between repair attempts when cancelled
        job2 = JobExecutionEngine.create_job(self.session, self.user, 'repair')
        old_ts = timezone.now() - timedelta(minutes=10)
        Job.objects.filter(id=job2.id).update(status='running', updated_at=old_ts)
        job2.refresh_from_db()

        call_count = {'n': 0}

        def fake_llm_repair(*args, **kwargs):
            call_count['n'] += 1
            # Request cancellation during attempt 1 so attempt 2 must not run
            Job.objects.filter(id=job2.id).update(cancel_requested=True)
            return "not valid json"

        broken_files = {"app/broken.py": "def bad(:\n    pass\n"}
        with patch('llm_engine.router.LLMRouter.generate', side_effect=fake_llm_repair):
            res = CodeRepairEngine.run_repair_loop(
                session=self.session,
                files_dict=broken_files,
                max_attempts=3,
                provider_name='mock',
                job=job2,
            )

        job2.refresh_from_db()
        self.assertEqual(res['status'], 'cancelled')
        self.assertEqual(call_count['n'], 1)
        self.assertGreater(job2.updated_at, old_ts)


class Phase6ContextAndRubricTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='context_user', email='context@example.com', password='Password123!')
        self.session = Session.objects.create(user=self.user, title="Context Session", status='interviewing')

    def test_rubric_score_computation_in_code(self):
        from dialogue.completeness import CompletenessEngine
        history = [{'role': 'user', 'content': 'I want a Django app with PostgreSQL'}]
        eval_res = CompletenessEngine.evaluate_rubric(history, provider_name='free')
        self.assertIn('score', eval_res)
        # Check calculation: covered core_features(0.25*0.5=0.125) + tech_stack(0.15) + purpose(0.10) = ~23%
        self.assertGreater(eval_res['score'], 0)
        self.assertFalse(eval_res['is_estimated'])

    def test_rubric_keyword_fallback(self):
        from dialogue.completeness import CompletenessEngine
        # Force exception path by testing fallback method directly
        history = [{'role': 'user', 'content': 'I want a Python Django REST API'}]
        score = CompletenessEngine._calculate_keyword_fallback_score(history)
        self.assertGreaterEqual(score, 40)

    def test_context_builder_budget_respected(self):
        from llm_engine.context import ContextBuilder
        from chat.models import Message

        # Add 12 conversation messages
        for i in range(12):
            Message.objects.create(session=self.session, role='user' if i % 2 == 0 else 'assistant', content=f"Message turn #{i} with extra text")

        ctx = ContextBuilder.build_context(self.session, purpose='chat', task_prompt='Build app', model_id='default', provider_name='free')
        self.assertIn('assembled_prompt', ctx)
        self.assertLessEqual(ctx['token_count'], 8000)
        self.assertIn("Message turn #", ctx['assembled_prompt'])

    def test_refresh_conversation_summary(self):
        from llm_engine.context import ContextBuilder
        from chat.models import Message

        for i in range(10):
            Message.objects.create(session=self.session, role='user' if i % 2 == 0 else 'assistant', content=f"Technical statement #{i}")

        summary = ContextBuilder.refresh_conversation_summary(self.session, provider_name='free')
        self.session.refresh_from_db()
        self.assertTrue(len(self.session.summary_text) > 0)


class Phase7RuntimeChecksTestCase(TestCase):
    def setUp(self):
        self.normal_user = User.objects.create_user(username='normal_user', email='normal@example.com', password='Password123!')
        self.staff_user = User.objects.create_user(username='staff_user', email='staff@example.com', password='Password123!', is_staff=True)
        self.valid_files = {
            "main.py": "def main():\n    print('Hello World')\n\nif __name__ == '__main__':\n    main()\n"
        }

    @override_settings(RUNTIME_CHECKS_ENABLED=False)
    def test_flag_off_prevents_execution(self):
        res = RuntimeVerifier.run_verification(self.valid_files, user=self.staff_user)
        self.assertFalse(res['executed'])
        self.assertTrue(res['passed'])
        self.assertEqual(res['reason'], 'Runtime checks disabled')

    @override_settings(RUNTIME_CHECKS_ENABLED=True)
    def test_non_staff_user_prevents_execution(self):
        res = RuntimeVerifier.run_verification(self.valid_files, user=self.normal_user)
        self.assertFalse(res['executed'])
        self.assertTrue(res['passed'])
        self.assertEqual(res['reason'], 'Runtime checks restricted to staff users')

    @override_settings(RUNTIME_CHECKS_ENABLED=True)
    def test_staff_user_executes_successfully(self):
        res = RuntimeVerifier.run_verification(self.valid_files, user=self.staff_user)
        self.assertTrue(res['executed'])
        self.assertTrue(res['passed'])
        self.assertEqual(res['error_count'], 0)

    @override_settings(RUNTIME_CHECKS_ENABLED=True)
    def test_environment_stripping(self):
        import os
        os.environ['HOST_SECRET_TOKEN'] = 'super_secret_123'
        try:
            env_check_files = {
                "check_env.py": (
                    "import os\n"
                    "val = os.environ.get('HOST_SECRET_TOKEN')\n"
                    "if val is not None:\n"
                    "    raise ValueError(f'Host secret leaked: {val}')\n"
                )
            }
            res = RuntimeVerifier.run_verification(env_check_files, user=self.staff_user)
            self.assertTrue(res['executed'])
            self.assertTrue(res['passed'], f"Environment stripping failed: {res.get('issues')}")
        finally:
            os.environ.pop('HOST_SECRET_TOKEN', None)

    @override_settings(RUNTIME_CHECKS_ENABLED=True, RUNTIME_CHECKS_TIMEOUT=1)
    def test_timeout_cancellation(self):
        slow_files = {
            "test_slow.py": "import unittest\nimport time\nclass SlowTest(unittest.TestCase):\n    def test_sleep(self):\n        time.sleep(10)\n"
        }
        res = RuntimeVerifier.run_verification(slow_files, user=self.staff_user)
        self.assertTrue(res['executed'])
        self.assertFalse(res['passed'])
        self.assertGreater(res['error_count'], 0)
        self.assertIn("timed out", res['issues'][0]['message'])



    @override_settings(RUNTIME_CHECKS_ENABLED=True)
    def test_missing_package_skipped(self):
        missing_dep_files = {
            "main.py": "import nonexistent_package_xyz_99\n",
            "requirements.txt": "nonexistent-package-xyz-99==1.0.0\n"
        }
        res = RuntimeVerifier.run_verification(missing_dep_files, user=self.staff_user)
        self.assertFalse(res['executed'])
        self.assertTrue(res['passed'])
        self.assertIn("runtime checks skipped: requires nonexistent-package-xyz-99", res['reason'])


from django.test import Client
from chat.models import Job, GeneratedCode, VerificationRun
from generator.jobs import JobExecutionEngine, JobConcurrencyError
from llm_engine.router import LLMRouter, UsageLimitExceededError
from llm_engine.models import LLMCallLog
from exporter.archiver import ZipArchiver
import io
import zipfile

class Phase8SecurityHardeningTestCase(TestCase):
    def setUp(self):
        self.user_a = User.objects.create_user(username='usera', email='usera@example.com', password='Password123!')
        self.user_a.profile.is_verified = True
        self.user_a.profile.save()

        self.user_b = User.objects.create_user(username='userb', email='userb@example.com', password='Password123!')
        self.user_b.profile.is_verified = True
        self.user_b.profile.save()

        self.session_a = Session.objects.create(user=self.user_a, title="User A Session")
        self.code_a = GeneratedCode.objects.create(session=self.session_a, module_name="todo/models.py", code_content="# User A code")
        self.job_a = JobExecutionEngine.create_job(self.session_a, self.user_a, job_type="plan")

        self.client_b = Client()
        self.client_b.force_login(self.user_b)

    def test_idor_protection(self):
        # User B trying to access User A's objects -> HTTP 404
        resp = self.client_b.get(f'/chat/{self.session_a.id}/')
        self.assertEqual(resp.status_code, 404)

        resp = self.client_b.post(f'/api/chat/{self.session_a.id}/send/', {'message': 'hack'}, content_type='application/json')
        self.assertEqual(resp.status_code, 404)

        resp = self.client_b.post(f'/chat/{self.session_a.id}/delete/')
        self.assertEqual(resp.status_code, 404)

        resp = self.client_b.post(f'/chat/{self.session_a.id}/rename/', {'title': 'Hacked'}, content_type='application/json')
        self.assertEqual(resp.status_code, 404)

        resp = self.client_b.get(f'/api/code/{self.code_a.id}/')
        self.assertEqual(resp.status_code, 404)

        resp = self.client_b.get(f'/api/jobs/{self.job_a.id}/events/')
        self.assertEqual(resp.status_code, 404)

        resp = self.client_b.post(f'/api/jobs/{self.job_a.id}/cancel/')
        self.assertEqual(resp.status_code, 404)

        resp = self.client_b.get(f'/api/session/{self.session_a.id}/download/')
        self.assertEqual(resp.status_code, 404)

    def test_api_key_encryption_and_masking(self):
        profile = self.user_a.profile
        raw_key = "sk-proj-1234567890abcdef"
        profile.set_openai_key(raw_key)
        profile.save()

        # Encrypted field is obfuscated/encrypted in storage
        self.assertNotEqual(profile.encrypted_openai_key, raw_key)
        # Decryption restores exact key
        self.assertEqual(profile.get_openai_key(), raw_key)
        # Masking returns last 4 chars preceded by dots
        self.assertEqual(profile.get_masked_openai_key(), "••••••••cdef")

    def test_otp_security_lockout_and_expiry(self):
        profile = self.user_a.profile
        otp = profile.generate_otp()

        # Invalid OTP attempt
        valid, msg = profile.verify_otp_with_reason("000000")
        self.assertFalse(valid)
        self.assertEqual(profile.otp_failed_attempts, 1)

        # Trigger 5 failed attempts lockout
        for _ in range(4):
            profile.verify_otp_with_reason("000000")

        self.assertEqual(profile.otp_failed_attempts, 5)
        self.assertIsNotNone(profile.otp_lockout_until)

        # Blocked during lockout even if correct OTP is supplied
        valid, msg = profile.verify_otp_with_reason(otp)
        self.assertFalse(valid)
        self.assertIn("Too many failed verification attempts", msg)

    def test_otp_resend_cooldown(self):
        profile = self.user_a.profile
        profile.generate_otp()
        can_resend, reason = profile.can_resend_otp()
        self.assertFalse(can_resend)
        self.assertIn("Please wait", reason)

    @override_settings(DAILY_USER_TOKEN_LIMIT=1000)
    def test_daily_token_usage_limit(self):
        LLMCallLog.objects.create(
            user=self.user_a,
            purpose='chat',
            provider='mock',
            input_tokens=600,
            output_tokens=500
        )
        with self.assertRaises(UsageLimitExceededError):
            LLMRouter.generate("Hello world", user=self.user_a)

    @override_settings(MAX_CONCURRENT_JOBS_PER_USER=1)
    def test_concurrent_jobs_limit(self):
        session_a2 = Session.objects.create(user=self.user_a, title="Session A2")
        with self.assertRaises(JobConcurrencyError):
            JobExecutionEngine.create_job(session_a2, self.user_a, job_type="plan")

    def test_zip_export_safety_and_verification_report(self):
        VerificationRun.objects.create(
            session=self.session_a,
            level="static",
            passed=True,
            error_count=0,
            warning_count=0,
            issues=[]
        )
        zip_bytes = ZipArchiver.create_project_zip(self.session_a)
        with zipfile.ZipFile(io.BytesIO(zip_bytes), 'r') as zf:
            file_names = zf.namelist()
            self.assertIn("todo/models.py", file_names)
            self.assertIn("README.md", file_names)
            self.assertIn("VERIFICATION.md", file_names)

            verif_content = zf.read("VERIFICATION.md").decode('utf-8')
            self.assertIn("Verification Report", verif_content)
            self.assertIn("Status**: PASSED", verif_content)


from django.core.management import call_command
from django.conf import settings
import glob
import os
import json

class Phase9EvaluationBenchmarkTestCase(TestCase):


    def test_run_benchmark_management_command(self):
        call_command('run_benchmark', specs='01_todo_app', provider='mock')

        results_dir = os.path.join(settings.BASE_DIR, 'benchmarks', 'results')
        json_files = glob.glob(os.path.join(results_dir, 'benchmark_*.json'))
        csv_files = glob.glob(os.path.join(results_dir, 'benchmark_*.csv'))

        self.assertGreater(len(json_files), 0)
        self.assertGreater(len(csv_files), 0)

        latest_json = sorted(json_files)[-1]
        with open(latest_json, 'r', encoding='utf-8') as f:
            payload = json.load(f)

        self.assertEqual(payload['provider'], 'mock')
        self.assertIn('summary', payload)
        self.assertIn('results', payload)
        self.assertEqual(len(payload['results']), 1)
        self.assertEqual(payload['results'][0]['spec_name'], '01_todo_app')

    def test_benchmark_comparison_flag(self):
        call_command('run_benchmark', specs='01_todo_app', provider='mock')
        results_dir = os.path.join(settings.BASE_DIR, 'benchmarks', 'results')
        json_files = sorted(glob.glob(os.path.join(results_dir, 'benchmark_*.json')))
        baseline_file = json_files[-1]

        call_command('run_benchmark', specs='01_todo_app', provider='mock', compare=baseline_file)


class CodeGenerationRobustnessTestCase(TestCase):
    def test_dart_verification_colliding_imports(self):
        from generator.verifier import StaticVerifier
        files = {
            'lib/board.dart': 'enum PlayerColor { white, black }\nclass Board {}\n',
            'lib/engine.dart': 'enum PlayerColor { white, black }\nclass Engine {}\n',
            'lib/game.dart': 'import "board.dart";\nimport "engine.dart";\nvoid run() { PlayerColor c = PlayerColor.white; }\n'
        }
        res = StaticVerifier.verify_project(files)
        self.assertFalse(res['passed'])
        checks = [i['check'] for i in res['issues']]
        self.assertIn('colliding_import', checks)

    def test_dart_verification_private_member_access(self):
        from generator.verifier import StaticVerifier
        files = {
            'lib/board.dart': 'class Board {\n  void _initializeBoard() {}\n}\n',
            'lib/engine.dart': 'import "board.dart";\nvoid start(Board b) {\n  b._initializeBoard();\n}\n'
        }
        res = StaticVerifier.verify_project(files)
        self.assertFalse(res['passed'])
        checks = [i['check'] for i in res['issues']]
        self.assertIn('private_member_access', checks)

    def test_dart_verification_missing_constructor_param(self):
        from generator.verifier import StaticVerifier
        files = {
            'lib/service.dart': 'class OnlineGameService {\n  OnlineGameService({required String backendUrl, required String websocketUrl});\n}\n',
            'lib/main.dart': 'import "service.dart";\nvoid main() {\n  final s = OnlineGameService();\n}\n'
        }
        res = StaticVerifier.verify_project(files)
        self.assertFalse(res['passed'])
        checks = [i['check'] for i in res['issues']]
        self.assertIn('missing_constructor_param', checks)

    def test_dart_verification_void_in_condition(self):
        from generator.verifier import StaticVerifier
        files = {
            'lib/engine.dart': 'class ChessEngine {\n  void makeMove(int r, int c) {}\n}\n',
            'lib/ui.dart': 'import "engine.dart";\nvoid play(ChessEngine e) {\n  if (e.makeMove(1, 2)) {}\n}\n'
        }
        res = StaticVerifier.verify_project(files)
        self.assertFalse(res['passed'])
        checks = [i['check'] for i in res['issues']]
        self.assertIn('void_in_condition', checks)

    def test_dart_verification_null_safety_map_access(self):
        from generator.verifier import StaticVerifier
        files = {
            'lib/game.dart': 'void check(Map<String, dynamic> data) {\n  final res = data["key"].property;\n}\n'
        }
        res = StaticVerifier.verify_project(files)
        self.assertFalse(res['passed'])
        checks = [i['check'] for i in res['issues']]
        self.assertIn('null_safety_map_access', checks)

    def test_dart_clean_project(self):
        from generator.verifier import StaticVerifier
        files = {
            'pubspec.yaml': 'name: chess_app\nenvironment:\n  sdk: ">=3.0.0 <4.0.0"\n',
            'lib/enums.dart': 'enum PlayerColor { white, black }\n',
            'lib/board.dart': 'import "enums.dart";\nclass Board {\n  PlayerColor color;\n  Board({this.color = PlayerColor.white});\n  bool isValid() => true;\n}\n',
            'lib/main.dart': 'import "board.dart";\nvoid main() {\n  final b = Board();\n  if (b.isValid()) {}\n}\n'
        }
        res = StaticVerifier.verify_project(files)
        self.assertTrue(res['passed'])
        self.assertEqual(res['error_count'], 0)

    def test_n_plus_one_query_detected(self):
        from generator.verifier import StaticVerifier
        files = {
            'app/models.py': (
                'from django.db import models\n'
                'class Customer(models.Model):\n    name = models.CharField(max_length=100)\n'
                'class Order(models.Model):\n    customer = models.ForeignKey(Customer, on_delete=models.CASCADE)\n'
            ),
            'app/views.py': (
                'from app.models import Order\n'
                'def list_orders(request):\n'
                '    orders = Order.objects.all()\n'
                '    for o in orders:\n'
                '        print(o.customer.name)\n'
            )
        }
        res = StaticVerifier.verify_project(files)
        self.assertFalse(res['passed'])
        checks = [i['check'] for i in res['issues']]
        self.assertIn('n_plus_one_query', checks)

    def test_n_plus_one_query_with_select_related_passes(self):
        from generator.verifier import StaticVerifier
        files = {
            'app/models.py': (
                'from django.db import models\n'
                'class Customer(models.Model):\n    name = models.CharField(max_length=100)\n'
                'class Order(models.Model):\n    customer = models.ForeignKey(Customer, on_delete=models.CASCADE)\n'
            ),
            'app/views.py': (
                'from app.models import Order\n'
                'def list_orders(request):\n'
                '    orders = Order.objects.select_related("customer").all()\n'
                '    for o in orders:\n'
                '        print(o.customer.name)\n'
            )
        }
        res = StaticVerifier.verify_project(files)
        n1_issues = [i for i in res['issues'] if i['check'] == 'n_plus_one_query']
        self.assertEqual(len(n1_issues), 0)

    def test_n_plus_one_query_inside_loop_body(self):
        from generator.verifier import StaticVerifier
        files = {
            'app/views.py': (
                'from app.models import Order\n'
                'def fetch_by_ids(ids):\n'
                '    for i in ids:\n'
                '        o = Order.objects.get(id=i)\n'
            )
        }
        res = StaticVerifier.verify_project(files)
        self.assertFalse(res['passed'])
        checks = [i['check'] for i in res['issues']]
        self.assertIn('n_plus_one_query', checks)

    def test_code_builder_dart_and_python_signatures(self):
        from generator.code_builder import CodeBuilder
        files = {
            'lib/models.dart': (
                'enum GameMode { singlePlayer, twoPlayer }\n'
                'class Game {\n'
                '  Game({required this.title});\n'
                '  bool start() => true;\n'
                '  void _hidden() {}\n'
                '}\n'
            ),
            'app/models.py': (
                'from django.db import models\n'
                'class Task(models.Model):\n'
                '    title = models.CharField(max_length=100)\n'
                '    user = models.ForeignKey("User", on_delete=models.CASCADE)\n'
                '    def is_done(self): return True\n'
            )
        }
        sigs = CodeBuilder.extract_signatures(files)
        dart_sig = sigs['lib/models.dart']
        self.assertIn('enum GameMode', dart_sig)
        self.assertIn('Constructor: Game({required this.title})', dart_sig)
        self.assertIn('Method: bool start()', dart_sig)
        self.assertNotIn('_hidden', dart_sig)

        py_sig = sigs['app/models.py']
        self.assertIn('class Task(Model):', py_sig)
        self.assertIn('title = models.CharField', py_sig)
        self.assertIn('user = models.ForeignKey', py_sig)

    def test_flutter_harness_auto_creates_asset_gitkeep(self):
        from exporter.harness_agent import AIHarnessPackager
        from chat.models import Session
        from django.contrib.auth.models import User
        user = User.objects.create_user(username='flutuser', email='flut@test.com')
        session = Session.objects.create(user=user, mode='mode1', status='ready')
        existing_files = {
            'pubspec.yaml': (
                "name: my_game\n"
                "flutter:\n"
                "  assets:\n"
                "    - assets/images/\n"
                "    - assets/sounds/\n"
            ),
            'lib/main.dart': 'void main() {}\n'
        }
        packaged = AIHarnessPackager.generate_harness(session, existing_files, 'my_game')
        self.assertIn('assets/images/.gitkeep', packaged)
        self.assertIn('assets/sounds/.gitkeep', packaged)
        self.assertIn('run.sh', packaged)
        self.assertIn('grep -E', packaged['run.sh'])

    def test_runtime_flutter_verification_detects_compiler_errors(self):
        from generator.runtime_verifier import RuntimeVerifier
        broken_files = {
            'pubspec.yaml': (
                "name: flutter_chess_game\n"
                "environment:\n  sdk: '>=3.0.0 <4.0.0'\n"
                "dependencies:\n  flutter:\n    sdk: flutter\n"
            ),
            'lib/chess_engine/board.dart': 'enum PlayerColor { white, black }\nclass Board { void _init() {} }\n',
            'lib/chess_engine/chess_engine.dart': (
                "import 'package:flutter_chess_game/chess_engine/board.dart';\n"
                "enum PlayerColor { white, black }\n"
                "class ChessEngine {\n"
                "  final Board _board = Board();\n"
                "  void start() { _board._init(); }\n"
                "}\n"
            ),
            'lib/main.dart': (
                "import 'package:flutter/material.dart';\n"
                "import 'package:flutter_chess_game/chess_engine/board.dart';\n"
                "import 'package:flutter_chess_game/chess_engine/chess_engine.dart';\n"
                "void main() {\n"
                "  PlayerColor c = PlayerColor.white;\n"
                "  final engine = ChessEngine();\n"
                "  runApp(const MaterialApp());\n"
                "}\n"
            )
        }
        res = RuntimeVerifier.run_dart_verification(broken_files)
        if res.get('executed'):
            self.assertFalse(res['passed'])
            self.assertGreater(res['error_count'], 0)

    def test_runtime_flutter_verification_clean_project_passes(self):
        from generator.runtime_verifier import RuntimeVerifier
        clean_files = {
            'pubspec.yaml': (
                "name: clean_flutter_app\n"
                "environment:\n  sdk: '>=3.0.0 <4.0.0'\n"
                "dependencies:\n  flutter:\n    sdk: flutter\n"
                "flutter:\n"
                "  assets:\n"
                "    - assets/images/\n"
            ),
            'lib/main.dart': (
                "import 'package:flutter/material.dart';\n"
                "void main() => runApp(const MaterialApp(home: Scaffold(body: Text('Ready'))));\n"
            )
        }
        res = RuntimeVerifier.run_dart_verification(clean_files)
        if res.get('executed'):
            self.assertTrue(res['passed'])
            self.assertEqual(res['error_count'], 0)

    def test_static_verifier_bracket_mismatch(self):
        from generator.verifier import StaticVerifier
        bad_bracket_files = {
            'src/index.js': "function test() { return (1 + 2; }"
        }
        res = StaticVerifier.verify_project(bad_bracket_files)
        self.assertFalse(res['passed'])
        self.assertTrue(any(i['check'] == 'syntax' for i in res['issues']))

    def test_static_verifier_javascript_unresolved_import(self):
        from generator.verifier import StaticVerifier
        files = {
            'src/index.js': "import { helper } from './utils/helper';\nconsole.log(helper());",
            'package.json': json.dumps({"name": "test-app", "dependencies": {}})
        }
        res = StaticVerifier.verify_project(files)
        self.assertFalse(res['passed'])
        self.assertTrue(any(i['check'] == 'unresolved_import' for i in res['issues']))

    def test_static_verifier_javascript_missing_package_dependency(self):
        from generator.verifier import StaticVerifier
        files = {
            'src/index.js': "import axios from 'axios';\nconsole.log(axios);",
            'package.json': json.dumps({"name": "test-app", "dependencies": {"react": "^18.0.0"}})
        }
        res = StaticVerifier.verify_project(files)
        self.assertFalse(res['passed'])
        self.assertTrue(any(i['check'] == 'missing_package_dependency' for i in res['issues']))

    def test_static_verifier_go_multiple_packages_in_dir(self):
        from generator.verifier import StaticVerifier
        files = {
            'pkg/util/a.go': "package util\nfunc A() {}",
            'pkg/util/b.go': "package helper\nfunc B() {}"
        }
        res = StaticVerifier.verify_project(files)
        self.assertFalse(res['passed'])
        self.assertTrue(any(i['check'] == 'multiple_packages_in_dir' for i in res['issues']))

    def test_static_verifier_rust_unresolved_module(self):
        from generator.verifier import StaticVerifier
        files = {
            'Cargo.toml': '[package]\nname = "my_app"\nversion = "0.1.0"',
            'src/main.rs': "mod non_existent;\nfn main() {}"
        }
        res = StaticVerifier.verify_project(files)
        self.assertFalse(res['passed'])
        self.assertTrue(any(i['check'] == 'unresolved_module' for i in res['issues']))

    def test_static_verifier_c_missing_header(self):
        from generator.verifier import StaticVerifier
        files = {
            'main.c': '#include "missing_header.h"\nint main() { return 0; }'
        }
        res = StaticVerifier.verify_project(files)
        self.assertFalse(res['passed'])
        self.assertTrue(any(i['check'] == 'missing_header' for i in res['issues']))

    def test_static_verifier_runner_script_checks(self):
        from generator.verifier import StaticVerifier
        no_shebang = {
            'run.sh': 'echo "no shebang"'
        }
        res1 = StaticVerifier.verify_project(no_shebang)
        self.assertFalse(res1['passed'])
        self.assertTrue(any(i['check'] == 'missing_shebang' for i in res1['issues']))

        missing_target = {
            'run.sh': '#!/bin/bash\npython manage.py runserver 0.0.0.0:8000'
        }
        res2 = StaticVerifier.verify_project(missing_target)
        self.assertFalse(res2['passed'])
        self.assertTrue(any(i['check'] == 'missing_runner_target' for i in res2['issues']))

    def test_runtime_verifier_node_syntax_check(self):
        from generator.runtime_verifier import RuntimeVerifier
        broken_js = {
            'index.js': "function broken() { const a = ; }"
        }
        res = RuntimeVerifier.run_node_verification(broken_js)
        if res.get('executed'):
            self.assertFalse(res['passed'])
            self.assertTrue(any(i['check'] == 'node_syntax' for i in res['issues']))

        clean_js = {
            'index.js': "function clean() { return 42; }\nconsole.log(clean());"
        }
        res_clean = RuntimeVerifier.run_node_verification(clean_js)
        if res_clean.get('executed'):
            self.assertTrue(res_clean['passed'])

    def test_runtime_verifier_shell_syntax_check(self):
        from generator.runtime_verifier import RuntimeVerifier
        broken_sh = {
            'run.sh': "#!/bin/bash\nif [ \"$1\" == \"test\" ]; then\necho \"missing fi\"\n"
        }
        res = RuntimeVerifier.run_shell_verification(broken_sh)
        if res.get('executed'):
            self.assertFalse(res['passed'])
            self.assertTrue(any(i['check'] == 'bash_syntax' for i in res['issues']))

        clean_sh = {
            'run.sh': "#!/bin/bash\necho 'Running clean runner'\nexit 0\n"
        }
        res_clean = RuntimeVerifier.run_shell_verification(clean_sh)
        if res_clean.get('executed'):
            self.assertTrue(res_clean['passed'])

    def test_runtime_verifier_gcc_syntax_check(self):
        from generator.runtime_verifier import RuntimeVerifier
        broken_c = {
            'main.c': "#include <stdio.h>\nint main() { printf(\"hi\") return 0; }\n"
        }
        res = RuntimeVerifier.run_c_cpp_verification(broken_c)
        if res.get('executed'):
            self.assertFalse(res['passed'])
            self.assertTrue(any(i['check'] == 'gcc_syntax' for i in res['issues']))

        clean_c = {
            'main.c': "#include <stdio.h>\nint main() { printf(\"hi\\n\"); return 0; }\n"
        }
        res_clean = RuntimeVerifier.run_c_cpp_verification(clean_c)
        if res_clean.get('executed'):
            self.assertTrue(res_clean['passed'])


class HarmonizerAndRepairTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='harmuser', email='harm@example.com', password='Password123!')
        self.session = Session.objects.create(user=self.user, title="Harmonizer Session")

    def test_dart_harmonizer_package_name_sync(self):
        from generator.harmonizer import UniversalProjectHarmonizer
        files = {
            'pubspec.yaml': "name: chess_application\ndescription: Chess App\ndependencies:\n  flutter:\n    sdk: flutter\n",
            'lib/main.dart': "import 'package:flutter_chess_game/ui/game_screen.dart';\nvoid main() {}\n",
            'lib/ui/game_screen.dart': "class GameScreen {}\n"
        }
        UniversalProjectHarmonizer.harmonize(files)
        self.assertIn("name: flutter_chess_game", files['pubspec.yaml'])

    def test_dart_harmonizer_inject_dependencies_and_assets_gitkeep(self):
        from generator.harmonizer import UniversalProjectHarmonizer
        files = {
            'pubspec.yaml': (
                "name: flutter_chess_game\n"
                "dependencies:\n"
                "  flutter:\n"
                "    sdk: flutter\n\n"
                "flutter:\n"
                "  assets:\n"
                "    - assets/images/\n"
                "    - assets/sounds/\n"
            ),
            'lib/main.dart': (
                "import 'package:uuid/uuid.dart';\n"
                "import 'package:http/http.dart' as http;\n"
                "import 'package:collection/collection.dart';\n"
                "void main() {}\n"
            )
        }
        UniversalProjectHarmonizer.harmonize(files)
        # Verify dependencies were injected
        self.assertIn("uuid:", files['pubspec.yaml'])
        self.assertIn("http:", files['pubspec.yaml'])
        self.assertIn("collection:", files['pubspec.yaml'])
        # Verify .gitkeep placeholders were generated for declared assets
        self.assertIn("assets/images/.gitkeep", files)
        self.assertIn("assets/sounds/.gitkeep", files)

    def test_dart_harmonizer_removes_broken_imports(self):
        from generator.harmonizer import UniversalProjectHarmonizer
        files = {
            'pubspec.yaml': "name: flutter_chess_game\ndependencies:\n  flutter:\n    sdk: flutter\n",
            'lib/main.dart': (
                "import 'package:flutter_chess_game/nonexistent_file.dart';\n"
                "import 'missing_relative.dart';\n"
                "void main() {}\n"
            )
        }
        UniversalProjectHarmonizer.harmonize(files)
        self.assertNotIn("nonexistent_file.dart", files['lib/main.dart'])
        self.assertNotIn("missing_relative.dart", files['lib/main.dart'])

    def test_python_harmonizer_requirements_sync(self):
        from generator.harmonizer import UniversalProjectHarmonizer
        files = {
            'requirements.txt': "Django>=4.2\n",
            'views.py': "import rest_framework\nfrom PIL import Image\nimport requests\nimport yaml\n"
        }
        UniversalProjectHarmonizer.harmonize(files)
        reqs = files['requirements.txt']
        self.assertIn("djangorestframework", reqs)
        self.assertIn("Pillow", reqs)
        self.assertIn("requests", reqs)
        self.assertIn("PyYAML", reqs)

    def test_node_harmonizer_package_json(self):
        from generator.harmonizer import UniversalProjectHarmonizer
        files = {
            'index.js': "console.log('Hello Node');\n"
        }
        UniversalProjectHarmonizer.harmonize(files, project_name="my_express_app")
        self.assertIn('package.json', files)
        self.assertIn('"name": "my-express-app"', files['package.json'])

    def test_runner_harmonizer_shebang(self):
        from generator.harmonizer import UniversalProjectHarmonizer
        files = {
            'run.sh': "flutter run -d chrome\n"
        }
        UniversalProjectHarmonizer.harmonize(files)
        self.assertTrue(files['run.sh'].startswith("#!/usr/bin/env bash\nset -e\n"))


class CodeBuilderExtractionTestCase(TestCase):
    def test_readme_with_inner_bash_block_is_not_corrupted(self):
        from unittest.mock import patch
        from generator.code_builder import CodeBuilder

        readme = "# My Project\n\nInstall dependencies:\n\n```bash\nnpm i\n```\n\nRun tests.\n"
        with patch('llm_engine.router.LLMRouter.generate', return_value=readme):
            result = CodeBuilder.generate_code_for_module('README.md', 'A Node project')
        self.assertIn('# My Project', result)
        self.assertIn('```bash\nnpm i\n```', result)
        self.assertNotEqual(result.strip(), 'npm i')

    def test_readme_wrapped_in_outer_markdown_fence_unwraps_only_outer_fence(self):
        from unittest.mock import patch
        from generator.code_builder import CodeBuilder

        wrapped = "```markdown\n# My Project\n\n```bash\nnpm i\n```\n```"
        with patch('llm_engine.router.LLMRouter.generate', return_value=wrapped):
            result = CodeBuilder.generate_code_for_module('README.md', 'A Node project')
        self.assertTrue(result.startswith('# My Project'))
        self.assertIn('```bash\nnpm i\n```', result)

    def test_python_file_with_usage_example_keeps_only_python_block(self):
        from unittest.mock import patch
        from generator.code_builder import CodeBuilder

        llm_output = (
            "Here is the module:\n\n"
            "```python\nx = 1\n```\n\n"
            "Run it with:\n\n"
            "```bash\npython a.py\n```\n"
        )
        with patch('llm_engine.router.LLMRouter.generate', return_value=llm_output):
            result = CodeBuilder.generate_code_for_module('a.py', 'Simple script')
        self.assertEqual(result, 'x = 1')
        self.assertNotIn('python a.py', result)

    def test_normal_single_fenced_block(self):
        from unittest.mock import patch
        from generator.code_builder import CodeBuilder

        llm_output = "```python\ndef greet():\n    return 'hi'\n```"
        with patch('llm_engine.router.LLMRouter.generate', return_value=llm_output):
            result = CodeBuilder.generate_code_for_module('app/greet.py', 'Greeting helper')
        self.assertEqual(result, "def greet():\n    return 'hi'")

    def test_code_with_no_fences_returned_unchanged(self):
        from unittest.mock import patch
        from generator.code_builder import CodeBuilder

        raw = "def add(a, b):\n    return a + b\n"
        with patch('llm_engine.router.LLMRouter.generate', return_value=raw):
            result = CodeBuilder.generate_code_for_module('math_utils.py', 'Math utils')
        self.assertEqual(result, raw)

    def test_non_matching_language_blocks_picks_longest(self):
        from unittest.mock import patch
        from generator.code_builder import CodeBuilder

        llm_output = "```\nshort\n```\n\n```\nline1 = 1\nline2 = 2\nline3 = 3\n```"
        with patch('llm_engine.router.LLMRouter.generate', return_value=llm_output):
            result = CodeBuilder.generate_code_for_module('data.txt', 'Data file')
        self.assertEqual(result, "line1 = 1\nline2 = 2\nline3 = 3")

    def test_empty_result_raises_error(self):
        from unittest.mock import patch
        from generator.code_builder import CodeBuilder

        for empty_resp in ("", "   \n  ", "```python\n\n```"):
            with patch('llm_engine.router.LLMRouter.generate', return_value=empty_resp):
                with self.assertRaises(ValueError):
                    CodeBuilder.generate_code_for_module('app.py', 'App')

    def test_issue_14_wrapped_python_with_fenced_docstring_not_cut(self):
        """Regression test (#14): a Python function wrapped in ```python with ``` inside its docstring must not be cut."""
        import ast
        from unittest.mock import patch
        from generator.code_builder import CodeBuilder

        inner_code = (
            'def f():\n'
            '    """\n'
            '    Example:\n'
            '    ```python\n'
            '    f()\n'
            '    ```\n'
            '    """\n'
            '    return 42'
        )
        llm_output = f"```python\n{inner_code}\n```"
        with patch('llm_engine.router.LLMRouter.generate', return_value=llm_output):
            result = CodeBuilder.generate_code_for_module('app/helpers.py', 'Helpers')

        self.assertEqual(result, inner_code)
        ast.parse(result)

    def test_issue_14_unwrapped_python_with_fenced_docstring_returned_unchanged(self):
        """Regression test (#14): a valid Python file with no outer fence and ``` in its docstring must be returned unchanged."""
        import ast
        from unittest.mock import patch
        from generator.code_builder import CodeBuilder

        raw_code = (
            'def f():\n'
            '    """\n'
            '    Usage:\n'
            '    ```bash\n'
            '    python helpers.py\n'
            '    ```\n'
            '    """\n'
            '    return 42\n'
        )
        with patch('llm_engine.router.LLMRouter.generate', return_value=raw_code):
            result = CodeBuilder.generate_code_for_module('app/helpers.py', 'Helpers')

        self.assertEqual(result, raw_code)
        ast.parse(result)

    def test_issue_14_indented_fences_ignored_for_non_python_files(self):
        """Regression test (#14): indented ``` inside a non-Python file wrapped in an outer fence must not truncate the file."""
        from unittest.mock import patch
        from generator.code_builder import CodeBuilder

        inner_js = (
            '/**\n'
            ' * Example:\n'
            ' *   ```js\n'
            ' *   greet();\n'
            ' *   ```\n'
            ' */\n'
            'export function greet() {\n'
            '  return "hi";\n'
            '}'
        )
        llm_output = f"```js\n{inner_js}\n```"
        with patch('llm_engine.router.LLMRouter.generate', return_value=llm_output):
            result = CodeBuilder.generate_code_for_module('src/greet.js', 'Greet helper')

        self.assertEqual(result, inner_js)


class TreeSitterSyntaxCheckerTestCase(TestCase):
    """Comprehensive tests for Issue #26 tree-sitter syntax checker across all supported languages."""

    def tearDown(self):
        from generator.syntax_checker import TreeSitterSyntaxChecker
        TreeSitterSyntaxChecker.reset_cache()

    def test_all_languages_valid_and_broken_samples(self):
        from generator.verifier import StaticVerifier

        samples = [
            (
                'javascript',
                'src/app.js',
                "const re = /['\"(]/;\nexport function greet(name) { return `Hello ${name}`; }\n",
                "export function greet(name) { return (1 + ; }\n",
            ),
            (
                'jsx',
                'src/Card.jsx',
                "export function Card() {\n  return <div>Don't worry: https://a.com</div>;\n}\n",
                "export function Card() {\n  return <div><span></div>;\n}\n",
            ),
            (
                'typescript',
                'src/types.ts',
                "export interface User { id: number; name: string; }\nexport const u: User = { id: 1, name: 'Ada' };\n",
                "export interface User { id: number; name: ; }\n",
            ),
            (
                'tsx',
                'src/View.tsx',
                "export const View = ({ msg }: { msg: string }) => <p>Don't worry: https://a.com {msg}</p>;\n",
                "export const View = ({ msg }: { msg: string }) => <p>{msg</p>;\n",
            ),
            (
                'rust',
                'src/lib.rs',
                "pub fn first<'a>(s: &'a str) -> &'a str { s }\n",
                "pub fn first<'a>(s: &'a str) -> &'a str { let x = ; }\n",
            ),
            (
                'go',
                'main.go',
                'package main\n\nimport "fmt"\n\nfunc main() {\n\tp := `C:\\`\n\tfmt.Println(p)\n}\n',
                'package main\n\nfunc main() {\n\tx := (\n}\n',
            ),
            (
                'java',
                'src/Main.java',
                'public class Main {\n    static String block = """\n        Hello "world"\n        """;\n    public static void main(String[] args) {}\n}\n',
                'public class Main {\n    public static void main(String[] args) {\n        int x = ;\n    }\n}\n',
            ),
            (
                'kotlin',
                'src/Main.kt',
                'val msg = """\n    Don\'t worry about "quotes"\n""".trimIndent()\nfun main() { println(msg) }\n',
                'fun main() {\n    val x = (\n}\n',
            ),
            (
                'swift',
                'Sources/main.swift',
                'func greet(name: String) -> String {\n    return "Hello, \\(name)"\n}\n',
                'func greet(name: String) -> String {\n    return (\n}\n',
            ),
            (
                'c_sharp',
                'Program.cs',
                'class Program {\n    static string path = @"C:\\";\n    static void Main() { System.Console.WriteLine(path); }\n}\n',
                'class Program {\n    static void Main() {\n        int x = ;\n    }\n}\n',
            ),
            (
                'php',
                'index.php',
                "<?php\n$text = <<<EOT\nHello \"world\" (unbalanced 'quote\nEOT;\necho $text;\n",
                "<?php\nfunction broken( {\n    echo 1;\n}\n",
            ),
            (
                'ruby',
                'app.rb',
                "def greet(name)\n  \"Hello, #{name}\"\nend\n",
                "def greet(name\n  puts name\n",
            ),
            (
                'dart',
                'lib/main.dart',
                "void main() {\n  final s = '''it's fine''';\n  print(s);\n}\n",
                "void main() {\n  final s = 'missing brace';\n",
            ),
            (
                'vue',
                'src/App.vue',
                "<template>\n  <div>Don't worry</div>\n</template>\n<script lang=\"ts\">\nconst count: number = 1;\nexport default { count };\n</script>\n",
                "<template>\n  <div>Hi</div>\n</template>\n<script lang=\"ts\">\nconst count: number = ;\n</script>\n",
            ),
            (
                'svelte',
                'src/App.svelte',
                "<script>\n  let name = \"world\";\n</script>\n<h1>Hello {name}!</h1>\n",
                "<script>\n  let name = ;\n</script>\n<h1>Hello</h1>\n",
            ),
        ]

        for label, path, valid_code, broken_code in samples:
            valid_res = StaticVerifier.verify_project({path: valid_code})
            valid_syntax_errors = [i for i in valid_res['issues'] if i['check'] == 'syntax' and i['severity'] == 'error']
            self.assertEqual(
                valid_syntax_errors,
                [],
                f"Expected 0 syntax errors for valid {label} ({path}), got: {valid_syntax_errors}",
            )
            self.assertIn(path, valid_res['checked_files'], f"Expected {path} in checked_files for {label}")

            broken_res = StaticVerifier.verify_project({path: broken_code})
            broken_syntax_errors = [i for i in broken_res['issues'] if i['check'] == 'syntax' and i['severity'] == 'error']
            self.assertTrue(
                len(broken_syntax_errors) >= 1,
                f"Expected >=1 syntax error for broken {label} ({path}), got: {broken_res['issues']}",
            )
            self.assertFalse(broken_res['passed'])

        # Vue original line number check: error on line 5 of the .vue file
        vue_broken = (
            "<template>\n"
            "  <div>Hi</div>\n"
            "</template>\n"
            "<script lang=\"ts\">\n"
            "const count: number = ;\n"
            "</script>\n"
        )
        vue_res = StaticVerifier.verify_project({'src/LineTest.vue': vue_broken})
        vue_errs = [i for i in vue_res['issues'] if i['check'] == 'syntax']
        self.assertTrue(vue_errs)
        self.assertEqual(vue_errs[0]['line'], 5)

    def test_css_warnings_and_skipped_blade_scss_html_and_max_5_cap(self):
        from generator.verifier import StaticVerifier

        # 1. Valid CSS -> 0 issues; broken CSS -> warning (NOT error, so passed=True)
        ok_css = StaticVerifier.verify_project({'styles.css': "body { color: #111; margin: 0; }\n"})
        self.assertEqual(ok_css['issues'], [])
        self.assertIn('styles.css', ok_css['checked_files'])

        bad_css = StaticVerifier.verify_project({'styles.css': "body { color: ; ; ; {{{ }\n"})
        css_warns = [i for i in bad_css['issues'] if i['check'] == 'syntax' and i['severity'] == 'warning']
        css_errs = [i for i in bad_css['issues'] if i['check'] == 'syntax' and i['severity'] == 'error']
        self.assertTrue(css_warns, f"Expected CSS syntax warning, got: {bad_css['issues']}")
        self.assertEqual(css_errs, [])
        self.assertTrue(bad_css['passed'])

        # 2. Blade, SCSS, and HTML must be skipped (not checked)
        skipped_files = {
            'views/home.blade.php': "@extends('layout')\n@section('content') {{{ broken @endsection\n",
            'styles/app.scss': "$primary: #333; .a { &:hover { color: $primary; }\n",
            'index.html': "<div><span>unclosed\n",
        }
        skip_res = StaticVerifier.verify_project(skipped_files)
        self.assertEqual([i for i in skip_res['issues'] if i['check'] == 'syntax'], [])
        for p in skipped_files:
            self.assertNotIn(p, skip_res['checked_files'])

        # 3. Cap at max 5 syntax errors per file
        many_errors_js = "\n".join([f"const x{i} = ;" for i in range(12)]) + "\n"
        cap_res = StaticVerifier.verify_project({'many.js': many_errors_js})
        syntax_errs = [i for i in cap_res['issues'] if i['check'] == 'syntax']
        self.assertLessEqual(len(syntax_errs), 5)
        self.assertGreaterEqual(len(syntax_errs), 1)

    def test_missing_grammar_logs_warning_and_marks_not_checked(self):
        from unittest.mock import patch
        from generator.syntax_checker import TreeSitterSyntaxChecker
        from generator.verifier import StaticVerifier

        TreeSitterSyntaxChecker.reset_cache()
        real_import = __import__('importlib').import_module

        def fake_import(name, *args, **kwargs):
            if name == 'tree_sitter_ruby':
                raise ImportError("No module named 'tree_sitter_ruby'")
            return real_import(name, *args, **kwargs)

        with patch('generator.syntax_checker.importlib.import_module', side_effect=fake_import):
            with self.assertLogs('generator.syntax_checker', level='WARNING') as cm:
                res = StaticVerifier.verify_project({'app.rb': "def broken(\n"})

        self.assertTrue(any('ruby' in ln.lower() for ln in cm.output))
        self.assertIn('ruby', res['unchecked_languages'])
        self.assertIn('not checked', res['unchecked_languages']['ruby'])
        self.assertIn('app.rb', res['unchecked_files'])
        self.assertNotIn('app.rb', res['checked_files'])


class Issue27PathSafetyAndLimitsTestCase(TestCase):
    """Tests for Issue #27: framework extensions, special files, dotfiles, blocked paths, and MAX_FILES_PER_PROJECT."""

    def test_allowed_framework_extensions_special_files_and_dotfiles(self):
        allowed_paths = [
            # .NET / C#
            'MyApp.csproj', 'MyApp.sln', 'Directory.Build.props',
            'Views/Home/Index.cshtml', 'Components/Counter.razor', 'Resources/Strings.resx',
            # Ruby
            'app/views/home/index.erb', 'lib/tasks/db.rake', 'config.ru',
            # Templates
            'views/index.ejs', 'views/home.hbs', 'views/layout.pug',
            'templates/base.twig', 'templates/mail.jinja', 'templates/page.jinja2',
            'src/pages/index.astro', 'templates/email.tmpl',
            # Apple / Xcode / Android ProGuard
            'ios/Runner/Info.plist', 'ios/Runner/Main.storyboard', 'ios/Runner/Launch.xib',
            'ios/Runner.xcodeproj/project.pbxproj', 'ios/Runner/Runner.entitlements',
            'ios/Flutter/Release.xcconfig', 'android/app/proguard-rules.pro',
            # Schemas / APIs / Data / SVG
            'prisma/schema.prisma', 'schema/api.graphql', 'proto/service.proto',
            'data/seed.csv', 'assets/logo.svg',
            # Special file names
            'artisan', 'gradlew', 'mvnw', 'Rakefile', 'ios/Podfile',
            # Allowed dotfiles (as file names)
            'public/.htaccess', '.editorconfig', '.dockerignore', '.eslintrc.json',
            '.prettierrc', '.babelrc', '.browserslistrc', '.metadata',
            'assets/images/.gitkeep', '.gitignore', '.env.example',
        ]
        for p in allowed_paths:
            self.assertEqual(PathSafetyManager.validate_path(p), p, f"Expected allowed path: {p}")

    def test_blocked_paths_extensions_and_dot_folders(self):
        blocked_paths = [
            '.env',
            'config/.env',
            '.git/config',
            '.github/workflows/ci.yml',
            '.ssh/id_rsa',
            'certs/server.pem',
            'certs/private.key',
            'libs/app.jar',
            '/etc/passwd',
            'C:\\Windows\\System32\\cmd.exe',
            '../outside.py',
            'app/../../secret.py',
            # Allowed dotfiles MUST be rejected when used as folder names
            '.htaccess/evil.py',
            '.metadata/secret.txt',
            '.editorconfig/app.py',
            '.gitkeep/foo.py',
        ]
        for p in blocked_paths:
            with self.assertRaises(PathSafetyError, msg=f"Expected blocked path: {p}"):
                PathSafetyManager.validate_path(p)

    def test_max_files_per_project_planner_and_protocol_limits(self):
        from django.conf import settings
        self.assertEqual(settings.MAX_FILES_PER_PROJECT, 100)
        self.assertEqual(PathSafetyManager.get_max_files_per_project(), 100)

        with override_settings(MAX_FILES_PER_PROJECT=5):
            # 1. Planner accepts exactly max (5) files
            plan_exact = {
                'project_name': 'exact_limit_app',
                'tech_stack': 'Python',
                'files': [
                    {'path': f'app/f{i}.py', 'role': f'File {i}', 'dependencies': [], 'exports': []}
                    for i in range(5)
                ],
            }
            validated = PlanValidator.validate_and_sort_plan(plan_exact)
            self.assertEqual(len(validated['generation_order']), 5)

            # 2. Planner rejects max + 1 (6) files
            plan_over = {
                'project_name': 'over_limit_app',
                'tech_stack': 'Python',
                'files': [
                    {'path': f'app/f{i}.py', 'role': f'File {i}', 'dependencies': [], 'exports': []}
                    for i in range(6)
                ],
            }
            with self.assertRaises(PathSafetyError):
                PlanValidator.validate_and_sort_plan(plan_over)

            # 3. EditProtocolEngine still blocks creating a 6th file when 5 already exist
            existing = {f'app/f{i}.py': 'x = 1\n' for i in range(5)}
            payload = {
                'operations': [
                    {'op': 'create_file', 'path': 'app/f5.py', 'content': 'x = 2\n'}
                ]
            }
            with self.assertRaises(ProtocolValidationError):
                EditProtocolEngine.validate_operations(payload, existing)


class Fix29MultiStackPlanningAndCodegenTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='fix29user', email='fix29@example.com', password='Password123!')
        self.session = Session.objects.create(user=self.user, title="Fix29 Session")

    def test_planner_detect_stack_and_targeted_rules_only(self):
        cases = [
            ("Build a Flutter e-commerce app", "flutter", "pubspec.yaml", "XcodeGen"),
            ("Android app with Jetpack Compose in Kotlin", "android_kotlin", "settings.gradle.kts", "laravel/framework"),
            ("iOS SwiftUI habit tracker", "ios_swiftui", "project.yml", "settings.gradle.kts"),
            ("Spring Boot REST API for orders", "spring_boot", "pom.xml", "Gemfile"),
            ("Laravel inventory management portal", "laravel", "laravel/framework", "Microsoft.NET.Sdk.Web"),
            ("Ruby on Rails blog with comments", "rails", "config/routes.rb", "laravel/framework"),
            ("ASP.NET Core web API in C#", "aspnet_core", ".csproj", "pubspec.yaml"),
            ("Plain PHP contact form site", "php", "public/index.php", "laravel/framework"),
            ("Vue 3 dashboard with Vite", "vue", "src/App.vue", "src/App.svelte"),
            ("Svelte task tracker", "svelte", "src/App.svelte", "src/App.vue"),
        ]
        for srs, expected_stack, must_include, must_exclude in cases:
            stack, defaulted = PlanGenerator.detect_stack_from_text(srs)
            self.assertEqual(stack, expected_stack, f"Failed for: {srs}")
            self.assertFalse(defaulted)
            prompt = PlanGenerator.build_system_prompt(srs)
            self.assertIn(must_include, prompt, f"Missing expected rule in prompt for {expected_stack}")
            self.assertNotIn(must_exclude, prompt, f"Leaked unrelated stack rule in prompt for {expected_stack}")
            self.assertIn("Maximum files allowed:", prompt)
            self.assertIn("Allowed file extensions:", prompt)

    def test_mobile_app_defaults_to_flutter_and_respects_named_tech(self):
        import json
        from unittest.mock import patch

        stack, defaulted = PlanGenerator.detect_stack_from_text("Build a mobile app for tracking daily workouts.")
        self.assertEqual(stack, "flutter")
        self.assertTrue(defaulted)
        sys_prompt = PlanGenerator.build_system_prompt("Build a mobile app for tracking daily workouts.")
        self.assertIn("Flutter", sys_prompt)
        self.assertIn("assumptions", sys_prompt)

        # Named mobile technologies must always be respected
        self.assertEqual(PlanGenerator.detect_stack_from_text("Build a mobile app in Kotlin"), ("android_kotlin", False))
        self.assertEqual(PlanGenerator.detect_stack_from_text("Build an iOS mobile app with SwiftUI"), ("ios_swiftui", False))
        self.assertEqual(PlanGenerator.detect_stack_from_text("Build a mobile app using React Native"), ("node", False))

        # generate_plan records Flutter assumption even if LLM omits it
        fake_plan = {
            "project_name": "workout_app",
            "stack": {"language": "dart", "framework": "flutter", "database": "sqlite", "other": []},
            "files": [
                {"path": "pubspec.yaml", "purpose": "deps", "depends_on": [], "exports": []},
                {"path": "lib/main.dart", "purpose": "entry", "depends_on": ["pubspec.yaml"], "exports": []},
            ],
            "assumptions": [],
        }
        with patch("llm_engine.router.LLMRouter.generate", return_value=json.dumps(fake_plan)):
            plan = PlanGenerator.generate_plan("Build a mobile app for tracking daily workouts.", self.session)
        self.assertTrue(any("flutter" in a.lower() for a in plan.plan_data.get("assumptions", [])))

    def test_go_word_in_normal_text_does_not_select_golang(self):
        from generator.file_planner import FilePlanner
        from llm_engine.prompt_templates import PromptTemplates

        srs = "E-commerce website in PHP where users can go to the cart and checkout."
        self.assertEqual(PlanGenerator.detect_stack_from_text(srs), ("php", False))

        srs_generic = "A store where users can go to the cart and pay."
        stack, _ = PlanGenerator.detect_stack_from_text(srs_generic)
        self.assertNotEqual(stack, "go")

        prompt = PromptTemplates.get_code_generation_prompt(srs_generic, "index.html")
        self.assertNotIn("Go (Golang)", prompt)

        # Explicit golang / Go language / .go file MUST select Go
        self.assertEqual(PlanGenerator.detect_stack_from_text("Build an API in golang"), ("go", False))
        self.assertEqual(PlanGenerator.detect_stack_from_text("Build a CLI using Go language"), ("go", False))
        self.assertIn("Go (Golang)", PromptTemplates.get_code_generation_prompt("Simple server", "main.go"))
        self.assertIn("Go (Golang)", PromptTemplates.get_code_generation_prompt("Use golang for API", "Dockerfile"))
        self.assertIn("Go (Golang)", PromptTemplates.get_code_generation_prompt("Use Go language for API", "Dockerfile"))

        # Mode 2 should not pick Go for "go to the cart"
        mods = FilePlanner.get_module_list("Shop where users can go to the cart in PHP")
        self.assertNotIn("go.mod", mods)
        self.assertTrue(any(m.endswith(".php") for m in mods))

    def test_mode2_file_planner_does_not_fallback_to_django(self):
        from generator.file_planner import FilePlanner

        laravel_files = FilePlanner.get_module_list("Laravel")
        self.assertIn("composer.json", laravel_files)
        self.assertTrue(any(f.endswith(".php") for f in laravel_files))
        self.assertNotIn("models.py", laravel_files)

        kotlin_files = FilePlanner.get_module_list("Android Kotlin")
        self.assertIn("settings.gradle.kts", kotlin_files)
        self.assertIn("app/build.gradle.kts", kotlin_files)
        self.assertTrue(any(f.endswith(".kt") for f in kotlin_files))
        self.assertNotIn("models.py", kotlin_files)

        for stack_name, expected_ext in [
            ("iOS SwiftUI", ".swift"),
            ("Rails", ".rb"),
            ("ASP.NET Core", ".cs"),
            ("Vue", ".vue"),
            ("Svelte", ".svelte"),
        ]:
            mods = FilePlanner.get_module_list(stack_name)
            self.assertTrue(any(m.endswith(expected_ext) for m in mods), f"Failed Mode 2 fallback for {stack_name}: {mods}")
            self.assertNotIn("models.py", mods)

    def test_code_generation_prompt_detects_all_extensions_and_adds_rules(self):
        from llm_engine.prompt_templates import PromptTemplates

        ext_cases = [
            ("src/main/java/App.java", "Java", "CRITICAL JAVA / SPRING BOOT RULES"),
            ("app/MainActivity.kt", "Kotlin", "CRITICAL KOTLIN / ANDROID RULES"),
            ("Sources/ContentView.swift", "Swift", "CRITICAL SWIFT / SWIFTUI RULES"),
            ("app/Http/Controllers/HomeController.php", "PHP", "CRITICAL PHP / LARAVEL RULES"),
            ("Controllers/ItemsController.cs", "C# / ASP.NET Core", "CRITICAL C# / ASP.NET CORE RULES"),
            ("app/controllers/home_controller.rb", "Ruby", "CRITICAL RUBY / RAILS RULES"),
            ("src/App.vue", "Vue.js", "CRITICAL VUE.JS RULES"),
            ("src/App.svelte", "Svelte", "CRITICAL SVELTE RULES"),
        ]
        for filename, expected_stack, expected_rule in ext_cases:
            prompt = PromptTemplates.get_code_generation_prompt("Build a web app", filename)
            self.assertIn(f"Tech Stack: {expected_stack}", prompt)
            self.assertIn(expected_rule, prompt)

    def test_extract_signatures_for_java_kotlin_swift_csharp_php_ruby(self):
        from generator.code_builder import CodeBuilder

        files = {
            "UserService.java": (
                "package com.demo;\n"
                "public class UserService {\n"
                "    private void secret() {}\n"
                "    public String findUser(Long id) { return \"a\"; }\n"
                "}\n"
            ),
            "UserRepo.kt": (
                "package com.demo\n"
                "data class User(val id: Int)\n"
                "class UserRepo {\n"
                "    private fun helper() {}\n"
                "    suspend fun getUser(id: Int): User? = null\n"
                "}\n"
            ),
            "AuthService.swift": (
                "public struct AuthService {\n"
                "    private func hidden() {}\n"
                "    public func login(email: String) async throws -> Bool { return true }\n"
                "}\n"
            ),
            "OrderController.cs": (
                "namespace Demo.Controllers;\n"
                "public class OrderController {\n"
                "    private void Helper() {}\n"
                "    public async Task<string> GetOrder(int id) { return \"ok\"; }\n"
                "}\n"
            ),
            "OrderService.php": (
                "<?php\n"
                "namespace App\\Services;\n"
                "class OrderService {\n"
                "    private function secret(): void {}\n"
                "    public function createOrder(array $data): int { return 1; }\n"
                "}\n"
            ),
            "order_service.rb": (
                "class OrderService < BaseService\n"
                "  def create(attrs)\n"
                "    attrs\n"
                "  end\n"
                "  private\n"
                "  def secret_helper\n"
                "  end\n"
                "end\n"
            ),
        }

        sigs = CodeBuilder.extract_signatures(files)

        self.assertIn("class UserService", sigs["UserService.java"])
        self.assertIn("findUser(Long id)", sigs["UserService.java"])
        self.assertNotIn("secret", sigs["UserService.java"])

        self.assertIn("class User", sigs["UserRepo.kt"])
        self.assertIn("class UserRepo", sigs["UserRepo.kt"])
        self.assertIn("fun getUser(id: Int): User?", sigs["UserRepo.kt"])
        self.assertNotIn("helper", sigs["UserRepo.kt"])

        self.assertIn("struct AuthService", sigs["AuthService.swift"])
        self.assertIn("func login(email: String) -> Bool", sigs["AuthService.swift"])
        self.assertNotIn("hidden", sigs["AuthService.swift"])

        self.assertIn("class OrderController", sigs["OrderController.cs"])
        self.assertIn("GetOrder(int id)", sigs["OrderController.cs"])
        self.assertNotIn("Helper", sigs["OrderController.cs"])

        self.assertIn("class OrderService", sigs["OrderService.php"])
        self.assertIn("function createOrder(array $data): int", sigs["OrderService.php"])
        self.assertNotIn("secret", sigs["OrderService.php"])

        self.assertIn("class OrderService < BaseService", sigs["order_service.rb"])
        self.assertIn("def create(attrs)", sigs["order_service.rb"])
        self.assertNotIn("secret_helper", sigs["order_service.rb"])


class Fix30CompilersAndHonestReportingTests(TestCase):
    def test_php_verification_valid_broken_and_skips_blade(self):
        import shutil
        # *.blade.php must never be passed to php -l
        blade_only = {"resources/views/home.blade.php": "<div>{{ $title }}</div>"}
        res_blade = RuntimeVerifier.run_php_verification(blade_only)
        self.assertFalse(res_blade['executed'])

        if not shutil.which('php'):
            self.skipTest("php binary not installed")

        valid_php = {"index.php": "<?php\nfunction greet(string $name): string { return 'Hi ' . $name; }\n"}
        res_ok = RuntimeVerifier.run_php_verification(valid_php)
        self.assertTrue(res_ok['executed'])
        self.assertTrue(res_ok['passed'], res_ok.get('issues'))

        broken_php = {"index.php": "<?php\nfunction greet($name { return $name; }\n"}
        res_bad = RuntimeVerifier.run_php_verification(broken_php)
        self.assertTrue(res_bad['executed'])
        self.assertFalse(res_bad['passed'])
        self.assertGreater(res_bad['error_count'], 0)

    def test_ruby_verification_valid_and_broken(self):
        import shutil
        if not shutil.which('ruby'):
            self.skipTest("ruby binary not installed")

        valid_rb = {"app.rb": "class Greeter\n  def hi(name)\n    puts name\n  end\nend\n"}
        res_ok = RuntimeVerifier.run_ruby_verification(valid_rb)
        self.assertTrue(res_ok['executed'])
        self.assertTrue(res_ok['passed'], res_ok.get('issues'))

        broken_rb = {"app.rb": "def greet(name\n  puts name\nend\n"}
        res_bad = RuntimeVerifier.run_ruby_verification(broken_rb)
        self.assertTrue(res_bad['executed'])
        self.assertFalse(res_bad['passed'])
        self.assertGreater(res_bad['error_count'], 0)

    def test_go_verification_valid_and_broken(self):
        import shutil
        if not shutil.which('gofmt'):
            self.skipTest("gofmt binary not installed")

        valid_go = {"main.go": 'package main\nimport "fmt"\nfunc main() { fmt.Println("hi") }\n'}
        res_ok = RuntimeVerifier.run_go_verification(valid_go)
        self.assertTrue(res_ok['executed'])
        self.assertTrue(res_ok['passed'], res_ok.get('issues'))

        broken_go = {"main.go": 'package main\nfunc main( { }\n'}
        res_bad = RuntimeVerifier.run_go_verification(broken_go)
        self.assertTrue(res_bad['executed'])
        self.assertFalse(res_bad['passed'])
        self.assertGreater(res_bad['error_count'], 0)

    def test_java_verification_plain_and_spring_imports(self):
        import shutil
        if not shutil.which('javac'):
            self.skipTest("javac binary not installed")

        # 1. Valid plain Java
        valid_java = {
            "Main.java": "public class Main {\n    public static void main(String[] args) {\n        System.out.println(\"hi\");\n    }\n}\n"
        }
        res_ok = RuntimeVerifier.run_java_verification(valid_java)
        self.assertTrue(res_ok['executed'])
        self.assertTrue(res_ok['passed'], res_ok.get('issues'))

        # 2. Broken plain Java
        broken_java = {
            "Main.java": "public class Main {\n    public static void main(String[] args) {\n        int x = ;\n    }\n}\n"
        }
        res_bad = RuntimeVerifier.run_java_verification(broken_java)
        self.assertTrue(res_bad['executed'])
        self.assertFalse(res_bad['passed'])
        self.assertGreater(res_bad['error_count'], 0)

        # 3. Valid Java with Spring Boot external imports -> passes (missing external symbols ignored)
        spring_valid = {
            "pom.xml": "<project></project>",
            "src/main/java/com/demo/HelloController.java": (
                "package com.demo;\n"
                "import org.springframework.web.bind.annotation.GetMapping;\n"
                "import org.springframework.web.bind.annotation.RestController;\n"
                "@RestController\n"
                "public class HelloController {\n"
                "    @GetMapping(\"/hello\")\n"
                "    public String hello() {\n"
                "        return \"hello\";\n"
                "    }\n"
                "}\n"
            ),
        }
        res_spring_ok = RuntimeVerifier.run_java_verification(spring_valid)
        self.assertTrue(res_spring_ok['executed'])
        self.assertTrue(res_spring_ok['passed'], res_spring_ok.get('issues'))

        # 4. Spring Boot controller WITH a syntax error -> still fails!
        spring_broken = {
            "pom.xml": "<project></project>",
            "src/main/java/com/demo/HelloController.java": (
                "package com.demo;\n"
                "import org.springframework.web.bind.annotation.GetMapping;\n"
                "import org.springframework.web.bind.annotation.RestController;\n"
                "@RestController\n"
                "public class HelloController {\n"
                "    @GetMapping(\"/hello\")\n"
                "    public String hello() {\n"
                "        return \"hello\"\n"
                "    }\n"
                "}\n"
            ),
        }
        res_spring_bad = RuntimeVerifier.run_java_verification(spring_broken)
        self.assertTrue(res_spring_bad['executed'])
        self.assertFalse(res_spring_bad['passed'])
        self.assertGreater(res_spring_bad['error_count'], 0)

    def test_missing_tools_return_executed_false_with_reason(self):
        from unittest.mock import patch

        with patch('shutil.which', return_value=None):
            for fn, files in [
                (RuntimeVerifier.run_php_verification, {"index.php": "<?php echo 1; ?>"}),
                (RuntimeVerifier.run_ruby_verification, {"app.rb": "puts 1"}),
                (RuntimeVerifier.run_go_verification, {"main.go": "package main\nfunc main() {}"}),
                (RuntimeVerifier.run_java_verification, {"Main.java": "public class Main {}"}),
                (RuntimeVerifier.run_node_verification, {"app.js": "const x = 1;"}),
                (RuntimeVerifier.run_shell_verification, {"run.sh": "#!/usr/bin/env bash\necho ok\n"}),
                (RuntimeVerifier.run_c_cpp_verification, {"main.c": "int main() { return 0; }"}),
            ]:
                res = fn(files)
                self.assertFalse(res['executed'], f"{fn.__name__} should return executed=False when tool missing")
                self.assertTrue(res.get('reason'), f"{fn.__name__} should include a reason")

    def test_timeout_and_crash_return_executed_false_with_reason(self):
        import subprocess
        from unittest.mock import patch, MagicMock

        # Dart/Flutter analyze timeout MUST NOT return executed=True, passed=True
        with patch.object(RuntimeVerifier, '_find_flutter_binary', return_value='/fake/flutter'), \
             patch('subprocess.run', side_effect=[MagicMock(returncode=0), subprocess.TimeoutExpired(cmd='flutter', timeout=30)]):
            res_dart = RuntimeVerifier.run_dart_verification({"lib/main.dart": "void main() {}"})
        self.assertFalse(res_dart['executed'])
        self.assertIn('timed out', res_dart.get('reason', ''))

        # Other compiler checks on timeout
        for fn, files in [
            (RuntimeVerifier.run_php_verification, {"index.php": "<?php echo 1; ?>"}),
            (RuntimeVerifier.run_ruby_verification, {"app.rb": "puts 1"}),
            (RuntimeVerifier.run_go_verification, {"main.go": "package main\nfunc main() {}"}),
            (RuntimeVerifier.run_java_verification, {"Main.java": "public class Main {}"}),
            (RuntimeVerifier.run_node_verification, {"app.js": "const x = 1;"}),
            (RuntimeVerifier.run_shell_verification, {"run.sh": "#!/usr/bin/env bash\necho ok\n"}),
        ]:
            with patch('shutil.which', return_value='/fake/tool'), \
                 patch('subprocess.run', side_effect=subprocess.TimeoutExpired(cmd='tool', timeout=10)):
                res = fn(files)
            self.assertFalse(res['executed'], f"{fn.__name__} must return executed=False on timeout")
            self.assertIn('timed out', res.get('reason', ''))

        # Crash (negative returncode)
        with patch('shutil.which', return_value='/fake/javac'), \
             patch('subprocess.run', return_value=MagicMock(returncode=-11, stdout='', stderr='')):
            res_crash = RuntimeVerifier.run_java_verification({"Main.java": "public class Main {}"})
        self.assertFalse(res_crash['executed'])
        self.assertIn('crashed', res_crash.get('reason', ''))

    def test_php_ruby_go_output_parsing_mocked(self):
        from unittest.mock import patch, MagicMock

        # PHP parse error
        with patch('shutil.which', return_value='/fake/php'), \
             patch('subprocess.run', return_value=MagicMock(
                 returncode=255,
                 stdout="PHP Parse error: syntax error, unexpected '{' in /tmp/index.php on line 2\n",
                 stderr=""
             )):
            res_php = RuntimeVerifier.run_php_verification({"index.php": "<?php\nfunction f($a {\n"})
        self.assertTrue(res_php['executed'])
        self.assertFalse(res_php['passed'])
        self.assertEqual(res_php['issues'][0]['line'], 2)

        # Ruby syntax error
        with patch('shutil.which', return_value='/fake/ruby'), \
             patch('subprocess.run', return_value=MagicMock(
                 returncode=1,
                 stdout="",
                 stderr="/tmp/app.rb:3: syntax error, unexpected end-of-input\n"
             )):
            res_rb = RuntimeVerifier.run_ruby_verification({"app.rb": "def a\n"})
        self.assertTrue(res_rb['executed'])
        self.assertFalse(res_rb['passed'])
        self.assertEqual(res_rb['issues'][0]['line'], 3)

        # Go gofmt -e syntax error
        with patch('shutil.which', return_value='/fake/gofmt'), \
             patch('subprocess.run', return_value=MagicMock(
                 returncode=2,
                 stdout="",
                 stderr="/tmp/main.go:4:12: expected ')', found '{'\n"
             )):
            res_go = RuntimeVerifier.run_go_verification({"main.go": "package main\nfunc main( {\n"})
        self.assertTrue(res_go['executed'])
        self.assertFalse(res_go['passed'])
        self.assertEqual(res_go['issues'][0]['line'], 4)

    def test_honest_messages_and_readme_verification_summary(self):
        from generator.repair import CodeRepairEngine
        from exporter.harness_agent import AIHarnessPackager

        # 1. Mixed project: Java compiler-checked, Kotlin syntax-only, Blade not checked
        mixed_files = {
            "Main.java": "public class Main {}",
            "App.kt": "fun main() {}",
            "views/home.blade.php": "<h1>Hi</h1>",
        }
        static_res = {
            'passed': True,
            'error_count': 0,
            'warning_count': 0,
            'issues': [],
            'checked_files': ['Main.java', 'App.kt'],
            'unchecked_files': ['views/home.blade.php'],
            'unchecked_languages': [],
        }
        runtime_res = {
            'executed': True,
            'passed': True,
            'error_count': 0,
            'warning_count': 0,
            'issues': [],
            'compiler_checked_languages': {'Java': 'javac -proc:none'},
        }
        msg = CodeRepairEngine._format_honest_message(
            len(mixed_files), 0, static_res, 'verified',
            runtime_res=runtime_res, files=mixed_files, static_verif=static_res,
        )
        self.assertIn("Checked with a compiler/analyzer**: Java (javac -proc:none)", msg)
        self.assertIn("Syntax checked only**: Kotlin", msg)
        self.assertIn("Not checked**: Blade", msg)

        # 2. Unchecked-only project: must NEVER say "verified" or "Static verification passed"
        unchecked_files = {"notes.xyz": "opaque data"}
        static_unchecked = {
            'passed': True, 'error_count': 0, 'warning_count': 0, 'issues': [],
            'checked_files': [], 'unchecked_files': ['notes.xyz'], 'unchecked_languages': [],
        }
        msg_unchecked = CodeRepairEngine._format_honest_message(
            1, 0, static_unchecked, 'verified',
            runtime_res={'executed': False, 'passed': True}, files=unchecked_files, static_verif=static_unchecked,
        )
        self.assertNotIn("verified", msg_unchecked.lower())
        self.assertNotIn("Static verification passed", msg_unchecked)
        self.assertIn("Not checked**: XYZ", msg_unchecked)

        # 3. Swift project: must state it needs a Mac to build (in message AND README)
        swift_files = {"Sources/App.swift": "import SwiftUI\nstruct AppView: View { var body: some View { Text(\"Hi\") } }\n"}
        static_swift = {
            'passed': True, 'error_count': 0, 'warning_count': 0, 'issues': [],
            'checked_files': ['Sources/App.swift'], 'unchecked_files': [], 'unchecked_languages': [],
        }
        msg_swift = CodeRepairEngine._format_honest_message(
            1, 0, static_swift, 'verified',
            runtime_res={'executed': False, 'passed': True}, files=swift_files, static_verif=static_swift,
        )
        self.assertIn("Mac", msg_swift)
        self.assertIn("Syntax checked only**: Swift", msg_swift)

        readme_swift = AIHarnessPackager._build_turnkey_readme("SwiftDemo", swift_files, stack="ios_swift")
        self.assertIn("## Verification Summary", readme_swift)
        self.assertIn("Checked with a compiler/analyzer", readme_swift)
        self.assertIn("Syntax checked only", readme_swift)
        self.assertIn("Not checked", readme_swift)
        self.assertIn("Mac", readme_swift)

        # 4. needs_attention message includes error list and breakdown
        err_verif = {
            'passed': False,
            'error_count': 1,
            'warning_count': 0,
            'issues': [{'file': 'Main.java', 'line': 3, 'severity': 'error', 'check': 'javac', 'message': "';' expected"}],
            'checked_files': ['Main.java'],
            'unchecked_files': [],
            'unchecked_languages': [],
        }
        msg_err = CodeRepairEngine._format_honest_message(
            1, 2, err_verif, 'needs_attention',
            runtime_res=runtime_res, files={"Main.java": "class Main {}"}, static_verif=err_verif,
        )
        self.assertIn("1 verification issue(s) remain", msg_err)
        self.assertIn("Checked with a compiler/analyzer", msg_err)


class Fix31StackDetectionAndRulesTests(TestCase):
    def test_js_ts_files_get_js_rules_and_never_java_rules(self):
        from llm_engine.prompt_templates import PromptTemplates

        for filename in ("src/index.js", "src/App.jsx", "src/api.ts", "src/Button.tsx"):
            prompt = PromptTemplates.get_code_generation_prompt("Build a web app", filename)
            self.assertIn("CRITICAL JAVASCRIPT / TYPESCRIPT RULES", prompt, f"Missing JS rules for {filename}")
            self.assertNotIn("CRITICAL JAVA / SPRING BOOT RULES", prompt, f"Java rules leaked into {filename}")

            # Even if a caller passes tech_stack='Java / Spring Boot', file extension takes precedence
            prompt_mixed = PromptTemplates.get_code_generation_prompt(
                "Spring Boot with React frontend", filename, tech_stack="Java / Spring Boot"
            )
            self.assertIn("CRITICAL JAVASCRIPT / TYPESCRIPT RULES", prompt_mixed)
            self.assertNotIn("CRITICAL JAVA / SPRING BOOT RULES", prompt_mixed)

        # Unknown extension falls back to tech_stack with whole-word matching
        docker_js = PromptTemplates.get_code_generation_prompt(
            "Web app", "Dockerfile", tech_stack="JavaScript / TypeScript"
        )
        self.assertIn("CRITICAL JAVASCRIPT / TYPESCRIPT RULES", docker_js)
        self.assertNotIn("CRITICAL JAVA / SPRING BOOT RULES", docker_js)

        docker_java = PromptTemplates.get_code_generation_prompt(
            "Web app", "Dockerfile", tech_stack="Java / Spring Boot"
        )
        self.assertIn("CRITICAL JAVA / SPRING BOOT RULES", docker_java)

    def test_mobile_platform_defaults_and_native_overrides(self):
        # Android + iOS / iPhone together with no named tech -> Flutter + assumption
        for srs in (
            "Build an app for Android and iOS",
            "Build an app for Android and iPhone",
            "Build an Android app for tracking expenses",
            "Build an iOS app for notes",
        ):
            stack, defaulted = PlanGenerator.detect_stack_from_text(srs)
            self.assertEqual(stack, "flutter", f"Expected flutter for: {srs}")
            self.assertTrue(defaulted, f"Expected defaulted=True for: {srs}")
            sys_prompt = PlanGenerator.build_system_prompt(srs)
            self.assertIn("assumptions", sys_prompt)
            self.assertIn("Flutter", sys_prompt)

        # Explicit native technologies
        self.assertEqual(PlanGenerator.detect_stack_from_text("Build a native Android app"), ("android_kotlin", False))
        self.assertEqual(PlanGenerator.detect_stack_from_text("Android app with Jetpack Compose"), ("android_kotlin", False))
        self.assertEqual(PlanGenerator.detect_stack_from_text("Android app in Kotlin"), ("android_kotlin", False))
        self.assertEqual(PlanGenerator.detect_stack_from_text("Build a native iOS app"), ("ios_swiftui", False))
        self.assertEqual(PlanGenerator.detect_stack_from_text("iOS app with SwiftUI"), ("ios_swiftui", False))
        self.assertEqual(PlanGenerator.detect_stack_from_text("Build an Xcode project"), ("ios_swiftui", False))

    def test_named_backend_wins_and_special_combinations(self):
        self.assertEqual(
            PlanGenerator.detect_stack_from_text("Flask REST API used by an Android app"),
            ("flask", False),
        )
        self.assertEqual(
            PlanGenerator.detect_stack_from_text("Django website, later an iOS app"),
            ("django", False),
        )
        self.assertEqual(
            PlanGenerator.detect_stack_from_text("Kotlin Spring Boot microservice"),
            ("spring_boot", False),
        )
        self.assertEqual(
            PlanGenerator.detect_stack_from_text("Mobile app, not Flutter, use React Native"),
            ("node", False),
        )

    def test_go_detection_and_english_word_false_positives(self):
        # Go as a language
        for srs in ("Go REST API", "Go backend", "Service written in Go", "Go"):
            self.assertEqual(PlanGenerator.detect_stack_from_text(srs), ("go", False), f"Failed for: {srs}")

        # Normal English words must NOT trigger stacks
        for srs in (
            "E-commerce site where users can go to the cart",
            "Simulation where trains run on rails",
            "Portal where users can express interest in courses",
            "A swift delivery tracking service",
            "A graph node editor for diagrams",
        ):
            stack, defaulted = PlanGenerator.detect_stack_from_text(srs)
            self.assertIsNone(stack, f"False positive stack {stack!r} for: {srs}")
            self.assertFalse(defaulted)

    def test_plain_python_does_not_become_django_and_file_planner_matches(self):
        from generator.file_planner import FilePlanner

        self.assertEqual(
            PlanGenerator.detect_stack_from_text("A plain Python script to clean CSV files"),
            ("python", False),
        )

        # FilePlanner must agree with PlanGenerator
        py_files = FilePlanner.get_module_list("A plain Python script to clean CSV files")
        self.assertIn("main.py", py_files)
        self.assertNotIn("views.py", py_files)

        flask_files = FilePlanner.get_module_list("Flask REST API used by an Android app")
        self.assertIn("app.py", flask_files)
        self.assertNotIn("pubspec.yaml", flask_files)

        flutter_files = FilePlanner.get_module_list("App for Android and iPhone")
        self.assertIn("pubspec.yaml", flutter_files)

        spring_files = FilePlanner.get_module_list("Kotlin Spring Boot")
        self.assertIn("pom.xml", spring_files)

        rn_files = FilePlanner.get_module_list("Mobile app, not Flutter, use React Native")
        self.assertIn("package.json", rn_files)
        self.assertNotIn("pubspec.yaml", rn_files)

        go_files = FilePlanner.get_module_list("Go REST API")
        self.assertIn("go.mod", go_files)


class Fix35EmptyFileHandlingTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='fix35user', email='fix35@example.com', password='Password123!')

    def test_extract_code_allows_empty_only_for_empty_allowed_files(self):
        from generator.code_builder import CodeBuilder

        for allowed in ("shop/__init__.py", "shop/migrations/__init__.py", "assets/.gitkeep", "pkg/py.typed"):
            self.assertEqual(CodeBuilder._extract_code_from_response("", allowed), "")
            self.assertEqual(CodeBuilder._extract_code_from_response("   \n", allowed), "")
            self.assertEqual(CodeBuilder._extract_code_from_response("```python\n```", allowed), "")
            self.assertEqual(CodeBuilder._extract_code_from_response("# comment", allowed), "# comment")

        # Normal files still raise ValueError on empty replies
        with self.assertRaises(ValueError):
            CodeBuilder._extract_code_from_response("", "shop/views.py")
        with self.assertRaises(ValueError):
            CodeBuilder._extract_code_from_response("```python\n```", "shop/views.py")

    def test_mode1_django_plan_init_files_and_ai_skip_when_no_exports(self):
        from unittest.mock import patch
        from generator.jobs import JobExecutionEngine

        # 1. Plan with shop/__init__.py (with exports -> calls AI) and
        #    shop/migrations/__init__.py + assets/.gitkeep (no exports -> skips AI)
        session = Session.objects.create(user=self.user, title="DjangoShop")
        ProjectPlan.objects.create(
            session=session,
            plan_data={
                "project_name": "DjangoShop",
                "files": [
                    {"path": "shop/__init__.py", "purpose": "pkg", "depends_on": [], "exports": [{"name": "VERSION"}]},
                    {"path": "shop/migrations/__init__.py", "purpose": "migrations", "depends_on": [], "exports": []},
                    {"path": "assets/.gitkeep", "purpose": "placeholder", "depends_on": [], "exports": []},
                    {"path": "shop/models.py", "purpose": "models", "depends_on": [], "exports": []},
                ],
            },
            generation_order=[
                "shop/__init__.py",
                "shop/migrations/__init__.py",
                "assets/.gitkeep",
                "shop/models.py",
            ],
            version=1,
            status="approved",
        )
        job = JobExecutionEngine.create_job(session=session, user=self.user, job_type='generate')
        ai_called_for = []

        def _fake_llm(prompt="", purpose="", **kwargs):
            if purpose == 'codegen':
                first_line = prompt.splitlines()[0] if prompt else ""
                for mod in ("shop/__init__.py", "shop/migrations/__init__.py", "assets/.gitkeep", "shop/models.py"):
                    if f"`{mod}`" in first_line:
                        ai_called_for.append(mod)
                        if mod == "shop/__init__.py":
                            return "VERSION = '1.0.0'\n"
                        return "class Item:\n    pass\n"
            return "{}"

        with patch('llm_engine.router.LLMRouter.generate', side_effect=_fake_llm):
            JobExecutionEngine.run_job(job.id)

        job.refresh_from_db()
        session.refresh_from_db()
        self.assertEqual(job.status, 'succeeded')
        self.assertEqual(session.status, 'ready', f"Unexpected issues: {job.result_summary}")
        # AI must NOT be called for empty-allowed files with no exports
        self.assertNotIn("shop/migrations/__init__.py", ai_called_for)
        self.assertNotIn("assets/.gitkeep", ai_called_for)
        # AI MUST be called for shop/__init__.py because the plan listed exports
        self.assertIn("shop/__init__.py", ai_called_for)
        self.assertEqual(ProjectFile.objects.get(session=session, path="shop/__init__.py").content, "VERSION = '1.0.0'\n")
        self.assertEqual(ProjectFile.objects.get(session=session, path="shop/migrations/__init__.py").content, "")

        # 2. When AI IS called for shop/__init__.py and returns "", "```python\n```", or "# comment", it never fails
        from generator.code_builder import CodeBuilder
        for init_reply, expected in [("", ""), ("```python\n```", ""), ("# comment", "# comment")]:
            with patch('llm_engine.router.LLMRouter.generate', return_value=init_reply):
                res = CodeBuilder.generate_code_for_module("shop/__init__.py", "Django shop")
            self.assertEqual(res, expected)

    def test_mode1_normal_file_empty_once_then_good_retries_and_succeeds(self):
        from unittest.mock import patch
        from generator.jobs import JobExecutionEngine

        session = Session.objects.create(user=self.user, title="RetryApp")
        ProjectPlan.objects.create(
            session=session,
            plan_data={
                "project_name": "RetryApp",
                "files": [{"path": "shop/views.py", "purpose": "views", "depends_on": [], "exports": []}],
            },
            generation_order=["shop/views.py"],
            version=1,
            status="approved",
        )
        job = JobExecutionEngine.create_job(session=session, user=self.user, job_type='generate')
        attempts = {"count": 0}

        def _fake_llm(prompt="", purpose="", **kwargs):
            if purpose == 'codegen':
                attempts["count"] += 1
                if attempts["count"] == 1:
                    return ""
                return "def index():\n    return 'ok'\n"
            return "{}"

        with patch('llm_engine.router.LLMRouter.generate', side_effect=_fake_llm):
            JobExecutionEngine.run_job(job.id)

        job.refresh_from_db()
        session.refresh_from_db()
        self.assertEqual(attempts["count"], 2)
        self.assertEqual(job.status, 'succeeded')
        self.assertEqual(session.status, 'ready')
        pf = ProjectFile.objects.get(session=session, path="shop/views.py")
        self.assertIn("def index", pf.content)
        self.assertNotEqual(pf.status, 'has_issues')

    def test_mode1_normal_file_always_empty_marks_has_issues_and_keeps_other_files(self):
        from unittest.mock import patch
        from generator.jobs import JobExecutionEngine

        session = Session.objects.create(user=self.user, title="PartialApp")
        ProjectPlan.objects.create(
            session=session,
            plan_data={
                "project_name": "PartialApp",
                "files": [
                    {"path": "shop/models.py", "purpose": "models", "depends_on": [], "exports": []},
                    {"path": "shop/views.py", "purpose": "views", "depends_on": [], "exports": []},
                    {"path": "shop/utils.py", "purpose": "utils", "depends_on": [], "exports": []},
                ],
            },
            generation_order=["shop/models.py", "shop/views.py", "shop/utils.py"],
            version=1,
            status="approved",
        )
        job = JobExecutionEngine.create_job(session=session, user=self.user, job_type='generate')
        views_attempts = {"count": 0}

        def _fake_llm(prompt="", purpose="", **kwargs):
            if purpose == 'codegen':
                first_line = prompt.splitlines()[0] if prompt else ""
                if "`shop/views.py`" in first_line:
                    views_attempts["count"] += 1
                    return ""
                if "`shop/models.py`" in first_line:
                    return "class Product:\n    pass\n"
                if "`shop/utils.py`" in first_line:
                    return "def slugify(s):\n    return s.lower()\n"
            return "{}"

        with patch('llm_engine.router.LLMRouter.generate', side_effect=_fake_llm):
            JobExecutionEngine.run_job(job.id)

        job.refresh_from_db()
        session.refresh_from_db()
        # 1 initial attempt + 2 retries = 3 attempts
        self.assertEqual(views_attempts["count"], 3)
        self.assertEqual(job.status, 'succeeded')
        self.assertEqual(session.status, 'needs_attention')
        # Other files preserved
        self.assertIn("class Product", ProjectFile.objects.get(session=session, path="shop/models.py").content)
        self.assertIn("def slugify", ProjectFile.objects.get(session=session, path="shop/utils.py").content)
        # Empty file marked has_issues
        views_pf = ProjectFile.objects.get(session=session, path="shop/views.py")
        self.assertEqual(views_pf.status, 'has_issues')
        # Final message lists it and NEVER reports passed
        self.assertIn("shop/views.py", job.result_summary)
        self.assertNotIn("passed", job.result_summary.lower())
        readme_pf = ProjectFile.objects.get(session=session, path="README.md")
        self.assertNotIn("ready to run", readme_pf.content.lower())

    def test_mode2_handles_empty_init_retry_and_always_empty(self):
        from unittest.mock import patch
        from chat.views import _generate_next_module, _complete_incremental_project

        session = Session.objects.create(user=self.user, title="Mode2Empty", mode='incremental')
        plan = ProjectPlan.objects.create(
            session=session,
            plan_data={
                "project_name": "Mode2Empty",
                "files": [
                    {"path": "shop/migrations/__init__.py", "purpose": "mig", "depends_on": [], "exports": []},
                    {"path": "shop/__init__.py", "purpose": "pkg", "depends_on": [], "exports": [{"name": "API"}]},
                    {"path": "shop/models.py", "purpose": "models", "depends_on": [], "exports": []},
                    {"path": "shop/views.py", "purpose": "views", "depends_on": [], "exports": []},
                ],
            },
            generation_order=[
                "shop/migrations/__init__.py",
                "shop/__init__.py",
                "shop/models.py",
                "shop/views.py",
            ],
            version=1,
            status="approved",
        )
        ai_calls = []
        models_attempts = {"count": 0}

        def _fake_llm(prompt="", purpose="", **kwargs):
            if purpose == 'codegen':
                first_line = prompt.splitlines()[0] if prompt else ""
                for mod in plan.generation_order:
                    if f"`{mod}`" in first_line:
                        ai_calls.append(mod)
                        if mod == "shop/__init__.py":
                            return "```python\n```"
                        if mod == "shop/models.py":
                            models_attempts["count"] += 1
                            return "" if models_attempts["count"] == 1 else "class Order:\n    pass\n"
                        if mod == "shop/views.py":
                            return ""
            return "{}"

        with patch('llm_engine.router.LLMRouter.generate', side_effect=_fake_llm):
            # 1. shop/migrations/__init__.py -> skips AI
            m1, _, _, _ = _generate_next_module(session, self.user, None, summary="Django shop")
            self.assertEqual(m1, "shop/migrations/__init__.py")
            self.assertNotIn("shop/migrations/__init__.py", ai_calls)

            # 2. shop/__init__.py (with exports) -> calls AI, empty fence saved as ""
            m2, _, _, _ = _generate_next_module(session, self.user, None, summary="Django shop")
            self.assertEqual(m2, "shop/__init__.py")
            self.assertIn("shop/__init__.py", ai_calls)
            self.assertEqual(ProjectFile.objects.get(session=session, path="shop/__init__.py").content, "")

            # 3. shop/models.py -> empty once, then succeeds on retry
            m3, _, _, _ = _generate_next_module(session, self.user, None, summary="Django shop")
            self.assertEqual(m3, "shop/models.py")
            self.assertEqual(models_attempts["count"], 2)
            self.assertIn("class Order", ProjectFile.objects.get(session=session, path="shop/models.py").content)

            # 4. shop/views.py -> always empty, marked has_issues after 3 attempts
            m4, _, _, msg4 = _generate_next_module(session, self.user, None, summary="Django shop")
            self.assertEqual(m4, "shop/views.py")
            self.assertEqual(ProjectFile.objects.get(session=session, path="shop/views.py").status, "has_issues")
            self.assertIn("has_issues", msg4)

            # 5. Final completion must report needs_attention and list shop/views.py
            final_msg = _complete_incremental_project(session, plan, None)
            session.refresh_from_db()
            self.assertEqual(session.status, "needs_attention")
            self.assertIn("shop/views.py", final_msg)
            self.assertNotIn("passed", final_msg.lower())
















