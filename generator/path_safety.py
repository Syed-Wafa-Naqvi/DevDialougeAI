import os
from pathlib import PurePosixPath

class PathSafetyError(ValueError):
    """Raised when a file path or file content violates security guardrails."""
    pass

class PathSafetyManager:
    ALLOWED_EXTENSIONS = {
        # Python
        'py', 'pyi',
        # JavaScript, TypeScript & Web
        'js', 'jsx', 'ts', 'tsx', 'mjs', 'cjs', 'html', 'htm', 'css', 'scss', 'sass', 'vue', 'svelte',
        # Templates
        'ejs', 'hbs', 'pug', 'twig', 'jinja', 'jinja2', 'astro', 'tmpl',
        # Mobile & Multiplatform (Flutter / Dart / Swift / Kotlin / Apple / Android)
        'dart', 'swift', 'kt', 'kts', 'plist', 'storyboard', 'xib', 'pbxproj', 'entitlements', 'xcconfig', 'pro',
        # Systems & Backend (Go, Rust, Java, C, C++, C#, .NET)
        'go', 'mod', 'sum', 'rs', 'java', 'scala', 'c', 'cpp', 'cc', 'cxx', 'h', 'hpp', 'hxx',
        'cs', 'csproj', 'sln', 'props', 'cshtml', 'razor', 'resx',
        # Scripting & Web (PHP, Ruby)
        'php', 'rb', 'erb', 'rake', 'ru',
        # Shell & Runners
        'sh', 'bash', 'zsh', 'bat', 'cmd', 'ps1',
        # Schemas, APIs, Data, Vector & Config
        'prisma', 'graphql', 'proto', 'csv', 'svg',
        'json', 'jsonc', 'md', 'txt', 'yml', 'yaml', 'toml', 'cfg', 'ini', 'sql',
        'xml', 'gradle', 'properties', 'env.example', 'gitignore', 'dockerfile', 'lock',
    }

    ALLOWED_SPECIAL_FILES = {
        'dockerfile', 'makefile', 'procfile', 'gemfile', 'license', 'cname',
        'artisan', 'gradlew', 'mvnw', 'rakefile', 'podfile',
    }

    # Exact dotfiles allowed ONLY as a file name, NEVER as a folder name
    ALLOWED_DOTFILES = {
        '.gitignore', '.gitkeep', '.env.example',
        '.htaccess', '.editorconfig', '.dockerignore', '.eslintrc.json',
        '.prettierrc', '.babelrc', '.browserslistrc', '.metadata',
    }

    MAX_FILES_PER_PROJECT = 100
    MAX_FILE_SIZE_BYTES = 200 * 1024  # 200 KB

    @classmethod
    def get_max_files_per_project(cls) -> int:
        try:
            from django.conf import settings
            return int(getattr(settings, 'MAX_FILES_PER_PROJECT', cls.MAX_FILES_PER_PROJECT))
        except Exception:
            return cls.MAX_FILES_PER_PROJECT

    @classmethod
    def validate_path(cls, path_str: str) -> str:
        """
        Validates and normalizes a file path string.
        Raises PathSafetyError if unsafe. Returns cleaned relative path string.
        """
        if not path_str or not isinstance(path_str, str):
            raise PathSafetyError("Path must be a non-empty string.")

        # Check null bytes
        if '\x00' in path_str:
            raise PathSafetyError("Null bytes are not allowed in file paths.")

        # Check absolute path or drive letter
        if os.path.isabs(path_str) or ':' in path_str:
            raise PathSafetyError(f"Absolute paths and drive letters are prohibited: '{path_str}'")

        # Normalize path
        normalized = os.path.normpath(path_str).replace('\\', '/')

        # Check path traversal
        if normalized.startswith('../') or '/../' in normalized or normalized == '..':
            raise PathSafetyError(f"Path traversal ('..') is prohibited: '{path_str}'")

        # Check hidden folders: dotfiles are NEVER allowed as folder names
        parts = normalized.split('/')
        for folder in parts[:-1]:
            if folder.startswith('.'):
                raise PathSafetyError(f"Hidden system paths or dot-folders are prohibited: '{path_str}'")

        basename = parts[-1].lower()

        # Check dotfiles (allowed only as exact file names in ALLOWED_DOTFILES)
        if basename.startswith('.'):
            if basename in cls.ALLOWED_DOTFILES:
                return normalized
            raise PathSafetyError(f"Hidden system paths or dotfiles are prohibited: '{path_str}'")

        # Check exact special file names (no leading dot)
        if basename in cls.ALLOWED_SPECIAL_FILES:
            return normalized

        ext = basename.split('.')[-1] if '.' in basename else ''

        if ext not in cls.ALLOWED_EXTENSIONS:
            raise PathSafetyError(f"File extension '.{ext}' is not in the allowed extensions list.")

        return normalized


    @classmethod
    def validate_file_content(cls, content: str):
        """Validates file size limits."""
        if content is None:
            return
        content_bytes = content.encode('utf-8')
        if len(content_bytes) > cls.MAX_FILE_SIZE_BYTES:
            raise PathSafetyError(
                f"File content size ({len(content_bytes)} bytes) exceeds limit of {cls.MAX_FILE_SIZE_BYTES} bytes."
            )

    @classmethod
    def validate_project_file_count(cls, current_file_count: int, adding: int = 1):
        """
        Validates maximum file count per project.
        When adding=1 (default, used before adding a new file), rejects when
        current_file_count >= max_files. When adding=0 (used for validating a
        complete plan's file list), rejects only when current_file_count > max_files.
        """
        max_files = cls.get_max_files_per_project()
        if current_file_count + adding > max_files:
            raise PathSafetyError(
                f"Project file count limit reached ({max_files} max files allowed)."
            )
