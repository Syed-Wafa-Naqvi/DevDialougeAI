import json
import logging
import time
import urllib.request
import urllib.error
from django.conf import settings
from llm_engine.providers.base import BaseLLMProvider

logger = logging.getLogger('llm_engine.providers.gemini')


class GeminiProvider(BaseLLMProvider):
    def __init__(self, api_key: str = None, model: str = None):
        default_model = getattr(settings, 'GEMINI_FAST_MODEL', 'gemini-3.5-flash-lite')
        super().__init__(api_key=api_key, model=model or default_model)

    def is_available(self) -> bool:
        return bool(self.api_key and self.api_key.strip())

    def _sanitize_error(self, err: Exception) -> str:
        msg = str(err)
        if self.api_key and self.api_key.strip():
            msg = msg.replace(self.api_key.strip(), '[REDACTED]')
        return msg[:300]

    def _call_gemini_api(
        self,
        model: str,
        prompt: str,
        system_prompt: str = None,
        temperature: float = 0.7,
        timeout: int = 120,
    ) -> str:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self.api_key
        }
        
        contents = []
        if system_prompt:
            contents.append({"role": "user", "parts": [{"text": f"System Context: {system_prompt}"}]})
        contents.append({"role": "user", "parts": [{"text": prompt}]})

        payload = {
            "contents": contents,
            "generationConfig": {
                "temperature": temperature
            }
        }

        req = urllib.request.Request(url, data=json.dumps(payload).encode('utf-8'), headers=headers, method='POST')
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode('utf-8'))
            candidates = data.get('candidates', [])
            if candidates:
                parts = candidates[0].get('content', {}).get('parts', [])
                return "".join(p.get('text', '') for p in parts).strip()
            return ""

    def generate_completion(self, prompt: str, system_prompt: str = None, temperature: float = 0.7, timeout: int = None) -> str:
        if not self.is_available():
            raise ValueError("Google Gemini API key is missing.")

        req_timeout = timeout if timeout is not None else (self.timeout or 120)
        models_to_try = [
            self.model,
            getattr(settings, 'GEMINI_FAST_MODEL', 'gemini-3.5-flash-lite'),
            getattr(settings, 'GEMINI_STRONG_MODEL', 'gemini-3.8-flash'),
        ]
        models_to_try = list(dict.fromkeys([m for m in models_to_try if m]))

        last_error = None
        for m in models_to_try:
            for attempt in range(2):
                try:
                    res = self._call_gemini_api(m, prompt, system_prompt, temperature, timeout=req_timeout)
                    if res:
                        self.last_model_used = m
                        return res
                    logger.warning("[GEMINI] Model '%s' returned empty response (attempt %d).", m, attempt + 1)
                    break
                except urllib.error.HTTPError as http_err:
                    last_error = http_err
                    logger.warning(
                        "[GEMINI] Model '%s' failed (attempt %d): HTTP %s: %s",
                        m,
                        attempt + 1,
                        http_err.code,
                        self._sanitize_error(http_err),
                    )
                    # Transient rate-limit (429) or service unavailable (503): backoff and retry once
                    if http_err.code in (429, 503) and attempt == 0:
                        time.sleep(2.0)
                        continue
                    break
                except Exception as e:
                    last_error = e
                    logger.warning(
                        "[GEMINI] Model '%s' failed (attempt %d): %s: %s",
                        m,
                        attempt + 1,
                        type(e).__name__,
                        self._sanitize_error(e),
                    )
                    break

        raise RuntimeError(f"Gemini API Error: {self._sanitize_error(last_error) if last_error else 'Unknown error'}")
