import hashlib
import importlib
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger('generator.syntax_checker')

# Grammar specifications: language_key -> (python_module_name, loader_function_name)
LANGUAGE_GRAMMARS: Dict[str, Tuple[str, str]] = {
    'javascript': ('tree_sitter_javascript', 'language'),
    'typescript': ('tree_sitter_typescript', 'language_typescript'),
    'tsx': ('tree_sitter_typescript', 'language_tsx'),
    'java': ('tree_sitter_java', 'language'),
    'php': ('tree_sitter_php', 'language_php'),
    'ruby': ('tree_sitter_ruby', 'language'),
    'kotlin': ('tree_sitter_kotlin', 'language'),
    'swift': ('tree_sitter_swift', 'language'),
    'c_sharp': ('tree_sitter_c_sharp', 'language'),
    'rust': ('tree_sitter_rust', 'language'),
    'go': ('tree_sitter_go', 'language'),
    'css': ('tree_sitter_css', 'language'),
    'dart': ('tree_sitter_dart', 'language'),
}

EXTENSION_TO_LANGUAGE: Dict[str, str] = {
    '.js': 'javascript',
    '.jsx': 'javascript',
    '.mjs': 'javascript',
    '.cjs': 'javascript',
    '.ts': 'typescript',
    '.tsx': 'tsx',
    '.java': 'java',
    '.php': 'php',
    '.rb': 'ruby',
    '.kt': 'kotlin',
    '.kts': 'kotlin',
    '.swift': 'swift',
    '.cs': 'c_sharp',
    '.rs': 'rust',
    '.go': 'go',
    '.css': 'css',
    '.dart': 'dart',
}

_SCRIPT_TAG_RE = re.compile(
    r'<script\b([^>]*)>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)
_LANG_ATTR_RE = re.compile(
    r'''\blang\s*=\s*["']?([a-zA-Z0-9_+-]+)["']?''',
    re.IGNORECASE,
)


class TreeSitterSyntaxChecker:
    """
    Tree-sitter based syntax checker for non-Python languages.
    Reports ERROR and missing AST nodes (max 5 per file) with accurate 1-based
    line numbers and check name 'syntax'.
    """

    MAX_ERRORS_PER_FILE = 5
    _parser_cache: Dict[str, Any] = {}
    _failed_grammars: Dict[str, str] = {}

    @classmethod
    def reset_cache(cls) -> None:
        cls._parser_cache.clear()
        cls._failed_grammars.clear()

    @classmethod
    def _create_issue(cls, file_path: str, line: int, severity: str, message: str) -> dict:
        check = 'syntax'
        fingerprint_raw = f"{file_path}:{line}:{check}:{message}"
        fingerprint = hashlib.md5(fingerprint_raw.encode('utf-8')).hexdigest()
        return {
            'file': file_path,
            'line': line,
            'severity': severity,
            'check': check,
            'message': message,
            'fingerprint': fingerprint,
        }

    @classmethod
    def _get_parser(cls, lang_key: str) -> Tuple[Optional[Any], Optional[str]]:
        """
        Returns (Parser, None) if grammar is available, or (None, reason) if unavailable.
        Never raises on missing or broken grammar packages.
        """
        if lang_key in cls._parser_cache:
            return cls._parser_cache[lang_key], None
        if lang_key in cls._failed_grammars:
            return None, cls._failed_grammars[lang_key]

        spec = LANGUAGE_GRAMMARS.get(lang_key)
        if not spec:
            return None, f"Unsupported language '{lang_key}'"

        mod_name, fn_name = spec
        try:
            import tree_sitter
            mod = importlib.import_module(mod_name)
            lang_fn = getattr(mod, fn_name)
            language = tree_sitter.Language(lang_fn())
            parser = tree_sitter.Parser(language)
            cls._parser_cache[lang_key] = parser
            return parser, None
        except Exception as exc:
            reason = f"not checked ({mod_name} unavailable: {type(exc).__name__})"
            cls._failed_grammars[lang_key] = reason
            logger.warning("[SYNTAX CHECKER] Grammar '%s' (%s) could not be loaded: %s", lang_key, mod_name, exc)
            return None, reason

    @classmethod
    def _collect_syntax_issues(
        cls,
        file_path: str,
        source_bytes: bytes,
        parser: Any,
        severity: str = 'error',
        line_offset: int = 0,
        limit: int = MAX_ERRORS_PER_FILE,
    ) -> List[dict]:
        tree = parser.parse(source_bytes)
        root = tree.root_node
        if not root.has_error:
            return []

        issues: List[dict] = []
        stack = [root]

        while stack and len(issues) < limit:
            node = stack.pop()
            if node.type == 'ERROR':
                line_no = node.start_point[0] + 1 + line_offset
                raw_snippet = source_bytes[node.start_byte:min(node.end_byte, node.start_byte + 40)]
                snippet = raw_snippet.decode('utf-8', errors='replace').splitlines()[0].strip() if raw_snippet else ''
                msg = f"Syntax error near '{snippet}'" if snippet else "Syntax error"
                issues.append(cls._create_issue(file_path, line_no, severity, msg))
                continue
            if node.is_missing:
                line_no = node.start_point[0] + 1 + line_offset
                expected = node.type or 'token'
                issues.append(cls._create_issue(file_path, line_no, severity, f"Syntax error: missing '{expected}'"))
                continue
            if node.has_error and node.children:
                # Push children in reverse so left-to-right document order is preserved
                for child in reversed(node.children):
                    if child.has_error or child.is_missing or child.type == 'ERROR':
                        stack.append(child)

        return issues

    @classmethod
    def _extract_sfc_scripts(cls, content: str) -> List[Tuple[str, str, int]]:
        """
        Extracts <script> blocks from .vue or .svelte files.
        Returns list of (lang_key, script_content, zero_based_line_offset).
        """
        scripts: List[Tuple[str, str, int]] = []
        for match in _SCRIPT_TAG_RE.finditer(content):
            attrs = match.group(1) or ''
            body = match.group(2) or ''
            lang_match = _LANG_ATTR_RE.search(attrs)
            lang_val = (lang_match.group(1).lower() if lang_match else 'js')
            if lang_val in ('ts', 'typescript'):
                lang_key = 'typescript'
            elif lang_val == 'tsx':
                lang_key = 'tsx'
            else:
                lang_key = 'javascript'
            line_offset = content[:match.start(2)].count('\n')
            scripts.append((lang_key, body, line_offset))
        return scripts

    @classmethod
    def check_file(cls, file_path: str, content: str) -> Dict[str, Any]:
        """
        Checks a single file. Returns:
        {
            'checked': bool,
            'language': Optional[str],
            'issues': list[dict],
            'unchecked_reason': Optional[str],
        }
        """
        lower_path = file_path.lower()

        # Explicitly skip Blade templates, SCSS, and HTML
        if lower_path.endswith('.blade.php') or lower_path.endswith('.scss') or lower_path.endswith('.html') or lower_path.endswith('.htm'):
            return {'checked': False, 'language': None, 'issues': [], 'unchecked_reason': None}

        # Vue & Svelte Single-File Components: parse only <script> blocks, preserving original line numbers
        if lower_path.endswith(('.vue', '.svelte')):
            scripts = cls._extract_sfc_scripts(content or '')
            if not scripts:
                return {'checked': True, 'language': 'javascript', 'issues': [], 'unchecked_reason': None}

            all_issues: List[dict] = []
            checked_any = False
            first_unchecked_lang = None
            first_unchecked_reason = None

            for lang_key, body, line_offset in scripts:
                remaining = cls.MAX_ERRORS_PER_FILE - len(all_issues)
                if remaining <= 0:
                    break
                parser, err_reason = cls._get_parser(lang_key)
                if parser is None:
                    if first_unchecked_lang is None:
                        first_unchecked_lang = lang_key
                        first_unchecked_reason = err_reason
                    continue
                checked_any = True
                all_issues.extend(
                    cls._collect_syntax_issues(
                        file_path=file_path,
                        source_bytes=body.encode('utf-8'),
                        parser=parser,
                        severity='error',
                        line_offset=line_offset,
                        limit=remaining,
                    )
                )

            if not checked_any and first_unchecked_reason:
                return {
                    'checked': False,
                    'language': first_unchecked_lang,
                    'issues': [],
                    'unchecked_reason': first_unchecked_reason,
                }
            return {
                'checked': checked_any,
                'language': scripts[0][0],
                'issues': all_issues,
                'unchecked_reason': None,
            }

        # Standard file extensions
        ext = ''
        if '.' in lower_path:
            ext = '.' + lower_path.rsplit('.', 1)[-1]
        lang_key = EXTENSION_TO_LANGUAGE.get(ext)
        if not lang_key:
            return {'checked': False, 'language': None, 'issues': [], 'unchecked_reason': None}

        parser, err_reason = cls._get_parser(lang_key)
        if parser is None:
            return {
                'checked': False,
                'language': lang_key,
                'issues': [],
                'unchecked_reason': err_reason,
            }

        severity = 'warning' if lang_key == 'css' else 'error'
        issues = cls._collect_syntax_issues(
            file_path=file_path,
            source_bytes=(content or '').encode('utf-8'),
            parser=parser,
            severity=severity,
            line_offset=0,
            limit=cls.MAX_ERRORS_PER_FILE,
        )
        return {
            'checked': True,
            'language': lang_key,
            'issues': issues,
            'unchecked_reason': None,
        }

    @classmethod
    def check_files(cls, files: Dict[str, str]) -> Dict[str, Any]:
        """
        Checks all supported files in `files`.
        Returns:
        {
            'issues': list[dict],
            'checked_files': list[str],
            'unchecked_files': list[str],
            'unchecked_languages': dict[str, str],
        }
        """
        issues: List[dict] = []
        checked_files: List[str] = []
        unchecked_files: List[str] = []
        unchecked_languages: Dict[str, str] = {}

        for path, content in files.items():
            res = cls.check_file(path, content)
            if res['checked']:
                checked_files.append(path)
                issues.extend(res['issues'])
            elif res['unchecked_reason'] and res['language']:
                unchecked_files.append(path)
                unchecked_languages[res['language']] = res['unchecked_reason']

        return {
            'issues': issues,
            'checked_files': sorted(checked_files),
            'unchecked_files': sorted(unchecked_files),
            'unchecked_languages': unchecked_languages,
        }
