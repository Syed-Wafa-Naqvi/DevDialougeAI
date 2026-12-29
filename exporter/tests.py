import json
import subprocess
from django.test import TestCase, Client
from django.contrib.auth.models import User
from chat.models import Session, GeneratedCode
from exporter.archiver import ZipArchiver
from exporter.harness_agent import AIHarnessPackager


class ExporterTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='exporteruser', email='exporter@example.com', password='Password123!')
        self.user.profile.is_verified = True
        self.user.profile.save()
        self.session = Session.objects.create(user=self.user, title="Test App")
        GeneratedCode.objects.create(session=self.session, module_name="models.py", code_content="# Test models")

    def test_zip_archiver(self):
        zip_bytes = ZipArchiver.create_project_zip(self.session)
        self.assertTrue(len(zip_bytes) > 0)

    def test_download_zip_api(self):
        client = Client()
        client.login(username='exporteruser', password='Password123!')
        response = client.get(f'/api/session/{self.session.id}/download/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/zip')


class MultiStackHarnessTests(TestCase):
    def _build_fallback(self, existing_files, project_name="DemoApp"):
        new_files = {}
        AIHarnessPackager._apply_fallback_harness(existing_files, new_files, project_name)
        return new_files

    def _assert_valid_bash(self, script_text, label=""):
        res = subprocess.run(
            ["bash", "-n"],
            input=script_text,
            text=True,
            capture_output=True,
        )
        self.assertEqual(
            res.returncode,
            0,
            f"bash -n failed for {label}: {res.stderr}\n---\n{script_text}",
        )

    def test_flutter_stack(self):
        files = {
            "pubspec.yaml": "name: demo\ndependencies:\n  flutter:\n    sdk: flutter\n",
            "lib/main.dart": "void main() {}",
        }
        self.assertEqual(AIHarnessPackager.detect_stack(files), "flutter")
        out = self._build_fallback(files)
        self._assert_valid_bash(out["run.sh"], "flutter")
        self.assertIn("command -v flutter", out["run.sh"])
        self.assertIn("flutter pub get", out["run.sh"])
        self.assertIn("flutter run", out["run.sh"])
        self.assertIn("flutter pub get", out["run.bat"])
        self.assertIn(".dart_tool/", out[".gitignore"])
        self.assertIn("README.md", out)

    def test_django_stack(self):
        files = {
            "manage.py": "import django\n",
            "app/models.py": "from django.db import models\n",
        }
        self.assertEqual(AIHarnessPackager.detect_stack(files), "django")
        out = self._build_fallback(files)
        self._assert_valid_bash(out["run.sh"], "django")
        self.assertIn("command -v python", out["run.sh"])
        self.assertIn("manage.py migrate", out["run.sh"])
        self.assertIn("manage.py runserver", out["run.sh"])
        self.assertIn("manage.py runserver", out["run.bat"])
        self.assertIn("__pycache__/", out[".gitignore"])

    def test_flask_runs_actual_entry_file(self):
        files = {
            "app.py": "from flask import Flask\napp = Flask(__name__)\nif __name__ == '__main__':\n    app.run()\n",
            "templates/index.html": "<h1>Hello</h1>",
        }
        self.assertEqual(AIHarnessPackager.detect_stack(files), "python")
        out = self._build_fallback(files)
        self._assert_valid_bash(out["run.sh"], "flask")
        self.assertIn("python app.py", out["run.sh"])
        self.assertNotIn("python main.py", out["run.sh"])
        self.assertIn("python app.py", out["run.bat"])

    def test_fastapi_runs_uvicorn_on_actual_module(self):
        files = {
            "server.py": "from fastapi import FastAPI\napp = FastAPI()\n",
        }
        self.assertEqual(AIHarnessPackager.detect_stack(files), "python")
        out = self._build_fallback(files)
        self._assert_valid_bash(out["run.sh"], "fastapi")
        self.assertIn("uvicorn server:app", out["run.sh"])
        self.assertIn("uvicorn server:app", out["run.bat"])

    def test_plain_python_runs_actual_entry_file(self):
        files = {
            "cli.py": "if __name__ == '__main__':\n    print('hi')\n",
        }
        self.assertEqual(AIHarnessPackager.detect_stack(files), "python")
        out = self._build_fallback(files)
        self._assert_valid_bash(out["run.sh"], "python")
        self.assertIn("python cli.py", out["run.sh"])
        self.assertNotIn("python main.py", out["run.sh"])

    def test_node_prefers_start_when_present(self):
        files = {
            "package.json": json.dumps({"name": "api", "scripts": {"start": "node index.js", "dev": "nodemon index.js"}}),
            "index.js": "console.log('ok');",
        }
        self.assertEqual(AIHarnessPackager.detect_stack(files), "node")
        out = self._build_fallback(files)
        self._assert_valid_bash(out["run.sh"], "node-start")
        self.assertIn("command -v npm", out["run.sh"])
        self.assertIn("npm install", out["run.sh"])
        self.assertIn("npm start", out["run.sh"])
        self.assertIn("npm start", out["run.bat"])
        self.assertIn("node_modules/", out[".gitignore"])

    def test_react_vite_with_only_dev_script_uses_npm_run_dev(self):
        files = {
            "package.json": json.dumps({"name": "web", "scripts": {"dev": "vite", "build": "vite build"}}),
            "src/App.jsx": "export default function App() { return <div />; }",
        }
        self.assertEqual(AIHarnessPackager.detect_stack(files), "node")
        out = self._build_fallback(files)
        self._assert_valid_bash(out["run.sh"], "node-dev")
        self.assertIn("npm install", out["run.sh"])
        self.assertIn("npm run dev", out["run.sh"])
        self.assertNotIn("npm start", out["run.sh"])
        self.assertIn("npm run dev", out["run.bat"])

    def test_static_html_stack(self):
        files = {
            "index.html": "<!doctype html><html><body>Hi</body></html>",
            "style.css": "body { color: black; }",
        }
        self.assertEqual(AIHarnessPackager.detect_stack(files), "static_html")
        out = self._build_fallback(files)
        self._assert_valid_bash(out["run.sh"], "static_html")
        self.assertIn("http.server", out["run.sh"])
        self.assertIn("index.html", out["run.sh"])
        self.assertNotIn("pip install", out["run.sh"])
        self.assertNotIn("python main.py", out["run.sh"])
        self.assertNotIn("requirements.txt", out)

    def test_spring_maven_gradle_and_plain_java(self):
        maven_files = {
            "pom.xml": "<project><dependencies><dependency>spring-boot-starter-web</dependency></dependencies></project>",
            "src/main/java/App.java": "public class App { public static void main(String[] a) {} }",
        }
        self.assertEqual(AIHarnessPackager.detect_stack(maven_files), "spring_java")
        out_mvn = self._build_fallback(maven_files)
        self._assert_valid_bash(out_mvn["run.sh"], "java-maven")
        self.assertIn("spring-boot:run", out_mvn["run.sh"])
        self.assertIn("command -v mvn", out_mvn["run.sh"])
        self.assertIn("target/", out_mvn[".gitignore"])

        gradle_files = {
            "build.gradle": "plugins { id 'org.springframework.boot' version '3.2.0' }",
            "src/main/java/App.java": "public class App { public static void main(String[] a) {} }",
        }
        self.assertEqual(AIHarnessPackager.detect_stack(gradle_files), "spring_java")
        out_gradle = self._build_fallback(gradle_files)
        self._assert_valid_bash(out_gradle["run.sh"], "java-gradle")
        self.assertIn("bootRun", out_gradle["run.sh"])

        plain_java_files = {
            "Main.java": "public class Main { public static void main(String[] args) {} }",
        }
        self.assertEqual(AIHarnessPackager.detect_stack(plain_java_files), "spring_java")
        out_plain = self._build_fallback(plain_java_files)
        self._assert_valid_bash(out_plain["run.sh"], "java-plain")
        self.assertIn("javac", out_plain["run.sh"])
        self.assertIn("java -cp", out_plain["run.sh"])
        self.assertNotIn("pip install", out_plain["run.sh"])

    def test_php_root_and_public_dir(self):
        root_php = {"index.php": "<?php echo 'hi'; ?>"}
        self.assertEqual(AIHarnessPackager.detect_stack(root_php), "php")
        out_root = self._build_fallback(root_php)
        self._assert_valid_bash(out_root["run.sh"], "php-root")
        self.assertIn("command -v php", out_root["run.sh"])
        self.assertIn("php -S localhost:8000", out_root["run.sh"])
        self.assertNotIn("-t public", out_root["run.sh"])

        pub_php = {"public/index.php": "<?php echo 'hi'; ?>"}
        self.assertEqual(AIHarnessPackager.detect_stack(pub_php), "php")
        out_pub = self._build_fallback(pub_php)
        self._assert_valid_bash(out_pub["run.sh"], "php-public")
        self.assertIn("php -S localhost:8000 -t public", out_pub["run.sh"])
        self.assertIn("php -S localhost:8000 -t public", out_pub["run.bat"])

    def test_laravel_with_js_files_and_missing_artisan(self):
        files = {
            "composer.json": json.dumps({"require": {"laravel/framework": "^11.0"}}),
            "app/Http/Controllers/HomeController.php": "<?php class HomeController {}",
            "resources/js/app.js": "console.log('vite');",
            "package.json": json.dumps({"scripts": {"dev": "vite"}}),
        }
        self.assertEqual(AIHarnessPackager.detect_stack(files), "laravel")
        out = self._build_fallback(files)
        self._assert_valid_bash(out["run.sh"], "laravel")
        sh = out["run.sh"]
        self.assertIn("command -v php", sh)
        self.assertIn("command -v composer", sh)
        self.assertIn('if [ ! -f "artisan" ]', sh)
        self.assertIn("composer create-project laravel/laravel", sh)
        self.assertIn("composer install", sh)
        self.assertIn(".env.example", sh)
        self.assertIn("php artisan key:generate", sh)
        self.assertIn("php artisan migrate", sh)
        self.assertIn("php artisan serve", sh)
        self.assertIn("vendor/", out[".gitignore"])

    def test_rails_with_missing_bin_rails(self):
        files = {
            "Gemfile": "source 'https://rubygems.org'\ngem 'rails', '~> 7.1'\n",
            "app/controllers/home_controller.rb": "class HomeController < ApplicationController; end\n",
            "app/javascript/application.js": "console.log('rails');",
        }
        self.assertEqual(AIHarnessPackager.detect_stack(files), "rails")
        out = self._build_fallback(files)
        self._assert_valid_bash(out["run.sh"], "rails")
        sh = out["run.sh"]
        self.assertIn("command -v bundle", sh)
        self.assertIn('if [ ! -f "bin/rails" ]', sh)
        self.assertIn("rails new", sh)
        self.assertIn("bundle install", sh)
        self.assertIn("db:prepare", sh)
        self.assertIn("rails server", sh)

    def test_plain_ruby_stack(self):
        files = {"app.rb": "puts 'hello'\n"}
        self.assertEqual(AIHarnessPackager.detect_stack(files), "ruby")
        out = self._build_fallback(files)
        self._assert_valid_bash(out["run.sh"], "ruby")
        self.assertIn("command -v ruby", out["run.sh"])
        self.assertIn("ruby app.rb", out["run.sh"])

    def test_dotnet_stack(self):
        files = {
            "Demo.csproj": "<Project Sdk=\"Microsoft.NET.Sdk.Web\"></Project>",
            "Program.cs": "var builder = WebApplication.CreateBuilder(args);",
        }
        self.assertEqual(AIHarnessPackager.detect_stack(files), "dotnet")
        out = self._build_fallback(files)
        self._assert_valid_bash(out["run.sh"], "dotnet")
        self.assertIn("command -v dotnet", out["run.sh"])
        self.assertIn("dotnet restore", out["run.sh"])
        self.assertIn("dotnet run", out["run.sh"])
        self.assertIn("dotnet restore", out["run.bat"])
        self.assertIn("dotnet run", out["run.bat"])
        self.assertIn("bin/", out[".gitignore"])

    def test_android_kotlin_stack(self):
        files = {
            "app/build.gradle.kts": "plugins { id(\"com.android.application\") }",
            "app/src/main/java/com/example/MainActivity.kt": "class MainActivity {}",
        }
        self.assertEqual(AIHarnessPackager.detect_stack(files), "android_kotlin")
        out = self._build_fallback(files)
        self._assert_valid_bash(out["run.sh"], "android_kotlin")
        sh = out["run.sh"]
        self.assertIn("ANDROID_HOME", sh)
        self.assertIn("gradle wrapper", sh)
        self.assertIn("./gradlew installDebug", sh)
        self.assertIn("gradlew.bat installDebug", out["run.bat"])
        self.assertIn(".gradle/", out[".gitignore"])

    def test_ios_swift_stack(self):
        files = {
            "Sources/App.swift": "import SwiftUI\n@main struct DemoApp: App {}",
            "project.yml": "name: Demo\n",
        }
        self.assertEqual(AIHarnessPackager.detect_stack(files), "ios_swift")
        out = self._build_fallback(files)
        self._assert_valid_bash(out["run.sh"], "ios_swift")
        sh = out["run.sh"]
        self.assertIn("Darwin", sh)
        self.assertIn("xcodegen", sh)
        self.assertIn("project.yml", sh)
        self.assertIn("macOS", out["run.bat"])

    def test_c_cpp_variants(self):
        cmake_files = {
            "CMakeLists.txt": "cmake_minimum_required(VERSION 3.16)\nproject(demo)\n",
            "main.cpp": "int main() { return 0; }\n",
        }
        self.assertEqual(AIHarnessPackager.detect_stack(cmake_files), "c_cpp")
        out_cmake = self._build_fallback(cmake_files)
        self._assert_valid_bash(out_cmake["run.sh"], "cpp-cmake")
        self.assertIn("command -v cmake", out_cmake["run.sh"])
        self.assertIn("cmake --build build", out_cmake["run.sh"])

        make_files = {
            "Makefile": "all:\n\tgcc main.c -o app\n",
            "main.c": "int main() { return 0; }\n",
        }
        out_make = self._build_fallback(make_files)
        self._assert_valid_bash(out_make["run.sh"], "c-make")
        self.assertIn("command -v make", out_make["run.sh"])
        self.assertIn("make", out_make["run.sh"])

        plain_c = {"main.c": "#include <stdio.h>\nint main(){return 0;}\n"}
        out_c = self._build_fallback(plain_c)
        self._assert_valid_bash(out_c["run.sh"], "c-plain")
        self.assertIn("command -v gcc", out_c["run.sh"])
        self.assertIn("gcc", out_c["run.sh"])
        self.assertNotIn("pip install", out_c["run.sh"])

        plain_cpp = {"main.cpp": "#include <iostream>\nint main(){return 0;}\n"}
        out_cpp = self._build_fallback(plain_cpp)
        self._assert_valid_bash(out_cpp["run.sh"], "cpp-plain")
        self.assertIn("command -v g++", out_cpp["run.sh"])
        self.assertIn("g++", out_cpp["run.sh"])

    def test_go_and_rust_stacks(self):
        go_files = {"go.mod": "module demo\n", "main.go": "package main\nfunc main() {}\n"}
        self.assertEqual(AIHarnessPackager.detect_stack(go_files), "go")
        out_go = self._build_fallback(go_files)
        self._assert_valid_bash(out_go["run.sh"], "go")
        self.assertIn("command -v go", out_go["run.sh"])
        self.assertIn("go run", out_go["run.sh"])

        rust_files = {"Cargo.toml": "[package]\nname='demo'\n", "src/main.rs": "fn main() {}\n"}
        self.assertEqual(AIHarnessPackager.detect_stack(rust_files), "rust")
        out_rust = self._build_fallback(rust_files)
        self._assert_valid_bash(out_rust["run.sh"], "rust")
        self.assertIn("command -v cargo", out_rust["run.sh"])
        self.assertIn("cargo run", out_rust["run.sh"])
        self.assertIn("target/", out_rust[".gitignore"])

    def test_unknown_stack_generates_readme_only(self):
        files = {"notes.xyz": "custom format data"}
        self.assertEqual(AIHarnessPackager.detect_stack(files), "unknown")
        out = self._build_fallback(files)
        self.assertIn("README.md", out)
        self.assertNotIn("run.sh", out)
        self.assertNotIn("run.bat", out)
        self.assertNotIn("requirements.txt", out)
        self.assertNotIn(".gitignore", out)

    def test_never_overwrites_existing_generated_files(self):
        files = {
            "app.py": "print('hi')\n",
            "run.sh": "#!/usr/bin/env bash\necho custom\n",
            "run.bat": "@echo off\necho custom\n",
            ".gitignore": "custom_ignore/\n",
            "README.md": "# My Custom README\n",
        }
        out = self._build_fallback(files)
        self.assertNotIn("run.sh", out)
        self.assertNotIn("run.bat", out)
        self.assertNotIn(".gitignore", out)
        self.assertNotIn("README.md", out)


class Fix32RunScriptsAndResultMessagesTests(TestCase):
    def _build_fallback(self, existing_files, project_name="DemoApp", **kwargs):
        new_files = {}
        AIHarnessPackager._apply_fallback_harness(existing_files, new_files, project_name, **kwargs)
        return new_files

    def _assert_valid_bash(self, script_text, label=""):
        res = subprocess.run(["bash", "-n"], input=script_text, text=True, capture_output=True)
        self.assertEqual(res.returncode, 0, f"bash -n failed for {label}: {res.stderr}\n{script_text}")

    def test_1_laravel_and_rails_run_bat_tmp_skel_before_block_and_guarded_rmdir(self):
        laravel_files = {
            "composer.json": json.dumps({"require": {"laravel/framework": "^11.0"}}),
            "routes/web.php": "<?php\n",
        }
        out_laravel = self._build_fallback(laravel_files)
        bat_l = out_laravel["run.bat"]
        self.assertLess(bat_l.index('set "TMP_SKEL='), bat_l.index("if not exist artisan ("))
        self.assertIn('if not "%TMP_SKEL%"=="" if exist "%TMP_SKEL%" rmdir /s /q "%TMP_SKEL%"', bat_l)

        rails_files = {
            "Gemfile": "source 'https://rubygems.org'\ngem 'rails'\n",
            "config/routes.rb": "Rails.application.routes.draw {}\n",
        }
        out_rails = self._build_fallback(rails_files)
        bat_r = out_rails["run.bat"]
        self.assertLess(bat_r.index('set "TMP_SKEL='), bat_r.index("if not exist bin\\rails ("))
        self.assertIn('if not "%TMP_SKEL%"=="" if exist "%TMP_SKEL%" rmdir /s /q "%TMP_SKEL%"', bat_r)

    def test_2_plain_java_run_bat_compiles_all_files_together_via_sources_list(self):
        files = {
            "Main.java": "public class Main { public static void main(String[] a) { new Helper(); } }",
            "Helper.java": "public class Helper {}",
        }
        out = self._build_fallback(files)
        bat = out["run.bat"]
        self.assertIn('set "fpath=!fpath:\\=/!"', bat)
        self.assertIn('echo "!fpath!">> sources.txt', bat)
        self.assertIn("javac -d out @sources.txt", bat)
        self.assertNotIn("for /r %%f in (*.java) do javac", bat)

    def test_3_maven_without_spring_boot_does_not_run_spring_boot_run(self):
        plain_maven = {
            "pom.xml": "<project><groupId>com.demo</groupId><artifactId>cli</artifactId></project>",
            "src/main/java/com/demo/App.java": "package com.demo;\npublic class App { public static void main(String[] a) {} }\n",
        }
        out = self._build_fallback(plain_maven)
        self._assert_valid_bash(out["run.sh"], "plain-maven")
        self.assertNotIn("spring-boot:run", out["run.sh"])
        self.assertNotIn("spring-boot:run", out["run.bat"])
        self.assertNotIn("spring-boot:run", out["README.md"])
        self.assertIn("mvn compile", out["run.sh"])
        self.assertIn("java -cp target/classes com.demo.App", out["run.sh"])
        self.assertIn("java -cp target\\classes com.demo.App", out["run.bat"])

    def test_4_subfolders_install_and_start_without_fake_root_package_json(self):
        # frontend/package.json + backend/server.js
        files_node = {
            "frontend/package.json": json.dumps({"name": "web", "scripts": {"dev": "vite"}}),
            "frontend/src/App.jsx": "export default function App() { return null; }",
            "backend/server.js": "console.log('api');",
        }
        out_node = self._build_fallback(files_node)
        self._assert_valid_bash(out_node["run.sh"], "subfolders-node")
        self.assertNotIn("package.json", out_node)
        self.assertIn('cd "frontend"', out_node["run.sh"])
        self.assertIn("npm install", out_node["run.sh"])
        self.assertIn("npm run dev", out_node["run.sh"])
        self.assertIn('cd "backend"', out_node["run.sh"])
        self.assertIn("node server.js", out_node["run.sh"])
        self.assertIn("frontend", out_node["run.bat"])
        self.assertIn("backend", out_node["run.bat"])
        self.assertIn("cd frontend && npm install && npm run dev", out_node["README.md"])

        # frontend/package.json + backend/manage.py
        files_dj = {
            "frontend/package.json": json.dumps({"name": "web", "scripts": {"dev": "vite"}}),
            "backend/manage.py": "import django\n",
            "backend/requirements.txt": "django>=5.0\n",
        }
        out_dj = self._build_fallback(files_dj)
        self._assert_valid_bash(out_dj["run.sh"], "subfolders-django")
        self.assertNotIn("package.json", out_dj)
        self.assertIn('cd "backend"', out_dj["run.sh"])
        self.assertIn("manage.py runserver", out_dj["run.sh"])
        self.assertIn('cd "frontend"', out_dj["run.sh"])
        self.assertIn("npm run dev", out_dj["run.sh"])

    def test_5_cmake_runs_program_after_building(self):
        files = {
            "CMakeLists.txt": "cmake_minimum_required(VERSION 3.16)\nproject(calc)\nadd_executable(calc_app main.cpp)\n",
            "main.cpp": "int main() { return 0; }\n",
        }
        out = self._build_fallback(files)
        self._assert_valid_bash(out["run.sh"], "cmake-run")
        self.assertIn("cmake --build build", out["run.sh"])
        self.assertIn("./build/calc_app", out["run.sh"])
        self.assertIn("build\\calc_app.exe", out["run.bat"])
        self.assertIn("./build/calc_app", out["README.md"])

    def test_6_readme_manual_commands_are_real_project_commands(self):
        plain_java = {"Main.java": "public class Main { public static void main(String[] a) {} }"}
        readme_java = self._build_fallback(plain_java)["README.md"]
        self.assertNotIn("or ./gradlew", readme_java)
        self.assertIn("javac -d out", readme_java)
        self.assertIn("java -cp out Main", readme_java)

        plain_c = {"main.c": "int main() { return 0; }"}
        readme_c = self._build_fallback(plain_c)["README.md"]
        self.assertNotIn("make / cmake", readme_c)
        self.assertIn("gcc", readme_c)

    def test_7_honest_message_shell_only_does_not_claim_compiler_checks_passed(self):
        from generator.repair import CodeRepairEngine

        files = {"App.kt": "fun main() {}", "run.sh": "#!/usr/bin/env bash\necho ok\n"}
        static_res = {
            'passed': True, 'error_count': 0, 'warning_count': 0, 'issues': [],
            'checked_files': ['App.kt'], 'unchecked_files': [], 'unchecked_languages': [],
        }
        shell_only_runtime = {
            'executed': True, 'passed': True, 'error_count': 0, 'warning_count': 0, 'issues': [],
            'compiler_checked_languages': {'Shell': 'bash -n'},
        }
        msg = CodeRepairEngine._format_honest_message(
            2, 0, static_res, 'verified',
            runtime_res=shell_only_runtime, files=files, static_verif=static_res,
        )
        self.assertNotIn("Compiler checks passed", msg)
        self.assertIn("Runtime checks were not run", msg)

        # When the project's own language IS compiler-checked, it DOES say "Compiler checks passed"
        java_runtime = {
            'executed': True, 'passed': True, 'error_count': 0, 'warning_count': 0, 'issues': [],
            'compiler_checked_languages': {'Java': 'javac -proc:none', 'Shell': 'bash -n'},
        }
        java_files = {"Main.java": "public class Main {}", "run.sh": "#!/usr/bin/env bash\necho ok\n"}
        java_static = {
            'passed': True, 'error_count': 0, 'warning_count': 0, 'issues': [],
            'checked_files': ['Main.java'], 'unchecked_files': [], 'unchecked_languages': [],
        }
        msg_java = CodeRepairEngine._format_honest_message(
            2, 0, java_static, 'verified',
            runtime_res=java_runtime, files=java_files, static_verif=java_static,
        )
        self.assertIn("Compiler checks passed", msg_java)

    def test_8_readme_written_from_final_verification_and_not_ready_when_errors_remain(self):
        from unittest.mock import patch
        from chat.models import ProjectPlan, ProjectFile
        from generator.jobs import JobExecutionEngine

        # Direct README check when errors remain
        err_summary = (
            "2 files generated. 1 verification issue(s) remain that could not be auto-fixed:\n"
            "- Main.java: syntax error\n\n"
            "- **Checked with a compiler/analyzer**: Java (javac -proc:none)\n"
            "- **Syntax checked only**: None\n"
            "- **Not checked**: None"
        )
        readme_err = AIHarnessPackager._build_turnkey_readme(
            "BrokenJava",
            {"Main.java": "class Main {"},
            stack="spring_java",
            verification_summary=err_summary,
            has_errors=True,
        )
        self.assertNotIn("ready to run", readme_err.lower())
        self.assertIn("1 verification issue(s) remain", readme_err)

        # End-to-end JobExecutionEngine updates README.md from final verification result
        user = User.objects.create_user(username='fix32job', email='fix32@example.com', password='Password123!')
        session = Session.objects.create(user=user, title="BrokenApp")
        plan = ProjectPlan.objects.create(
            session=session,
            plan_data={
                "project_name": "BrokenApp",
                "files": [{"path": "app.py", "purpose": "main", "depends_on": [], "exports": []}],
            },
            generation_order=["app.py"],
            version=1,
            status="approved",
        )
        job = JobExecutionEngine.create_job(session=session, user=user, job_type='generate')
        fake_repair_res = {
            'status': 'needs_attention',
            'files': {'app.py': 'def broken(:\n', 'run.sh': '#!/usr/bin/env bash\npython app.py\n'},
            'attempts': 1,
            'verification': {'passed': False, 'error_count': 1, 'warning_count': 0, 'issues': []},
            'honest_message': (
                "2 files generated. 1 verification issue(s) remain that could not be auto-fixed:\n"
                "- app.py: SyntaxError\n\n"
                "- **Checked with a compiler/analyzer**: None\n"
                "- **Syntax checked only**: Python\n"
                "- **Not checked**: None"
            ),
        }
        with patch('generator.code_builder.CodeBuilder.generate_code_for_module', return_value='def broken(:\n'), \
             patch('generator.repair.CodeRepairEngine.run_repair_loop', return_value=fake_repair_res):
            JobExecutionEngine.run_job(job.id)

        readme_pf = ProjectFile.objects.get(session=session, path='README.md')
        self.assertIn("1 verification issue(s) remain", readme_pf.content)
        self.assertNotIn("ready to run", readme_pf.content.lower())


class Fix33MultiPartAndStaticHtmlTests(TestCase):
    def _run_full_job_and_open_zip(self, project_name: str, files_map: dict):
        """
        Runs the FULL JobExecutionEngine.run_job (codegen -> harness -> harmonizer ->
        static & runtime verification -> final README rewrite) and ZipArchiver.create_project_zip,
        returning (job, session, zip_files_dict).
        """
        import io
        import zipfile
        from unittest.mock import patch
        from chat.models import ProjectPlan
        from generator.jobs import JobExecutionEngine

        user, _ = User.objects.get_or_create(
            username='fix33user',
            defaults={'email': 'fix33@example.com'},
        )
        session = Session.objects.create(user=user, title=project_name)
        file_order = list(files_map.keys())
        ProjectPlan.objects.create(
            session=session,
            plan_data={
                "project_name": project_name,
                "files": [{"path": p, "purpose": p, "depends_on": [], "exports": []} for p in file_order],
            },
            generation_order=file_order,
            version=1,
            status="approved",
        )
        job = JobExecutionEngine.create_job(session=session, user=user, job_type='generate')

        def _fake_codegen(module_name, *args, **kwargs):
            return files_map[module_name]

        with patch('generator.code_builder.CodeBuilder.generate_code_for_module', side_effect=_fake_codegen), \
             patch('generator.runtime_verifier.RuntimeVerifier.run_dart_verification', return_value={'executed': False, 'passed': True, 'reason': 'skipped in test', 'issues': []}):
            JobExecutionEngine.run_job(job.id)

        job.refresh_from_db()
        session.refresh_from_db()
        zip_bytes = ZipArchiver.create_project_zip(session)
        with zipfile.ZipFile(io.BytesIO(zip_bytes), 'r') as zf:
            zip_files = {name: zf.read(name).decode('utf-8', errors='replace') for name in zf.namelist()}
        return job, session, zip_files

    def _assert_valid_bash(self, script_text: str, label: str):
        res = subprocess.run(["bash", "-n"], input=script_text, text=True, capture_output=True)
        self.assertEqual(res.returncode, 0, f"bash -n failed for {label}: {res.stderr}\n{script_text}")

    def test_full_job_plain_html_and_browser_js(self):
        files = {
            "index.html": "<!doctype html><html><body><script src=\"js/app.js\"></script></body></html>",
            "js/app.js": "document.addEventListener('DOMContentLoaded', () => { console.log('ready'); });\n",
            "style.css": "body { margin: 0; }\n",
        }
        job, session, zf = self._run_full_job_and_open_zip("PortfolioSite", files)
        self.assertEqual(job.status, 'succeeded')
        self.assertEqual(session.status, 'ready', f"Unexpected errors: {job.result_summary}")
        self.assertNotIn("package.json", zf)
        self.assertNotIn("requirements.txt", zf)
        self._assert_valid_bash(zf["run.sh"], "plain-html-js")
        self.assertIn("http.server", zf["run.sh"])
        self.assertNotIn("npm install", zf["run.sh"])
        self.assertIn("http.server", zf["README.md"])

    def test_full_job_flutter_and_django(self):
        files = {
            "mobile/pubspec.yaml": "name: demo_mobile\nenvironment:\n  sdk: '>=3.0.0 <4.0.0'\ndependencies:\n  flutter:\n    sdk: flutter\n",
            "mobile/lib/main.dart": "void main() {}\n",
            "backend/manage.py": "import os\nimport sys\ndef main():\n    pass\n",
            "backend/requirements.txt": "django>=5.0\n",
        }
        job, session, zf = self._run_full_job_and_open_zip("FlutterDjangoApp", files)
        self.assertEqual(job.status, 'succeeded')
        self.assertEqual(session.status, 'ready', f"Unexpected errors: {job.result_summary}")
        # No fake root manifests
        self.assertNotIn("pubspec.yaml", zf)
        self.assertNotIn("requirements.txt", zf)
        self.assertNotIn("package.json", zf)
        self._assert_valid_bash(zf["run.sh"], "flutter-django")
        # Backend starts first in background, mobile starts last in foreground
        self.assertIn('cd "backend"', zf["run.sh"])
        self.assertIn('cd "mobile"', zf["run.sh"])
        self.assertLess(zf["run.sh"].index('cd "backend"'), zf["run.sh"].index('cd "mobile"'))
        self.assertIn("trap cleanup EXIT INT TERM", zf["run.sh"])
        self.assertIn("cd backend", zf["README.md"])
        self.assertIn("cd mobile", zf["README.md"])

    def test_full_job_django_and_react(self):
        files = {
            "backend/manage.py": "import os\ndef main():\n    pass\n",
            "backend/requirements.txt": "django>=5.0\n",
            "frontend/package.json": json.dumps({"name": "web", "scripts": {"dev": "vite"}, "dependencies": {"react": "^18.0.0"}}),
            "frontend/src/App.jsx": "export default function App() { return <div>Hello</div>; }\n",
        }
        job, session, zf = self._run_full_job_and_open_zip("DjangoReactApp", files)
        self.assertEqual(job.status, 'succeeded')
        self.assertEqual(session.status, 'ready', f"Unexpected errors: {job.result_summary}")
        self.assertNotIn("package.json", zf)
        self.assertNotIn("requirements.txt", zf)
        self._assert_valid_bash(zf["run.sh"], "django-react")
        self.assertLess(zf["run.sh"].index('cd "backend"'), zf["run.sh"].index('cd "frontend"'))
        self.assertIn("manage.py runserver", zf["run.sh"])
        self.assertIn("npm run dev", zf["run.sh"])
        self.assertIn("cd backend", zf["README.md"])
        self.assertIn("cd frontend && npm install && npm run dev", zf["README.md"])

    def test_full_job_flask_root_and_react_subfolder(self):
        files = {
            "app.py": "from flask import Flask\napp = Flask(__name__)\nif __name__ == '__main__':\n    app.run()\n",
            "requirements.txt": "flask>=3.0\n",
            "frontend/package.json": json.dumps({"name": "web", "scripts": {"dev": "vite"}, "dependencies": {"react": "^18.0.0"}}),
            "frontend/src/App.jsx": "export default function App() { return <h1>Hi</h1>; }\n",
        }
        job, session, zf = self._run_full_job_and_open_zip("FlaskReactApp", files)
        self.assertEqual(job.status, 'succeeded')
        self.assertEqual(session.status, 'ready', f"Unexpected errors: {job.result_summary}")
        self.assertNotIn("package.json", zf)
        self._assert_valid_bash(zf["run.sh"], "flask-root-react")
        # Root Flask backend starts first in background, frontend/ React starts last
        self.assertIn("python app.py", zf["run.sh"])
        self.assertIn('cd "frontend"', zf["run.sh"])
        self.assertLess(zf["run.sh"].index("python app.py"), zf["run.sh"].index('cd "frontend"'))
        self.assertIn("python app.py", zf["README.md"])
        self.assertIn("cd frontend && npm install && npm run dev", zf["README.md"])

    def test_full_job_laravel_and_vue(self):
        files = {
            "backend/composer.json": json.dumps({"require": {"laravel/framework": "^11.0"}}),
            "backend/routes/web.php": "<?php\n$routes = ['/'];\n",
            "frontend/package.json": json.dumps({"name": "vue-ui", "scripts": {"dev": "vite"}, "dependencies": {"vue": "^3.4.0"}}),
            "frontend/src/App.vue": "<template><div>Hi</div></template>\n<script setup>\nconst msg = 'hi';\n</script>\n",
        }
        job, session, zf = self._run_full_job_and_open_zip("LaravelVueApp", files)
        self.assertEqual(job.status, 'succeeded')
        self.assertEqual(session.status, 'ready', f"Unexpected errors: {job.result_summary}")
        self.assertNotIn("package.json", zf)
        self.assertNotIn("requirements.txt", zf)
        self._assert_valid_bash(zf["run.sh"], "laravel-vue")
        self.assertIn("php artisan serve", zf["run.sh"])
        self.assertIn('cd "frontend"', zf["run.sh"])
        self.assertLess(zf["run.sh"].index('cd "backend"'), zf["run.sh"].index('cd "frontend"'))
        self.assertIn("php artisan serve", zf["README.md"])
        self.assertIn("cd frontend && npm install && npm run dev", zf["README.md"])

    def test_full_job_spring_and_react(self):
        files = {
            "backend/pom.xml": "<project><dependencies><dependency>spring-boot-starter-web</dependency></dependencies></project>",
            "backend/src/main/java/com/demo/App.java": (
                "package com.demo;\n"
                "import org.springframework.boot.SpringApplication;\n"
                "public class App { public static void main(String[] args) { SpringApplication.run(App.class, args); } }\n"
            ),
            "frontend/package.json": json.dumps({"name": "react-ui", "scripts": {"dev": "vite"}, "dependencies": {"react": "^18.0.0"}}),
            "frontend/src/App.jsx": "export default function App() { return <main>App</main>; }\n",
        }
        job, session, zf = self._run_full_job_and_open_zip("SpringReactApp", files)
        self.assertEqual(job.status, 'succeeded')
        self.assertEqual(session.status, 'ready', f"Unexpected errors: {job.result_summary}")
        self.assertNotIn("package.json", zf)
        self.assertNotIn("requirements.txt", zf)
        self._assert_valid_bash(zf["run.sh"], "spring-react")
        self.assertIn("mvn spring-boot:run", zf["run.sh"])
        self.assertIn('cd "frontend"', zf["run.sh"])
        self.assertLess(zf["run.sh"].index('cd "backend"'), zf["run.sh"].index('cd "frontend"'))
        self.assertIn("mvn spring-boot:run", zf["README.md"])
        self.assertIn("cd frontend && npm install && npm run dev", zf["README.md"])

    def test_planner_multi_stack_and_go_express_edge_cases(self):
        from generator.planner import PlanGenerator
        from generator.file_planner import FilePlanner

        stacks, defaulted = PlanGenerator.detect_stacks_from_text("Flutter mobile app with Django backend")
        self.assertEqual(set(stacks), {"flutter", "django"})
        self.assertFalse(defaulted)
        sys_prompt = PlanGenerator.build_system_prompt("Flutter mobile app with Django backend")
        self.assertIn("Flutter", sys_prompt)
        self.assertIn("Django", sys_prompt)
        self.assertIn("MULTI-PART PROJECT STRUCTURE", sys_prompt)

        mods = FilePlanner.get_module_list("Flutter mobile app with Django backend")
        self.assertTrue(any(m.startswith("mobile/") for m in mods))
        self.assertTrue(any(m.startswith("backend/") for m in mods))

        # Go in lists & Express + MongoDB
        self.assertEqual(PlanGenerator.detect_stack_from_text("Tech stack: Go, PostgreSQL"), ("go", False))
        self.assertEqual(PlanGenerator.detect_stack_from_text("Language: Go"), ("go", False))
        self.assertEqual(PlanGenerator.detect_stack_from_text("go app by app walkthrough"), (None, False))
        self.assertEqual(PlanGenerator.detect_stack_from_text("Express + MongoDB REST API"), ("node", False))


class Fix34SingleProjectAndFullMultiPartSetupTests(Fix33MultiPartAndStaticHtmlTests):
    def test_single_project_fastapi_package_not_split(self):
        files = {
            "requirements.txt": "fastapi>=0.110.0\nuvicorn>=0.28.0\n",
            "app/__init__.py": "",
            "app/main.py": "from fastapi import FastAPI\napp = FastAPI()\n@app.get('/')\ndef root():\n    return {'ok': True}\n",
        }
        self.assertEqual(AIHarnessPackager._detect_subprojects(files), [])
        job, session, zf = self._run_full_job_and_open_zip("FastApiPkg", files)
        self.assertEqual(job.status, 'succeeded')
        self.assertEqual(session.status, 'ready', f"Unexpected errors: {job.result_summary}")
        self._assert_valid_bash(zf["run.sh"], "fastapi-pkg")
        self.assertNotIn("Multi-Part", zf["run.sh"])
        self.assertIn("uvicorn app.main:app", zf["run.sh"])
        self.assertIn("uvicorn app.main:app", zf["run.bat"])

    def test_single_project_flask_run_py_and_shop_package_not_split(self):
        files = {
            "run.py": "from shop.app import app\nif __name__ == '__main__':\n    app.run()\n",
            "shop/__init__.py": "",
            "shop/app.py": "from flask import Flask\napp = Flask(__name__)\n",
        }
        self.assertEqual(AIHarnessPackager._detect_subprojects(files), [])
        job, session, zf = self._run_full_job_and_open_zip("FlaskShop", files)
        self.assertEqual(job.status, 'succeeded')
        self.assertEqual(session.status, 'ready', f"Unexpected errors: {job.result_summary}")
        self._assert_valid_bash(zf["run.sh"], "flask-shop")
        self.assertNotIn("Multi-Part", zf["run.sh"])
        self.assertIn("python run.py", zf["run.sh"])
        self.assertIn("python run.py", zf["run.bat"])

    def test_single_project_plain_python_with_notes_subpkg_not_split(self):
        files = {
            "main.py": "print('main')\n",
            "notes/main.py": "print('notes')\n",
        }
        self.assertEqual(AIHarnessPackager._detect_subprojects(files), [])
        job, session, zf = self._run_full_job_and_open_zip("NotesCli", files)
        self.assertEqual(job.status, 'succeeded')
        self.assertEqual(session.status, 'ready', f"Unexpected errors: {job.result_summary}")
        self._assert_valid_bash(zf["run.sh"], "plain-py-notes")
        self.assertNotIn("Multi-Part", zf["run.sh"])
        self.assertIn("python main.py", zf["run.sh"])

    def test_single_project_multi_page_static_html_not_split(self):
        files = {
            "index.html": "<!doctype html><html><body>Home</body></html>",
            "about/index.html": "<!doctype html><html><body>About</body></html>",
            "blog/index.html": "<!doctype html><html><body>Blog</body></html>",
        }
        self.assertEqual(AIHarnessPackager._detect_subprojects(files), [])
        job, session, zf = self._run_full_job_and_open_zip("StaticMultiPage", files)
        self.assertEqual(job.status, 'succeeded')
        self.assertEqual(session.status, 'ready', f"Unexpected errors: {job.result_summary}")
        self._assert_valid_bash(zf["run.sh"], "static-multipage")
        self.assertNotIn("Multi-Part", zf["run.sh"])
        self.assertIn("http.server", zf["run.sh"])

    def test_single_project_node_with_server_and_public_not_split(self):
        files = {
            "package.json": json.dumps({"name": "web", "scripts": {"start": "node server/index.js"}}),
            "server/index.js": "console.log('server');\n",
            "public/index.html": "<!doctype html><html><body>UI</body></html>",
        }
        self.assertEqual(AIHarnessPackager._detect_subprojects(files), [])
        job, session, zf = self._run_full_job_and_open_zip("NodeSingle", files)
        self.assertEqual(job.status, 'succeeded')
        self.assertEqual(session.status, 'ready', f"Unexpected errors: {job.result_summary}")
        self._assert_valid_bash(zf["run.sh"], "node-single")
        self.assertNotIn("Multi-Part", zf["run.sh"])
        self.assertIn("npm start", zf["run.sh"])

    def test_single_project_go_with_server_subpkg_not_split(self):
        files = {
            "go.mod": "module demo\ngo 1.22\n",
            "main.go": "package main\nfunc main() {}\n",
            "server/main.go": "package server\nfunc Start() {}\n",
        }
        self.assertEqual(AIHarnessPackager._detect_subprojects(files), [])
        job, session, zf = self._run_full_job_and_open_zip("GoSingle", files)
        self.assertEqual(job.status, 'succeeded')
        self.assertEqual(session.status, 'ready', f"Unexpected errors: {job.result_summary}")
        self._assert_valid_bash(zf["run.sh"], "go-single")
        self.assertNotIn("Multi-Part", zf["run.sh"])
        self.assertIn("go run .", zf["run.sh"])

    def test_multipart_flutter_django_has_full_setup_in_sh_and_bat(self):
        files = {
            "mobile/pubspec.yaml": "name: demo_mobile\nenvironment:\n  sdk: '>=3.0.0 <4.0.0'\ndependencies:\n  flutter:\n    sdk: flutter\n",
            "mobile/lib/main.dart": "void main() {}\n",
            "backend/manage.py": "import os\ndef main():\n    pass\n",
            "backend/requirements.txt": "django>=5.0\n",
        }
        job, session, zf = self._run_full_job_and_open_zip("FullFlutterDjango", files)
        self.assertEqual(job.status, 'succeeded')
        self.assertEqual(session.status, 'ready', f"Unexpected errors: {job.result_summary}")
        sh = zf["run.sh"]
        bat = zf["run.bat"]
        self._assert_valid_bash(sh, "full-flutter-django")
        # Full Flutter setup in both run.sh and run.bat
        self.assertIn("$HOME/flutter/bin", sh)
        self.assertIn("flutter create . --suppress-analytics", sh)
        self.assertIn("flutter devices", sh)
        self.assertIn("http://127.0.0.1:8000", sh)
        self.assertIn("flutter create . --suppress-analytics", bat)
        self.assertIn("flutter devices", bat)
        self.assertIn("http://127.0.0.1:8000", bat)

    def test_multipart_laravel_vue_has_full_skeleton_and_unique_ports(self):
        files = {
            "backend/composer.json": json.dumps({"require": {"laravel/framework": "^11.0"}}),
            "backend/routes/web.php": "<?php\n$ok = true;\n",
            "frontend/package.json": json.dumps({"name": "vue-ui", "scripts": {"dev": "vite"}, "dependencies": {"vue": "^3.4.0"}}),
            "frontend/src/App.vue": "<template><div>Hi</div></template>\n<script setup>\nconst a = 1;\n</script>\n",
        }
        job, session, zf = self._run_full_job_and_open_zip("FullLaravelVue", files)
        self.assertEqual(job.status, 'succeeded')
        self.assertEqual(session.status, 'ready', f"Unexpected errors: {job.result_summary}")
        sh = zf["run.sh"]
        bat = zf["run.bat"]
        self._assert_valid_bash(sh, "full-laravel-vue")
        # Full Laravel skeleton creation in both run.sh and run.bat
        self.assertIn("composer create-project laravel/laravel", sh)
        self.assertIn("php artisan key:generate", sh)
        self.assertIn("--port=8000", sh)
        self.assertIn("--port 5173", sh)
        self.assertIn("http://127.0.0.1:8000", sh)
        self.assertIn("http://127.0.0.1:5173", sh)
        self.assertIn("composer create-project laravel/laravel", bat)
        self.assertIn('if not "%TMP_SKEL%"=="" if exist "%TMP_SKEL%" rmdir /s /q "%TMP_SKEL%"', bat)
        self.assertIn("http://127.0.0.1:8000", bat)
        self.assertIn("http://127.0.0.1:5173", bat)

    def test_two_parts_never_share_same_port(self):
        files = {
            "service_a/manage.py": "import django\n",
            "service_a/requirements.txt": "django>=5.0\n",
            "service_b/manage.py": "import django\n",
            "service_b/requirements.txt": "django>=5.0\n",
        }
        parts = AIHarnessPackager._detect_subprojects(files)
        self.assertEqual(len(parts), 2)
        ports = [p['port'] for p in parts]
        self.assertEqual(len(set(ports)), 2, f"Duplicate ports assigned: {ports}")
        self.assertEqual(ports, [8000, 8001])


class Fix36DjangoMigrationsReadmeAndUrlsTests(Fix33MultiPartAndStaticHtmlTests):
    def test_1_full_job_django_items_and_apps_orders_creates_both_tables_from_run_sh(self):
        import os
        import sqlite3
        import sys
        import tempfile

        files = {
            "manage.py": (
                "#!/usr/bin/env python\n"
                "import os\n"
                "import sys\n"
                "def main():\n"
                "    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'proj.settings')\n"
                "    from django.core.management import execute_from_command_line\n"
                "    execute_from_command_line(sys.argv)\n"
                "if __name__ == '__main__':\n"
                "    main()\n"
            ),
            "requirements.txt": "django>=5.0\n",
            "proj/__init__.py": "",
            "proj/settings.py": (
                "from pathlib import Path\n"
                "BASE_DIR = Path(__file__).resolve().parent.parent\n"
                "SECRET_KEY = 'test-key'\n"
                "DEBUG = True\n"
                "ALLOWED_HOSTS = ['*']\n"
                "INSTALLED_APPS = [\n"
                "    'django.contrib.contenttypes',\n"
                "    'django.contrib.auth',\n"
                "    'items',\n"
                "    'apps.orders',\n"
                "]\n"
                "ROOT_URLCONF = 'proj.urls'\n"
                "DATABASES = {'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': BASE_DIR / 'db.sqlite3'}}\n"
                "DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'\n"
            ),
            "proj/urls.py": "from django.urls import path\nurlpatterns = []\n",
            "items/__init__.py": "",
            "items/models.py": (
                "from django.db import models\n"
                "class Item(models.Model):\n"
                "    name = models.CharField(max_length=100)\n"
            ),
            "apps/__init__.py": "",
            "apps/orders/__init__.py": "",
            "apps/orders/apps.py": (
                "from django.apps import AppConfig\n"
                "class OrdersConfig(AppConfig):\n"
                "    default_auto_field = 'django.db.models.BigAutoField'\n"
                "    name = 'apps.orders'\n"
            ),
            "apps/orders/models.py": (
                "from django.db import models\n"
                "class Order(models.Model):\n"
                "    code = models.CharField(max_length=50)\n"
            ),
        }

        job, session, zf = self._run_full_job_and_open_zip("ShopDjango", files)
        self.assertEqual(job.status, 'succeeded')
        self.assertEqual(session.status, 'ready', f"Unexpected errors: {job.result_summary}")

        sh = zf["run.sh"]
        bat = zf["run.bat"]
        self._assert_valid_bash(sh, "django-items-orders")
        self.assertIn("python manage.py makemigrations items orders", sh)
        self.assertNotIn("|| true", sh)
        self.assertNotIn("makemigrations app", sh)
        self.assertIn("python manage.py makemigrations items orders", bat)

        # Extract the exact makemigrations & migrate commands from run.sh and execute them in a temp dir
        mig_cmds = [
            ln.strip() for ln in sh.splitlines()
            if ln.strip().startswith("python manage.py makemigrations") or ln.strip() == "python manage.py migrate"
        ]
        self.assertEqual(mig_cmds, ["python manage.py makemigrations items orders", "python manage.py migrate"])

        with tempfile.TemporaryDirectory() as tmpdir:
            for rel_path, content in zf.items():
                fp = os.path.join(tmpdir, rel_path)
                os.makedirs(os.path.dirname(fp), exist_ok=True)
                with open(fp, "w", encoding="utf-8") as f:
                    f.write(content)

            clean_env = {k: v for k, v in os.environ.items() if k != 'DJANGO_SETTINGS_MODULE'}
            for cmd_str in mig_cmds:
                argv = [sys.executable] + cmd_str.split()[1:]
                proc = subprocess.run(argv, cwd=tmpdir, env=clean_env, capture_output=True, text=True, timeout=30)
                self.assertEqual(proc.returncode, 0, f"Command failed: {cmd_str}\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}")

            db_path = os.path.join(tmpdir, "db.sqlite3")
            self.assertTrue(os.path.exists(db_path), "db.sqlite3 was not created by migrate")
            conn = sqlite3.connect(db_path)
            try:
                tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            finally:
                conn.close()
            self.assertIn("items_item", tables)
            self.assertIn("orders_order", tables)

    def test_2_django_in_backend_and_appconfig_label_and_no_models(self):
        # Django in backend/ with AppConfig.label override
        files = {
            "backend/manage.py": "import django\n",
            "backend/requirements.txt": "django>=5.0\n",
            "backend/items/models.py": "from django.db import models\nclass Item(models.Model): pass\n",
            "backend/apps/orders/apps.py": "from django.apps import AppConfig\nclass OrdersCfg(AppConfig):\n    label = 'shop_orders'\n",
            "backend/apps/orders/models.py": "from django.db import models\nclass Order(models.Model): pass\n",
            "frontend/package.json": json.dumps({"name": "web", "scripts": {"dev": "vite"}}),
            "frontend/src/App.jsx": "export default function App() { return null; }\n",
        }
        out = {}
        AIHarnessPackager._apply_fallback_harness(files, out, "MultiDjango")
        self._assert_valid_bash(out["run.sh"], "django-backend")
        self.assertIn("python manage.py makemigrations items shop_orders", out["run.sh"])
        self.assertIn("python manage.py makemigrations items shop_orders", out["run.bat"])
        self.assertNotIn("makemigrations items shop_orders || true", out["run.sh"])

        # Django with NO apps with models -> only migrate, no makemigrations
        no_model_files = {
            "manage.py": "import django\n",
            "proj/settings.py": "DEBUG = True\n",
        }
        out_nm = {}
        AIHarnessPackager._apply_fallback_harness(no_model_files, out_nm, "NoModelsDjango")
        self.assertNotIn("makemigrations", out_nm["run.sh"])
        self.assertIn("python manage.py migrate", out_nm["run.sh"])

    def test_3_ai_written_django_runner_without_makemigrations_is_replaced(self):
        from unittest.mock import patch

        user = User.objects.create_user(username='fix36ai', email='fix36ai@example.com', password='Password123!')
        session = Session.objects.create(user=user, title="AIDjango")
        existing = {
            "manage.py": "import django\n",
            "items/models.py": "from django.db import models\nclass Item(models.Model): pass\n",
            "apps/orders/models.py": "from django.db import models\nclass Order(models.Model): pass\n",
        }
        bad_ai_resp = json.dumps({
            "detected_language": "python",
            "files": [
                {"path": "run.sh", "content": "#!/usr/bin/env bash\npython manage.py migrate\npython manage.py runserver\n"},
                {"path": "run.bat", "content": "@echo off\npython manage.py migrate\npython manage.py runserver\n"},
            ],
        })
        with patch('llm_engine.router.LLMRouter.generate', return_value=bad_ai_resp):
            harness = AIHarnessPackager.generate_harness(session, existing, "AIDjango")

        self.assertIn("python manage.py makemigrations items orders", harness["run.sh"])
        self.assertIn("python manage.py makemigrations items orders", harness["run.bat"])

    def test_4_readme_manual_commands_per_python_type_have_venv_and_os_sections(self):
        cases = [
            (
                "django",
                {"manage.py": "import django\n", "items/models.py": "from django.db import models\nclass Item(models.Model): pass\n"},
                ["python3 -m venv venv", "source venv/bin/activate", "venv\\Scripts\\activate.bat", "pip install -r requirements.txt", "python manage.py makemigrations items", "python manage.py migrate"],
            ),
            (
                "python",
                {"app.py": "from flask import Flask\napp = Flask(__name__)\n"},
                ["python3 -m venv venv", "source venv/bin/activate", "venv\\Scripts\\activate.bat", "pip install -r requirements.txt", "python app.py"],
            ),
            (
                "python",
                {"main.py": "from fastapi import FastAPI\napp = FastAPI()\n"},
                ["python3 -m venv venv", "source venv/bin/activate", "venv\\Scripts\\activate.bat", "pip install -r requirements.txt", "uvicorn main:app"],
            ),
            (
                "python",
                {"cli.py": "print('hi')\n"},
                ["python3 -m venv venv", "source venv/bin/activate", "venv\\Scripts\\activate.bat", "pip install -r requirements.txt", "python cli.py"],
            ),
        ]
        for stack, files, expected_snippets in cases:
            readme = AIHarnessPackager._build_turnkey_readme("PyDemo", files, stack=stack)
            self.assertIn("**macOS / Linux**", readme)
            self.assertIn("**Windows**", readme)
            for snippet in expected_snippets:
                self.assertIn(snippet, readme, f"Missing {snippet!r} in README for {stack} ({list(files.keys())})")

    def test_5_verifier_ast_url_check_handles_all_valid_and_invalid_url_styles(self):
        from generator.verifier import StaticVerifier

        valid_files = {
            "shop/views.py": (
                "from django.http import HttpResponse\n"
                "from django.views import View\n"
                "def home(request): return HttpResponse('hi')\n"
                "def secret(request): return HttpResponse('secret')\n"
                "class ItemView(View): pass\n"
            ),
            "shop/urls.py": (
                "from django.urls import path, include\n"
                "from django.http import HttpResponse\n"
                "from django.contrib.auth.decorators import login_required\n"
                "from . import views\n"
                "from .views import ItemView, secret\n"
                "urlpatterns = [\n"
                "    path('ping/', lambda request: HttpResponse('pong')),\n"
                "    path('api/', include('api.urls')),\n"
                "    path('items/', ItemView.as_view()),\n"
                "    path('home/', views.home),\n"
                "    path('secret/', login_required(secret)),\n"
                "    path('secret2/', login_required(ItemView.as_view())),\n"
                "]\n"
            ),
        }
        res_ok = StaticVerifier.verify_project(valid_files)
        url_errors = [i for i in res_ok['issues'] if i['check'] == 'unresolved_url_view']
        self.assertEqual(url_errors, [], f"False URL errors: {url_errors}")

        invalid_files = {
            "shop/urls.py": (
                "from django.urls import path\n"
                "from django.contrib.auth.decorators import login_required\n"
                "urlpatterns = [\n"
                "    path('bad1/', missing_view),\n"
                "    path('bad2/', MissingClass.as_view()),\n"
                "    path('bad3/', login_required(also_missing)),\n"
                "]\n"
            ),
        }
        res_bad = StaticVerifier.verify_project(invalid_files)
        bad_msgs = [i['message'] for i in res_bad['issues'] if i['check'] == 'unresolved_url_view']
        self.assertEqual(len(bad_msgs), 3, f"Expected 3 unresolved URL errors, got: {bad_msgs}")
        self.assertTrue(any('missing_view' in m for m in bad_msgs))
        self.assertTrue(any('MissingClass' in m for m in bad_msgs))
        self.assertTrue(any('also_missing' in m for m in bad_msgs))


class Fix37LastDjangoCasesTests(Fix33MultiPartAndStaticHtmlTests):
    def test_1_full_job_django_with_non_django_ml_models_py_ignored(self):
        files = {
            "manage.py": "import django\n",
            "requirements.txt": "django>=5.0\n",
            "proj/__init__.py": "",
            "proj/settings.py": "INSTALLED_APPS = ['django.contrib.auth', 'items']\n",
            "items/__init__.py": "",
            "items/models.py": "from django.db import models\nclass Item(models.Model):\n    name = models.CharField(max_length=50)\n",
            "ml/__init__.py": "",
            "ml/models.py": "def predict(x):\n    return x * 2\n\nclass LinearScorer:\n    def score(self, x):\n        return x\n",
        }
        job, session, zf = self._run_full_job_and_open_zip("DjangoWithML", files)
        self.assertEqual(job.status, 'succeeded')
        self.assertEqual(session.status, 'ready', f"Unexpected errors: {job.result_summary}")
        self._assert_valid_bash(zf["run.sh"], "django-ml")
        self.assertIn("python manage.py makemigrations items", zf["run.sh"])
        self.assertNotIn("makemigrations items ml", zf["run.sh"])
        self.assertNotIn("makemigrations ml", zf["run.sh"])

    def test_2_full_job_django_app_missing_from_installed_apps_reported_as_error(self):
        from generator.verifier import StaticVerifier

        files = {
            "manage.py": "import django\n",
            "requirements.txt": "django>=5.0\n",
            "proj/__init__.py": "",
            "proj/settings.py": "INSTALLED_APPS = ['django.contrib.auth', 'items']\n",
            "items/__init__.py": "",
            "items/models.py": "from django.db import models\nclass Item(models.Model):\n    name = models.CharField(max_length=50)\n",
            "billing/__init__.py": "",
            "billing/models.py": "from django.db import models\nclass Invoice(models.Model):\n    total = models.IntegerField()\n",
        }
        verif = StaticVerifier.verify_project(files)
        missing_issues = [i for i in verif['issues'] if i['check'] == 'missing_installed_app']
        self.assertEqual(len(missing_issues), 1)
        self.assertEqual(missing_issues[0]['file'], 'proj/settings.py')
        self.assertIn('billing', missing_issues[0]['message'])

        # Full job detects the error and marks session needs_attention when repair mock cannot fix it
        job, session, zf = self._run_full_job_and_open_zip("MissingAppDjango", files)
        self.assertEqual(job.status, 'succeeded')
        self.assertEqual(session.status, 'needs_attention')
        self.assertIn("billing", job.result_summary)
        # billing is NOT in INSTALLED_APPS, so run.sh only migrates installed app 'items'
        self.assertIn("python manage.py makemigrations items", zf["run.sh"])
        self.assertNotIn("billing", zf["run.sh"])

    def test_3_full_job_django_in_backend_replaces_ai_runner_without_makemigrations_and_formats_readme(self):
        from unittest.mock import patch

        files = {
            "backend/manage.py": "import django\n",
            "backend/requirements.txt": "django>=5.0\n",
            "backend/proj/__init__.py": "",
            "backend/proj/settings.py": "INSTALLED_APPS = ['django.contrib.auth', 'items.apps.ItemsConfig']\n",
            "backend/items/__init__.py": "",
            "backend/items/apps.py": "from django.apps import AppConfig\nclass ItemsConfig(AppConfig):\n    name = 'items'\n",
            "backend/items/models.py": "from django.db import models\nclass Item(models.Model):\n    name = models.CharField(max_length=50)\n",
            "frontend/package.json": json.dumps({"name": "web", "scripts": {"dev": "vite"}, "dependencies": {"react": "^18.0.0"}}),
            "frontend/src/App.jsx": "export default function App() { return <div>Hi</div>; }\n",
        }
        ai_bad_multipart = json.dumps({
            "detected_language": "python",
            "files": [
                {
                    "path": "run.sh",
                    "content": "#!/usr/bin/env bash\n(cd backend && python manage.py migrate && python manage.py runserver) &\n(cd frontend && npm install && npm run dev)\n",
                },
                {
                    "path": "run.bat",
                    "content": "@echo off\nstart cmd /k \"cd backend && python manage.py migrate && python manage.py runserver\"\ncd frontend && npm run dev\n",
                },
            ],
        })

        with patch('llm_engine.router.LLMRouter.generate', return_value=ai_bad_multipart):
            job, session, zf = self._run_full_job_and_open_zip("BackendDjangoReact", files)

        self.assertEqual(job.status, 'succeeded')
        self.assertEqual(session.status, 'ready', f"Unexpected errors: {job.result_summary}")
        self._assert_valid_bash(zf["run.sh"], "backend-django-replaced")
        # Both run.sh and run.bat must have been replaced with our migration-complete versions
        self.assertIn("python manage.py makemigrations items", zf["run.sh"])
        self.assertIn("python manage.py makemigrations items", zf["run.bat"])

        # README must show each part under its own heading, "Open a new terminal for each part", and Windows commands
        readme = zf["README.md"]
        self.assertIn("Open a new terminal for each part", readme)
        self.assertIn("### backend (django)", readme)
        self.assertIn("### frontend (node)", readme)
        self.assertIn("**Windows**", readme)
        self.assertIn("venv\\Scripts\\activate.bat", readme)
        self.assertIn("python manage.py makemigrations items", readme)

    def test_4_full_job_custom_user_abstract_user_and_indirect_model_inheritance(self):
        files = {
            "manage.py": "import django\n",
            "requirements.txt": "django>=5.0\n",
            "proj/__init__.py": "",
            "proj/settings.py": "INSTALLED_APPS = ['django.contrib.auth', 'accounts', 'catalog']\n",
            "accounts/__init__.py": "",
            "accounts/models.py": (
                "from django.contrib.auth.models import AbstractUser\n"
                "from django.db import models\n"
                "class CustomUser(AbstractUser):\n"
                "    bio = models.TextField(blank=True)\n"
            ),
            "common/__init__.py": "",
            "common/base.py": (
                "from django.db import models\n"
                "class TimeStampedModel(models.Model):\n"
                "    created_at = models.DateTimeField(auto_now_add=True)\n"
                "    class Meta:\n"
                "        abstract = True\n"
            ),
            "catalog/__init__.py": "",
            "catalog/models.py": (
                "from common.base import TimeStampedModel\n"
                "from django.db import models\n"
                "class Product(TimeStampedModel):\n"
                "    title = models.CharField(max_length=100)\n"
            ),
        }
        job, session, zf = self._run_full_job_and_open_zip("CustomUserApp", files)
        self.assertEqual(job.status, 'succeeded')
        self.assertEqual(session.status, 'ready', f"Unexpected errors: {job.result_summary}")
        self._assert_valid_bash(zf["run.sh"], "custom-user-django")
        self.assertIn("python manage.py makemigrations accounts catalog", zf["run.sh"])
        self.assertIn("python manage.py makemigrations accounts catalog", zf["run.bat"])






