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

    @classmethod
    def get_module_list(cls, tech_stack: str = "django", provider_name: str = None, session=None, user=None) -> list:
        ts_lower = (tech_stack or "").lower()
        detected_stack, _ = PlanGenerator.detect_stack_from_text(tech_stack or "")

        # If a full requirements summary was passed, attempt dynamic LLM planning if available
        known_short = {
            "django", "flutter", "fastapi", "flask", "go", "golang", "rust",
            "laravel", "rails", "spring", "spring boot", "kotlin", "android",
            "swift", "ios", "php", "vue", "svelte", "dotnet", "aspnet", "ruby",
        }
        if len(tech_stack or "") > 50 and ts_lower.strip() not in known_short:
            try:
                from llm_engine.router import LLMRouter
                stack_hint = ""
                if detected_stack and detected_stack in PlanGenerator.STACK_RULES:
                    stack_hint = f"\n\n{PlanGenerator.STACK_RULES[detected_stack]}"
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
                            if detected_stack and detected_stack not in ('django', 'fastapi', 'flask', 'python'):
                                if all(p.endswith('.py') or p == 'templates/index.html' for p in cleaned):
                                    cleaned = []
                            if len(cleaned) >= 2:
                                return cleaned
            except Exception:
                pass

        # Contextual stack-aware fallbacks
        if detected_stack == 'flutter':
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

        if detected_stack in cls.STACK_FALLBACKS:
            return list(cls.STACK_FALLBACKS[detected_stack])

        # C/C++ or static HTML checks
        if re.search(r'\b(c\+\+|cpp|cmake)\b', ts_lower):
            return ["CMakeLists.txt", "main.cpp", "include/app.hpp"]
        if re.search(r'\b(static\s+html|html/css|plain\s+html)\b', ts_lower):
            return ["index.html", "styles.css", "app.js"]

        # Default Django / Python stack only when no other stack was requested
        return ["models.py", "views.py", "templates/index.html"]



