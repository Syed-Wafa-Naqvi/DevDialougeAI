import json
import urllib.request
import urllib.error
from django.conf import settings
from llm_engine.providers.base import BaseLLMProvider

class DeepSeekProvider(BaseLLMProvider):
    def __init__(self, api_key: str = None, model: str = None):
        default_model = getattr(settings, 'DEEPSEEK_FAST_MODEL', 'deepseek-flash')
        super().__init__(api_key=api_key, model=model or default_model)

    def is_available(self) -> bool:
        return bool(self.api_key and self.api_key.strip())

    def generate_completion(self, prompt: str, system_prompt: str = None, temperature: float = None) -> str:
        if not self.is_available():
            raise ValueError("DeepSeek API key is missing.")

        url = "https://api.deepseek.com/v1/chat/completions"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}"
        }
        
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        payload = {
            "model": self.model,
            "messages": messages,
        }
        if temperature is not None:
            payload["temperature"] = temperature

        req = urllib.request.Request(url, data=json.dumps(payload).encode('utf-8'), headers=headers, method='POST')
        req_timeout = self.timeout or 120
        try:
            with urllib.request.urlopen(req, timeout=req_timeout) as resp:
                data = json.loads(resp.read().decode('utf-8'))
                self.last_model_used = self.model
                return data['choices'][0]['message']['content'].strip()
        except Exception as e:
            raise RuntimeError(f"DeepSeek API Error: {str(e)}")
