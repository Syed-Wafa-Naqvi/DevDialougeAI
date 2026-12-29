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

