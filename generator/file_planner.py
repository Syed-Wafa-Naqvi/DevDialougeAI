import json
import re
from generator.planner import PlanGenerator
from generator.path_safety import PathSafetyManager


class FilePlanner:
    STACK_FALLBACKS = {
        'android_kotlin': [
            "settings.gradle.kts",
            "build.gradle.kts",
            "app/build.gradle.kts",
            "app/src/main/AndroidManifest.xml",
            "app/src/main/java/com/example/app/MainActivity.kt",
        ],
        'ios_swiftui': [
            "project.yml",
            "Sources/App.swift",
            "Sources/ContentView.swift",
            "Resources/Info.plist",
        ],
        'laravel': [
            "composer.json",
            ".env.example",
            "routes/web.php",
            "app/Http/Controllers/HomeController.php",
            "app/Models/Item.php",
            "resources/views/welcome.blade.php",
        ],
        'rails': [
            "Gemfile",
            "config/routes.rb",
            "app/controllers/home_controller.rb",
            "app/models/item.rb",
            "app/views/home/index.html.erb",
        ],
        'spring_boot': [
            "pom.xml",
            "src/main/resources/application.properties",
            "src/main/java/com/app/Application.java",
            "src/main/java/com/app/controller/ApiController.java",
        ],
        'aspnet_core': [
            "App.csproj",
            "Program.cs",
            "appsettings.json",
            "Controllers/HomeController.cs",
            "Models/Item.cs",
        ],
        'php': [
            "public/index.php",
            "src/Router.php",
            "src/Controller.php",
        ],
        'vue': [
            "package.json",
            "index.html",
            "vite.config.js",
            "src/main.js",
            "src/App.vue",
            "src/components/MainView.vue",
        ],
        'svelte': [
            "package.json",
            "index.html",
            "vite.config.js",
            "src/main.js",
            "src/App.svelte",
            "src/lib/MainView.svelte",
        ],
        'go': [
            "go.mod",
            "main.go",
            "handlers/api.go",
            "models/data.go",
        ],
        'rust': [
            "Cargo.toml",
            "src/main.rs",
            "src/models.rs",
        ],
        'fastapi': [
            "main.py",
            "models.py",
            "schemas.py",
            "database.py",
        ],
        'flask': [
            "app.py",
            "models.py",
            "templates/index.html",
        ],
        'python': [
            "main.py",
            "utils.py",
            "requirements.txt",
        ],
        'node': [
            "package.json",
            "server.js",
            "models/User.js",
            "routes/api.js",
            "public/index.html",
        ],
        'ruby': [
            "Gemfile",
            "app.rb",
            "lib/service.rb",
        ],
        'django': [
            "models.py",
            "views.py",
            "templates/index.html",
        ],
    }

    _MOBILE_STACKS = {'flutter', 'android_kotlin', 'ios_swiftui'}
    _FRONTEND_STACKS = {'vue', 'svelte', 'node'}

    @classmethod
    def _fallback_for_stack(cls, stack_key: str, ts_lower: str) -> list:
        if stack_key == 'flutter':
            if "snake" in ts_lower or "game" in ts_lower:
                return [
                    "pubspec.yaml",
                    "lib/main.dart",
                    "lib/models/point.dart",
                    "lib/providers/game_provider.dart",
                    "lib/screens/game_screen.dart",
                    "test/widget_test.dart",
                ]
            return [
                "pubspec.yaml",
                "lib/main.dart",
                "lib/models/task.dart",
                "lib/screens/home_screen.dart",
                "lib/widgets/task_tile.dart",
                "test/widget_test.dart",
            ]
        return list(cls.STACK_FALLBACKS.get(stack_key, []))

    @classmethod
    def get_module_list(cls, tech_stack: str = "django", provider_name: str = None, session=None, user=None) -> list:
        ts_lower = (tech_stack or "").lower()
        detected_stacks, _ = PlanGenerator.detect_stacks_from_text(tech_stack or "")
        detected_stack = detected_stacks[0] if detected_stacks else None

        # If a full requirements summary was passed, attempt dynamic LLM planning if available
        known_short = {
            "django", "flutter", "fastapi", "flask", "go", "golang", "rust",
            "laravel", "rails", "spring", "spring boot", "kotlin", "android",
            "swift", "ios", "php", "vue", "svelte", "dotnet", "aspnet", "ruby",
        }
        if len(tech_stack or "") > 50 and ts_lower.strip() not in known_short:
            try:
                from llm_engine.router import LLMRouter
                stack_hints = [PlanGenerator.STACK_RULES[s] for s in detected_stacks if s in PlanGenerator.STACK_RULES]
                stack_hint = ("\n\n" + "\n\n".join(stack_hints)) if stack_hints else ""
                prompt = (
                    "Plan the necessary source code and configuration files for this software project.\n\n"
                    f"PROJECT SPECIFICATION:\n{tech_stack}{stack_hint}\n\n"
                    "INSTRUCTIONS:\n"
                    "Return ONLY a JSON array of relative file paths (e.g. [\"pubspec.yaml\", \"lib/main.dart\", ...]). "
                    "Do NOT return markdown or explanation, just the JSON array."
                )
                system_prompt = "You are an automated file structure planner. Output a valid JSON array of relative file paths."
                resp = LLMRouter.generate(
                    prompt=prompt,
                    system_prompt=system_prompt,
                    provider_name=provider_name,
                    purpose='plan',
                    session=session,
                    user=user,
                )
                match = re.search(r'\[\s*".*?"\s*\]', resp, re.DOTALL)
                if match:
                    parsed = json.loads(match.group(0))
                    if isinstance(parsed, list) and len(parsed) >= 2:
                        cleaned = []
                        for p in parsed:
                            if not isinstance(p, str):
                                continue
                            candidate = p.strip().lstrip('/')
                            if candidate.endswith(('.png', '.jpg', '.ico')):
                                continue
                            try:
                                cleaned.append(PathSafetyManager.validate_path(candidate))
                            except Exception:
                                continue
                        # Ensure a non-Django stack did not get a generic Django mock response
                        if len(cleaned) >= 2:
                            if detected_stacks and not all(s in ('django', 'fastapi', 'flask', 'python') for s in detected_stacks):
                                if all(p.endswith('.py') or p == 'templates/index.html' for p in cleaned):
                                    cleaned = []
                            if len(cleaned) >= 2:
                                return cleaned
            except Exception:
                pass

        # Multi-part project fallback: place each part in its own folder (mobile/, frontend/, backend/)
        if len(detected_stacks) > 1:
            combined = []
            used_dirs = set()
            for s in detected_stacks:
                if s in cls._MOBILE_STACKS:
                    folder = 'mobile'
                elif s in cls._FRONTEND_STACKS:
                    folder = 'frontend'
                else:
                    folder = 'backend'
                if folder in used_dirs:
                    folder = s
                used_dirs.add(folder)
                for rel_file in cls._fallback_for_stack(s, ts_lower):
                    combined.append(f"{folder}/{rel_file}")
            if combined:
                return combined

        # Single-stack contextual fallbacks
        if detected_stack:
            fb = cls._fallback_for_stack(detected_stack, ts_lower)
            if fb:
                return fb

        # C/C++ or static HTML checks
        if re.search(r'\b(c\+\+|cpp|cmake)\b', ts_lower):
            return ["CMakeLists.txt", "main.cpp", "include/app.hpp"]
        if re.search(r'\b(static\s+html|html/css|plain\s+html)\b', ts_lower):
            return ["index.html", "styles.css", "app.js"]

        # Default Django / Python stack only when no other stack was requested
        return ["models.py", "views.py", "templates/index.html"]



