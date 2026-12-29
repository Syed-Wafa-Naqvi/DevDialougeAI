import re
from graphlib import TopologicalSorter, CycleError
from generator.path_safety import PathSafetyManager, PathSafetyError

class PlanValidationError(ValueError):
    """Raised when a ProjectPlan JSON fails architectural contract validation."""
    pass

class PlanValidator:
    ALLOWED_COMMAND_PATTERNS = [
        r'^python\s+manage\.py\s+check.*$',
        r'^python\s+manage\.py\s+test.*$',
        r'^python\s+-m\s+pytest.*$',
        r'^python\s+-m\s+py_compile.*$',
        r'^pytest.*$',
        r'^npm\s+test.*$',
        r'^python\s+manage\.py\s+makemigrations\s+--check.*$',
    ]

    @classmethod
    def is_command_allowed(cls, cmd: str) -> bool:
        if not cmd or not isinstance(cmd, str):
            return False
        cmd_clean = cmd.strip()
        return any(re.match(pattern, cmd_clean) for pattern in cls.ALLOWED_COMMAND_PATTERNS)

    @classmethod
    def validate_and_sort_plan(cls, plan_data: dict) -> dict:
        """
        Validates the project plan dictionary and returns a dict containing:
        - 'clean_plan': normalized, sanitized plan data dict
        - 'generation_order': topologically sorted list of file paths
        Raises PlanValidationError if validation fails.
        """
        if not isinstance(plan_data, dict):
            raise PlanValidationError("Plan must be a JSON object.")

        files = plan_data.get('files')
        if not isinstance(files, list) or not files:
            raise PlanValidationError("Plan must contain a non-empty 'files' array.")

        PathSafetyManager.validate_project_file_count(len(files), adding=0)

        path_to_file = {}
        dependency_graph = {}
        errors = []

        # 1. Validate file paths & exports
        for idx, file_info in enumerate(files):
            if not isinstance(file_info, dict):
                errors.append(f"File #{idx+1}: must be a JSON object.")
                continue

            raw_path = file_info.get('path')
            try:
                clean_path = PathSafetyManager.validate_path(raw_path)
            except PathSafetyError as e:
                errors.append(f"File #{idx+1} ({raw_path}): {str(e)}")
                continue

            if clean_path in path_to_file:
                errors.append(f"Duplicate file path in plan: '{clean_path}'")
                continue

            # Validate exports uniqueness
            exports = file_info.get('exports', [])
            export_names = set()
            for exp in exports:
                if isinstance(exp, dict) and 'name' in exp:
                    name = exp['name']
                    if name in export_names:
                        errors.append(f"File '{clean_path}': duplicate export name '{name}'.")
                    export_names.add(name)

            file_info['path'] = clean_path
            path_to_file[clean_path] = file_info

        if errors:
            raise PlanValidationError("Plan validation failed:\n" + "\n".join(errors))

        # 2. Validate dependencies existence & build graph
        for clean_path, file_info in path_to_file.items():
            deps = file_info.get('depends_on', [])
            clean_deps = []
            for dep in deps:
                try:
                    clean_dep = PathSafetyManager.validate_path(dep)
                except PathSafetyError as e:
                    errors.append(f"File '{clean_path}' dependency '{dep}': {str(e)}")
                    continue

                if clean_dep not in path_to_file:
                    errors.append(f"File '{clean_path}' depends on '{clean_dep}', which is not defined in the plan.")
                else:
                    clean_deps.append(clean_dep)

            file_info['depends_on'] = clean_deps
            dependency_graph[clean_path] = set(clean_deps)

        if errors:
            raise PlanValidationError("Dependency validation failed:\n" + "\n".join(errors))

        # 3. Topological Sort (Cycle Detection)
        try:
            sorter = TopologicalSorter(dependency_graph)
            generation_order = list(sorter.static_order())
        except CycleError as e:
            cycle_nodes = " -> ".join(str(node) for node in e.args[1]) if len(e.args) > 1 else str(e)
            raise PlanValidationError(f"Dependency cycle detected in plan files: {cycle_nodes}")

        # 4. Filter check/test commands against allowlist
        check_cmds = [cmd for cmd in plan_data.get('check_commands', []) if cls.is_command_allowed(cmd)]
        test_cmds = [cmd for cmd in plan_data.get('test_commands', []) if cls.is_command_allowed(cmd)]

        plan_data['check_commands'] = check_cmds
        plan_data['test_commands'] = test_cmds

        return {
            'clean_plan': plan_data,
            'generation_order': generation_order
        }

class PlanGenerator:
    STACK_RULES = {
        'flutter': (
            "STACK RULES (Flutter / Dart):\n"
            "- Required files: pubspec.yaml, lib/main.dart, plus organized models/screens/widgets under lib/ and test/widget_test.dart.\n"
            "- Use Material 3 widgets, single source for shared enums, public cross-file members (no leading underscore), and built-in Material/Cupertino icons."
        ),
        'android_kotlin': (
            "STACK RULES (Android / Kotlin + Jetpack Compose):\n"
            "- Required files: settings.gradle.kts, build.gradle.kts, app/build.gradle.kts, app/src/main/AndroidManifest.xml, and app/src/main/java/<package>/MainActivity.kt.\n"
            "- Use Jetpack Compose with Material3, Kotlin DSL Gradle scripts, and valid package declarations. Do not include .jar binaries."
        ),
        'ios_swiftui': (
            "STACK RULES (iOS / SwiftUI):\n"
            "- Required files: project.yml (XcodeGen spec), Sources/<AppName>App.swift (@main), Sources/ContentView.swift, Resources/Info.plist.\n"
            "- Use XcodeGen project.yml to define targets and settings. Do NOT generate raw .pbxproj files."
        ),
        'spring_boot': (
            "STACK RULES (Java / Spring Boot):\n"
            "- Required files: pom.xml (or build.gradle), src/main/resources/application.properties, src/main/java/<package>/Application.java (@SpringBootApplication), plus controller/service/repository/model classes.\n"
            "- Target Spring Boot 3.x (jakarta.* imports) with standard Maven/Gradle directory layout."
        ),
        'laravel': (
            "STACK RULES (PHP / Laravel):\n"
            "- Required files: composer.json (requiring laravel/framework), .env.example, routes/web.php (or routes/api.php), app/Http/Controllers/..., app/Models/..., database/migrations/..., and resources/views/... for web apps.\n"
            "- Follow PSR-4 namespaces under App\\, Eloquent ORM models, and Laravel routing."
        ),
        'rails': (
            "STACK RULES (Ruby on Rails):\n"
            "- Required files: Gemfile (including gem 'rails'), config/routes.rb, app/controllers/..., app/models/..., app/views/..., and db/migrate/....\n"
            "- Follow Rails MVC conventions, RESTful routes, and ActiveRecord migrations."
        ),
        'aspnet_core': (
            "STACK RULES (C# / ASP.NET Core):\n"
            "- Required files: <AppName>.csproj (Microsoft.NET.Sdk.Web, net8.0), Program.cs, appsettings.json, plus Controllers/ and Models/ (or minimal API endpoints).\n"
            "- Use clean C# namespaces, dependency injection, and nullable reference types."
        ),
        'php': (
            "STACK RULES (Plain PHP):\n"
            "- Required files: public/index.php (or index.php), plus modular src/ classes and templates/ views.\n"
            "- Use modern PHP 8.x with strict types and PDO prepared statements for database access."
        ),
        'vue': (
            "STACK RULES (Vue 3 + Vite):\n"
            "- Required files: package.json (with vue, vite, @vitejs/plugin-vue, and \"dev\": \"vite\"), index.html, vite.config.js (or .ts), src/main.js (or .ts), src/App.vue, and src/components/....\n"
            "- Use Vue 3 <script setup> single-file components."
        ),
        'svelte': (
            "STACK RULES (Svelte + Vite):\n"
            "- Required files: package.json (with svelte, vite, @sveltejs/vite-plugin-svelte, and \"dev\": \"vite\"), index.html, vite.config.js (or .ts), src/main.js (or .ts), src/App.svelte, and src/lib/....\n"
            "- Use clean Svelte components and reactive stores."
        ),
        'django': (
            "STACK RULES (Python / Django):\n"
            "- Required files: manage.py, project settings/urls, app models.py, views.py, urls.py, templates/, and requirements.txt.\n"
            "- Use select_related/prefetch_related to avoid N+1 queries and include Django tests."
        ),
        'fastapi': (
            "STACK RULES (Python / FastAPI):\n"
            "- Required files: main.py (exposing FastAPI app), models.py, schemas.py, database.py, and requirements.txt."
        ),
        'flask': (
            "STACK RULES (Python / Flask):\n"
            "- Required files: app.py, models.py, templates/, and requirements.txt."
        ),
        'python': (
            "STACK RULES (Python):\n"
            "- Required files: main.py (or focused entry script), modular helper modules, and requirements.txt if third-party packages are used."
        ),
        'node': (
            "STACK RULES (Node.js / JavaScript / TypeScript):\n"
            "- Required files: package.json (with accurate scripts such as \"start\" or \"dev\"), entry point (e.g. server.js or src/main.tsx), and organized routes/components."
        ),
        'go': (
            "STACK RULES (Go / Golang):\n"
            "- Required files: go.mod, main.go, and organized packages (handlers/, models/)."
        ),
        'rust': (
            "STACK RULES (Rust):\n"
            "- Required files: Cargo.toml, src/main.rs, and modular src/ files."
        ),
    }

    SYSTEM_PROMPT = (
        "You are an expert software architect. Analyze the SRS requirements summary and generate a strict JSON project plan.\n"
        "Schema:\n"
        "{\n"
        '  "project_name": "app_name",\n'
        '  "stack": {"language": "<language>", "framework": "<framework>", "database": "<database>", "other": []},\n'
        '  "files": [\n'
        '    {\n'
        '      "path": "src/main.<ext>",\n'
        '      "purpose": "Application entry point",\n'
        '      "depends_on": [],\n'
        '      "exports": [{"name": "App", "kind": "class", "signature": "class App"}]\n'
        '    }\n'
        '  ],\n'
        '  "dependencies": ["<package-or-library>"],\n'
        '  "entry_points": ["src/main.<ext>"],\n'
        '  "check_commands": [],\n'
        '  "test_commands": [],\n'
        '  "assumptions": ["<explicit assumptions>"]\n'
        "}\n"
        "Return ONLY valid JSON."
    )

    @classmethod
    def _strip_negated_techs(cls, text: str) -> str:
        raw = (text or "").strip().lower()
        return re.sub(
            r'\b(?:not|no|without|instead\s+of|avoid|don\'?t\s+use|do\s+not\s+use)\s+'
            r'(?:using\s+)?(?:flutter|dart|django|flask|fastapi|rails|ruby\s+on\s+rails|laravel|'
            r'react\s+native|react|vue\.?js|vue|svelte|kotlin|swiftui|swift|java|spring\s*boot|'
            r'php|ruby|python|golang|go|rust|node\.?js|node|express\.?js|express)\b',
            ' ',
            raw,
        )

    @classmethod
    def _matches_go(cls, t: str) -> bool:
        return bool(
            re.match(r'^\s*go\s*$', t)
            or re.search(r'\bgolang\b|\bgo\s+language\b', t)
            or re.search(r'\b(?:written\s+in|built\s+(?:in|with)|using|in)\s+go\b', t)
            or re.search(
                r'\bgo\s+(?:rest\s+api|api|backend|server|service|microservice|cli|web\s+app|project|framework|gin|fiber|echo)\b',
                t,
            )
            or re.search(
                r'\b(?:tech\s+stack|stack|language|backend|technologies)\s*:\s*(?:[^.\n]*?,\s*)?go(?:\b(?=\s*[,+/&|;.\n]|$))',
                t,
            )
            or re.search(
                r'\bgo\s*[,+/&]\s*(?:postgres|postgresql|mysql|sqlite|mongodb|redis|react|vue|svelte|flutter|docker|grpc|graphql|gin|fiber|echo)\b',
                t,
            )
            or re.search(r'(?:^|[\s\'"`(])[\w./-]+\.go\b', t)
        )

    @classmethod
    def _matches_node(cls, t: str) -> bool:
        return bool(
            re.search(r'\b(node\.?js|nodejs|next\.?js|nextjs|express\.?js|react\s+native|react|typescript|javascript|vite)\b', t)
            or re.match(r'^\s*(?:node|express)\s*$', t)
            or re.search(r'\b(?:in|using|with|built\s+with|written\s+in)\s+(?:node|express)\b', t)
            or re.search(r'\b(?:node|express)\s+(?:app|application|api|backend|server|router|middleware|framework|project|service)\b', t)
            or re.search(
                r'\bexpress\s*[+,/&]\s*(?:mongo|mongodb|postgres|postgresql|mysql|sqlite|react|vue|svelte|node|typescript|javascript|redis)\b',
                t,
            )
        )

    @classmethod
    def detect_stacks_from_text(cls, text: str) -> tuple:
        """
        Detects ALL named technologies in an SRS summary or tech stack description.
        Returns (stacks: list[str], defaulted_mobile_to_flutter: bool).
        """
        t = cls._strip_negated_techs(text)
        if not t.strip():
            return [], False

        stacks = []

        def _add(key: str):
            if key not in stacks:
                stacks.append(key)

        has_spring = bool(re.search(r'\b(spring\s*boot|springboot|spring\s+framework)\b', t))
        if has_spring:
            _add('spring_boot')
        if re.search(r'\blaravel\b', t):
            _add('laravel')
        if re.search(r'\bdjango\b', t):
            _add('django')
        if re.search(r'\bfastapi\b', t):
            _add('fastapi')
        if re.search(r'\bflask\b', t):
            _add('flask')
        if (
            re.search(r'\bruby\s+on\s+rails\b', t)
            or re.match(r'^\s*rails\s*$', t)
            or re.search(r'\b(?:in|using|with|built\s+with|written\s+in)\s+rails\b', t)
            or re.search(r'\brails\s+(?:app|application|api|backend|server|project|framework|website|web|mvc|blog|site)\b', t)
        ):
            _add('rails')
        if re.search(r'\b(asp\.?\s*net|dotnet|blazor)\b', t) or re.search(r'(?:^|[\s(/,;])(?:\.net|c#|csharp)(?:$|[\s)/,;])', t):
            _add('aspnet_core')
        if re.search(r'\b(flutter|dart)\b', t):
            _add('flutter')
        if re.search(r'\b(vue\.?js|vuejs|vue|nuxt)\b', t):
            _add('vue')
        if re.search(r'\b(sveltekit|svelte)\b', t):
            _add('svelte')

        # Native mobile (skip android_kotlin if Kotlin was paired with Spring Boot)
        if re.search(r'\b(jetpack\s+compose|native\s+android)\b', t) or (re.search(r'\bkotlin\b', t) and not has_spring):
            _add('android_kotlin')
        if (
            re.search(r'\b(swiftui|xcodegen|xcode|native\s+ios)\b', t)
            or re.match(r'^\s*swift\s*$', t)
            or re.search(r'\b(?:in|using|with|built\s+with|written\s+in)\s+swift\b', t)
            or re.search(r'\bswift\s+(?:app|application|ios|mac|macos|package|project|code|language|server|vapor|backend|api)\b', t)
            or (re.search(r'\bswift\b', t) and re.search(r'\b(ios|iphone|ipad|macos)\b', t))
        ):
            _add('ios_swiftui')

        # Languages (only add generic language if its specific framework was not already added)
        if re.search(r'\bphp\b', t) and 'laravel' not in stacks:
            _add('php')
        if re.search(r'\b(rust|cargo)\b', t):
            _add('rust')
        if cls._matches_go(t):
            _add('go')
        if cls._matches_node(t):
            # Avoid adding redundant 'node' when Vue or Svelte is the only JS mention (e.g. 'Vue.js')
            if not (('vue' in stacks or 'svelte' in stacks) and not re.search(r'\b(react|express|node\.?js|nodejs|next\.?js|nextjs)\b', t)):
                _add('node')
        if re.search(r'\bjava\b', t) and 'spring_boot' not in stacks:
            _add('spring_boot')
        if re.search(r'\bruby\b', t) and 'rails' not in stacks:
            _add('ruby')
        if re.search(r'\bpython\b', t) and not any(k in stacks for k in ('django', 'fastapi', 'flask')):
            _add('python')

        if stacks:
            return stacks, False

        # Mobile app or mobile platform(s) requested with NO named technology -> default to Flutter
        if re.search(
            r'\b(mobile\s+app|mobile\s+application|smartphone\s+app|phone\s+app|cross[- ]platform\s+app|'
            r'android\s+app|android\s+application|ios\s+app|iphone\s+app|ipad\s+app)\b',
            t,
        ) or (re.search(r'\bandroid\b', t) and re.search(r'\b(ios|iphone|ipad)\b', t)):
            return ['flutter'], True

        return [], False

    @classmethod
    def detect_stack_from_text(cls, text: str) -> tuple:
        """
        Detects the primary target stack from an SRS summary or tech stack description.
        Returns (stack_key, defaulted_mobile_to_flutter: bool).
        """
        stacks, defaulted = cls.detect_stacks_from_text(text)
        return (stacks[0] if stacks else None), defaulted

    @classmethod
    def build_system_prompt(cls, srs_summary: str) -> str:
        stacks, defaulted_mobile = cls.detect_stacks_from_text(srs_summary)
        parts = [cls.SYSTEM_PROMPT]

        for stack_key in stacks:
            if stack_key in cls.STACK_RULES:
                parts.append(cls.STACK_RULES[stack_key])

        if len(stacks) > 1:
            parts.append(
                "MULTI-PART PROJECT STRUCTURE (MANDATORY):\n"
                "This project combines multiple technologies. Place each part in its own dedicated subfolder "
                "with its own dependency manifest and entry point (for example: `mobile/` for Flutter/Android/iOS, "
                "`frontend/` for React/Vue/Svelte, and `backend/` for Django/Flask/FastAPI/Laravel/Rails/Spring/Go/.NET)."
            )

        if defaulted_mobile:
            parts.append(
                "MOBILE APP DEFAULT:\n"
                "The user requested a mobile app without specifying a technology. "
                "Use Flutter (Dart) and explicitly record this choice in the \"assumptions\" array."
            )

        allowed_exts = ", ".join(sorted(PathSafetyManager.ALLOWED_EXTENSIONS))
        allowed_special = ", ".join(sorted(PathSafetyManager.ALLOWED_SPECIAL_FILES))
        allowed_dots = ", ".join(sorted(PathSafetyManager.ALLOWED_DOTFILES))
        max_files = PathSafetyManager.get_max_files_per_project()

        parts.append(
            "FILE CONSTRAINTS:\n"
            f"- Maximum files allowed: {max_files}.\n"
            f"- Allowed file extensions: {allowed_exts}.\n"
            f"- Allowed extensionless files: {allowed_special}.\n"
            f"- Allowed dotfiles (file names only, never folders): {allowed_dots}."
        )
        return "\n\n".join(parts)

    @classmethod
    def generate_plan(cls, srs_summary: str, session, provider_name: str = None) -> 'ProjectPlan':
        from llm_engine.router import LLMRouter
        from chat.models import ProjectPlan
        from generator.protocol import EditProtocolEngine

        _, defaulted_mobile = cls.detect_stack_from_text(srs_summary)
        system_prompt = cls.build_system_prompt(srs_summary)
        prompt = f"SRS Requirements Summary:\n{srs_summary}\n\nGenerate the complete multi-file project architecture plan in JSON format."

        attempts = 0
        last_error = ""

        while attempts < 3:
            attempts += 1
            curr_prompt = prompt if attempts == 1 else f"{prompt}\n\nPREVIOUS PLAN ATTEMPT FAILED VALIDATION:\n{last_error}\nFix the JSON plan to be valid."

            raw_resp = LLMRouter.generate(
                prompt=curr_prompt,
                system_prompt=system_prompt,
                provider_name=provider_name,
                purpose='plan',
                session=session,
                user=getattr(session, 'user', None)
            )

            try:
                plan_data = EditProtocolEngine.parse_payload(raw_resp)
                result = PlanValidator.validate_and_sort_plan(plan_data)
                clean_plan = result['clean_plan']
                gen_order = result['generation_order']

                if defaulted_mobile:
                    assumptions = clean_plan.get('assumptions')
                    if not isinstance(assumptions, list):
                        assumptions = []
                    if not any('flutter' in str(a).lower() for a in assumptions):
                        assumptions.append(
                            "Defaulted to Flutter for cross-platform mobile development because no specific mobile technology was named."
                        )
                    clean_plan['assumptions'] = assumptions

                latest_plan = session.plans.order_by('-version').first()
                new_version = (latest_plan.version + 1) if latest_plan else 1

                # Mark previous plans as superseded
                session.plans.filter(status='draft').update(status='superseded')

                project_plan = ProjectPlan.objects.create(
                    session=session,
                    plan_data=clean_plan,
                    generation_order=gen_order,
                    version=new_version,
                    status='draft'
                )
                return project_plan
            except Exception as e:
                last_error = str(e)

        raise PlanValidationError(f"Failed to generate a valid project plan after 3 attempts. Last error: {last_error}")

