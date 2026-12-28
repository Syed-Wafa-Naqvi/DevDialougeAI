import json
import logging
import re
from django.conf import settings
from llm_engine.router import LLMRouter
from llm_engine.prompt_templates import PromptTemplates

logger = logging.getLogger('dialogue.completeness')

class CompletenessEngine:
    RUBRIC_WEIGHTS = {
        'core_features': 0.25,
        'data_model': 0.20,
        'auth_and_roles': 0.15,
        'tech_stack': 0.15,
        'purpose_and_users': 0.10,
        'integrations': 0.05,
        'non_functional': 0.05,
        'deployment': 0.05,
    }

    TECH_KEYWORDS = {
        "app", "application", "system", "website", "api", "database", "sql", "nosql",
        "django", "react", "vue", "angular", "python", "node", "express", "postgres",
        "postgresql", "mongodb", "auth", "authentication", "user", "service", "model",
        "schema", "frontend", "backend", "fullstack", "endpoint", "rest", "graphql",
        "microservice", "dashboard", "feature", "store", "e-commerce", "chat", "pipeline",
        "tool", "code", "architecture", "component", "jwt", "oauth"
    }

    @classmethod
    def evaluate_rubric(cls, conversation_history: list, provider_name: str = None, session=None, user=None) -> dict:
        """
        Evaluates requirements completeness against an 8-category architectural rubric.
        Returns a dict: {'score': int, 'categories': dict, 'next_questions': list, 'contradictions': list, 'is_estimated': bool}
        """
        messages_text = "\n".join([f"{m.get('role').capitalize()}: {m.get('content')}" for m in conversation_history])
        if session and hasattr(session, 'attachments'):
            doc_texts = [att.extracted_text for att in session.attachments.all() if att.extracted_text]
            if doc_texts:
                messages_text += "\n\nATTACHED SPECIFICATIONS:\n" + "\n\n".join(doc_texts)
        prompt = f"Analyze this software design conversation transcript:\n\n{messages_text}\n\nEvaluate requirement coverage across all 8 rubric categories."
        system_prompt = PromptTemplates.get_completeness_system_prompt()

        try:
            resp = LLMRouter.generate(prompt=prompt, system_prompt=system_prompt, provider_name=provider_name, purpose='completeness', session=session, user=user)
            clean_resp = str(resp).strip()
            
            # Accept a plain number only if the whole reply is a number (optionally "85%" or "85/100")
            num_match = re.fullmatch(r'([0-9]{1,3})(?:\s*%|\s*/\s*100)?', clean_resp)
            if num_match:
                score = min(max(int(num_match.group(1)), 0), 100)
                return {
                    'score': score,
                    'categories': {},
                    'next_questions': [],
                    'contradictions': [],
                    'is_estimated': False
                }

            from generator.protocol import EditProtocolEngine
            data = EditProtocolEngine.parse_payload(resp)

            categories = data.get('categories', {})
            score_float = 0.0
            for cat, weight in cls.RUBRIC_WEIGHTS.items():
                val_str = str(categories.get(cat, 'missing')).lower().strip()
                multiplier = 1.0 if val_str == 'covered' else (0.5 if val_str == 'partial' else 0.0)
                score_float += weight * multiplier

            score = int(round(score_float * 100))
            logger.info("[COMPLETENESS RUBRIC] Calculated score: %d%% | Categories: %s", score, categories)
            return {
                'score': score,
                'categories': categories,
                'next_questions': data.get('next_questions', []),
                'contradictions': data.get('contradictions', []),
                'is_estimated': False
            }
        except Exception:
            # Fallback: Keyword-based estimation
            score = cls._calculate_keyword_fallback_score(conversation_history)
            return {
                'score': score,
                'categories': {},
                'next_questions': ["What is the primary purpose and target user base of this app?"],
                'contradictions': [],
                'is_estimated': True
            }

    @classmethod
    def _calculate_keyword_fallback_score(cls, conversation_history: list) -> int:
        found_keywords = set()
        for m in conversation_history:
            if m.get('role') == 'user':
                text = m.get('content', '').lower()
                words = set(re.findall(r'\b[a-z]{3,}\b', text))
                found_keywords.update(words.intersection(cls.TECH_KEYWORDS))
        return min(len(found_keywords) * 20, 100)

    @classmethod
    def calculate_score(cls, conversation_history: list, provider_name: str = None, session=None, user=None) -> int:
        eval_res = cls.evaluate_rubric(conversation_history, provider_name=provider_name, session=session, user=user)
        return eval_res['score']

    @classmethod
    def should_synthesize_summary(cls, conversation_history: list, latest_user_msg: str, provider_name: str = None, session=None, user=None) -> bool:
        from chat.approval import detect_generation_approval, is_question_text

        msg_text = (latest_user_msg or "").strip()
        msg_lower = msg_text.lower()
        if not msg_lower:
            return False

        # Questions are never approval or a trigger to synthesize/generate.
        if is_question_text(msg_text):
            return False

        explicit_patterns = [
            r'\bsummary\b',
            r'\bsummarize\b',
            r'\bbuild\s+(the\s+)?(code|project|app|files)\b',
            r'\bcompile\b',
            r'\bcreate\s+(the\s+)?(app|project)\b',
            r"\blet'?s\s+start\b",
            r'\bgenerate\s+(the\s+)?(project|code|codebase|files|now|all\s+files)\b',
            r'\ball\s+files\b',
            r'\bprovide\s+(me\s+)?all\s+files\b',
            r'\bgive\s+(me\s+)?(all\s+)?the\s+files\b',
            r"\bdon'?t\s+ask\s+more\s+questions\b",
            r'\bno\s+more\s+questions\b',
            r'\ball\s+files\s+at\s+once\b',
            r'\bgive\s+(me\s+)?(the\s+)?code\b',
            r'\bjust\s+code\b',
            r'\bstop\s+asking\s+questions\b',
        ]
        has_explicit = any(re.search(pat, msg_lower) for pat in explicit_patterns)
        has_negation = bool(re.search(r"\b(no|not|don'?t|do\s+not|never|wait|stop|hold|cancel|yet|already)\b", msg_lower))

        if has_explicit and not has_negation:
            user_msgs = [m for m in conversation_history if m.get('role') == 'user']
            if user_msgs:
                return True

        # Use the shared strict approval / direct-demand classifier (no loose word matching)
        assist_msgs = [m for m in conversation_history if m.get('role') == 'assistant']
        is_approval, is_direct_demand = detect_generation_approval(
            msg_text,
            action=None,
            assist_msgs=assist_msgs,
        )
        if is_direct_demand or (is_approval and assist_msgs):
            return True

        threshold = getattr(settings, 'COMPLETENESS_THRESHOLD', 70)
        # Fast keyword check first to avoid redundant LLM calls on early interview turns
        kw_score = cls._calculate_keyword_fallback_score(conversation_history)
        if kw_score < 50:
            return False
        score = cls.calculate_score(conversation_history, provider_name=provider_name, session=session, user=user)
        return score >= threshold


