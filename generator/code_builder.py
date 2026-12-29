import ast
import re
from llm_engine.router import LLMRouter
from llm_engine.prompt_templates import PromptTemplates

class CodeBuilder:
    @classmethod
    def _extract_dart_signatures(cls, content: str) -> list:
        lines = []
        # 1. Enums
        for m in re.finditer(r'enum\s+([A-Za-z0-9_]+)\s*\{([^}]+)\}', content):
            name = m.group(1)
            vals = [v.strip().split('(')[0].strip() for v in m.group(2).split(',') if v.strip()]
            lines.append(f'enum {name} {{ ' + ', '.join(vals) + ' }')

        # 2. Classes
        class_matches = list(re.finditer(r'class\s+([A-Za-z0-9_]+)(?:\s+extends\s+[A-Za-z0-9_]+)?(?:\s+implements\s+[A-Za-z0-9_,\s]+)?(?:\s+with\s+[A-Za-z0-9_,\s]+)?\s*\{', content))
        for i, cm in enumerate(class_matches):
            cname = cm.group(1)
            lines.append(f'class {cname}:')
            start = cm.end()
            end = class_matches[i+1].start() if i+1 < len(class_matches) else len(content)
            body = content[start:end]

            # Constructors
            for ctor_m in re.finditer(r'(?:const\s+)?(?:factory\s+)?\b' + cname + r'(?:\.[A-Za-z0-9_]+)?\s*\(([^)]*)\)', body):
                params = ctor_m.group(1).strip()
                lines.append(f'  Constructor: {cname}({params})')

            # Public methods
            for meth_m in re.finditer(r'^\s*([A-Za-z0-9_<>?,\s]+)\s+([a-zA-Z0-9_]+)\s*\(([^)]*)\)\s*(?:async\s*)?(?:\{|=>)', body, re.MULTILINE):
                ret_type, mname, params = meth_m.group(1).strip(), meth_m.group(2).strip(), meth_m.group(3).strip()
                if mname != cname and not mname.startswith('_'):
                    lines.append(f'  Method: {ret_type} {mname}({params})')

            # Public getters
            for get_m in re.finditer(r'^\s*([A-Za-z0-9_<>?,\s]+)\s+get\s+([a-zA-Z0-9_]+)', body, re.MULTILINE):
                lines.append(f'  Getter: {get_m.group(1).strip()} get {get_m.group(2).strip()}')

        return lines

    @classmethod
    def _extract_python_signatures(cls, content: str) -> list:
        lines = []
        try:
            tree = ast.parse(content)
            for node in tree.body:
                if isinstance(node, ast.ClassDef):
                    bases = [b.id if isinstance(b, ast.Name) else (b.attr if isinstance(b, ast.Attribute) else '') for b in node.bases]
                    base_str = f"({', '.join(b for b in bases if b)})" if any(bases) else ""
                    lines.append(f"class {node.name}{base_str}:")
                    for sub in node.body:
                        if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            args = [a.arg for a in sub.args.args if a.arg != 'self']
                            lines.append(f"  def {sub.name}({', '.join(args)}):")
                        elif isinstance(sub, ast.Assign):
                            for target in sub.targets:
                                if isinstance(target, ast.Name):
                                    val_str = ""
                                    if isinstance(sub.value, ast.Call):
                                        func_name = sub.value.func.attr if isinstance(sub.value.func, ast.Attribute) else ''
                                        val_str = f" = models.{func_name}(...)" if func_name else ""
                                    lines.append(f"  {target.id}{val_str}")
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    args = [a.arg for a in node.args.args]
                    lines.append(f"def {node.name}({', '.join(args)}):")
        except Exception:
            pass
        return lines

    @classmethod
    def _extract_java_signatures(cls, content: str) -> list:
        lines = []
        pkg = re.search(r'^\s*package\s+([\w.]+)\s*;', content, re.MULTILINE)
        if pkg:
            lines.append(f"package {pkg.group(1)};")
        for m in re.finditer(
            r'^\s*(?:public\s+)?(?:(?:abstract|final|static)\s+)*(class|interface|enum|record)\s+([A-Za-z0-9_]+)(?:[^{;]*)\{',
            content,
            re.MULTILINE,
        ):
            lines.append(f"{m.group(1)} {m.group(2)}")
        for m in re.finditer(
            r'^\s*public\s+(?:(?:static|final|synchronized|abstract|default)\s+)*(?:<[^>]+>\s+)?([A-Za-z0-9_<>\[\],.?]+)\s+([A-Za-z0-9_]+)\s*\(([^)]*)\)',
            content,
            re.MULTILINE,
        ):
            lines.append(f"  public {m.group(1)} {m.group(2)}({m.group(3).strip()})")
        return lines

    @classmethod
    def _extract_kotlin_signatures(cls, content: str) -> list:
        lines = []
        pkg = re.search(r'^\s*package\s+([\w.]+)', content, re.MULTILINE)
        if pkg:
            lines.append(f"package {pkg.group(1)}")
        for m in re.finditer(
            r'^\s*(?:(?:public|internal|open|abstract|data|sealed|enum|annotation|value)\s+)*(class|interface|object)\s+([A-Za-z0-9_]+)',
            content,
            re.MULTILINE,
        ):
            lines.append(f"{m.group(1)} {m.group(2)}")
        for line in content.splitlines():
            stripped = line.strip()
            if stripped.startswith(('private ', 'protected ')):
                continue
            m = re.match(
                r'^(?:(?:public|internal|open|override|suspend|inline|operator|infix)\s+)*fun\s+(?:<[^>]+>\s+)?((?:[A-Za-z0-9_<>?]+\.)?[A-Za-z0-9_]+)\s*\(([^)]*)\)(?:\s*:\s*([A-Za-z0-9_<>?.,\s]+?))?(?:\s*\{|\s*=|\s*$)',
                stripped,
            )
            if m:
                ret = f": {m.group(3).strip()}" if m.group(3) else ""
                lines.append(f"  fun {m.group(1)}({m.group(2).strip()}){ret}")
        return lines

    @classmethod
    def _extract_swift_signatures(cls, content: str) -> list:
        lines = []
        for line in content.splitlines():
            stripped = line.strip()
            if stripped.startswith(('private ', 'fileprivate ')):
                continue
            tm = re.match(
                r'^(?:(?:public|open|internal|final)\s+)*(class|struct|protocol|enum|actor)\s+([A-Za-z0-9_]+)',
                stripped,
            )
            if tm:
                lines.append(f"{tm.group(1)} {tm.group(2)}")
                continue
            fm = re.match(
                r'^(?:(?:public|open|internal|static|class|mutating|override)\s+)*func\s+([A-Za-z0-9_]+)\s*(?:<[^>]+>)?\s*\(([^)]*)\)(?:\s*(?:async\s*)?(?:throws\s*)?(?:->\s*([A-Za-z0-9_<>?\[\].,\s]+?))?)?(?:\s*\{|\s*$)',
                stripped,
            )
            if fm:
                ret = f" -> {fm.group(3).strip()}" if fm.group(3) else ""
                lines.append(f"  func {fm.group(1)}({fm.group(2).strip()}){ret}")
        return lines

    @classmethod
    def _extract_csharp_signatures(cls, content: str) -> list:
        lines = []
        ns = re.search(r'^\s*namespace\s+([\w.]+)', content, re.MULTILINE)
        if ns:
            lines.append(f"namespace {ns.group(1)}")
        for m in re.finditer(
            r'^\s*(?:public\s+)?(?:(?:static|abstract|sealed|partial)\s+)*(class|interface|struct|record|enum)\s+([A-Za-z0-9_]+)',
            content,
            re.MULTILINE,
        ):
            lines.append(f"{m.group(1)} {m.group(2)}")
        for m in re.finditer(
            r'^\s*public\s+(?:(?:static|virtual|override|abstract|async|sealed|new)\s+)*([A-Za-z0-9_<>\[\],.?]+)\s+([A-Za-z0-9_]+)\s*(?:<[^>]+>)?\s*\(([^)]*)\)',
            content,
            re.MULTILINE,
        ):
            lines.append(f"  public {m.group(1)} {m.group(2)}({m.group(3).strip()})")
        return lines

    @classmethod
    def _extract_php_signatures(cls, content: str) -> list:
        lines = []
        ns = re.search(r'^\s*namespace\s+([\w\\]+)\s*;', content, re.MULTILINE)
        if ns:
            lines.append(f"namespace {ns.group(1)};")
        for line in content.splitlines():
            stripped = line.strip()
            if stripped.startswith(('private ', 'protected ')):
                continue
            cm = re.match(
                r'^(?:(?:abstract|final|readonly)\s+)*(class|interface|trait|enum)\s+([A-Za-z0-9_]+)',
                stripped,
            )
            if cm:
                lines.append(f"{cm.group(1)} {cm.group(2)}")
                continue
            fm = re.match(
                r'^(?:public\s+)?(?:static\s+)?function\s+&?\s*([A-Za-z0-9_]+)\s*\(([^)]*)\)(?:\s*:\s*([?A-Za-z0-9_\\|]+))?',
                stripped,
            )
            if fm:
                ret = f": {fm.group(3)}" if fm.group(3) else ""
                lines.append(f"  function {fm.group(1)}({fm.group(2).strip()}){ret}")
        return lines

    @classmethod
    def _extract_ruby_signatures(cls, content: str) -> list:
        lines = []
        is_private = False
        for line in content.splitlines():
            stripped = line.strip()
            if stripped in ('private', 'protected'):
                is_private = True
                continue
            if stripped == 'public':
                is_private = False
                continue
            cm = re.match(r'^(class|module)\s+([A-Za-z0-9_:]+)(?:\s*<\s*([A-Za-z0-9_:]+))?', stripped)
            if cm:
                is_private = False
                base = f" < {cm.group(3)}" if cm.group(3) else ""
                lines.append(f"{cm.group(1)} {cm.group(2)}{base}")
                continue
            if not is_private:
                dm = re.match(r'^def\s+((?:self\.)?[A-Za-z0-9_]+[?!=]?)(?:\s*\(([^)]*)\))?', stripped)
                if dm:
                    params = f"({dm.group(2).strip()})" if dm.group(2) is not None else ""
                    lines.append(f"  def {dm.group(1)}{params}")
        return lines

    @classmethod
    def extract_signatures(cls, files_dict: dict) -> dict:
        """Extracts top signatures (classes, defs, exports, enums, constructors) from generated files for cross-file alignment."""
        sigs = {}
        for path, content in (files_dict or {}).items():
            if not content:
                continue

            lower_path = path.lower()
            if lower_path.endswith('.dart'):
                sig_lines = cls._extract_dart_signatures(content)
                sigs[path] = "\n".join(sig_lines[:30]) if sig_lines else content[:400]
            elif lower_path.endswith('.py'):
                sig_lines = cls._extract_python_signatures(content)
                sigs[path] = "\n".join(sig_lines[:30]) if sig_lines else content[:400]
            elif lower_path.endswith('.java'):
                sig_lines = cls._extract_java_signatures(content)
                sigs[path] = "\n".join(sig_lines[:30]) if sig_lines else content[:400]
            elif lower_path.endswith(('.kt', '.kts')):
                sig_lines = cls._extract_kotlin_signatures(content)
                sigs[path] = "\n".join(sig_lines[:30]) if sig_lines else content[:400]
            elif lower_path.endswith('.swift'):
                sig_lines = cls._extract_swift_signatures(content)
                sigs[path] = "\n".join(sig_lines[:30]) if sig_lines else content[:400]
            elif lower_path.endswith('.cs'):
                sig_lines = cls._extract_csharp_signatures(content)
                sigs[path] = "\n".join(sig_lines[:30]) if sig_lines else content[:400]
            elif lower_path.endswith('.php'):
                sig_lines = cls._extract_php_signatures(content)
                sigs[path] = "\n".join(sig_lines[:30]) if sig_lines else content[:400]
            elif lower_path.endswith('.rb'):
                sig_lines = cls._extract_ruby_signatures(content)
                sigs[path] = "\n".join(sig_lines[:30]) if sig_lines else content[:400]
            else:
                sig_lines = []
                for line in content.splitlines():
                    stripped = line.strip()
                    if (stripped.startswith(('class ', 'def ', 'function ', 'export ', 'void ', 'Future<', 'Widget ', 'enum ', 'type ', 'interface '))
                        or 'models.Model' in stripped or 'router.' in stripped or 'app.' in stripped):
                        sig_lines.append(stripped)
                sigs[path] = "\n".join(sig_lines[:25]) if sig_lines else content[:400]
        return sigs

    _EXT_TO_LANGS = {
        'py': {'py', 'python', 'python3'},
        'pyi': {'py', 'python', 'python3'},
        'js': {'js', 'javascript', 'node'},
        'mjs': {'js', 'javascript'},
        'cjs': {'js', 'javascript'},
        'jsx': {'jsx', 'javascript', 'js'},
        'ts': {'ts', 'typescript'},
        'tsx': {'tsx', 'typescript', 'ts'},
        'dart': {'dart', 'flutter'},
        'html': {'html', 'htm'},
        'htm': {'html', 'htm'},
        'css': {'css'},
        'scss': {'scss', 'sass', 'css'},
        'sass': {'sass', 'scss', 'css'},
        'json': {'json', 'jsonc'},
        'yaml': {'yaml', 'yml'},
        'yml': {'yaml', 'yml'},
        'sql': {'sql', 'sqlite', 'postgres', 'postgresql', 'mysql'},
        'sh': {'sh', 'bash', 'shell', 'zsh'},
        'bash': {'bash', 'sh', 'shell'},
        'bat': {'bat', 'batch', 'cmd'},
        'ps1': {'ps1', 'powershell'},
        'go': {'go', 'golang'},
        'rs': {'rs', 'rust'},
        'java': {'java'},
        'kt': {'kt', 'kotlin'},
        'kts': {'kts', 'kotlin'},
        'swift': {'swift'},
        'rb': {'rb', 'ruby'},
        'php': {'php'},
        'c': {'c'},
        'cpp': {'cpp', 'c++', 'cc', 'cxx'},
        'h': {'c', 'h', 'cpp'},
        'hpp': {'cpp', 'hpp', 'c++'},
        'cs': {'cs', 'csharp', 'c#'},
        'xml': {'xml'},
        'toml': {'toml'},
        'ini': {'ini', 'cfg'},
        'cfg': {'cfg', 'ini'},
        'gradle': {'gradle', 'groovy'},
        'dockerfile': {'dockerfile', 'docker'},
    }

    ALLOW_EMPTY_FILES = {'__init__.py', '.gitkeep', 'py.typed'}

    @classmethod
    def can_be_empty(cls, module_name: str) -> bool:
        basename = (module_name or '').rsplit('/', 1)[-1].lower()
        return basename in cls.ALLOW_EMPTY_FILES

    @classmethod
    def should_skip_ai_for_empty_file(cls, module_name: str, plan_data: dict = None) -> bool:
        """
        Returns True for files allowed to be empty (__init__.py, .gitkeep, py.typed)
        when the plan specifies no exports for that file.
        """
        if not cls.can_be_empty(module_name):
            return False
        if isinstance(plan_data, dict):
            for f in plan_data.get('files', []) or []:
                if isinstance(f, dict) and f.get('path') == module_name:
                    exports = f.get('exports')
                    if isinstance(exports, list) and len(exports) > 0:
                        return False
        return True

    @classmethod
    def _is_valid_python(cls, code: str) -> bool:
        try:
            ast.parse(code)
            return True
        except SyntaxError:
            return False

    @classmethod
    def _extract_code_from_response(cls, raw_code: str, module_name: str) -> str:
        """
        Extracts clean file content from an LLM response:
        - For .md files: never extract inner code blocks; only strip a fence wrapping the entire response.
        - For .py files: if the whole response already passes ast.parse, return it unchanged.
        - If the response starts with an unindented fence and its last line is a matching unindented
          closing fence, try the content between them first (for .py files, accept if ast.parse succeeds;
          for other files, accept if there are no unindented inner fences).
        - Otherwise, extract unindented fenced blocks and select only one (prefer language matching
          the file extension, otherwise the longest block).
        - If there are no fences, return the text unchanged.
        - For files allowed to be empty (__init__.py, .gitkeep, py.typed), return "" instead of raising.
        - For all other files, if the resulting content is empty, raise ValueError.
        """
        allow_empty = cls.can_be_empty(module_name)

        if raw_code is None or not raw_code.strip():
            if allow_empty:
                return ""
            raise ValueError(f"Generated code for '{module_name}' is empty.")

        # No fences at all -> return unchanged
        if "```" not in raw_code:
            return raw_code

        is_py = module_name.lower().endswith('.py')

        # For .py files, if the whole response already parses as valid Python, return it unchanged.
        if is_py and cls._is_valid_python(raw_code):
            return raw_code

        # Markdown files: never extract inner blocks; only remove an outer fence wrapping the whole response
        if module_name.lower().endswith('.md'):
            trimmed = raw_code.strip('\r\n')
            lines = trimmed.splitlines()
            if len(lines) >= 2:
                open_match = re.match(r'^(`{3,})([a-zA-Z0-9_+-]*)[ \t]*$', lines[0])
                if open_match and re.match(rf'^{re.escape(open_match.group(1))}[ \t]*$', lines[-1]):
                    fence = open_match.group(1)
                    lang = open_match.group(2).lower()
                    if lang in ('md', 'markdown', ''):
                        inner_lines = lines[1:-1]
                        if len(fence) > 3 or lang in ('md', 'markdown') or sum(1 for ln in inner_lines if ln.startswith('```')) % 2 == 0:
                            unwrapped = "\n".join(inner_lines).strip()
                            if not unwrapped:
                                raise ValueError(f"Generated code for '{module_name}' is empty.")
                            return unwrapped
            return raw_code

        # If the response starts with an unindented fence and ends with a matching unindented closing fence,
        # try the content between them first so fences inside docstrings/comments do not truncate the file.
        trimmed = raw_code.strip('\r\n')
        lines = trimmed.splitlines()
        if len(lines) >= 2:
            open_match = re.match(r'^(`{3,})([a-zA-Z0-9_+-]*)[ \t]*$', lines[0])
            if open_match and re.match(rf'^{re.escape(open_match.group(1))}[ \t]*$', lines[-1]):
                inner = "\n".join(lines[1:-1]).strip()
                if not inner:
                    if allow_empty:
                        return ""
                    raise ValueError(f"Generated code for '{module_name}' is empty.")
                if is_py:
                    if cls._is_valid_python(inner):
                        return inner
                elif not re.search(r'^`{3,}', inner, re.MULTILINE):
                    return inner

        # Non-markdown files: extract fenced blocks (matching only fences at start of line with no indentation)
        # and pick only ONE.
        blocks = [
            (m.group(1).lower().strip(), m.group(2).strip())
            for m in re.finditer(
                r'^`{3,}([a-zA-Z0-9_+-]*)[ \t]*\r?\n(.*?)^`{3,}[ \t]*(?:\r?\n|$)',
                raw_code,
                re.DOTALL | re.MULTILINE,
            )
        ]

        non_empty_blocks = [(lang, body) for lang, body in blocks if body]
        if non_empty_blocks:
            basename = module_name.rsplit('/', 1)[-1].lower()
            ext = basename.rsplit('.', 1)[-1] if '.' in basename else basename
            expected_langs = cls._EXT_TO_LANGS.get(ext, {ext})

            matching = [(lang, body) for lang, body in non_empty_blocks if lang in expected_langs]
            chosen = max(matching, key=lambda b: len(b[1]))[1] if matching else max(non_empty_blocks, key=lambda b: len(b[1]))[1]
            return chosen

        # Fences were present, but no complete non-empty block was found
        stripped_lines = raw_code.strip('\r\n').splitlines()
        if stripped_lines and stripped_lines[0].startswith("```"):
            stripped_lines = stripped_lines[1:]
        if stripped_lines and stripped_lines[-1].startswith("```"):
            stripped_lines = stripped_lines[:-1]
        fallback = "\n".join(stripped_lines).strip()
        if not fallback:
            if allow_empty:
                return ""
            raise ValueError(f"Generated code for '{module_name}' is empty.")
        return fallback

    @classmethod
    def generate_code_with_retries(
        cls,
        module_name: str,
        requirements_summary: str,
        modifications: str = "",
        tech_stack: str = None,
        all_files: list = None,
        existing_files: dict = None,
        provider_name: str = None,
        session=None,
        user=None,
        plan_data: dict = None,
        max_empty_retries: int = 2,
    ) -> tuple:
        """
        Generates code for a module with empty-file handling:
        - Files allowed to be empty (__init__.py, .gitkeep, py.typed) with no exports in
          plan_data are created directly as "" without calling the AI.
        - Other files that receive an empty reply are retried up to `max_empty_retries` times.
        - If still empty after retries, returns ("", True) so the caller can mark the file
          'has_issues' and continue generating the rest of the project.
        Returns (code_content: str, had_empty_issue: bool).
        """
        if cls.should_skip_ai_for_empty_file(module_name, plan_data=plan_data):
            return "", False

        curr_mods = modifications
        for attempt in range(max_empty_retries + 1):
            try:
                code = cls.generate_code_for_module(
                    module_name=module_name,
                    requirements_summary=requirements_summary,
                    modifications=curr_mods,
                    tech_stack=tech_stack,
                    all_files=all_files,
                    existing_files=existing_files,
                    provider_name=provider_name,
                    session=session,
                    user=user,
                )
                return code, False
            except ValueError as e:
                if "is empty" not in str(e):
                    raise
                if attempt < max_empty_retries:
                    retry_hint = (
                        f"Your previous reply for `{module_name}` was empty. "
                        "Provide the complete, non-empty source code for this file."
                    )
                    curr_mods = f"{modifications}\n{retry_hint}".strip() if modifications else retry_hint
                    continue
                return "", True
        return "", True

    @classmethod
    def generate_code_for_module(
        cls, 
        module_name: str, 
        requirements_summary: str, 
        modifications: str = "", 
        tech_stack: str = None,
        all_files: list = None,
        existing_files: dict = None,
        provider_name: str = None,
        session = None,
        user = None
    ) -> str:
        signatures = cls.extract_signatures(existing_files) if existing_files else None
        prompt = PromptTemplates.get_code_generation_prompt(
            requirements_summary=requirements_summary,
            module_name=module_name,
            tech_stack=tech_stack,
            all_files=all_files,
            existing_signatures=signatures
        )
        if module_name.endswith('.html'):
            prompt += (
                "\n\nCRITICAL REQUIREMENT FOR HTML:\n"
                "Return ONLY executable, clean HTML markup (starting with <!DOCTYPE html> or <html>). "
                "Do NOT return markdown tutorials, how-to-run instructions, or explanation steps."
            )
        if modifications:
            prompt += f"\n\nModifications requested by user: {modifications}"
            
        code = LLMRouter.generate(prompt=prompt, provider_name=provider_name, purpose='codegen', session=session, user=user)
        return cls._extract_code_from_response(code, module_name)
