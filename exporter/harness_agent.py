import json
import logging
import re
from llm_engine.router import LLMRouter
from generator.path_safety import PathSafetyManager
from generator.harmonizer import UniversalProjectHarmonizer

logger = logging.getLogger(__name__)

class AIHarnessPackager:
    """
    Universal AI Packager Agent:
    Uses the user's configured AI key to inspect any codebase (Python, JavaScript/TypeScript,
    Go, Rust, Java, Flutter, C++, etc.) and dynamically generate missing build manifests,
    environment configuration, and 1-click startup runners so the project runs turn-key in any IDE.
    """

    @classmethod
    def generate_harness(cls, session, existing_files: dict, project_name: str) -> dict:
        orig_existing = dict(existing_files)
        file_list = sorted(list(existing_files.keys()))
        display_title = project_name.replace('_', ' ')

        # Gather brief snippets to help the AI detect the language & framework
        file_snippets = []
        for path in file_list[:8]:
            snippet = existing_files[path][:350].strip()
            file_snippets.append(f"--- File: {path} ---\n{snippet}")
        snippets_text = "\n\n".join(file_snippets)

        # Retrieve requirements summary or concept from session messages
        summary = getattr(session, 'summary_text', '') or ""
        if not summary:
            for msg in reversed(list(session.messages.order_by('id'))):
                if "project concept" in msg.content.lower() or "requirements summary" in msg.content.lower():
                    summary = msg.content[:1200]
                    break

        prompt = (
            f"Project Name: {display_title}\n"
            f"Generated Codebase Files:\n" + "\n".join([f"- {p}" for p in file_list]) + "\n\n"
            f"Codebase Snippets:\n{snippets_text}\n\n"
            f"Project Specification Context:\n{summary}\n\n"
            "TASK:\n"
            "You are an autonomous DevOps & Build Engineer AI agent. "
            "Analyze the programming language, framework, and architecture used in this codebase (e.g. Node.js/TypeScript, Python, Go, Rust, Java, Flutter, C++, Ruby, etc.).\n"
            "Generate ALL missing setup, dependency manifests, and 1-click runner scripts so that ANY developer can extract this ZIP and run it in any IDE (VS Code, PyCharm, Cursor, etc.) or terminal with ZERO manual configuration.\n\n"
            "MANDATORY OUTPUT FILES (only generate if not already present in the codebase):\n"
            "1. Dependency/Package Manifest (e.g. package.json, requirements.txt, go.mod, Cargo.toml, pom.xml, etc.).\n"
            "2. One-click runner script for Unix/macOS: `run.sh` (complete executable script that installs dependencies, sets up virtualenv/tools if needed, and starts the development server or runs the app).\n"
            "3. One-click runner script for Windows: `run.bat` (batch script doing the equivalent).\n"
            "4. `.gitignore` appropriate for this language.\n"
            "5. Turnkey `README.md` with: project overview, 1-click start command, and step-by-step IDE instructions.\n"
            "6. Any missing core entry points or configuration files necessary for this codebase to compile or run.\n\n"
            "RESPONSE FORMAT:\n"
            "Return ONLY a valid JSON object matching this schema:\n"
            "{\n"
            "  \"detected_language\": \"python|javascript|typescript|go|rust|java|other\",\n"
            "  \"files\": [\n"
            "    {\"path\": \"run.sh\", \"content\": \"...\"},\n"
            "    {\"path\": \"requirements.txt\", \"content\": \"...\"}\n"
            "  ]\n"
            "}\n"
            "Do NOT include conversational text outside the JSON."
        )

        system_prompt = (
            "You are an autonomous DevOps & Build Engineer AI agent. "
            "Generate complete, working project build files, manifests, and startup scripts in JSON format."
        )

        new_files = {}

        try:
            raw_response = LLMRouter.generate(
                prompt=prompt,
                system_prompt=system_prompt,
                purpose='harness_generation',
                session=session,
                user=getattr(session, 'user', None)
            )
            parsed = cls._parse_json_response(raw_response)
            if parsed and isinstance(parsed.get('files'), list):
                for f in parsed['files']:
                    path = f.get('path', '').strip()
                    content = f.get('content', '')
                    if path and path not in existing_files:
                        try:
                            safe_path = PathSafetyManager.validate_path(path)
                            new_files[safe_path] = content
                        except Exception:
                            pass
        except Exception as e:
            logger.warning(f"AI Harness Agent invocation warning: {e}")

        # Retrieve latest honest verification summary from session jobs if available
        verification_summary = None
        has_errors = False
        if session is not None and hasattr(session, 'jobs'):
            try:
                latest_job = session.jobs.filter(status='succeeded').order_by('-created_at').first()
                if latest_job and latest_job.result_summary and 'Checked with a compiler/analyzer' in latest_job.result_summary:
                    verification_summary = latest_job.result_summary
                has_errors = getattr(session, 'status', '') == 'needs_attention'
            except Exception:
                pass

        # Detect subprojects and stack from actual project files before applying fallbacks
        subprojects = cls._detect_subprojects(existing_files)
        detected_stack = 'subprojects' if subprojects else cls.detect_stack(existing_files)

        # Strip mismatched AI-generated manifests/runners before fallback generation
        if detected_stack == 'static_html':
            new_files.pop("requirements.txt", None)
            new_files.pop("package.json", None)
            if "run.sh" in new_files and ("manage.py" in new_files["run.sh"] or "pip install" in new_files["run.sh"]):
                new_files.pop("run.sh", None)
                new_files.pop("run.bat", None)
                new_files.pop("README.md", None)
        elif subprojects:
            has_root_py = any('/' not in p and p.endswith('.py') for p in existing_files)
            if not has_root_py:
                new_files.pop("requirements.txt", None)
            if any(p.endswith('/package.json') for p in existing_files):
                new_files.pop("package.json", None)
            if any(p.endswith('/pubspec.yaml') for p in existing_files):
                new_files.pop("pubspec.yaml", None)
            # If AI runner omits any detected subfolder, regenerate accurate multi-part runners
            sub_dirs = [s['dir'] for s in subprojects if s['dir'] != '.']
            if "run.sh" in new_files and any(d not in new_files["run.sh"] for d in sub_dirs):
                new_files.pop("run.sh", None)
                new_files.pop("run.bat", None)
                new_files.pop("README.md", None)
            # Also validate Django migration commands for every Django part in AI-written scripts
            for svc in subprojects:
                if svc['stack'] == 'django':
                    part_apps = cls._find_django_app_labels(svc['files'])
                    if "run.sh" in new_files and not cls._django_script_has_valid_migrations(new_files["run.sh"], part_apps):
                        new_files.pop("run.sh", None)
                        new_files.pop("README.md", None)
                    if "run.bat" in new_files and not cls._django_script_has_valid_migrations(new_files["run.bat"], part_apps):
                        new_files.pop("run.bat", None)
        elif detected_stack == 'django':
            django_apps = cls._find_django_app_labels(existing_files)
            if "run.sh" in new_files and not cls._django_script_has_valid_migrations(new_files["run.sh"], django_apps):
                new_files.pop("run.sh", None)
            if "run.bat" in new_files and not cls._django_script_has_valid_migrations(new_files["run.bat"], django_apps):
                new_files.pop("run.bat", None)
        elif detected_stack != 'django' and "run.sh" in new_files and "manage.py" in new_files["run.sh"] and "manage.py" not in existing_files:
            new_files.pop("run.sh", None)
            new_files.pop("run.bat", None)
            new_files.pop("README.md", None)

        # Ensure fallback coverage if AI was unavailable or omitted essential runner files
        cls._apply_fallback_harness(
            existing_files,
            new_files,
            project_name,
            verification_summary=verification_summary,
            has_errors=has_errors,
        )

        # Sanity check: Ensure manifests match the actual languages present
        has_root_py_files = any('/' not in p and p.endswith('.py') for p in existing_files)
        has_any_py_files = any(p.endswith('.py') for p in existing_files)
        if (not has_any_py_files or (subprojects and not has_root_py_files)) and "requirements.txt" in new_files:
            del new_files["requirements.txt"]

        has_js_files = any(p.endswith(('.js', '.jsx', '.ts', '.tsx')) for p in existing_files)
        if (not has_js_files or detected_stack == 'static_html' or any(p.endswith('/package.json') for p in existing_files)) and "package.json" in new_files:
            del new_files["package.json"]

        has_dart_files = any(p.endswith('.dart') for p in existing_files) or "pubspec.yaml" in existing_files
        if has_dart_files and not subprojects:
            if "requirements.txt" in new_files:
                del new_files["requirements.txt"]

            asset_sh_snippet = (
                "# Ensure all declared asset directories exist so Flutter does not halt\n"
                "if [ -f \"pubspec.yaml\" ]; then\n"
                "    grep -E '^\\s*-\\s*assets/' pubspec.yaml 2>/dev/null | sed -e 's/^[ \\t]*-[ \\t]*//' | while read -r asset_dir; do\n"
                "        if [ -n \"$asset_dir\" ]; then\n"
                "            clean_dir=\"${asset_dir%/}\"\n"
                "            mkdir -p \"$clean_dir\" 2>/dev/null || true\n"
                "            touch \"$clean_dir/.gitkeep\" 2>/dev/null || true\n"
                "        fi\n"
                "    done\n"
                "fi\n"
            )

            # If runner contains python commands for a dart project or missing asset guard, patch with flutter runner
            if "run.sh" in new_files:
                run_content = new_files["run.sh"]
                if "python" in run_content or "pip" in run_content or r"grep -E '^\s*-\s*assets/' pubspec.yaml" not in run_content:
                    new_files["run.sh"] = (
                        "#!/usr/bin/env bash\n"
                        "set -e\n"
                        f"echo 'Starting Flutter Project: {display_title}...'\n"
                        "if ! command -v flutter >/dev/null 2>&1; then\n"
                        "    for cand in \"$HOME/flutter/bin\" \"$HOME/development/flutter/bin\" \"$HOME/.flutter/bin\" \"/snap/bin\" \"/opt/flutter/bin\"; do\n"
                        "        if [ -x \"$cand/flutter\" ]; then\n"
                        "            export PATH=\"$cand:$PATH\"\n"
                        "            break\n"
                        "        fi\n"
                        "    done\n"
                        "fi\n"
                        "if ! command -v flutter >/dev/null 2>&1; then\n"
                        "    echo '[ERROR] Flutter SDK not found in PATH.'\n"
                        "    echo 'If installed, add it to your PATH: export PATH=\"$HOME/flutter/bin:$PATH\"'\n"
                        "    echo '   Or install from https://flutter.dev/docs/get-started/install'\n"
                        "    exit 1\n"
                        "fi\n"
                        "echo 'Fetching Flutter dependencies...'\n"
                        f"{asset_sh_snippet}"
                        "if [ ! -d \"web\" ] && [ ! -d \"linux\" ] && [ ! -d \"android\" ] && [ ! -d \"windows\" ] && [ ! -d \"macos\" ]; then\n"
                        "    echo 'Generating native platform targets (web, desktop, mobile)...'\n"
                        "    flutter create . --suppress-analytics\n"
                        "    if [ -f \"test/widget_test.dart\" ] && grep -q \"MyApp\" test/widget_test.dart 2>/dev/null; then\n"
                        "        rm -f test/widget_test.dart\n"
                        "    fi\n"
                        f"{asset_sh_snippet}"
                        "fi\n"
                        "flutter pub get\n"
                        "# Select optimal target: prefer native desktop if available, otherwise chrome/web\n"
                        "TARGET_DEV=\"\"\n"
                        "if flutter devices 2>/dev/null | grep -qi \"linux.*desktop\"; then\n"
                        "    TARGET_DEV=\"-d linux\"\n"
                        "elif flutter devices 2>/dev/null | grep -qi \"windows.*desktop\"; then\n"
                        "    TARGET_DEV=\"-d windows\"\n"
                        "elif flutter devices 2>/dev/null | grep -qi \"macos.*desktop\"; then\n"
                        "    TARGET_DEV=\"-d macos\"\n"
                        "elif flutter devices 2>/dev/null | grep -qi \"chrome.*web\"; then\n"
                        "    TARGET_DEV=\"-d chrome\"\n"
                        "fi\n"
                        "if [ -n \"$TARGET_DEV\" ]; then\n"
                        "    echo \"Launching Flutter App ($TARGET_DEV)...\"\n"
                        "    flutter run $TARGET_DEV || flutter run\n"
                        "else\n"
                        "    echo 'Launching Flutter App...'\n"
                        "    flutter run\n"
                        "fi\n"
                    )

            if "run.bat" in new_files:
                run_bat_content = new_files["run.bat"]
                if "python" in run_bat_content or "pip" in run_bat_content or "mkdir assets" not in run_bat_content:
                    new_files["run.bat"] = (
                        "@echo off\n"
                        f"echo Starting Flutter Project: {display_title}...\n"
                        "where flutter >nul 2>nul\n"
                        "if %errorlevel% neq 0 (\n"
                        "    if exist \"%USERPROFILE%\\flutter\\bin\\flutter.bat\" set \"PATH=%USERPROFILE%\\flutter\\bin;%PATH%\"\n"
                        "    if exist \"C:\\src\\flutter\\bin\\flutter.bat\" set \"PATH=C:\\src\\flutter\\bin;%PATH%\"\n"
                        "    if exist \"C:\\flutter\\bin\\flutter.bat\" set \"PATH=C:\\flutter\\bin;%PATH%\"\n"
                        ")\n"
                        "where flutter >nul 2>nul\n"
                        "if %errorlevel% neq 0 (\n"
                        "    echo [ERROR] Flutter SDK not found in PATH. Install from https://flutter.dev\n"
                        "    pause\n"
                        "    exit /b 1\n"
                        ")\n"
                        "if exist pubspec.yaml (\n"
                        "    if not exist assets\\images mkdir assets\\images 2>nul\n"
                        "    if not exist assets\\sounds mkdir assets\\sounds 2>nul\n"
                        "    if not exist assets mkdir assets 2>nul\n"
                        ")\n"
                        "echo Fetching Flutter dependencies...\n"
                        "if not exist \"web\" if not exist \"windows\" if not exist \"android\" (\n"
                        "    echo Generating native platform targets...\n"
                        "    call flutter create . --suppress-analytics\n"
                        "    if exist test\\widget_test.dart findstr /m \"MyApp\" test\\widget_test.dart >nul 2>nul && del /f /q test\\widget_test.dart >nul 2>nul\n"
                        ")\n"
                        "call flutter pub get\n"
                        "echo Launching Flutter App...\n"
                        "call flutter devices 2>nul | findstr /i \"windows.*desktop\" >nul 2>nul\n"
                        "if %errorlevel% equ 0 (\n"
                        "    call flutter run -d windows\n"
                        ") else (\n"
                        "    call flutter run -d chrome || call flutter run\n"
                        ")\n"
                        "pause\n"
                    )

            # Guarantee placeholder files for any declared assets in pubspec.yaml
            pubspec_content = existing_files.get("pubspec.yaml", "") or new_files.get("pubspec.yaml", "")
            if pubspec_content:
                for line in pubspec_content.splitlines():
                    m = re.match(r'^\s*-\s*(assets/[a-zA-Z0-9_\-\./]+)', line)
                    if m:
                        asset_path = m.group(1).rstrip('/')
                        gitkeep_path = f"{asset_path}/.gitkeep"
                        if not any(f.startswith(asset_path + "/") for f in orig_existing.keys()):
                            new_files[gitkeep_path] = ""

        combined = {**existing_files, **new_files}
        UniversalProjectHarmonizer.harmonize(combined, project_name)
        for k, v in combined.items():
            if k not in existing_files:
                new_files[k] = v
            elif k in ('pubspec.yaml', 'requirements.txt', 'package.json') and v != existing_files[k]:
                new_files[k] = v

        logger.info("[HARNESS PACKAGER] Generated %d runner/manifest files for '%s': %s", len(new_files), project_name, list(new_files.keys()))
        return new_files


    @classmethod
    def _parse_json_response(cls, text: str) -> dict:
        text = text.strip()
        if "```" in text:
            matches = re.findall(r'```(?:json)?\s*([\s\S]*?)\s*```', text)
            if matches:
                text = matches[0].strip()
        try:
            return json.loads(text)
        except Exception:
            start = text.find('{')
            end = text.rfind('}')
            if start != -1 and end != -1:
                try:
                    return json.loads(text[start:end+1])
                except Exception:
                    pass
        return {}

    @classmethod
    def detect_stack(cls, files: dict) -> str:
        """
        Detects the primary framework/language stack from project files.
        Specific frameworks are checked before generic languages so e.g. a Laravel
        project containing JS assets is detected as 'laravel', not 'node'.
        """
        paths = list(files.keys())
        lower_paths = {p.lower() for p in paths}
        basenames = {p.rsplit('/', 1)[-1].lower() for p in paths}

        def _content_contains(path_match_fn, needle: str) -> bool:
            for p, c in files.items():
                if path_match_fn(p) and needle in (c or ''):
                    return True
            return False

        # 1. Flutter / Dart
        if 'pubspec.yaml' in lower_paths or any(p.endswith('.dart') for p in lower_paths):
            return 'flutter'

        # 2. Laravel (before PHP and Node)
        if (
            'artisan' in basenames
            or any(p.endswith('.blade.php') for p in lower_paths)
            or _content_contains(lambda p: p.lower().endswith('composer.json'), 'laravel/framework')
            or ('routes/web.php' in lower_paths or 'routes/api.php' in lower_paths)
        ):
            return 'laravel'

        # 3. Ruby on Rails (before Ruby and Node)
        if (
            'bin/rails' in lower_paths
            or _content_contains(lambda p: p.rsplit('/', 1)[-1].lower() == 'gemfile', 'rails')
            or ('config/routes.rb' in lower_paths and any(p.startswith('app/controllers/') for p in lower_paths))
        ):
            return 'rails'

        # 4. Django (before generic Python and Node)
        if (
            'manage.py' in basenames
            or (
                any(p.endswith('settings.py') for p in lower_paths)
                and any(p.endswith('urls.py') for p in lower_paths)
            )
            or _content_contains(lambda p: p.lower().endswith('.py'), 'from django')
            or _content_contains(lambda p: p.lower().endswith('.py'), 'import django')
        ):
            return 'django'

        # 5. Android Kotlin (before generic Spring/Java/Gradle)
        has_android_manifest = any(p.endswith('androidmanifest.xml') for p in lower_paths)
        has_android_gradle = _content_contains(
            lambda p: p.lower().endswith(('build.gradle', 'build.gradle.kts')),
            'com.android.application',
        )
        if has_android_manifest or has_android_gradle:
            return 'android_kotlin'

        # 6. iOS Swift
        if (
            any(p.endswith('.swift') for p in lower_paths)
            or any(p.endswith('.pbxproj') for p in lower_paths)
            or (
                'project.yml' in lower_paths
                and _content_contains(lambda p: p.lower() == 'project.yml', 'iOS')
            )
        ):
            return 'ios_swift'

        # 7. .NET / C#
        if any(p.endswith(('.csproj', '.sln', '.cs')) for p in lower_paths):
            return 'dotnet'

        # 8. Spring / Java / Gradle / Maven
        if (
            'pom.xml' in basenames
            or any(p.endswith(('build.gradle', 'build.gradle.kts')) for p in lower_paths)
            or any(p.endswith('.java') for p in lower_paths)
        ):
            return 'spring_java'

        # 9. Plain PHP
        if 'composer.json' in basenames or any(p.endswith('.php') for p in lower_paths):
            return 'php'

        # 10. Plain Ruby
        if 'gemfile' in basenames or any(p.endswith('.rb') for p in lower_paths):
            return 'ruby'

        # 11. Go
        if 'go.mod' in basenames or any(p.endswith('.go') for p in lower_paths):
            return 'go'

        # 12. Rust
        if 'cargo.toml' in basenames or any(p.endswith('.rs') for p in lower_paths):
            return 'rust'

        # 13. C / C++
        if any(p.endswith(('.c', '.cpp', '.cc', '.cxx', '.h', '.hpp', '.hxx')) for p in lower_paths):
            return 'c_cpp'

        # 14. Python (Flask / FastAPI / plain Python)
        if any(p.endswith('.py') for p in lower_paths):
            return 'python'

        # 15. Plain Static HTML (index.html + browser .js with no package.json, no server code, no JSX/TS/Vue/Svelte)
        if UniversalProjectHarmonizer._is_static_html_only_js(files):
            return 'static_html'

        # 16. Node.js / JS / TS / React / Vue / Svelte
        if (
            'package.json' in basenames
            or any(p.endswith(('.js', '.jsx', '.ts', '.tsx', '.mjs', '.cjs', '.vue', '.svelte')) for p in lower_paths)
        ):
            return 'node'

        # 17. Static HTML (HTML without JS)
        if any(p.endswith(('.html', '.htm')) for p in lower_paths):
            return 'static_html'

        return 'unknown'

    @classmethod
    def _find_python_entry(cls, all_files: dict, port: int = 8000):
        """Returns (run_cmd_unix, run_cmd_win, entry_description) for a non-Django Python project."""
        py_files = sorted(p for p in all_files if p.endswith('.py'))

        # Check FastAPI first
        for p in py_files:
            content = all_files.get(p, '') or ''
            if 'FastAPI(' in content:
                mod = p[:-3].replace('/', '.')
                cmd = f"uvicorn {mod}:app --reload --host 127.0.0.1 --port {port}"
                return cmd, cmd, p

        # Prefer root entry files (e.g. run.py + shop/app.py -> run.py)
        root_preferred = ('run.py', 'app.py', 'main.py', 'server.py', 'wsgi.py', 'index.py', 'cli.py')
        has_flask = any('Flask(' in (all_files.get(p, '') or '') for p in py_files)
        if has_flask:
            for cand in ('run.py', 'app.py', 'main.py', 'server.py', 'wsgi.py'):
                if cand in all_files:
                    return f"python {cand}", f"python {cand}", cand
            for p in py_files:
                if 'Flask(' in (all_files.get(p, '') or ''):
                    return f"python {p}", f"python {p}", p

        for cand in ('app.py', 'main.py', 'server.py', 'run.py', 'index.py', 'cli.py'):
            if cand in all_files:
                return f"python {cand}", f"python {cand}", cand
        for cand in root_preferred:
            for p in py_files:
                if p.endswith('/' + cand):
                    return f"python {p}", f"python {p}", p

        entry = py_files[0] if py_files else 'main.py'
        return f"python {entry}", f"python {entry}", entry

    @classmethod
    def _find_node_script(cls, all_files: dict, prefix: str = '') -> str:
        """Returns 'npm start' if scripts.start exists, otherwise 'npm run dev' if scripts.dev exists."""
        pkg_path = f"{prefix.rstrip('/')}/package.json" if prefix else 'package.json'
        pkg_raw = all_files.get(pkg_path, '')
        if pkg_raw:
            try:
                pkg = json.loads(pkg_raw)
                scripts = pkg.get('scripts', {}) if isinstance(pkg, dict) else {}
                if isinstance(scripts, dict):
                    if 'start' in scripts:
                        return 'npm start'
                    if 'dev' in scripts:
                        return 'npm run dev'
            except Exception:
                pass
        return 'npm start'

    @classmethod
    def _find_cmake_target(cls, all_files: dict) -> str:
        cmake_raw = all_files.get('CMakeLists.txt', '')
        if cmake_raw:
            m = re.search(r'add_executable\s*\(\s*([A-Za-z0-9_\-]+)', cmake_raw)
            if m:
                return m.group(1)
        return 'app'

    _INTERNAL_FRAMEWORK_DIRS = {
        'lib', 'src', 'test', 'tests', 'assets', 'static', 'templates', 'public',
        'routes', 'database', 'resources', 'config', 'controllers', 'models', 'views',
        'handlers', 'include', 'js', 'css', 'images', 'fonts', 'migrations', 'db',
        'bin', 'cmd', 'pkg', 'internal', 'sources', 'styles', 'scripts', 'utils',
    }

    _SUBPROJECT_MANIFESTS = {
        'package.json', 'pubspec.yaml', 'manage.py', 'composer.json', 'gemfile',
        'pom.xml', 'build.gradle', 'build.gradle.kts', 'go.mod', 'cargo.toml',
        'requirements.txt',
    }

    _ENTRY_ONLY_ALLOWED_DIRS = {'backend', 'frontend', 'mobile', 'client', 'server', 'api'}

    _SUBPROJECT_ENTRIES = {
        'main.py', 'app.py', 'server.py', 'index.js', 'server.js', 'index.html', 'main.go',
    }

    _FRONTEND_OR_MOBILE_STACKS = {'flutter', 'android_kotlin', 'ios_swift', 'static_html'}
    _FRONTEND_DIR_HINTS = {'frontend', 'client', 'web', 'ui', 'mobile', 'app_ui'}
    _BACKEND_DIR_HINTS = {'backend', 'server', 'api', 'service', 'services', 'worker'}

    _DEFAULT_STACK_PORTS = {
        'django': 8000,
        'laravel': 8000,
        'php': 8000,
        'static_html': 8000,
        'python': 8000,
        'spring_java': 8080,
        'go': 8080,
        'rust': 8080,
        'rails': 3000,
        'dotnet': 5000,
        'node': 3000,
    }

    _NO_PORT_STACKS = {'flutter', 'android_kotlin', 'ios_swift', 'c_cpp'}

    @classmethod
    def _classify_part_role(cls, part_dir: str, stack: str, part_files: dict) -> str:
        """Returns 'backend' (start first in background) or 'frontend' (start last in foreground)."""
        d_lower = (part_dir or '').lower()
        if stack in cls._FRONTEND_OR_MOBILE_STACKS:
            return 'frontend'
        if d_lower in cls._FRONTEND_DIR_HINTS:
            return 'frontend'
        if d_lower in cls._BACKEND_DIR_HINTS:
            return 'backend'
        if stack == 'node':
            pkg_raw = (part_files.get('package.json') or '').lower()
            if any(k in pkg_raw for k in ('vite', 'react', 'vue', 'svelte', 'next', 'nuxt', 'angular')):
                return 'frontend'
            if any(p.lower().endswith(('.jsx', '.tsx', '.vue', '.svelte')) for p in part_files):
                return 'frontend'
            return 'backend'
        return 'backend'

    @classmethod
    def _preferred_port(cls, stack: str, part_files: dict, role: str) -> int:
        if stack in cls._NO_PORT_STACKS:
            return None
        if stack == 'node':
            pkg_raw = (part_files.get('package.json') or '').lower()
            if 'vite' in pkg_raw:
                return 5173
            return 3000 if role == 'frontend' else 4000
        if stack == 'python':
            if any('Flask(' in (c or '') for p, c in part_files.items() if p.endswith('.py')):
                return 5000
            return 8000
        return cls._DEFAULT_STACK_PORTS.get(stack, 8000)

    @classmethod
    def _root_uses_entry_subfolder(cls, root_top_names: set, sub_top_names: set, sub_stack: str) -> bool:
        """
        Returns True if the main folder is already a project that uses an entry-only
        subfolder (e.g. root package.json + server/index.js, root go.mod + server/main.go,
        root requirements.txt/run.py/main.py + server/main.py, root index.html + client/index.html).
        """
        if not root_top_names:
            return False
        if sub_stack == 'node' and 'package.json' in root_top_names:
            return True
        if sub_stack == 'go' and ('go.mod' in root_top_names or 'main.go' in root_top_names):
            return True
        if sub_stack in ('python', 'django') and bool(
            root_top_names & {'requirements.txt', 'manage.py', 'run.py', 'main.py', 'app.py', 'pyproject.toml', 'setup.py'}
        ):
            return True
        if sub_stack == 'static_html' and ('index.html' in root_top_names or 'index.htm' in root_top_names):
            return True
        return False

    @classmethod
    def _detect_subprojects(cls, all_files: dict) -> list:
        """
        Detects multi-part projects while never splitting single projects.
        1. A subfolder is a separate part if it has its own manifest:
           package.json, pubspec.yaml, manage.py, composer.json, Gemfile, pom.xml,
           build.gradle(.kts), go.mod, Cargo.toml, *.csproj, or requirements.txt.
        2. An entry file alone (main.py, app.py, index.js, server.js, index.html, main.go)
           counts ONLY if the folder is named backend, frontend, mobile, client, server,
           or api AND the main folder is not already a project that uses it.
        3. Assigns each part a unique port and orders backends first, frontend/mobile last.
        """
        harness_names = {'run.sh', 'run.bat', 'readme.md', '.gitignore'}
        project_files = {
            p: c for p, c in (all_files or {}).items()
            if p.lower() not in harness_names
        }
        if not project_files:
            return []

        dir_files = {}
        for path, content in project_files.items():
            if '/' in path:
                top_dir, rel = path.split('/', 1)
                dir_files.setdefault(top_dir, {})[rel] = content

        root_top_names = {p.lower() for p in project_files if '/' not in p}
        root_has_laravel_or_rails_or_android = bool(
            root_top_names & {'composer.json', 'gemfile', 'settings.gradle.kts', 'settings.gradle', 'build.gradle.kts', 'build.gradle'}
        )

        # 1. Identify standalone subfolder projects
        subproject_dirs = set()
        parts = []
        for top_dir in sorted(dir_files.keys()):
            d_lower = top_dir.lower()
            if d_lower in cls._INTERNAL_FRAMEWORK_DIRS:
                continue
            if d_lower == 'app':
                if root_has_laravel_or_rails_or_android:
                    continue
                if any(
                    'com.android.application' in (c or '')
                    for p, c in dir_files[top_dir].items()
                    if p.lower().endswith(('build.gradle', 'build.gradle.kts'))
                ):
                    continue

            sub = dir_files[top_dir]
            sub_top_names = {p.lower() for p in sub if '/' not in p}
            has_manifest = bool(sub_top_names & cls._SUBPROJECT_MANIFESTS) or any(
                p.lower().endswith('.csproj') for p in sub_top_names
            )

            sub_stack = cls.detect_stack(sub)
            if sub_stack == 'unknown':
                continue

            if not has_manifest:
                # Entry-file-only subfolder counts ONLY for recognized service dir names
                # AND when the main folder is not already a project using it.
                if d_lower not in cls._ENTRY_ONLY_ALLOWED_DIRS:
                    continue
                if not bool(sub_top_names & cls._SUBPROJECT_ENTRIES):
                    continue
                if cls._root_uses_entry_subfolder(root_top_names, sub_top_names, sub_stack):
                    continue

            subproject_dirs.add(top_dir)
            role = cls._classify_part_role(top_dir, sub_stack, sub)
            parts.append({'dir': top_dir, 'stack': sub_stack, 'files': sub, 'role': role})

        if not parts:
            return []

        # 2. Check if the root folder itself ALSO contains a standalone part
        remaining_root_files = {
            p: c for p, c in project_files.items()
            if not ('/' in p and p.split('/', 1)[0] in subproject_dirs)
        }
        if remaining_root_files:
            root_stack = cls.detect_stack(remaining_root_files)
            if root_stack != 'unknown':
                role = cls._classify_part_role('.', root_stack, remaining_root_files)
                parts.append({'dir': '.', 'stack': root_stack, 'files': remaining_root_files, 'role': role})

        if not (len(parts) >= 2 or (len(parts) == 1 and parts[0]['dir'] != '.')):
            return []

        # Sort: backends first (background), frontend/mobile last (foreground)
        parts.sort(key=lambda p: (0 if p['role'] == 'backend' else 1, '' if p['dir'] == '.' else p['dir']))

        # Assign unique non-colliding ports and display addresses
        used_ports = set()
        for part in parts:
            pref = cls._preferred_port(part['stack'], part['files'], part['role'])
            if pref is not None:
                port = pref
                while port in used_ports:
                    port += 1
                used_ports.add(port)
                part['port'] = port
                part['address'] = f"http://127.0.0.1:{port}"
            else:
                part['port'] = None
                part['address'] = f"{part['stack']} app"
            part['manual'] = cls._build_manual_command(part['files'], part['stack'], port=part['port'])

        return parts

    _DJANGO_MODEL_BASES = {
        'Model', 'models.Model', 'AbstractUser', 'AbstractBaseUser', 'AbstractBaseSession',
    }

    @classmethod
    def _ast_base_name(cls, node) -> str:
        import ast as _ast
        if isinstance(node, _ast.Name):
            return node.id
        if isinstance(node, _ast.Attribute):
            parent = cls._ast_base_name(node.value)
            return f"{parent}.{node.attr}" if parent else node.attr
        return ""

    @classmethod
    def _find_django_model_app_dirs(cls, all_files: dict) -> dict:
        """
        Finds every folder containing real Django model classes (inheriting from
        models.Model directly, through another project class, or through a Django
        model base such as AbstractUser / AbstractBaseUser).
        Returns dict: {app_dir: {'label': str, 'dotted': str, 'config_class': str|None, 'model_file': str}}.
        """
        import ast as _ast

        # 1. Build project-wide class inheritance map across all .py files
        class_bases = {}
        ast_by_path = {}
        for path, content in (all_files or {}).items():
            if not path.endswith('.py') or not content:
                continue
            try:
                tree = _ast.parse(content)
            except SyntaxError:
                continue
            ast_by_path[path] = tree
            for node in _ast.walk(tree):
                if isinstance(node, _ast.ClassDef):
                    bases = {cls._ast_base_name(b) for b in node.bases if cls._ast_base_name(b)}
                    class_bases.setdefault(node.name, set()).update(bases)

        def _is_django_model_base(base_name: str, visited=None) -> bool:
            if not base_name:
                return False
            short = base_name.rsplit('.', 1)[-1]
            if base_name in cls._DJANGO_MODEL_BASES or short in cls._DJANGO_MODEL_BASES:
                return True
            if visited is None:
                visited = set()
            if short in visited:
                return False
            visited.add(short)
            for parent_base in class_bases.get(short, ()):
                if _is_django_model_base(parent_base, visited):
                    return True
            return False

        # 2. Group candidate model files by app directory
        app_model_files = {}
        for path in sorted((all_files or {}).keys()):
            norm = path.replace('\\', '/').lstrip('./')
            parts = norm.split('/')
            if len(parts) >= 2 and parts[-1] == 'models.py':
                app_dir = '/'.join(parts[:-1])
                app_model_files.setdefault(app_dir, []).append(path)
            elif len(parts) >= 3 and parts[-2] == 'models' and parts[-1].endswith('.py'):
                app_dir = '/'.join(parts[:-2])
                app_model_files.setdefault(app_dir, []).append(path)

        result = {}
        for app_dir, mfiles in sorted(app_model_files.items()):
            has_real_model = False
            for mf in mfiles:
                tree = ast_by_path.get(mf)
                if not tree:
                    continue
                for node in tree.body:
                    if isinstance(node, _ast.ClassDef):
                        if any(_is_django_model_base(cls._ast_base_name(b)) for b in node.bases):
                            has_real_model = True
                            break
                if has_real_model:
                    break
            if not has_real_model:
                continue

            label = None
            config_class = None
            apps_py = all_files.get(f"{app_dir}/apps.py", '') or ''
            if apps_py:
                try:
                    tree = _ast.parse(apps_py)
                    for node in tree.body:
                        if isinstance(node, _ast.ClassDef):
                            is_app_cfg = any(
                                (isinstance(b, _ast.Name) and 'AppConfig' in b.id)
                                or (isinstance(b, _ast.Attribute) and 'AppConfig' in b.attr)
                                for b in node.bases
                            )
                            if is_app_cfg:
                                config_class = node.name
                                for stmt in node.body:
                                    if isinstance(stmt, _ast.Assign):
                                        for tgt in stmt.targets:
                                            if isinstance(tgt, _ast.Name) and tgt.id == 'label':
                                                if isinstance(stmt.value, _ast.Constant) and isinstance(stmt.value.value, str) and stmt.value.value.strip():
                                                    label = stmt.value.value.strip()
                except Exception:
                    m = re.search(r'^\s*label\s*=\s*[\'"]([a-zA-Z0-9_]+)[\'"]', apps_py, re.MULTILINE)
                    if m:
                        label = m.group(1)

            if not label:
                label = app_dir.rsplit('/', 1)[-1]
            result[app_dir] = {
                'label': label,
                'dotted': app_dir.replace('/', '.'),
                'config_class': config_class,
                'model_file': mfiles[0],
            }
        return result

    @classmethod
    def _extract_installed_apps(cls, all_files: dict):
        """
        Extracts string entries from INSTALLED_APPS in settings.py (or settings/*.py).
        Returns list[str] if INSTALLED_APPS was found and parsed, or None if not readable.
        """
        import ast as _ast

        settings_paths = [
            p for p in sorted((all_files or {}).keys())
            if p.endswith('/settings.py') or p == 'settings.py' or ('/settings/' in p and p.endswith('.py'))
        ]
        if not settings_paths:
            return None

        found_any = False
        entries = []

        def _collect_strings(node):
            if isinstance(node, (_ast.List, _ast.Tuple, _ast.Set)):
                for elt in node.elts:
                    if isinstance(elt, _ast.Constant) and isinstance(elt.value, str):
                        entries.append(elt.value.strip())
            elif isinstance(node, _ast.BinOp) and isinstance(node.op, _ast.Add):
                _collect_strings(node.left)
                _collect_strings(node.right)

        for sp in settings_paths:
            content = all_files.get(sp, '') or ''
            try:
                tree = _ast.parse(content)
            except SyntaxError:
                continue
            for node in tree.body:
                if isinstance(node, _ast.Assign):
                    for tgt in node.targets:
                        if isinstance(tgt, _ast.Name) and tgt.id == 'INSTALLED_APPS':
                            found_any = True
                            _collect_strings(node.value)
                elif isinstance(node, _ast.AugAssign) and isinstance(node.target, _ast.Name) and node.target.id == 'INSTALLED_APPS':
                    found_any = True
                    _collect_strings(node.value)
        return entries if found_any else None

    @classmethod
    def _is_app_in_installed_apps(cls, app_dir: str, label: str, config_class: str, installed_apps: list) -> bool:
        dotted = app_dir.replace('/', '.')
        last_name = app_dir.rsplit('/', 1)[-1]
        candidates = {label, last_name, dotted}
        if config_class:
            candidates.add(f"{dotted}.apps.{config_class}")
            candidates.add(f"{last_name}.apps.{config_class}")
        for entry in installed_apps:
            if entry in candidates:
                return True
            if entry.startswith(f"{dotted}.apps.") or entry.startswith(f"{last_name}.apps."):
                return True
        return False

    @classmethod
    def _find_django_app_labels(cls, all_files: dict) -> list:
        """
        Finds real Django apps that define Django models (inheriting from models.Model,
        AbstractUser, etc.) AND appear in INSTALLED_APPS (when INSTALLED_APPS is readable).
        Uses AppConfig.label if set, otherwise the last folder name (e.g. apps/items -> items).
        """
        model_apps = cls._find_django_model_app_dirs(all_files)
        if not model_apps:
            return []

        installed_apps = cls._extract_installed_apps(all_files)
        labels = []
        for app_dir, info in model_apps.items():
            if installed_apps is not None:
                if not cls._is_app_in_installed_apps(app_dir, info['label'], info['config_class'], installed_apps):
                    continue
            if info['label'] not in labels:
                labels.append(info['label'])
        return sorted(labels)

    @classmethod
    def _django_script_has_valid_migrations(cls, script: str, app_labels: list) -> bool:
        """
        Checks that a Django runner script runs makemigrations for all detected app labels
        before migrate (without hiding errors via '|| true').
        """
        if not script:
            return False
        mig_match = re.search(r'manage\.py\s+migrate\b', script)
        if not mig_match:
            return False
        if not app_labels:
            # No apps with models: must not run a bogus 'makemigrations app'
            return not bool(re.search(r'manage\.py\s+makemigrations\s+app\b', script))
        before_migrate = script[:mig_match.start()]
        mm_lines = [
            ln for ln in before_migrate.splitlines()
            if 'makemigrations' in ln and 'manage.py' in ln
        ]
        if not mm_lines:
            return False
        if any('|| true' in ln for ln in mm_lines):
            return False
        combined_mm = " ".join(mm_lines)
        return all(re.search(r'\b' + re.escape(lbl) + r'\b', combined_mm) for lbl in app_labels)

    @classmethod
    def _find_java_main_class(cls, all_files: dict) -> str:
        java_files = sorted(p for p in all_files if p.endswith('.java'))
        for p in java_files:
            content = all_files.get(p, '') or ''
            if 'public static void main' in content:
                pkg_m = re.search(r'^\s*package\s+([a-zA-Z0-9_.]+)\s*;', content, re.MULTILINE)
                cls_name = p.rsplit('/', 1)[-1][:-5]
                return f"{pkg_m.group(1)}.{cls_name}" if pkg_m else cls_name
        if java_files:
            return java_files[0].rsplit('/', 1)[-1][:-5]
        return 'Main'

    @classmethod
    def _build_stack_scripts(cls, stack: str, all_files: dict, display_title: str, project_name: str, port: int = None) -> tuple:
        """
        Single source of truth for full Unix (sh_body) and Windows (bat_body) setup & run
        scripts for every stack. Shared by both single-project and multi-part runners.
        """
        # 0. Flutter / Dart
        if stack == 'flutter':
            asset_sh_snippet = (
                "# Ensure all declared asset directories exist so Flutter does not halt\n"
                "if [ -f \"pubspec.yaml\" ]; then\n"
                "    grep -E '^\\s*-\\s*assets/' pubspec.yaml 2>/dev/null | sed -e 's/^[ \\t]*-[ \\t]*//' | while read -r asset_dir; do\n"
                "        if [ -n \"$asset_dir\" ]; then\n"
                "            clean_dir=\"${asset_dir%/}\"\n"
                "            mkdir -p \"$clean_dir\" 2>/dev/null || true\n"
                "            touch \"$clean_dir/.gitkeep\" 2>/dev/null || true\n"
                "        fi\n"
                "    done\n"
                "fi\n"
            )
            sh_body = (
                f"echo 'Starting Flutter Project: {display_title}...'\n"
                "if ! command -v flutter >/dev/null 2>&1; then\n"
                "    for cand in \"$HOME/flutter/bin\" \"$HOME/development/flutter/bin\" \"$HOME/.flutter/bin\" \"/snap/bin\" \"/opt/flutter/bin\"; do\n"
                "        if [ -x \"$cand/flutter\" ]; then\n"
                "            export PATH=\"$cand:$PATH\"\n"
                "            break\n"
                "        fi\n"
                "    done\n"
                "fi\n"
                "if ! command -v flutter >/dev/null 2>&1; then\n"
                "    echo '[ERROR] Flutter SDK not found in PATH.'\n"
                "    echo 'If installed, add it to your PATH: export PATH=\"$HOME/flutter/bin:$PATH\"'\n"
                "    echo '   Or install from https://flutter.dev/docs/get-started/install'\n"
                "    exit 1\n"
                "fi\n"
                "echo 'Fetching Flutter dependencies...'\n"
                f"{asset_sh_snippet}"
                "if [ ! -d \"web\" ] && [ ! -d \"linux\" ] && [ ! -d \"android\" ] && [ ! -d \"windows\" ] && [ ! -d \"macos\" ]; then\n"
                "    echo 'Generating native platform targets (web, desktop, mobile)...'\n"
                "    flutter create . --suppress-analytics\n"
                "    if [ -f \"test/widget_test.dart\" ] && grep -q \"MyApp\" test/widget_test.dart 2>/dev/null; then\n"
                "        rm -f test/widget_test.dart\n"
                "    fi\n"
                f"{asset_sh_snippet}"
                "fi\n"
                "flutter pub get\n"
                "TARGET_DEV=\"\"\n"
                "if flutter devices 2>/dev/null | grep -qi \"linux.*desktop\"; then\n"
                "    TARGET_DEV=\"-d linux\"\n"
                "elif flutter devices 2>/dev/null | grep -qi \"windows.*desktop\"; then\n"
                "    TARGET_DEV=\"-d windows\"\n"
                "elif flutter devices 2>/dev/null | grep -qi \"macos.*desktop\"; then\n"
                "    TARGET_DEV=\"-d macos\"\n"
                "elif flutter devices 2>/dev/null | grep -qi \"chrome.*web\"; then\n"
                "    TARGET_DEV=\"-d chrome\"\n"
                "fi\n"
                "if [ -n \"$TARGET_DEV\" ]; then\n"
                "    echo \"Launching Flutter App ($TARGET_DEV)...\"\n"
                "    flutter run $TARGET_DEV || flutter run\n"
                "else\n"
                "    echo 'Launching Flutter App...'\n"
                "    flutter run\n"
                "fi\n"
            )
            bat_body = (
                f"echo Starting Flutter Project: {display_title}...\n"
                "where flutter >nul 2>nul\n"
                "if %errorlevel% neq 0 (\n"
                "    if exist \"%USERPROFILE%\\flutter\\bin\\flutter.bat\" set \"PATH=%USERPROFILE%\\flutter\\bin;%PATH%\"\n"
                "    if exist \"C:\\src\\flutter\\bin\\flutter.bat\" set \"PATH=C:\\src\\flutter\\bin;%PATH%\"\n"
                "    if exist \"C:\\flutter\\bin\\flutter.bat\" set \"PATH=C:\\flutter\\bin;%PATH%\"\n"
                ")\n"
                "where flutter >nul 2>nul\n"
                "if %errorlevel% neq 0 (\n"
                "    echo [ERROR] Flutter SDK not found in PATH. Install from https://flutter.dev\n"
                "    exit /b 1\n"
                ")\n"
                "if exist pubspec.yaml (\n"
                "    if not exist assets\\images mkdir assets\\images 2>nul\n"
                "    if not exist assets\\sounds mkdir assets\\sounds 2>nul\n"
                "    if not exist assets mkdir assets 2>nul\n"
                ")\n"
                "echo Fetching Flutter dependencies...\n"
                "if not exist \"web\" if not exist \"windows\" if not exist \"android\" (\n"
                "    echo Generating native platform targets...\n"
                "    call flutter create . --suppress-analytics\n"
                "    if exist test\\widget_test.dart findstr /m \"MyApp\" test\\widget_test.dart >nul 2>nul && del /f /q test\\widget_test.dart >nul 2>nul\n"
                ")\n"
                "call flutter pub get\n"
                "echo Launching Flutter App...\n"
                "call flutter devices 2>nul | findstr /i \"windows.*desktop\" >nul 2>nul\n"
                "if %errorlevel% equ 0 (\n"
                "    call flutter run -d windows\n"
                ") else (\n"
                "    call flutter run -d chrome || call flutter run\n"
                ")\n"
            )
            return sh_body, bat_body

        # 1. Laravel
        if stack == 'laravel':
            serve_cmd = f"php artisan serve --host=127.0.0.1 --port={port}" if port else "php artisan serve"
            sh_body = (
                f"echo 'Starting Laravel Project: {display_title}...'\n"
                "if ! command -v php >/dev/null 2>&1; then\n"
                "    echo '[ERROR] PHP is not installed. Install PHP 8.2+ from https://www.php.net/downloads'\n"
                "    exit 1\n"
                "fi\n"
                "if ! command -v composer >/dev/null 2>&1; then\n"
                "    echo '[ERROR] Composer is not installed. Install Composer from https://getcomposer.org/download/'\n"
                "    exit 1\n"
                "fi\n"
                "if [ ! -f \"artisan\" ]; then\n"
                "    echo 'Creating official Laravel skeleton in temporary directory and copying missing files...'\n"
                "    TMP_SKEL=\"$(mktemp -d)\"\n"
                "    trap 'rm -rf \"$TMP_SKEL\"' EXIT\n"
                "    composer create-project laravel/laravel \"$TMP_SKEL\" --no-interaction --prefer-dist\n"
                "    (cd \"$TMP_SKEL\" && find . -mindepth 1 | while read -r item; do\n"
                "        rel=\"${item#./}\"\n"
                "        if [ -d \"$item\" ]; then\n"
                "            mkdir -p \"$OLDPWD/$rel\"\n"
                "        elif [ ! -e \"$OLDPWD/$rel\" ]; then\n"
                "            mkdir -p \"$(dirname \"$OLDPWD/$rel\")\"\n"
                "            cp -p \"$item\" \"$OLDPWD/$rel\"\n"
                "        fi\n"
                "    done)\n"
                "fi\n"
                "composer install --no-interaction\n"
                "if [ ! -f \".env\" ] && [ -f \".env.example\" ]; then\n"
                "    cp .env.example .env\n"
                "fi\n"
                "php artisan key:generate --force\n"
                "php artisan migrate --force\n"
                f"{serve_cmd}\n"
            )
            bat_body = (
                f"echo Starting Laravel Project: {display_title}...\n"
                "where php >nul 2>nul || (echo [ERROR] PHP not found. Install PHP from https://www.php.net/downloads & exit /b 1)\n"
                "where composer >nul 2>nul || (echo [ERROR] Composer not found. Install Composer from https://getcomposer.org/download/ & exit /b 1)\n"
                "set \"TMP_SKEL=%TEMP%\\laravel_skel_%RANDOM%\"\n"
                "if not exist artisan (\n"
                "    echo Creating Laravel skeleton in temp directory...\n"
                "    call composer create-project laravel/laravel \"%TMP_SKEL%\" --no-interaction --prefer-dist\n"
                "    robocopy \"%TMP_SKEL%\" \".\" /E /XC /XN /XO >nul\n"
                "    if not \"%TMP_SKEL%\"==\"\" if exist \"%TMP_SKEL%\" rmdir /s /q \"%TMP_SKEL%\"\n"
                ")\n"
                "call composer install --no-interaction\n"
                "if not exist .env if exist .env.example copy .env.example .env\n"
                "php artisan key:generate --force\n"
                "php artisan migrate --force\n"
                f"{serve_cmd}\n"
            )
            return sh_body, bat_body

        # 2. Ruby on Rails
        if stack == 'rails':
            srv_cmd = f"bundle exec rails server -p {port}" if port else "bundle exec rails server"
            sh_body = (
                f"echo 'Starting Rails Project: {display_title}...'\n"
                "if ! command -v ruby >/dev/null 2>&1; then\n"
                "    echo '[ERROR] Ruby is not installed. Install Ruby from https://www.ruby-lang.org/en/downloads/'\n"
                "    exit 1\n"
                "fi\n"
                "if ! command -v bundle >/dev/null 2>&1; then\n"
                "    echo '[ERROR] Bundler is not installed. Run: gem install bundler'\n"
                "    exit 1\n"
                "fi\n"
                "if [ ! -f \"bin/rails\" ]; then\n"
                "    if ! command -v rails >/dev/null 2>&1; then\n"
                "        echo '[ERROR] Rails CLI is not installed. Run: gem install rails'\n"
                "        exit 1\n"
                "    fi\n"
                "    echo 'Creating official Rails skeleton in temporary directory and copying missing files...'\n"
                "    TMP_SKEL=\"$(mktemp -d)\"\n"
                "    trap 'rm -rf \"$TMP_SKEL\"' EXIT\n"
                "    rails new \"$TMP_SKEL\" --skip-git --skip-bundle\n"
                "    (cd \"$TMP_SKEL\" && find . -mindepth 1 | while read -r item; do\n"
                "        rel=\"${item#./}\"\n"
                "        if [ -d \"$item\" ]; then\n"
                "            mkdir -p \"$OLDPWD/$rel\"\n"
                "        elif [ ! -e \"$OLDPWD/$rel\" ]; then\n"
                "            mkdir -p \"$(dirname \"$OLDPWD/$rel\")\"\n"
                "            cp -p \"$item\" \"$OLDPWD/$rel\"\n"
                "        fi\n"
                "    done)\n"
                "fi\n"
                "bundle install\n"
                "bundle exec rails db:prepare\n"
                f"{srv_cmd}\n"
            )
            bat_body = (
                f"echo Starting Rails Project: {display_title}...\n"
                "where ruby >nul 2>nul || (echo [ERROR] Ruby not found. Install Ruby from https://rubyinstaller.org/ & exit /b 1)\n"
                "where bundle >nul 2>nul || (echo [ERROR] Bundler not found. Run: gem install bundler & exit /b 1)\n"
                "set \"TMP_SKEL=%TEMP%\\rails_skel_%RANDOM%\"\n"
                "if not exist bin\\rails (\n"
                "    where rails >nul 2>nul || (echo [ERROR] Rails CLI not found. Run: gem install rails & exit /b 1)\n"
                "    call rails new \"%TMP_SKEL%\" --skip-git --skip-bundle\n"
                "    robocopy \"%TMP_SKEL%\" \".\" /E /XC /XN /XO >nul\n"
                "    if not \"%TMP_SKEL%\"==\"\" if exist \"%TMP_SKEL%\" rmdir /s /q \"%TMP_SKEL%\"\n"
                ")\n"
                "call bundle install\n"
                "call bundle exec rails db:prepare\n"
                f"call {srv_cmd}\n"
            )
            return sh_body, bat_body

        # 3. Django
        if stack == 'django':
            p_num = port or 8000
            app_labels = cls._find_django_app_labels(all_files)
            makemig_line = f"python manage.py makemigrations {' '.join(app_labels)}\n" if app_labels else ""
            sh_body = (
                f"echo 'Starting {display_title}...'\n\n"
                "PY_BIN=''\n"
                "for cand in python3.13 python3.12 python3.11 python3 python; do\n"
                "    if command -v \"$cand\" >/dev/null 2>&1; then\n"
                "        if \"$cand\" -c 'import ensurepip' >/dev/null 2>&1; then\n"
                "            PY_BIN=\"$cand\"\n"
                "            break\n"
                "        fi\n"
                "    fi\n"
                "done\n"
                "if [ -z \"$PY_BIN\" ]; then\n"
                "    if command -v python3 >/dev/null 2>&1; then\n"
                "        PY_BIN='python3'\n"
                "    elif command -v python >/dev/null 2>&1; then\n"
                "        PY_BIN='python'\n"
                "    else\n"
                "        echo '[ERROR] Python 3 is not installed. Install Python 3 from https://www.python.org/downloads/'\n"
                "        exit 1\n"
                "    fi\n"
                "fi\n\n"
                "if [ -d 'venv' ] && [ ! -f 'venv/bin/activate' ] && [ ! -f 'venv/Scripts/activate' ]; then\n"
                "    rm -rf venv\n"
                "fi\n"
                "if [ ! -d 'venv' ]; then\n"
                "    \"$PY_BIN\" -m venv venv || python3 -m venv venv || python -m venv venv\n"
                "fi\n"
                "source venv/bin/activate\n"
                "if [ -f 'requirements.txt' ]; then pip install -r requirements.txt; fi\n"
                f"{makemig_line}"
                "python manage.py migrate\n"
                f"python manage.py runserver 127.0.0.1:{p_num}\n"
            )
            bat_body = (
                f"echo Starting {display_title}...\n"
                "where python >nul 2>nul || (echo [ERROR] Python 3 not found. Install from https://www.python.org/downloads/ & exit /b 1)\n"
                "if not exist venv ( python -m venv venv )\n"
                "call venv\\Scripts\\activate.bat\n"
                "if exist requirements.txt pip install -r requirements.txt\n"
                f"{makemig_line}"
                "python manage.py migrate\n"
                f"python manage.py runserver 127.0.0.1:{p_num}\n"
            )
            return sh_body, bat_body

        # 4. Android Kotlin
        if stack == 'android_kotlin':
            sh_body = (
                f"echo 'Building & Installing Android Kotlin Project: {display_title}...'\n"
                "if [ -z \"${ANDROID_HOME:-}\" ] && [ -z \"${ANDROID_SDK_ROOT:-}\" ]; then\n"
                "    echo '[ERROR] Android SDK not found. Install Android Studio / SDK and set ANDROID_HOME or ANDROID_SDK_ROOT.'\n"
                "    exit 1\n"
                "fi\n"
                "if [ ! -f \"./gradlew\" ]; then\n"
                "    if ! command -v gradle >/dev/null 2>&1; then\n"
                "        echo '[ERROR] Gradle is not installed and ./gradlew is missing. Install Gradle from https://gradle.org/install/'\n"
                "        exit 1\n"
                "    fi\n"
                "    echo 'Generating Gradle wrapper...'\n"
                "    gradle wrapper\n"
                "fi\n"
                "chmod +x ./gradlew\n"
                "./gradlew installDebug\n"
            )
            bat_body = (
                f"echo Building and Installing Android Kotlin Project: {display_title}...\n"
                "if \"%ANDROID_HOME%\"==\"\" if \"%ANDROID_SDK_ROOT%\"==\"\" (\n"
                "    echo [ERROR] Android SDK not found. Install Android Studio / SDK and set ANDROID_HOME.\n"
                "    exit /b 1\n"
                ")\n"
                "if not exist gradlew.bat (\n"
                "    where gradle >nul 2>nul || (echo [ERROR] Gradle not found. Install Gradle from https://gradle.org/install/ & exit /b 1)\n"
                "    call gradle wrapper\n"
                ")\n"
                "call gradlew.bat installDebug\n"
            )
            return sh_body, bat_body

        # 5. iOS Swift
        if stack == 'ios_swift':
            sh_body = (
                f"echo 'Building iOS Swift Project: {display_title}...'\n"
                "if [ \"$(uname -s)\" != \"Darwin\" ]; then\n"
                "    echo '[ERROR] iOS Swift projects require macOS and Xcode. This OS is not macOS.'\n"
                "    exit 1\n"
                "fi\n"
                "if ! command -v xcodebuild >/dev/null 2>&1; then\n"
                "    echo '[ERROR] Xcode Command Line Tools / Xcode not found. Install Xcode from the Mac App Store.'\n"
                "    exit 1\n"
                "fi\n"
                "if ! ls -d *.xcodeproj >/dev/null 2>&1; then\n"
                "    if ! command -v xcodegen >/dev/null 2>&1; then\n"
                "        echo '[ERROR] No .xcodeproj found and XcodeGen is not installed. Run: brew install xcodegen'\n"
                "        exit 1\n"
                "    fi\n"
                "    echo 'Generating Xcode project via XcodeGen from project.yml...'\n"
                "    xcodegen generate --spec project.yml\n"
                "fi\n"
                "PROJ_FILE=\"$(ls -d *.xcodeproj | head -n 1)\"\n"
                "xcodebuild -project \"$PROJ_FILE\" -sdk iphonesimulator build\n"
            )
            bat_body = (
                "echo [ERROR] iOS Swift projects require macOS and Xcode and cannot be built on Windows.\n"
                "exit /b 1\n"
            )
            return sh_body, bat_body

        # 6. .NET / C#
        if stack == 'dotnet':
            env_sh = f"ASPNETCORE_URLS=http://127.0.0.1:{port} " if port else ""
            env_bat = f"set \"ASPNETCORE_URLS=http://127.0.0.1:{port}\"\n" if port else ""
            sh_body = (
                f"echo 'Starting .NET Project: {display_title}...'\n"
                "if ! command -v dotnet >/dev/null 2>&1; then\n"
                "    echo '[ERROR] .NET SDK is not installed. Install it from https://dotnet.microsoft.com/download'\n"
                "    exit 1\n"
                "fi\n"
                "dotnet restore\n"
                f"{env_sh}dotnet run\n"
            )
            bat_body = (
                f"echo Starting .NET Project: {display_title}...\n"
                "where dotnet >nul 2>nul || (echo [ERROR] .NET SDK not found. Install from https://dotnet.microsoft.com/download & exit /b 1)\n"
                "dotnet restore\n"
                f"{env_bat}dotnet run\n"
            )
            return sh_body, bat_body

        # 7. Spring / Java
        if stack == 'spring_java':
            pom_paths = [p for p in all_files if p.rsplit('/', 1)[-1].lower() == 'pom.xml']
            has_maven = bool(pom_paths)
            pom_content = "\n".join(all_files.get(p, '') or '' for p in pom_paths).lower()
            is_spring_maven = 'spring-boot' in pom_content or 'org.springframework.boot' in pom_content
            has_gradle = any(p.lower().endswith(('build.gradle', 'build.gradle.kts')) for p in all_files)
            main_class = cls._find_java_main_class(all_files)
            port_sh = f"SERVER_PORT={port} " if port else ""
            port_bat = f"set \"SERVER_PORT={port}\"\n" if port else ""
            if has_maven and is_spring_maven:
                sh_body = (
                    f"echo 'Starting Maven / Spring Project: {display_title}...'\n"
                    "if [ -f \"./mvnw\" ]; then\n"
                    "    chmod +x ./mvnw\n"
                    f"    {port_sh}./mvnw spring-boot:run\n"
                    "else\n"
                    "    if ! command -v mvn >/dev/null 2>&1; then\n"
                    "        echo '[ERROR] Maven (mvn) is not installed. Install Maven from https://maven.apache.org/install.html'\n"
                    "        exit 1\n"
                    "    fi\n"
                    f"    {port_sh}mvn spring-boot:run\n"
                    "fi\n"
                )
                bat_body = (
                    f"echo Starting Maven / Spring Project: {display_title}...\n"
                    f"{port_bat}"
                    "if exist mvnw.cmd (\n"
                    "    call mvnw.cmd spring-boot:run\n"
                    ") else (\n"
                    "    where mvn >nul 2>nul || (echo [ERROR] Maven not found. Install from https://maven.apache.org/ & exit /b 1)\n"
                    "    call mvn spring-boot:run\n"
                    ")\n"
                )
                return sh_body, bat_body
            if has_maven:
                sh_body = (
                    f"echo 'Compiling and running Maven Java Project: {display_title}...'\n"
                    "if [ -f \"./mvnw\" ]; then\n"
                    "    chmod +x ./mvnw\n"
                    "    ./mvnw compile\n"
                    "else\n"
                    "    if ! command -v mvn >/dev/null 2>&1; then\n"
                    "        echo '[ERROR] Maven (mvn) is not installed. Install Maven from https://maven.apache.org/install.html'\n"
                    "        exit 1\n"
                    "    fi\n"
                    "    mvn compile\n"
                    "fi\n"
                    f"java -cp target/classes {main_class}\n"
                )
                bat_body = (
                    f"echo Compiling and running Maven Java Project: {display_title}...\n"
                    "if exist mvnw.cmd (\n"
                    "    call mvnw.cmd compile\n"
                    ") else (\n"
                    "    where mvn >nul 2>nul || (echo [ERROR] Maven not found. Install from https://maven.apache.org/ & exit /b 1)\n"
                    "    call mvn compile\n"
                    ")\n"
                    f"java -cp target\\classes {main_class}\n"
                )
                return sh_body, bat_body
            if has_gradle:
                sh_body = (
                    f"echo 'Starting Gradle / Java Project: {display_title}...'\n"
                    "if [ -f \"./gradlew\" ]; then\n"
                    "    chmod +x ./gradlew\n"
                    f"    {port_sh}./gradlew bootRun || ./gradlew run\n"
                    "else\n"
                    "    if ! command -v gradle >/dev/null 2>&1; then\n"
                    "        echo '[ERROR] Gradle is not installed. Install Gradle from https://gradle.org/install/'\n"
                    "        exit 1\n"
                    "    fi\n"
                    f"    {port_sh}gradle bootRun || gradle run\n"
                    "fi\n"
                )
                bat_body = (
                    f"echo Starting Gradle / Java Project: {display_title}...\n"
                    f"{port_bat}"
                    "if exist gradlew.bat (\n"
                    "    call gradlew.bat bootRun\n"
                    ") else (\n"
                    "    where gradle >nul 2>nul || (echo [ERROR] Gradle not found. Install from https://gradle.org/install/ & exit /b 1)\n"
                    "    call gradle bootRun\n"
                    ")\n"
                )
                return sh_body, bat_body
            sh_body = (
                f"echo 'Compiling and running Java Project: {display_title}...'\n"
                "if ! command -v javac >/dev/null 2>&1 || ! command -v java >/dev/null 2>&1; then\n"
                "    echo '[ERROR] Java JDK (javac/java) is not installed. Install OpenJDK from https://adoptium.net/'\n"
                "    exit 1\n"
                "fi\n"
                "mkdir -p out\n"
                "javac -d out $(find . -name '*.java')\n"
                f"java -cp out {main_class}\n"
            )
            bat_body = (
                "setlocal enabledelayedexpansion\n"
                f"echo Compiling and running Java Project: {display_title}...\n"
                "where javac >nul 2>nul || (echo [ERROR] Java JDK not found. Install OpenJDK from https://adoptium.net/ & exit /b 1)\n"
                "if not exist out mkdir out\n"
                "type nul > sources.txt\n"
                "for /r %%f in (*.java) do (\n"
                "    set \"fpath=%%~ff\"\n"
                "    set \"fpath=!fpath:\\=/!\"\n"
                "    echo \"!fpath!\">> sources.txt\n"
                ")\n"
                "javac -d out @sources.txt\n"
                "del /q sources.txt\n"
                f"java -cp out {main_class}\n"
            )
            return sh_body, bat_body

        # 8. Plain PHP
        if stack == 'php':
            p_num = port or 8000
            has_public = any(p.startswith('public/') for p in all_files)
            php_cmd = f"php -S localhost:{p_num} -t public" if has_public else f"php -S localhost:{p_num}"
            sh_body = (
                f"echo 'Starting PHP Project: {display_title}...'\n"
                "if ! command -v php >/dev/null 2>&1; then\n"
                "    echo '[ERROR] PHP is not installed. Install PHP from https://www.php.net/downloads'\n"
                "    exit 1\n"
                "fi\n"
                "if [ -f \"composer.json\" ] && command -v composer >/dev/null 2>&1; then\n"
                "    composer install --no-interaction\n"
                "fi\n"
                f"{php_cmd}\n"
            )
            bat_body = (
                f"echo Starting PHP Project: {display_title}...\n"
                "where php >nul 2>nul || (echo [ERROR] PHP not found. Install from https://www.php.net/downloads & exit /b 1)\n"
                f"{php_cmd}\n"
            )
            return sh_body, bat_body

        # 9. Plain Ruby
        if stack == 'ruby':
            rb_files = sorted(p for p in all_files if p.endswith('.rb'))
            entry_rb = next((c for c in ('app.rb', 'main.rb', 'server.rb') if c in all_files), rb_files[0] if rb_files else 'main.rb')
            sh_body = (
                f"echo 'Starting Ruby Project: {display_title}...'\n"
                "if ! command -v ruby >/dev/null 2>&1; then\n"
                "    echo '[ERROR] Ruby is not installed. Install Ruby from https://www.ruby-lang.org/en/downloads/'\n"
                "    exit 1\n"
                "fi\n"
                "if [ -f \"Gemfile\" ]; then\n"
                "    if ! command -v bundle >/dev/null 2>&1; then\n"
                "        echo '[ERROR] Bundler is not installed. Run: gem install bundler'\n"
                "        exit 1\n"
                "    fi\n"
                "    bundle install\n"
                f"    bundle exec ruby {entry_rb}\n"
                "else\n"
                f"    ruby {entry_rb}\n"
                "fi\n"
            )
            bat_body = (
                f"echo Starting Ruby Project: {display_title}...\n"
                "where ruby >nul 2>nul || (echo [ERROR] Ruby not found. Install from https://rubyinstaller.org/ & exit /b 1)\n"
                f"ruby {entry_rb}\n"
            )
            return sh_body, bat_body

        # 10. Go
        if stack == 'go':
            p_sh = f"PORT={port} " if port else ""
            p_bat = f"set \"PORT={port}\"\n" if port else ""
            sh_body = (
                f"echo 'Starting {display_title}...'\n"
                "if ! command -v go >/dev/null 2>&1; then\n"
                "    echo '[ERROR] Go is not installed. Install Go from https://go.dev/dl/'\n"
                "    exit 1\n"
                "fi\n"
                f"{p_sh}go run .\n"
            )
            bat_body = (
                f"echo Starting {display_title}...\n"
                "where go >nul 2>nul || (echo [ERROR] Go not found. Install from https://go.dev/dl/ & exit /b 1)\n"
                f"{p_bat}go run .\n"
            )
            return sh_body, bat_body

        # 11. Rust
        if stack == 'rust':
            p_sh = f"PORT={port} " if port else ""
            p_bat = f"set \"PORT={port}\"\n" if port else ""
            sh_body = (
                f"echo 'Starting {display_title}...'\n"
                "if ! command -v cargo >/dev/null 2>&1; then\n"
                "    echo '[ERROR] Rust/Cargo is not installed. Install from https://rustup.rs/'\n"
                "    exit 1\n"
                "fi\n"
                f"{p_sh}cargo run\n"
            )
            bat_body = (
                f"echo Starting {display_title}...\n"
                "where cargo >nul 2>nul || (echo [ERROR] Rust/Cargo not found. Install from https://rustup.rs/ & exit /b 1)\n"
                f"{p_bat}cargo run\n"
            )
            return sh_body, bat_body

        # 12. C / C++
        if stack == 'c_cpp':
            has_cmake = any(p.rsplit('/', 1)[-1] == 'CMakeLists.txt' for p in all_files)
            has_make = any(p.rsplit('/', 1)[-1].lower() == 'makefile' for p in all_files)
            is_cpp = any(p.endswith(('.cpp', '.cc', '.cxx', '.hpp', '.hxx')) for p in all_files)
            compiler = 'g++' if is_cpp else 'gcc'
            src_ext = '*.cpp' if is_cpp else '*.c'
            cmake_target = cls._find_cmake_target(all_files)
            if has_cmake:
                sh_body = (
                    f"echo 'Building and running C/C++ Project with CMake: {display_title}...'\n"
                    "if ! command -v cmake >/dev/null 2>&1; then\n"
                    "    echo '[ERROR] CMake is not installed. Install CMake from https://cmake.org/download/'\n"
                    "    exit 1\n"
                    "fi\n"
                    "cmake -S . -B build\n"
                    "cmake --build build\n"
                    f"if [ -x \"./build/{cmake_target}\" ]; then\n"
                    f"    ./build/{cmake_target}\n"
                    "else\n"
                    "    BIN=\"$(find build -maxdepth 2 -type f -perm -111 ! -name '*.so*' ! -name '*.sh' | head -n 1)\"\n"
                    "    if [ -n \"$BIN\" ]; then\n"
                    "        \"$BIN\"\n"
                    "    fi\n"
                    "fi\n"
                )
                bat_body = (
                    f"echo Building C/C++ Project: {display_title}...\n"
                    "where cmake >nul 2>nul || (echo [ERROR] CMake not found. Install from https://cmake.org/ & exit /b 1)\n"
                    "cmake -S . -B build\n"
                    "cmake --build build\n"
                    f"if exist \"build\\Debug\\{cmake_target}.exe\" (\n"
                    f"    \"build\\Debug\\{cmake_target}.exe\"\n"
                    f") else if exist \"build\\{cmake_target}.exe\" (\n"
                    f"    \"build\\{cmake_target}.exe\"\n"
                    ")\n"
                )
                return sh_body, bat_body
            if has_make:
                sh_body = (
                    f"echo 'Building C/C++ Project with Make: {display_title}...'\n"
                    "if ! command -v make >/dev/null 2>&1; then\n"
                    "    echo '[ERROR] make is not installed. Install build-essential / Xcode Command Line Tools.'\n"
                    "    exit 1\n"
                    "fi\n"
                    "make\n"
                )
                bat_body = (
                    f"echo Building C/C++ Project: {display_title}...\n"
                    "where make >nul 2>nul || (echo [ERROR] make not found. Install MinGW / MSYS2 & exit /b 1)\n"
                    "make\n"
                )
                return sh_body, bat_body
            sh_body = (
                f"echo 'Compiling and running C/C++ Project: {display_title}...'\n"
                f"if ! command -v {compiler} >/dev/null 2>&1; then\n"
                f"    echo '[ERROR] {compiler} is not installed. Install GCC/G++ (e.g. build-essential).'\n"
                "    exit 1\n"
                "fi\n"
                f"{compiler} $(find . -name '{src_ext}') -o app\n"
                "./app\n"
            )
            bat_body = (
                f"echo Building C/C++ Project: {display_title}...\n"
                f"where {compiler} >nul 2>nul || (echo [ERROR] {compiler} not found. Install MinGW-w64 & exit /b 1)\n"
                f"{compiler} {src_ext} -o app.exe\n"
                "app.exe\n"
            )
            return sh_body, bat_body

        # 13. Python (Flask / FastAPI / plain Python)
        if stack == 'python':
            p_num = port or 8000
            run_unix, run_win, _ = cls._find_python_entry(all_files, port=p_num)
            port_prefix_sh = f"PORT={port} FLASK_RUN_PORT={port} " if (port and 'uvicorn' not in run_unix) else ""
            port_prefix_bat = f"set \"PORT={port}\"\nset \"FLASK_RUN_PORT={port}\"\n" if (port and 'uvicorn' not in run_win) else ""
            sh_body = (
                f"echo 'Starting {display_title}...'\n\n"
                "PY_BIN=''\n"
                "for cand in python3.13 python3.12 python3.11 python3 python; do\n"
                "    if command -v \"$cand\" >/dev/null 2>&1; then\n"
                "        if \"$cand\" -c 'import ensurepip' >/dev/null 2>&1; then\n"
                "            PY_BIN=\"$cand\"\n"
                "            break\n"
                "        fi\n"
                "    fi\n"
                "done\n"
                "if [ -z \"$PY_BIN\" ]; then\n"
                "    if command -v python3 >/dev/null 2>&1; then\n"
                "        PY_BIN='python3'\n"
                "    elif command -v python >/dev/null 2>&1; then\n"
                "        PY_BIN='python'\n"
                "    else\n"
                "        echo '[ERROR] Python 3 is not installed. Install Python 3 from https://www.python.org/downloads/'\n"
                "        exit 1\n"
                "    fi\n"
                "fi\n\n"
                "if [ -d 'venv' ] && [ ! -f 'venv/bin/activate' ] && [ ! -f 'venv/Scripts/activate' ]; then\n"
                "    rm -rf venv\n"
                "fi\n"
                "if [ ! -d 'venv' ]; then\n"
                "    \"$PY_BIN\" -m venv venv || python3 -m venv venv || python -m venv venv\n"
                "fi\n"
                "source venv/bin/activate\n"
                "if [ -f 'requirements.txt' ]; then pip install -r requirements.txt; fi\n"
                f"{port_prefix_sh}{run_unix}\n"
            )
            bat_body = (
                f"echo Starting {display_title}...\n"
                "where python >nul 2>nul || (echo [ERROR] Python 3 not found. Install from https://www.python.org/downloads/ & exit /b 1)\n"
                "if not exist venv ( python -m venv venv )\n"
                "call venv\\Scripts\\activate.bat\n"
                "if exist requirements.txt pip install -r requirements.txt\n"
                f"{port_prefix_bat}{run_win}\n"
            )
            return sh_body, bat_body

        # 14. Node.js / React / Vue / Svelte
        if stack == 'node':
            has_pkg = 'package.json' in all_files
            if has_pkg:
                node_cmd = cls._find_node_script(all_files)
                pkg_raw = (all_files.get('package.json') or '').lower()
                if port and 'vite' in pkg_raw and node_cmd == 'npm run dev':
                    run_sh_cmd = f"PORT={port} npm run dev -- --port {port}"
                    run_bat_cmd = f"set \"PORT={port}\"\ncall npm run dev -- --port {port}"
                elif port:
                    run_sh_cmd = f"PORT={port} {node_cmd}"
                    run_bat_cmd = f"set \"PORT={port}\"\ncall {node_cmd}"
                else:
                    run_sh_cmd = node_cmd
                    run_bat_cmd = f"call {node_cmd}"
                sh_body = (
                    f"echo 'Starting {display_title}...'\n"
                    "if ! command -v node >/dev/null 2>&1 || ! command -v npm >/dev/null 2>&1; then\n"
                    "    echo '[ERROR] Node.js and npm are required. Install Node.js from https://nodejs.org/'\n"
                    "    exit 1\n"
                    "fi\n"
                    "npm install\n"
                    f"{run_sh_cmd}\n"
                )
                bat_body = (
                    f"echo Starting {display_title}...\n"
                    "where npm >nul 2>nul || (echo [ERROR] Node.js/npm not found. Install from https://nodejs.org/ & exit /b 1)\n"
                    "call npm install\n"
                    f"{run_bat_cmd}\n"
                )
                return sh_body, bat_body
            entry_js = next((f for f in ('server.js', 'index.js', 'app.js') if f in all_files), 'index.js')
            p_sh = f"PORT={port} " if port else ""
            p_bat = f"set \"PORT={port}\"\n" if port else ""
            sh_body = (
                f"echo 'Starting {display_title}...'\n"
                "if ! command -v node >/dev/null 2>&1; then\n"
                "    echo '[ERROR] Node.js is required. Install Node.js from https://nodejs.org/'\n"
                "    exit 1\n"
                "fi\n"
                f"{p_sh}node {entry_js}\n"
            )
            bat_body = (
                f"echo Starting {display_title}...\n"
                "where node >nul 2>nul || (echo [ERROR] Node.js not found. Install from https://nodejs.org/ & exit /b 1)\n"
                f"{p_bat}node {entry_js}\n"
            )
            return sh_body, bat_body

        # 15. Static HTML
        if stack == 'static_html':
            p_num = port or 8000
            sh_body = (
                f"echo 'Serving Static HTML Project: {display_title}...'\n"
                "if command -v python3 >/dev/null 2>&1; then\n"
                f"    echo 'Serving at http://127.0.0.1:{p_num}'\n"
                f"    python3 -m http.server {p_num}\n"
                "elif command -v python >/dev/null 2>&1; then\n"
                f"    echo 'Serving at http://127.0.0.1:{p_num}'\n"
                f"    python -m http.server {p_num}\n"
                "elif command -v open >/dev/null 2>&1 && [ -f \"index.html\" ]; then\n"
                "    open index.html\n"
                "elif command -v xdg-open >/dev/null 2>&1 && [ -f \"index.html\" ]; then\n"
                "    xdg-open index.html\n"
                "else\n"
                "    echo '[ERROR] Python 3 is not installed to run a local server. Install Python 3 or open index.html in your browser.'\n"
                "    exit 1\n"
                "fi\n"
            )
            bat_body = (
                f"echo Opening Static HTML Project: {display_title}...\n"
                "where python >nul 2>nul\n"
                "if %errorlevel% equ 0 (\n"
                f"    echo Serving at http://127.0.0.1:{p_num}\n"
                f"    python -m http.server {p_num}\n"
                ") else if exist index.html (\n"
                "    start index.html\n"
                ") else (\n"
                "    echo [ERROR] Python not found and index.html missing. Install Python from https://www.python.org/\n"
                "    exit /b 1\n"
                ")\n"
            )
            return sh_body, bat_body

        return "", ""

    @classmethod
    def _apply_fallback_harness(cls, existing_files: dict, new_files: dict, project_name: str, verification_summary: str = None, has_errors: bool = False):
        """
        Guarantees that every downloaded project has stack-appropriate runners,
        .gitignore, and README without ever overwriting generated project files.
        """
        all_files = {**existing_files, **new_files}
        display_title = project_name.replace('_', ' ')
        subprojects = cls._detect_subprojects(all_files)
        stack = 'subprojects' if subprojects else cls.detect_stack(all_files)

        # Multi-part project: reuse the exact same full per-stack setup for every part
        if stack == 'subprojects':
            if "run.sh" not in all_files:
                sh_lines = [
                    "#!/usr/bin/env bash",
                    "set -e",
                    f"echo 'Starting Multi-Part Project: {display_title}...'",
                ]
                for svc in subprojects:
                    sh_lines.append(f"echo '  - {svc["dir"]} ({svc["stack"]}): {svc["address"]}'")
                sh_lines += [
                    "PIDS=()",
                    "cleanup() { for pid in \"${PIDS[@]}\"; do kill \"$pid\" 2>/dev/null || true; done; }",
                    "trap cleanup EXIT INT TERM",
                ]
                for idx, svc in enumerate(subprojects):
                    sdir = svc['dir']
                    part_title = f"{display_title} ({sdir})" if sdir != '.' else display_title
                    sh_body, _ = cls._build_stack_scripts(svc['stack'], svc['files'], part_title, project_name, port=svc.get('port'))
                    cd_line = "" if sdir == '.' else f'cd "{sdir}"\n'
                    indented = "\n".join("    " + ln if ln else "" for ln in (cd_line + sh_body).splitlines())
                    sh_lines.append(f"run_part_{idx}() {{\n    (\n{indented}\n    )\n}}")
                for idx, svc in enumerate(subprojects):
                    if idx == len(subprojects) - 1:
                        sh_lines.append(f"run_part_{idx}")
                    else:
                        sh_lines.append(f"run_part_{idx} &")
                        sh_lines.append("PIDS+=($!)")
                new_files["run.sh"] = "\n".join(sh_lines) + "\n"

            if "run.bat" not in all_files:
                bat_lines = ["@echo off"]
                for idx in range(len(subprojects)):
                    bat_lines.append(f'if "%~1"=="__part_{idx}" goto :part_{idx}')
                bat_lines.append(f"echo Starting Multi-Part Project: {display_title}...")
                for svc in subprojects:
                    bat_lines.append(f"echo   - {svc['dir']} ({svc['stack']}): {svc['address']}")
                bg_titles = []
                for idx, svc in enumerate(subprojects):
                    sdir = svc['dir']
                    if idx == len(subprojects) - 1:
                        bat_lines.append(f'call "%~f0" __part_{idx}')
                    else:
                        title = f"DevDialogue_{sdir}_{idx}"
                        bg_titles.append(title)
                        bat_lines.append(f'start "{title}" cmd /k call "%~f0" __part_{idx}')
                for title in bg_titles:
                    bat_lines.append(f'taskkill /FI "WINDOWTITLE eq {title}*" /T /F >nul 2>nul')
                bat_lines.append("pause")
                bat_lines.append("exit /b 0")
                for idx, svc in enumerate(subprojects):
                    sdir = svc['dir']
                    part_title = f"{display_title} ({sdir})" if sdir != '.' else display_title
                    _, bat_body = cls._build_stack_scripts(svc['stack'], svc['files'], part_title, project_name, port=svc.get('port'))
                    bat_lines.append("")
                    bat_lines.append(f":part_{idx}")
                    if sdir == '.':
                        bat_lines.append('cd /d "%~dp0"')
                    else:
                        bat_lines.append(f'cd /d "%~dp0{sdir}"')
                    bat_lines.append(bat_body.rstrip("\n"))
                    bat_lines.append("exit /b %errorlevel%")
                new_files["run.bat"] = "\n".join(bat_lines) + "\n"

            if ".gitignore" not in all_files:
                new_files[".gitignore"] = (
                    "node_modules/\nvenv/\n__pycache__/\n*.py[cod]\ndist/\nbuild/\n"
                    "target/\nvendor/\n.dart_tool/\n.env\n*.log\n.DS_Store\n"
                )

        # Single-project stacks: add missing stack manifests / .gitignore, then reuse _build_stack_scripts
        elif stack != 'unknown':
            if stack == 'flutter':
                clean_proj_name = re.sub(r'[^a-zA-Z0-9_]', '_', project_name.lower()).strip('_') or 'flutter_app'
                if "pubspec.yaml" not in all_files:
                    new_files["pubspec.yaml"] = (
                        f"name: {clean_proj_name}\n"
                        f"description: {display_title} generated by DevDialogue AI\n"
                        "publish_to: 'none'\n"
                        "version: 1.0.0+1\n\n"
                        "environment:\n"
                        "  sdk: '>=3.0.0 <4.0.0'\n\n"
                        "dependencies:\n"
                        "  flutter:\n"
                        "    sdk: flutter\n"
                        "  cupertino_icons: ^1.0.6\n\n"
                        "dev_dependencies:\n"
                        "  flutter_test:\n"
                        "    sdk: flutter\n"
                        "  flutter_lints: ^3.0.0\n\n"
                        "flutter:\n"
                        "  uses-material-design: true\n"
                    )
                pubspec_content = all_files.get("pubspec.yaml", "") or new_files.get("pubspec.yaml", "")
                if pubspec_content:
                    for line in pubspec_content.splitlines():
                        m = re.match(r'^\s*-\s*(assets/[a-zA-Z0-9_\-\./]+)', line)
                        if m:
                            asset_path = m.group(1).rstrip('/')
                            gitkeep_path = f"{asset_path}/.gitkeep"
                            if not any(f.startswith(asset_path + "/") for f in all_files.keys()):
                                new_files[gitkeep_path] = ""
            elif stack == 'django':
                if "requirements.txt" not in all_files:
                    new_files["requirements.txt"] = "django>=5.0,<6.0\nrequests>=2.31.0\n"
            elif stack == 'ios_swift':
                if "project.yml" not in all_files and not any(p.endswith('.pbxproj') for p in all_files):
                    safe_name = re.sub(r'[^a-zA-Z0-9]', '', display_title) or 'App'
                    new_files["project.yml"] = (
                        f"name: {safe_name}\n"
                        "options:\n"
                        "  bundleIdPrefix: com.example\n"
                        "targets:\n"
                        f"  {safe_name}:\n"
                        "    type: application\n"
                        "    platform: iOS\n"
                        "    deploymentTarget: \"16.0\"\n"
                        "    sources: [.]\n"
                    )
            elif stack == 'go':
                if "go.mod" not in all_files:
                    new_files["go.mod"] = f"module {project_name.lower()}\n\ngo 1.22\n"
            elif stack == 'rust':
                if "Cargo.toml" not in all_files:
                    new_files["Cargo.toml"] = (
                        f'[package]\nname = "{project_name.lower()}"\nversion = "0.1.0"\nedition = "2021"\n\n[dependencies]\n'
                    )
            elif stack == 'python':
                run_unix, _, _ = cls._find_python_entry(all_files)
                if "requirements.txt" not in all_files:
                    if 'uvicorn' in run_unix:
                        new_files["requirements.txt"] = "fastapi>=0.110.0\nuvicorn>=0.28.0\nrequests>=2.31.0\n"
                    elif any('Flask(' in (c or '') for p, c in all_files.items() if p.endswith('.py')):
                        new_files["requirements.txt"] = "flask>=3.0.0\nrequests>=2.31.0\n"
                    else:
                        new_files["requirements.txt"] = "requests>=2.31.0\n"
            elif stack == 'node':
                has_any_pkg_json = any(p.rsplit('/', 1)[-1].lower() == 'package.json' for p in all_files)
                if not has_any_pkg_json:
                    entry_js = "server.js" if "server.js" in all_files else "index.js"
                    new_files["package.json"] = json.dumps({
                        "name": project_name.lower(),
                        "version": "1.0.0",
                        "description": f"{display_title} generated by DevDialogue AI",
                        "main": entry_js,
                        "scripts": {
                            "start": f"node {entry_js}",
                            "dev": f"nodemon {entry_js}" if entry_js == "server.js" else f"node {entry_js}"
                        },
                        "dependencies": {
                            "express": "^4.19.2",
                            "cors": "^2.8.5"
                        }
                    }, indent=2)

            merged_for_scripts = {**all_files, **new_files}
            sh_body, bat_body = cls._build_stack_scripts(stack, merged_for_scripts, display_title, project_name)
            if "run.sh" not in all_files and sh_body:
                new_files["run.sh"] = "#!/usr/bin/env bash\nset -e\n" + sh_body
            if "run.bat" not in all_files and bat_body:
                new_files["run.bat"] = "@echo off\n" + bat_body + "pause\n"

            gitignore_map = {
                'flutter': ".dart_tool/\n.packages\nbuild/\n.pub/\n*.lock\n.flutter-plugins\n.flutter-plugins-dependencies\n",
                'laravel': "/vendor/\n/node_modules/\n.env\n/storage/*.key\n/public/build/\n/public/hot\n*.log\n",
                'rails': "/log/*\n/tmp/*\n/storage/*\n/db/*.sqlite3\n.env\n/node_modules/\n",
                'django': "venv/\n__pycache__/\n*.py[cod]\ndb.sqlite3\n*.log\n.DS_Store\n",
                'python': "venv/\n__pycache__/\n*.py[cod]\ndb.sqlite3\n*.log\n.DS_Store\n",
                'android_kotlin': ".gradle/\nbuild/\napp/build/\nlocal.properties\n*.iml\n.idea/\n*.apk\n*.aab\n",
                'ios_swift': ".build/\nDerivedData/\n*.xcuserstate\n*.xcworkspace/xcuserdata/\n.DS_Store\n",
                'dotnet': "bin/\nobj/\n.vs/\n*.user\n*.suo\n",
                'spring_java': "target/\nbuild/\nout/\n.gradle/\n*.class\n*.jar\n.idea/\n",
                'php': "vendor/\n.env\n*.log\n",
                'ruby': ".bundle/\nvendor/bundle/\n*.gem\n.env\n",
                'go': "*.exe\n*.exe~\n*.dll\n*.so\n*.dylib\n",
                'rust': "target/\nCargo.lock\n",
                'c_cpp': "build/\n*.o\n*.obj\n*.exe\napp\n",
                'node': "node_modules/\ndist/\nbuild/\n.env\n*.log\n.DS_Store\n",
                'static_html': ".DS_Store\nThumbs.db\n*.log\n",
            }
            if ".gitignore" not in all_files and stack in gitignore_map:
                new_files[".gitignore"] = gitignore_map[stack]

        # Ensure turnkey README.md exists (never overwrite an existing generated README.md)
        all_final_files = {**existing_files, **new_files}
        if "README.md" not in existing_files:
            new_files["README.md"] = cls._build_turnkey_readme(
                display_title=display_title,
                all_files=all_final_files,
                stack=stack,
                verification_summary=verification_summary,
                has_errors=has_errors,
            )

    @classmethod
    def _build_verification_section(cls, all_files: dict, verification_summary: str = None) -> str:
        if verification_summary and 'Checked with a compiler/analyzer' in verification_summary:
            return f"## Verification Summary\n\n{verification_summary}\n"
        try:
            from generator.verifier import StaticVerifier
            from generator.repair import CodeRepairEngine
            static_res = StaticVerifier.verify_project(all_files)
            breakdown = CodeRepairEngine.build_verification_breakdown(
                files=all_files,
                static_verif=static_res,
                runtime_res=None,
            )
            return f"## Verification Summary\n\n{CodeRepairEngine.format_verification_breakdown(breakdown)}\n"
        except Exception:
            return ""

    @classmethod
    def _build_manual_command(cls, all_files: dict, stack: str, port: int = None) -> str:
        if stack == 'subprojects':
            subprojects = cls._detect_subprojects(all_files)
            cmds = []
            for svc in subprojects:
                sdir = svc['dir']
                manual = svc.get('manual', './run.sh')
                cmds.append(manual if sdir == '.' else f"cd {sdir} && {manual}")
            return "\n".join(cmds) if cmds else "./run.sh"

        if stack == 'spring_java':
            pom_paths = [p for p in all_files if p.rsplit('/', 1)[-1].lower() == 'pom.xml']
            if pom_paths:
                pom_content = "\n".join(all_files.get(p, '') or '' for p in pom_paths).lower()
                mvn = './mvnw' if 'mvnw' in all_files else 'mvn'
                if 'spring-boot' in pom_content or 'org.springframework.boot' in pom_content:
                    return f"SERVER_PORT={port} {mvn} spring-boot:run" if port else f"{mvn} spring-boot:run"
                main_class = cls._find_java_main_class(all_files)
                return f"{mvn} compile && java -cp target/classes {main_class}"
            if any(p.lower().endswith(('build.gradle', 'build.gradle.kts')) for p in all_files):
                gradle = './gradlew' if 'gradlew' in all_files else 'gradle'
                return f"{gradle} bootRun"
            main_class = cls._find_java_main_class(all_files)
            return f"mkdir -p out && javac -d out $(find . -name '*.java') && java -cp out {main_class}"

        if stack == 'c_cpp':
            if any(p.rsplit('/', 1)[-1] == 'CMakeLists.txt' for p in all_files):
                target = cls._find_cmake_target(all_files)
                return f"cmake -S . -B build && cmake --build build && ./build/{target}"
            if any(p.rsplit('/', 1)[-1].lower() == 'makefile' for p in all_files):
                return "make"
            is_cpp = any(p.endswith(('.cpp', '.cc', '.cxx', '.hpp', '.hxx')) for p in all_files)
            comp = 'g++' if is_cpp else 'gcc'
            ext = '*.cpp' if is_cpp else '*.c'
            return f"{comp} $(find . -name '{ext}') -o app && ./app"

        if stack == 'php':
            p_num = port or 8000
            return f"php -S localhost:{p_num} -t public" if any(p.startswith('public/') for p in all_files) else f"php -S localhost:{p_num}"

        if stack == 'ruby':
            rb_files = sorted(p for p in all_files if p.endswith('.rb'))
            entry_rb = next((c for c in ('app.rb', 'main.rb', 'server.rb') if c in all_files), rb_files[0] if rb_files else 'main.rb')
            return f"bundle install && bundle exec ruby {entry_rb}" if 'Gemfile' in all_files else f"ruby {entry_rb}"

        p_num = port or 8000
        if stack == 'django':
            app_labels = cls._find_django_app_labels(all_files)
            makemig = f"python manage.py makemigrations {' '.join(app_labels)} && " if app_labels else ""
            return (
                "python3 -m venv venv && source venv/bin/activate && "
                f"pip install -r requirements.txt && {makemig}python manage.py migrate && "
                f"python manage.py runserver 127.0.0.1:{p_num}"
            )
        if stack == 'python':
            run_unix = cls._find_python_entry(all_files, port=p_num)[0]
            return f"python3 -m venv venv && source venv/bin/activate && pip install -r requirements.txt && {run_unix}"

        static_cmds = {
            'flutter': 'flutter pub get && flutter run',
            'laravel': f"composer install && php artisan serve --host=127.0.0.1 --port={p_num}" if port else 'composer install && php artisan serve',
            'rails': f"bundle install && bundle exec rails server -p {port}" if port else 'bundle install && bundle exec rails server',
            'node': f"npm install && {cls._find_node_script(all_files)}",
            'static_html': f'python3 -m http.server {p_num}',
            'dotnet': 'dotnet restore && dotnet run',
            'android_kotlin': './gradlew installDebug',
            'ios_swift': 'xcodegen generate --spec project.yml && xcodebuild -sdk iphonesimulator build',
            'go': 'go run .',
            'rust': 'cargo run',
        }
        return static_cmds.get(stack, './run.sh')

    @classmethod
    def _build_python_manual_section(cls, all_files: dict, stack: str, port: int = None) -> str:
        p_num = port or 8000
        if stack == 'django':
            app_labels = cls._find_django_app_labels(all_files)
            mm_line = f"python manage.py makemigrations {' '.join(app_labels)}\n" if app_labels else ""
            tail = f"{mm_line}python manage.py migrate\npython manage.py runserver 127.0.0.1:{p_num}"
        else:
            tail = cls._find_python_entry(all_files, port=p_num)[0]
        unix_block = (
            "python3 -m venv venv\n"
            "source venv/bin/activate\n"
            "pip install -r requirements.txt\n"
            f"{tail}"
        )
        win_block = (
            "python -m venv venv\n"
            "venv\\Scripts\\activate.bat\n"
            "pip install -r requirements.txt\n"
            f"{tail}"
        )
        return (
            "## Option 2: Manual Terminal Run\n\n"
            "- **macOS / Linux**:\n"
            "  ```bash\n"
            + "\n".join(f"  {ln}" for ln in unix_block.splitlines()) + "\n"
            "  ```\n"
            "- **Windows**:\n"
            "  ```cmd\n"
            + "\n".join(f"  {ln}" for ln in win_block.splitlines()) + "\n"
            "  ```"
        )

    @classmethod
    def _build_multipart_manual_section(cls, all_files: dict) -> str:
        subprojects = cls._detect_subprojects(all_files)
        if not subprojects:
            return "## Option 2: Manual Terminal Run\n\n```bash\n./run.sh\n```"

        lines = [
            "## Option 2: Manual Terminal Run",
            "",
            "Open a new terminal for each part:",
        ]
        for svc in subprojects:
            sdir = svc['dir']
            stack = svc['stack']
            pfiles = svc['files']
            port = svc.get('port')
            title = "Root" if sdir == '.' else sdir
            lines.append("")
            lines.append(f"### {title} ({stack}) — {svc['address']}")
            lines.append("")

            cd_unix = "" if sdir == '.' else f"cd {sdir}\n"
            cd_win = "" if sdir == '.' else f"cd {sdir}\n"

            if stack in ('django', 'python'):
                p_num = port or 8000
                if stack == 'django':
                    app_labels = cls._find_django_app_labels(pfiles)
                    mm_line = f"python manage.py makemigrations {' '.join(app_labels)}\n" if app_labels else ""
                    tail = f"{mm_line}python manage.py migrate\npython manage.py runserver 127.0.0.1:{p_num}"
                else:
                    tail = cls._find_python_entry(pfiles, port=p_num)[0]
                unix_cmds = f"{cd_unix}python3 -m venv venv\nsource venv/bin/activate\npip install -r requirements.txt\n{tail}"
                win_cmds = f"{cd_win}python -m venv venv\nvenv\\Scripts\\activate.bat\npip install -r requirements.txt\n{tail}"
            else:
                manual_cmd = svc.get('manual') or cls._build_manual_command(pfiles, stack, port=port)
                unix_cmds = manual_cmd if sdir == '.' else f"cd {sdir} && {manual_cmd}"
                win_cmds = manual_cmd if sdir == '.' else f"cd {sdir} && {manual_cmd}"

            lines.append("- **macOS / Linux**:")
            lines.append("  ```bash")
            for ln in unix_cmds.splitlines():
                lines.append(f"  {ln}")
            lines.append("  ```")
            lines.append("- **Windows**:")
            lines.append("  ```cmd")
            for ln in win_cmds.splitlines():
                lines.append(f"  {ln}")
            lines.append("  ```")

        return "\n".join(lines)

    @classmethod
    def _build_turnkey_readme(cls, display_title: str, all_files: dict, stack: str = 'unknown', verification_summary: str = None, has_errors: bool = False, **kwargs) -> str:
        files_list = "\n".join([f"- `{p}`" for p in sorted(all_files.keys()) if p != "README.md"])
        verif_section = cls._build_verification_section(all_files, verification_summary=verification_summary)
        verif_block = f"\n---\n\n{verif_section}" if verif_section else ""

        if not has_errors and verification_summary and 'verification issue(s) remain' in verification_summary:
            has_errors = True

        stack_labels = {
            'subprojects': 'Multi-Folder Full-Stack',
            'flutter': 'Flutter (Dart)',
            'laravel': 'Laravel (PHP)',
            'rails': 'Ruby on Rails',
            'django': 'Python (Django)',
            'python': 'Python',
            'node': 'Node.js',
            'static_html': 'Static HTML',
            'spring_java': 'Java',
            'php': 'PHP',
            'ruby': 'Ruby',
            'dotnet': '.NET (C#)',
            'android_kotlin': 'Android (Kotlin)',
            'ios_swift': 'iOS (Swift)',
            'go': 'Go (Golang)',
            'rust': 'Rust',
            'c_cpp': 'C / C++',
        }

        if stack == 'unknown' or stack not in stack_labels:
            return (
                f"# {display_title}\n\n"
                "Generated by **DevDialogue AI** — Lead Systems Architect.\n\n"
                "## Included Project Files\n\n"
                f"{files_list}\n"
                f"{verif_block}"
            )

        label = stack_labels[stack]
        if stack == 'subprojects':
            manual_section = cls._build_multipart_manual_section(all_files)
        elif stack in ('django', 'python'):
            manual_section = cls._build_python_manual_section(all_files, stack)
        else:
            manual_cmd = cls._build_manual_command(all_files, stack)
            manual_section = (
                "## Option 2: Manual Terminal Run\n\n"
                "```bash\n"
                f"{manual_cmd}\n"
                "```"
            )
        intro_line = (
            f"This project is a **{label}** application. Verification issues remain and should be reviewed before running."
            if has_errors
            else f"This project is a complete **{label}** application ready to run in any IDE or terminal."
        )
        return (
            f"# {display_title}\n\n"
            "Generated by **DevDialogue AI** — Lead Systems Architect.\n\n"
            f"{intro_line}\n\n"
            "---\n\n"
            "## Option 1: 1-Click Startup (Recommended)\n\n"
            "- **macOS / Linux**:\n"
            "  ```bash\n"
            "  ./run.sh\n"
            "  ```\n"
            "- **Windows**:\n"
            "  ```cmd\n"
            "  run.bat\n"
            "  ```\n\n"
            "---\n\n"
            f"{manual_section}\n\n"
            "---\n\n"
            "## Architecture & File Breakdown\n\n"
            f"{files_list}\n"
            f"{verif_block}"
        )


