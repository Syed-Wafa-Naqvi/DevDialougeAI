from django.test import TestCase
from dialogue.completeness import CompletenessEngine
from dialogue.interviewer import InterviewerService
from dialogue.synthesizer import SRSSynthesizer
from dialogue.ambiguity import AmbiguityChecker

class DialogueEngineTestCase(TestCase):
    def test_completeness_triggers(self):
        history = [{'role': 'user', 'content': 'I want a Python API'}]
        self.assertTrue(CompletenessEngine.should_synthesize_summary(history, 'summary', provider_name='free'))
        self.assertFalse(CompletenessEngine.should_synthesize_summary(history, 'hello', provider_name='free'))

    def test_offtopic_does_not_trigger_summary(self):
        history = [
            {'role': 'user', 'content': 'Which Model are u using'},
            {'role': 'assistant', 'content': 'I am DevDialogue AI'},
            {'role': 'user', 'content': "Who's the president of INDIA"}
        ]
        self.assertFalse(CompletenessEngine.should_synthesize_summary(history, "Who's the president of INDIA", provider_name='free'))

    def test_calculate_score(self):
        history = [{'role': 'user', 'content': 'Python backend'}]
        score = CompletenessEngine.calculate_score(history, provider_name='free')
        self.assertGreaterEqual(score, 0)
        self.assertLessEqual(score, 100)

    def test_interviewer_service(self):
        history = [{'role': 'user', 'content': 'Build a Django task app'}]
        q = InterviewerService.generate_next_question(history, provider_name='free')
        self.assertIsInstance(q, str)

    def test_synthesizer(self):
        history = [{'role': 'user', 'content': 'Build a Django task app'}]
        summary = SRSSynthesizer.synthesize_summary(history, provider_name='free')
        self.assertIn("Requirements", summary)

    def test_evaluate_rubric_plain_number_sentence_fallback_and_valid_json(self):
        import json
        from unittest.mock import patch

        history = [{'role': 'user', 'content': 'Build a Django REST API app with PostgreSQL database and JWT auth'}]
        expected_kw = CompletenessEngine._calculate_keyword_fallback_score(history)

        # Plain numbers: "85", "85%", "85/100"
        for raw in ("85", "85%", "85/100"):
            with patch('dialogue.completeness.LLMRouter.generate', return_value=raw):
                res = CompletenessEngine.evaluate_rubric(history)
            self.assertEqual(res['score'], 85, f"Expected 85 for '{raw}', got {res['score']}")
            self.assertFalse(res['is_estimated'])

        # Prose sentence containing numbers must NOT extract "8"; must fall back to keyword estimate
        prose = "Across 8 categories I would rate this 85/100"
        with patch('dialogue.completeness.LLMRouter.generate', return_value=prose):
            res_prose = CompletenessEngine.evaluate_rubric(history)
        self.assertNotEqual(res_prose['score'], 8)
        self.assertTrue(res_prose['is_estimated'])
        self.assertEqual(res_prose['score'], expected_kw)

        # Valid JSON rubric
        valid_json = json.dumps({
            "categories": {
                "core_features": "covered",
                "data_model": "covered",
                "auth_and_roles": "covered",
                "tech_stack": "covered",
                "purpose_and_users": "covered",
                "integrations": "missing",
                "non_functional": "missing",
                "deployment": "missing",
            },
            "next_questions": ["How will you deploy?"],
            "contradictions": [],
        })
        with patch('dialogue.completeness.LLMRouter.generate', return_value=valid_json):
            res_json = CompletenessEngine.evaluate_rubric(history)
        self.assertEqual(res_json['score'], 85)
        self.assertFalse(res_json['is_estimated'])

    def test_should_synthesize_summary_forwards_session_and_user_to_llm_router(self):
        from unittest.mock import patch, MagicMock

        history = [{'role': 'user', 'content': 'Build a Django REST API app with PostgreSQL database and JWT auth'}]
        fake_session = MagicMock()
        fake_session.attachments.all.return_value = []
        fake_user = MagicMock()

        with patch('dialogue.completeness.LLMRouter.generate', return_value='80') as mock_gen:
            result = CompletenessEngine.should_synthesize_summary(
                history,
                'Using PostgreSQL for persistence',
                provider_name='auto',
                session=fake_session,
                user=fake_user,
            )

        self.assertTrue(result)
        mock_gen.assert_called_once()
        self.assertIs(mock_gen.call_args.kwargs.get('session'), fake_session)
        self.assertIs(mock_gen.call_args.kwargs.get('user'), fake_user)

    def test_send_and_stream_pass_session_and_user_to_completeness_engine(self):
        import json
        from unittest.mock import patch
        from django.test import Client
        from django.contrib.auth.models import User
        from chat.models import Session

        user = User.objects.create_user(username='comp_u', email='comp@example.com', password='Password123!')
        user.profile.is_verified = True
        user.profile.save()
        client = Client()
        client.force_login(user)

        session = Session.objects.create(user=user, mode='mode1', status='active')

        with patch('dialogue.completeness.CompletenessEngine.should_synthesize_summary', return_value=False) as mock_should:
            resp_send = client.post(
                f'/api/chat/{session.id}/send/',
                data={'message': 'Build a Django REST API with PostgreSQL', 'provider': 'mock'},
            )
            self.assertEqual(resp_send.status_code, 200)
            self.assertEqual(mock_should.call_args.kwargs.get('session').id, session.id)
            self.assertEqual(mock_should.call_args.kwargs.get('user').id, user.id)

            mock_should.reset_mock()
            resp_stream = client.post(
                f'/api/chat/{session.id}/stream/',
                data=json.dumps({'message': 'Add JWT authentication', 'provider': 'mock'}),
                content_type='application/json',
            )
            self.assertEqual(resp_stream.status_code, 200)
            b"".join(resp_stream.streaming_content)
            self.assertEqual(mock_should.call_args.kwargs.get('session').id, session.id)
            self.assertEqual(mock_should.call_args.kwargs.get('user').id, user.id)
