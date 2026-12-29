import os
import json
import urllib.request
import urllib.error
from django.conf import settings
from llm_engine.providers.base import BaseLLMProvider

class ClaudeProvider(BaseLLMProvider):
    def __init__(self, api_key: str = None, model: str = None):
        resolved_key = api_key or os.environ.get('ANTHROPIC_API_KEY') or os.environ.get('CLAUDE_API_KEY')
        default_model = getattr(settings, 'ANTHROPIC_MODEL', 'claude-sonnet-5-5')
        super().__init__(api_key=resolved_key, model=model or default_model)

    def is_available(self) -> bool:
        return bool(self.api_key and self.api_key.strip())

    def generate_completion(self, prompt: str, system_prompt: str = None, temperature: float = None) -> str:
        if not self.is_available():
            raise ValueError("Anthropic Claude API key is missing.")

        api_model = os.environ.get('ANTHROPIC_MODEL', '').strip() or self.model

        url = "https://api.anthropic.com/v1/messages"
        headers = {
            "Content-Type": "application/json",
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01"
        }

        payload = {
            "model": api_model,
            "max_tokens": 16000,
            "messages": [{"role": "user", "content": prompt}]
        }
        if temperature is not None:
            payload["temperature"] = temperature
        if system_prompt:
            payload["system"] = system_prompt

        req = urllib.request.Request(url, data=json.dumps(payload).encode('utf-8'), headers=headers, method='POST')
        req_timeout = self.timeout or 240
        try:
            with urllib.request.urlopen(req, timeout=req_timeout) as resp:
                data = json.loads(resp.read().decode('utf-8'))
                self.last_model_used = api_model
        except urllib.error.HTTPError as e:
            try:
                err_data = json.loads(e.read().decode('utf-8'))
                err_msg = err_data.get('error', {}).get('message') or str(e)
            except Exception:
                err_msg = str(e)
            raise RuntimeError(f"Claude API Error: {err_msg}")
        except Exception as e:
            raise RuntimeError(f"Claude API Error: {str(e)}")

        if data.get('stop_reason') == 'max_tokens':
            raise RuntimeError("Claude API response truncated (stop_reason='max_tokens').")

        content_blocks = data.get('content') or []
        text_parts = [
            block.get('text', '')
            for block in content_blocks
            if isinstance(block, dict) and block.get('type') == 'text'
        ]
        return "".join(text_parts).strip()
