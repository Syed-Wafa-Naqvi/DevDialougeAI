# DevDialogue AI

An interactive, conversation-driven specification elicitation and codebase generation engine designed to eliminate prompt ambiguity in software prototyping.

---

## 🚀 Key Features & Capabilities

- **Enterprise Multi-App Architecture**: Decoupled, domain-driven Django applications (`accounts/`, `llm_engine/`, `dialogue/`, `generator/`, `chat/`, `exporter/`).
- **Multi-Model AI Engine**: Support for **Free AI (LLaMA 3.3 / Qwen)** out-of-the-box + **Google Gemini (3.5 Flash Lite / 3.8 Flash)**, **OpenAI (GPT-6 Luna)**, **Claude Sonnet 5.5**, and **DeepSeek (V4 Pro / Flash)** via `.env` keys.
- **Dynamic Elicitation & Dialogue Engine (Mode 1)**: Live AI-driven interviewing that adapts to developer inputs, detects conflicting constraints, calculates readiness completeness (0-100%), and synthesizes formal SRS summaries.
- **Incremental Code Generation (Mode 2)**: Module-by-module generation with live developer feedback & module modification loops before advancing.
- **Multi-Stack Code Generation**: Generates full production code across Python/Django, FastAPI, Node.js/Express/React, and Flask.
- **One-Click Project ZIP Export**: In-memory `.zip` project packager containing all generated modules and a project `README.md`.
- **Prism.js Syntax Highlighting**: Professional syntax highlighting for Python, HTML, JavaScript, CSS, and JSON in the split-screen code console.
- **Secure OTP Verification**: Email verification with a dynamic 2-minute countdown timer and admin overrides.

---

## 🏗️ Architecture & App Structure

```
DevDialougeAI/
├── accounts/          # User authentication, OTP verification, profiles, settings
├── llm_engine/        # Multi-model AI router (Free AI, Gemini, GPT-6 Luna, Claude Sonnet 5.5, DeepSeek)
├── dialogue/          # Requirement elicitation, ambiguity detection, completeness scoring
├── generator/         # Multi-stack file tree planner & code generator
├── chat/              # Chat sessions, interactive messaging, split-screen UI
├── exporter/          # In-memory ZIP archiver & download API
├── core/              # Templates, CSS styling & static assets
├── config/            # Root Django project settings & URL dispatcher
└── manage.py
```

---

## 🛠️ Installation & Setup

1. **Clone the repository**:
   ```bash
   git clone https://github.com/Syed-Wafa-Naqvi/DevDialougeAI.git
   cd DevDialougeAI
   ```

2. **Set up a virtual environment**:
   ```bash
   python3 -m venv env
   source env/bin/activate
   ```

3. **Install dependencies**:
   ```bash
   pip install -r requirements.txt
   ```

4. **Configure environment variables**:
   ```bash
   cp .env.example .env
   # Update SECRET_KEY, DEBUG, and optional API keys in .env
   python -c "from django.core.management.utils import get_random_secret_key; print('SECRET_KEY=' + get_random_secret_key())"
   ```

5. **Run database migrations**:
   ```bash
   python manage.py migrate
   ```

6. **Run the test suite**:
   ```bash
   python manage.py test
   ```

7. **Start the development server**:
   ```bash
   python manage.py runserver
   ```

---

## 🚀 Deployment

For production deployments:

1. **Run database migrations**:
   ```bash
   python manage.py migrate
   ```

2. **Collect static files**:
   ```bash
   python manage.py collectstatic --noinput
   ```

3. **Start the application with a WSGI/ASGI server**:
   ```bash
   gunicorn config.wsgi:application --bind 0.0.0.0:8000
   ```

4. **Reverse Proxy (Nginx + HTTPS / AWS Load Balancer)**:
   Set the following environment variables in production behind a TLS-terminating proxy:
   ```env
   DEBUG=False
   ALLOWED_HOSTS=yourdomain.com
   TRUST_PROXY_HEADERS=True
   CSRF_TRUSTED_ORIGINS=https://yourdomain.com
   SECURE_SSL_REDIRECT=True
   MAX_UPLOAD_SIZE_BYTES=10485760
   ```
   Configure Nginx to forward `X-Forwarded-Proto` and serve **only** public profile pictures from `/media/profile_pics/` (never expose `/media/` directly; private chat attachments are served through Django's owner-checked `/api/attachments/<id>/` endpoint):
   ```nginx
   server {
       listen 443 ssl;
       server_name yourdomain.com;
       client_max_body_size 12m;

       location /media/profile_pics/ {
           alias /path/to/DevDialougeAI/media/profile_pics/;
       }

       location / {
           proxy_pass http://127.0.0.1:8000;
           proxy_set_header Host $host;
           proxy_set_header X-Real-IP $remote_addr;
           proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
           proxy_set_header X-Forwarded-Proto $scheme;
       }
   }
   ```


---

## ⚡ Lite Runtime Checks (Optional & Feature-Flagged)

DevDialogue AI includes an optional **Lite Runtime Verification Engine** (`generator/runtime_verifier.py`) that runs execution checks (`compileall`, `manage.py check`, `pytest`/`unittest`) on generated code.

> **⚠️ Security & Isolation Notice**:
> Lite Runtime Checks execute generated Python code using system subprocesses with environment stripping and `resource.setrlimit` constraints (CPU time, memory caps, file size limits). This mode **does not provide full container isolation** (no Docker).
> - Restricted exclusively to **staff/admin users** when `RUNTIME_CHECKS_ENABLED=True`.
> - Only enable on server environments where subprocess execution risk is acceptable.

### Configuration (`.env`)
```env
RUNTIME_CHECKS_ENABLED=False
RUNTIME_CHECKS_TIMEOUT=60
RUNTIME_CHECKS_VENV_PATH=/path/to/venv/bin/python
```

---

## Autonomous Self-Healing (Optional & Feature-Flagged)

DevDialogue AI includes an optional self-healing engine (`core/self_healing.py`) that isolates candidate fixes in a temporary git worktree outside the project directory, runs the full Django test suite before touching live code, and optionally commits and pushes verified fixes to `origin`.

- Disabled by default (`SELF_HEALING_ENABLED=False`, `SELF_HEALING_AUTO_PUSH=False`).
- Never auto-repairs `core/self_healing.py`, `core/middleware.py`, `config/`, migrations, or test files.
- Enforces a cap of 3 auto-pushes per day, scans candidate code for environment secrets, and skips pushing when the live file has unpushed local changes.

### Configuration (`.env`)
```env
SELF_HEALING_ENABLED=False
SELF_HEALING_AUTO_COMMIT=False
SELF_HEALING_AUTO_PUSH=False
SELF_HEALING_BASE_BRANCH=main
SELF_HEALING_PUSH_BRANCH=main
SELF_HEALING_TEST_TIMEOUT=600
```

