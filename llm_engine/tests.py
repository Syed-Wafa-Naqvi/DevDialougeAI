import json
import os
from unittest.mock import patch, MagicMock
from django.test import TestCase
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
