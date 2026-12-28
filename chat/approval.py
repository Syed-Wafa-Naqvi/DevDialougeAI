import re
from typing import List, Optional, Tuple

_NEGATION_PATTERN = re.compile(
    r"\b(no|not|don'?t|do\s+not|never|wait|stop|hold|cancel|yet|refuse)\b",
    re.IGNORECASE,
)

_CHANGE_VERBS_PATTERN = re.compile(
    r"\b(add|remove|delete|change|modify|update|rename|replace|fix|make|use|switch|include|refactor|rewrite|edit|implement|instead)\b",
    re.IGNORECASE,
)

# Phrases that contain negation words ("don't", "no", "stop") but explicitly mean
# "stop interviewing me and generate the code now".
_NO_MORE_QUESTIONS_PATTERNS = [
    re.compile(r"\bdon'?t\s+ask\s+(?:me\s+)?(?:any\s+)?more\s+questions?\b", re.IGNORECASE),
    re.compile(r"\bno\s+more\s+questions?\b", re.IGNORECASE),
    re.compile(r"\bstop\s+asking\s+(?:me\s+)?(?:any\s+)?(?:more\s+)?questions?\b", re.IGNORECASE),
]

_CODE_DEMAND_TRIGGERS = (
    "provide me all files",
    "provide all files",
    "give me all files",
    "give me the files",
    "don't ask more questions",
    "dont ask more questions",
    "no more questions",
    "all files at once",
    "give me the code",
    "give code",
    "generate files",
    "just code",
    "stop asking questions",
)

_STRICT_APPROVAL_PATTERNS = [
    r'^(yes|y|proceed|approve|confirm|ok|okay|sure|go ahead|looks good|looks great|lgtm|perfect|fine|accepted|approved)[.!]?$',
    r'^(proceed|start|begin|go ahead)\s+(with\s+)?(generation|code|building|all files|project)[.!]?$',
    r'^(generate|build)\s+(the\s+)?(code|files|codebase|project|all files)[.!]?$',
    r'^(yes|sure|okay|yep|yup)[,\s]+(please\s+)?(proceed|generate|build|start|go ahead)(\s+(and|&)\s+(generate|build|proceed))?(\s+(with\s+)?(it|code|generation|the files|files|all files|the codebase|project))?[.!]?$',
    r'^proceed with code generation and build all project files[.!]?$',
]

_AFFIRMATIVE_OPENER = re.compile(
    r'^(yes|yep|yup|yeah|sure|ok|okay|approved?|proceed|go ahead|continue|next|looks good|lgtm)\b',
    re.IGNORECASE,
)

_QUESTION_OPENER = re.compile(
    r'^(how|what|why|where|when|which)\b',
    re.IGNORECASE,
)

_ASSISTANT_PROCEED_PROMPTS = (
    "proceed",
    "generate the files",
    "generate the complete",
    "ready to proceed",
    "generate your",
    "shall i generate",
    "should i proceed",
    "bring this architecture",
)


def is_question_text(user_content: str) -> bool:
    """Return True when the user's message is a question (ends with '?' or opens with a wh-word)."""
    text = (user_content or "").strip()
    if not text:
        return False
    return text.endswith("?") or bool(_QUESTION_OPENER.match(text))


def detect_generation_approval(
    user_content: str,
    action: Optional[str] = None,
    assist_msgs: Optional[List[dict]] = None,
) -> Tuple[bool, bool]:
    """
    Shared approval and direct-code-demand classifier used by both
    chat/views.py (send_message_api) and chat/events.py (stream_agent_response).

    Returns (is_approval, is_direct_code_demand).
    """
    if action in ('generate', 'approve_module'):
        return True, False
    if action == 'changes':
        return False, False

    text = (user_content or "").strip()
    lower = text.lower()
    if not lower:
        return False, False

    # Questions are never approval or a generation trigger.
    if is_question_text(text):
        return False, False

    # Recognize and strip explicit "don't ask more questions" / "no more questions" /
    # "stop asking questions" phrases before checking for negations.
    matched_no_more_questions = False
    stripped = lower
    for pat in _NO_MORE_QUESTIONS_PATTERNS:
        if pat.search(stripped):
            matched_no_more_questions = True
            stripped = pat.sub(" ", stripped)

    # Any remaining negation blocks approval/generation
    # (e.g., "no, don't generate it yet", "wait, not yet", "No, don't proceed").
    if _NEGATION_PATTERN.search(stripped):
        return False, False

    is_direct_code_demand = matched_no_more_questions or any(trig in lower for trig in _CODE_DEMAND_TRIGGERS)

    is_approval = is_direct_code_demand
    if not is_approval and action is None:
        if any(re.match(pat, lower) for pat in _STRICT_APPROVAL_PATTERNS):
            is_approval = True
        elif _AFFIRMATIVE_OPENER.match(lower) and not _CHANGE_VERBS_PATTERN.search(lower):
            is_approval = True

    if not is_direct_code_demand and is_approval and assist_msgs and not _CHANGE_VERBS_PATTERN.search(lower):
        last_assist_text = (assist_msgs[-1].get('content') or '').lower()
        asked_to_proceed = any(p in last_assist_text for p in _ASSISTANT_PROCEED_PROMPTS)
        if asked_to_proceed:
            is_direct_code_demand = True

    return is_approval, is_direct_code_demand
