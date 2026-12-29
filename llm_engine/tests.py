import json
import os
from unittest.mock import patch, MagicMock
from django.test import TestCase, override_settings
from llm_engine.router import LLMRouter, MockFallbackProvider
from llm_engine.providers.claude_provider import ClaudeProvider

class LLMEngineTestCase(TestCase):
    def test_mock_fallback_provider(self):
        provider = MockFallbackProvider()
        self.assertTrue(provider.is_available())
        response = provider.generate_completion("interview question")
        self.assertIn("tech stack", response.lower())

    def test_router_fallback(self):
        provider = LLMRouter.get_provider("openai")
        self.assertTrue(provider.is_available())
        
        response = LLMRouter.generate("synthesize requirement summary")
        self.assertTrue("summary" in response.lower() or "requirement" in response.lower())


class ClaudeProviderTestCase(TestCase):
    def _make_mock_response(self, payload_dict):
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps(payload_dict).encode('utf-8')
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.__exit__.return_value = False
        return mock_resp

    @patch('llm_engine.providers.claude_provider.urllib.request.urlopen')
    def test_claude_sends_correct_model_id_max_tokens_timeout_and_optional_temperature(self, mock_urlopen):
        mock_urlopen.return_value = self._make_mock_response({
            "stop_reason": "end_turn",
            "content": [{"type": "text", "text": "OK"}],
        })

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('ANTHROPIC_MODEL', None)
            provider = ClaudeProvider(api_key='test-key')
            result = provider.generate_completion("hello")
            self.assertEqual(result, "OK")

            req = mock_urlopen.call_args.args[0]
            timeout = mock_urlopen.call_args.kwargs.get('timeout')
            sent_payload = json.loads(req.data.decode('utf-8'))

            self.assertEqual(sent_payload['model'], 'claude-sonnet-5-5')
            self.assertEqual(sent_payload['max_tokens'], 16000)
            self.assertEqual(timeout, 240)
            self.assertNotIn('temperature', sent_payload)

            # Explicit temperature is forwarded
            provider.generate_completion("hello", temperature=0.3)
            req_temp = mock_urlopen.call_args.args[0]
            sent_payload_temp = json.loads(req_temp.data.decode('utf-8'))
            self.assertEqual(sent_payload_temp['temperature'], 0.3)

        # ANTHROPIC_MODEL env var overrides the model ID
        with patch.dict(os.environ, {'ANTHROPIC_MODEL': 'claude-opus-4-6'}):
            provider = ClaudeProvider(api_key='test-key')
            provider.generate_completion("hello")
            req_override = mock_urlopen.call_args.args[0]
            sent_override = json.loads(req_override.data.decode('utf-8'))
            self.assertEqual(sent_override['model'], 'claude-opus-4-6')

    @patch('llm_engine.providers.claude_provider.urllib.request.urlopen')
    def test_claude_truncated_max_tokens_raises(self, mock_urlopen):
        mock_urlopen.return_value = self._make_mock_response({
            "stop_reason": "max_tokens",
            "content": [{"type": "text", "text": "def incomplete("}],
        })
        provider = ClaudeProvider(api_key='test-key')
        with self.assertRaises(RuntimeError) as ctx:
            provider.generate_completion("write a long file")
        self.assertIn("max_tokens", str(ctx.exception))

    @patch('llm_engine.providers.claude_provider.urllib.request.urlopen')
    def test_claude_response_starting_with_non_text_block_joins_all_text_blocks(self, mock_urlopen):
        mock_urlopen.return_value = self._make_mock_response({
            "stop_reason": "end_turn",
            "content": [
                {"type": "thinking", "thinking": "Internal reasoning"},
                {"type": "text", "text": "Hello "},
                {"type": "tool_use", "id": "t1", "name": "noop", "input": {}},
                {"type": "text", "text": "World!"},
            ],
        })
        provider = ClaudeProvider(api_key='test-key')
        result = provider.generate_completion("greet")
        self.assertEqual(result, "Hello World!")


class APIKeysAndProviderSelectionTestCase(TestCase):
    def setUp(self):
        from django.contrib.auth.models import User
        self.user = User.objects.create_user(username='keys_user', email='keys@example.com', password='Password123!')
        self.user.profile.is_verified = True
        self.user.profile.save()

    @override_settings(USE_MOCK_LLM=False)
    def test_each_saved_key_reaches_its_provider_and_available_providers(self):
        from django.test import Client
        from accounts.views import get_user_usage_stats
        from chat.models import Session
        from llm_engine.providers.gemini_provider import GeminiProvider
        from llm_engine.providers.openai_provider import OpenAIProvider
        from llm_engine.providers.claude_provider import ClaudeProvider
        from llm_engine.providers.deepseek_provider import DeepSeekProvider

        client = Client()
        client.force_login(self.user)
        resp = client.post('/settings/', {
            'action': 'update_keys',
            'gemini_api_key': 'user-gemini-key-1111',
            'openai_api_key': 'user-openai-key-2222',
            'claude_api_key': 'user-claude-key-3333',
            'deepseek_api_key': 'user-deepseek-key-4444',
        })
        self.assertEqual(resp.status_code, 302)
        self.user.profile.refresh_from_db()

        self.assertEqual(self.user.profile.get_gemini_key(), 'user-gemini-key-1111')
        self.assertEqual(self.user.profile.get_openai_key(), 'user-openai-key-2222')
        self.assertEqual(self.user.profile.get_claude_key(), 'user-claude-key-3333')
        self.assertEqual(self.user.profile.get_deepseek_key(), 'user-deepseek-key-4444')
        self.assertTrue(self.user.profile.get_masked_claude_key().endswith('3333'))
        self.assertTrue(self.user.profile.get_masked_deepseek_key().endswith('4444'))
        self.assertTrue(get_user_usage_stats(self.user)['has_custom_keys'])

        clean_env = {
            'OPENAI_API_KEY': '',
            'GEMINI_API_KEY': '',
            'ANTHROPIC_API_KEY': '',
            'CLAUDE_API_KEY': '',
            'DEEPSEEK_API_KEY': '',
        }
        with patch.dict(os.environ, clean_env):
            p_gem = LLMRouter.get_provider('gemini', user=self.user)
            p_oai = LLMRouter.get_provider('openai', user=self.user)
            p_cld = LLMRouter.get_provider('claude', user=self.user)
            p_dsk = LLMRouter.get_provider('deepseek', user=self.user)

            self.assertIsInstance(p_gem, GeminiProvider)
            self.assertEqual(p_gem.api_key, 'user-gemini-key-1111')
            self.assertIsInstance(p_oai, OpenAIProvider)
            self.assertEqual(p_oai.api_key, 'user-openai-key-2222')
            self.assertIsInstance(p_cld, ClaudeProvider)
            self.assertEqual(p_cld.api_key, 'user-claude-key-3333')
            self.assertIsInstance(p_dsk, DeepSeekProvider)
            self.assertEqual(p_dsk.api_key, 'user-deepseek-key-4444')

            sess = Session.objects.create(user=self.user, mode='mode1', status='active')
            chat_resp = client.get(f'/chat/{sess.uuid}/')
            self.assertEqual(chat_resp.status_code, 200)
            avail = chat_resp.context['available_providers']
            for expected in ('gemini', 'openai', 'claude', 'deepseek'):
                self.assertIn(expected, avail)

    @override_settings(USE_MOCK_LLM=False)
    def test_explicit_provider_without_key_raises_clear_error_while_auto_falls_back(self):
        from llm_engine.providers.gemini_provider import GeminiProvider
        from llm_engine.providers.free_provider import FreeAIProvider

        with patch.dict(os.environ, {
            'GEMINI_API_KEY': 'server-gemini-key',
            'OPENAI_API_KEY': '',
            'ANTHROPIC_API_KEY': '',
            'CLAUDE_API_KEY': '',
            'DEEPSEEK_API_KEY': '',
        }):
            # Explicit Claude with no key must raise clear error, NOT silently return Gemini
            with self.assertRaises(ValueError) as ctx:
                LLMRouter.get_provider('claude', user=self.user)
            self.assertIn('Claude is not configured', str(ctx.exception))

            with self.assertRaises(ValueError) as ctx2:
                LLMRouter.get_provider('deepseek', user=self.user)
            self.assertIn('DeepSeek is not configured', str(ctx2.exception))

            # "auto" still falls back to available Gemini key
            auto_p = LLMRouter.get_provider('auto', user=self.user)
            self.assertIsInstance(auto_p, GeminiProvider)

        # "auto" with no keys at all still falls back to FreeAIProvider
        with patch.dict(os.environ, {
            'GEMINI_API_KEY': '',
            'OPENAI_API_KEY': '',
            'ANTHROPIC_API_KEY': '',
            'CLAUDE_API_KEY': '',
            'DEEPSEEK_API_KEY': '',
        }):
            auto_free = LLMRouter.get_provider('auto', user=self.user)
            self.assertIsInstance(auto_free, FreeAIProvider)

    @override_settings(USE_MOCK_LLM=False)
    def test_generate_gemini_fallback_uses_user_key_before_server_key(self):
        self.user.profile.set_gemini_key('user-personal-gemini-key')
        self.user.profile.set_claude_key('user-claude-key')
        self.user.profile.save()

        used_gemini_keys = []

        def fake_gemini_completion(self_gem, prompt, system_prompt=None, temperature=0.7):
            used_gemini_keys.append(self_gem.api_key)
            return "fallback reply"

        with patch.dict(os.environ, {'GEMINI_API_KEY': 'server-gemini-key', 'ANTHROPIC_API_KEY': '', 'CLAUDE_API_KEY': ''}), \
             patch('llm_engine.providers.claude_provider.ClaudeProvider.generate_completion', side_effect=RuntimeError("Claude down")), \
             patch('llm_engine.providers.gemini_provider.GeminiProvider.generate_completion', fake_gemini_completion):
            out = LLMRouter.generate("hello", provider_name='claude', user=self.user)

        self.assertEqual(out, "fallback reply")
        self.assertEqual(used_gemini_keys, ['user-personal-gemini-key'])

    def test_document_processor_multimodal_vision_uses_get_gemini_key(self):
        from chat.document_processor import DocumentProcessor

        self.user.profile.set_gemini_key('user-vision-gemini-key')
        self.user.profile.save()

        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({
            "candidates": [{"content": {"parts": [{"text": "Extracted UI"}]}}]
        }).encode('utf-8')
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.__exit__.return_value = False

        with patch.dict(os.environ, {'GEMINI_API_KEY': ''}), \
             patch('urllib.request.urlopen', return_value=mock_resp) as mock_open:
            extracted = DocumentProcessor._call_multimodal_vision(b'fakeimg', 'screen.png', 'PNG', user=self.user)

        self.assertEqual(extracted, "Extracted UI")
        req = mock_open.call_args.args[0]
        self.assertEqual(req.get_header('X-goog-api-key'), 'user-vision-gemini-key')

    def test_issue_22_centralized_current_model_names_and_optional_temperature(self):
        """Regression test (#22): retired model names replaced via centralized settings; OpenAI/DeepSeek omit temperature unless explicitly set."""
        from django.conf import settings
        from llm_engine.providers.gemini_provider import GeminiProvider
        from llm_engine.providers.openai_provider import OpenAIProvider
        from llm_engine.providers.deepseek_provider import DeepSeekProvider

        # 1. Centralized model settings exist and use current non-retired model IDs
        self.assertEqual(getattr(settings, 'GEMINI_FAST_MODEL', None), 'gemini-3.5-flash-lite')
        self.assertEqual(getattr(settings, 'GEMINI_STRONG_MODEL', None), 'gemini-3.8-flash')
        self.assertEqual(getattr(settings, 'OPENAI_MODEL', None), 'gpt-6-luna')
        self.assertEqual(getattr(settings, 'DEEPSEEK_FAST_MODEL', None), 'deepseek-flash')
        self.assertEqual(getattr(settings, 'DEEPSEEK_STRONG_MODEL', None), 'deepseek-v4-pro')

        # 2. No retired model names remain in LLM_PURPOSE_ROUTING
        retired = {'gpt-4o', 'gpt-4o-mini', 'deepseek-chat', 'deepseek-coder', 'gemini-2.5-flash-lite', 'gemini-2.0-flash'}
        for purpose, entries in settings.LLM_PURPOSE_ROUTING.items():
            for _prov, model_id in entries:
                self.assertNotIn(model_id, retired, f"Retired model {model_id} still in LLM_PURPOSE_ROUTING[{purpose}]")

        # 3. Provider defaults use the centralized current model IDs
        self.assertEqual(GeminiProvider(api_key='k').model, 'gemini-3.5-flash-lite')
        self.assertEqual(OpenAIProvider(api_key='k').model, 'gpt-6-luna')
        self.assertEqual(DeepSeekProvider(api_key='k').model, 'deepseek-flash')

        # 4. OpenAI and DeepSeek send temperature ONLY when explicitly set
        for provider_cls in (OpenAIProvider, DeepSeekProvider):
            mock_resp = MagicMock()
            mock_resp.read.return_value = json.dumps({
                "choices": [{"message": {"content": "ok"}}]
            }).encode('utf-8')
            mock_resp.__enter__.return_value = mock_resp
            mock_resp.__exit__.return_value = False

            with patch('urllib.request.urlopen', return_value=mock_resp) as mock_open:
                p = provider_cls(api_key='test-key')
                p.generate_completion('hello')
                sent_default = json.loads(mock_open.call_args.args[0].data.decode('utf-8'))
                self.assertNotIn('temperature', sent_default, f"{provider_cls.__name__} must omit temperature by default")

                p.generate_completion('hello', temperature=0.3)
                sent_explicit = json.loads(mock_open.call_args.args[0].data.decode('utf-8'))
                self.assertEqual(sent_explicit.get('temperature'), 0.3)

    def test_issue_24_blank_model_env_vars_fall_back_to_defaults(self):
        """Regression test (#24): blank model env vars must fall back to defaults; unused DEFAULT_CHAT_MODEL/DEFAULT_CODEGEN_MODEL removed; README updated."""
        import subprocess
        import sys
        from pathlib import Path
        from django.conf import settings

        # 1. With every model env var set to blank, settings and every provider still resolve to defaults
        env = dict(os.environ)
        env['DJANGO_SETTINGS_MODULE'] = 'config.settings'
        env['DEBUG'] = 'True'
        for var in (
            'GEMINI_FAST_MODEL',
            'GEMINI_STRONG_MODEL',
            'OPENAI_MODEL',
            'ANTHROPIC_MODEL',
            'DEEPSEEK_FAST_MODEL',
            'DEEPSEEK_STRONG_MODEL',
            'FREE_CHAT_MODEL',
            'FREE_CODE_MODEL',
        ):
            env[var] = '   '

        check_script = (
            "import json, django; django.setup(); "
            "from django.conf import settings; "
            "from llm_engine.providers.gemini_provider import GeminiProvider; "
            "from llm_engine.providers.openai_provider import OpenAIProvider; "
            "from llm_engine.providers.claude_provider import ClaudeProvider; "
            "from llm_engine.providers.deepseek_provider import DeepSeekProvider; "
            "print(json.dumps({"
            "'gemini_fast': settings.GEMINI_FAST_MODEL, "
            "'gemini_strong': settings.GEMINI_STRONG_MODEL, "
            "'openai': settings.OPENAI_MODEL, "
            "'claude': settings.ANTHROPIC_MODEL, "
            "'deepseek_fast': settings.DEEPSEEK_FAST_MODEL, "
            "'deepseek_strong': settings.DEEPSEEK_STRONG_MODEL, "
            "'free_chat': settings.FREE_CHAT_MODEL, "
            "'free_code': settings.FREE_CODE_MODEL, "
            "'p_gemini': GeminiProvider(api_key='k').model, "
            "'p_openai': OpenAIProvider(api_key='k').model, "
            "'p_claude': ClaudeProvider(api_key='k').model, "
            "'p_deepseek': DeepSeekProvider(api_key='k').model, "
            "'has_default_chat': hasattr(settings, 'DEFAULT_CHAT_MODEL'), "
            "'has_default_codegen': hasattr(settings, 'DEFAULT_CODEGEN_MODEL')"
            "}))"
        )
        proc = subprocess.run(
            [sys.executable, '-c', check_script],
            cwd=str(settings.BASE_DIR),
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(out['gemini_fast'], 'gemini-3.5-flash-lite')
        self.assertEqual(out['gemini_strong'], 'gemini-3.8-flash')
        self.assertEqual(out['openai'], 'gpt-6-luna')
        self.assertEqual(out['claude'], 'claude-sonnet-5-5')
        self.assertEqual(out['deepseek_fast'], 'deepseek-flash')
        self.assertEqual(out['deepseek_strong'], 'deepseek-v4-pro')
        self.assertEqual(out['free_chat'], 'llama-3.3-70b')
        self.assertEqual(out['free_code'], 'qwen-2.5-coder')
        self.assertEqual(out['p_gemini'], 'gemini-3.5-flash-lite')
        self.assertEqual(out['p_openai'], 'gpt-6-luna')
        self.assertEqual(out['p_claude'], 'claude-sonnet-5-5')
        self.assertEqual(out['p_deepseek'], 'deepseek-flash')
        self.assertFalse(out['has_default_chat'])
        self.assertFalse(out['has_default_codegen'])

        # 2. README.md must not mention retired GPT-4o or Claude 3.5
        readme = (Path(settings.BASE_DIR) / 'README.md').read_text(encoding='utf-8')
        self.assertNotIn('GPT-4o', readme)
        self.assertNotIn('Claude 3.5', readme)
        self.assertIn('GPT-6 Luna', readme)
        self.assertIn('Claude Sonnet 5.5', readme)

    @override_settings(USE_MOCK_LLM=False)
    def test_issue_25_gemini_timeout_fallback_logs_actual_model_and_self_healing_uses_45s_timeout(self):
        """Regression test (#25): when first Gemini model times out, warning is logged (without key), second model's name is logged in router & LLMCallLog, and self_healing uses 45s timeout."""
        from llm_engine.models import LLMCallLog

        secret_key = 'secret-gem-key-do-not-log-999'
        clean_env = {
            'GEMINI_API_KEY': secret_key,
            'OPENAI_API_KEY': '',
            'ANTHROPIC_API_KEY': '',
            'CLAUDE_API_KEY': '',
            'DEEPSEEK_API_KEY': '',
        }

        call_timeouts = []

        def fake_urlopen(req, timeout=None):
            call_timeouts.append(timeout)
            if 'gemini-3.8-flash' in req.full_url:
                raise TimeoutError(f"timed out using {secret_key}")
            mock_resp = MagicMock()
            mock_resp.read.return_value = json.dumps({
                "candidates": [{"content": {"parts": [{"text": "fallback-model-reply"}]}}]
            }).encode('utf-8')
            mock_resp.__enter__.return_value = mock_resp
            mock_resp.__exit__.return_value = False
            return mock_resp

        # 1. codegen uses 120s timeout; first model times out, second answers and is logged
        with patch.dict(os.environ, clean_env), \
             patch('urllib.request.urlopen', side_effect=fake_urlopen), \
             self.assertLogs('llm_engine', level='INFO') as log_cm:
            out = LLMRouter.generate('generate code', purpose='codegen')

        self.assertEqual(out, 'fallback-model-reply')
        self.assertEqual(call_timeouts, [120, 120])

        all_logs = "\n".join(log_cm.output)
        self.assertNotIn(secret_key, all_logs)
        self.assertTrue(
            any('WARNING' in ln and 'gemini-3.8-flash' in ln for ln in log_cm.output),
            f"Expected WARNING log for failed gemini-3.8-flash, got: {log_cm.output}",
        )
        success_logs = [ln for ln in log_cm.output if 'LLM CALL SUCCESS' in ln]
        self.assertTrue(success_logs)
        self.assertIn('gemini-3.5-flash-lite', success_logs[-1])

        log_row = LLMCallLog.objects.order_by('-id').first()
        self.assertIsNotNone(log_row)
        self.assertEqual(log_row.model_id, 'gemini-3.5-flash-lite')

        # 2. self_healing uses 45-second timeout per model
        sh_timeouts = []

        def fake_urlopen_ok(req, timeout=None):
            sh_timeouts.append(timeout)
            mock_resp = MagicMock()
            mock_resp.read.return_value = json.dumps({
                "candidates": [{"content": {"parts": [{"text": "{}"}]}}]
            }).encode('utf-8')
            mock_resp.__enter__.return_value = mock_resp
            mock_resp.__exit__.return_value = False
            return mock_resp

        with patch.dict(os.environ, clean_env), \
             patch('urllib.request.urlopen', side_effect=fake_urlopen_ok):
            LLMRouter.generate('fix bug', purpose='self_healing')

        self.assertEqual(sh_timeouts, [45])

        # 3. Router Gemini fallback records the Gemini model_id, not the failed Claude model_id
        with patch.dict(os.environ, {**clean_env, 'ANTHROPIC_API_KEY': 'fake-claude-key'}), \
             patch('llm_engine.providers.claude_provider.ClaudeProvider.generate_completion', side_effect=RuntimeError('claude error')), \
             patch('urllib.request.urlopen', side_effect=fake_urlopen_ok):
            LLMRouter.generate('hello', provider_name='claude', purpose='chat')

        fb_row = LLMCallLog.objects.order_by('-id').first()
        self.assertEqual(fb_row.provider, 'gemini_fallback')
        self.assertEqual(fb_row.model_id, 'gemini-3.5-flash-lite')
