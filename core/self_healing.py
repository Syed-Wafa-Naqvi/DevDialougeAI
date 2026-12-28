import ast
import logging
import os
import py_compile
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from django.conf import settings
from django.utils import timezone

logger = logging.getLogger('core.self_healing')


class SelfHealingEngine:
    """
    DevDialogue AI Autonomous Self-Healing Engine.
    
    Responsibilities:
    1. Intercept unhandled exceptions and 500 crashes across views and middleware.
    2. Extract the offending file, line number, and complete traceback within project workspace.
    3. Concurrency & Safety Gate: Verify no active code generation jobs or active user traffic are disrupted.
    4. AI Autonomous Repair: Prompt available LLM to synthesize a complete, verified bugfix.
    5. Multi-tier Verification: Verify syntax (AST & py_compile) and execute Django test suite.
    6. Version Control: Commit verified fixes to git and push to origin remote.
    7. Application Server Hot-Reload: Trigger clean reloader restart and restore user session.
    """

    MAX_HEALING_ATTEMPTS = 3
    MAX_DAILY_AUTO_PUSHES = 3
    GIT_COMMAND_TIMEOUT = 60
    PROTECTED_FILES = frozenset({
        "core/self_healing.py",
        "core/middleware.py",
    })
    _SECRET_ENV_SUBSTRINGS = (
        "API_KEY",
        "SECRET_KEY",
        "SECRET",
        "PASSWORD",
        "TOKEN",
        "PRIVATE_KEY",
    )
    _SECRET_PREFIXES = (
        "sk-ant-",
        "sk-proj-",
        "AIzaSy",
        "ghp_",
        "github_pat_",
    )
    _healing_lock = threading.Lock()
    _state_lock = threading.Lock()

    _current_state: Dict[str, Any] = {
        "status": "idle",           # idle, diagnosing, repairing, verifying, reloading, restored, failed
        "active_incident": None,
        "last_incident": None,
        "step": "idle",
        "message": "All systems operational",
        "timestamp": time.time(),
        "attempts": 0,
    }

    @classmethod
    def reset_state(cls) -> None:
        with cls._state_lock:
            cls._current_state = {
                "status": "idle",
                "active_incident": None,
                "last_incident": None,
                "step": "idle",
                "message": "All systems operational",
                "timestamp": time.time(),
                "attempts": 0,
            }

    @classmethod
    def get_status(cls) -> Dict[str, Any]:
        with cls._state_lock:
            return dict(cls._current_state)

    @classmethod
    def is_healing_active(cls) -> bool:
        with cls._state_lock:
            return cls._current_state.get("status") in ("diagnosing", "repairing", "verifying", "reloading")

    @classmethod
    def update_state(cls, status: str, step: str, message: str, **kwargs) -> None:
        with cls._state_lock:
            cls._current_state.update({
                "status": status,
                "step": step,
                "message": message,
                "timestamp": time.time(),
                **kwargs
            })
        logger.info("[SELF-HEALING] [STATUS: %s] %s | %s", status.upper(), step, message)

    @classmethod
    def get_sanitized_status(cls, is_staff: bool = False) -> Dict[str, Any]:
        status_data = cls.get_status()
        if is_staff:
            return status_data

        safe_messages = {
            "idle": "All systems operational",
            "diagnosing": "System maintenance in progress",
            "repairing": "System maintenance in progress",
            "verifying": "System maintenance in progress",
            "reloading": "System maintenance in progress",
            "restored": "Services restored",
            "failed": "System maintenance could not complete",
        }
        cur_status = status_data.get("status", "idle")
        safe_active = None
        if isinstance(status_data.get("active_incident"), dict):
            safe_active = {"id": status_data["active_incident"].get("id")}
        safe_last = None
        if isinstance(status_data.get("last_incident"), dict):
            safe_last = {"id": status_data["last_incident"].get("id")}

        return {
            "status": cur_status,
            "active_incident": safe_active,
            "last_incident": safe_last,
            "step": status_data.get("step", "idle"),
            "message": safe_messages.get(cur_status, "System status available"),
            "timestamp": status_data.get("timestamp"),
            "attempts": status_data.get("attempts", 0),
        }

    @classmethod
    def validate_target_file(cls, target_file: Any) -> Optional[str]:
        """
        Validates that target_file resolves to a .py file inside settings.BASE_DIR.
        Returns the resolved absolute path string if valid, else None.
        """
        if not isinstance(target_file, str) or not target_file.strip():
            return None
        try:
            base_dir = Path(settings.BASE_DIR).resolve()
            raw_path = Path(target_file)
            candidate = raw_path.resolve() if raw_path.is_absolute() else (base_dir / raw_path).resolve()
            if candidate == base_dir or not candidate.is_relative_to(base_dir):
                return None
            if candidate.suffix != '.py':
                return None
            return str(candidate)
        except Exception:
            return None

    @classmethod
    def is_protected_path(cls, relative_file: Optional[str]) -> bool:
        """
        Returns True for sensitive/infrastructure paths that must never be auto-repaired:
        core/self_healing.py, core/middleware.py, config/*, migrations, and tests.
        """
        if not relative_file:
            return True
        rel_posix = relative_file.replace("\\", "/").lstrip("./")
        if rel_posix in cls.PROTECTED_FILES:
            return True
        parts = [p for p in rel_posix.split("/") if p]
        if not parts:
            return True
        if parts[0] == "config":
            return True
        if "migrations" in parts or "tests" in parts:
            return True
        basename = parts[-1].lower()
        if basename == "tests.py" or basename.startswith("test_") or basename.endswith("_test.py"):
            return True
        return False

    @classmethod
    def _contains_environment_secrets(cls, code: str) -> Optional[str]:
        """
        Scans candidate code for any API key, password, or SECRET_KEY value present
        in the environment or Django settings. Returns the matched label (never the value)
        if a secret is found, else None.
        """
        if not code:
            return None

        secret_candidates = []
        for env_key, env_val in os.environ.items():
            upper_k = env_key.upper()
            if any(sub in upper_k for sub in cls._SECRET_ENV_SUBSTRINGS):
                val = (env_val or "").strip()
                if len(val) >= 8 and val.lower() not in ("true", "false", "none", "null"):
                    secret_candidates.append((env_key, val))

        for setting_name in ("SECRET_KEY", "FIELD_ENCRYPTION_KEY", "EMAIL_HOST_PASSWORD"):
            val = getattr(settings, setting_name, None)
            if isinstance(val, str) and len(val.strip()) >= 8:
                secret_candidates.append((setting_name, val.strip()))

        for label, secret_val in secret_candidates:
            if secret_val in code:
                return label

        for prefix in cls._SECRET_PREFIXES:
            if prefix in code:
                return f"prefix:{prefix}"

        return None

    @classmethod
    def _daily_auto_push_count(cls) -> int:
        try:
            from chat.models import SelfHealingIncident
            today_start = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
            return SelfHealingIncident.objects.filter(
                git_pushed=True,
                resolved_at__gte=today_start,
            ).count()
        except Exception as exc:
            logger.warning("[SELF-HEALING] Could not query daily auto-push count: %s", exc)
            return 0

    @classmethod
    def cleanup_stale_incidents(cls) -> int:
        """
        On server startup, marks any lingering 'investigating' or 'repairing' incidents as 'failed'.
        """
        try:
            from chat.models import SelfHealingIncident
            updated = SelfHealingIncident.objects.filter(
                status__in=['investigating', 'repairing']
            ).update(status='failed')
            if updated:
                logger.info("[SELF-HEALING STARTUP] Marked %d stale incident(s) as failed.", updated)
            return updated
        except Exception:
            return 0

    @classmethod
    def _run_git(cls, args: list, cwd: str, timeout: Optional[int] = None) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env['GIT_TERMINAL_PROMPT'] = '0'
        return subprocess.run(
            ['git'] + list(args),
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout or cls.GIT_COMMAND_TIMEOUT,
        )

    @classmethod
    def _atomic_write_file(cls, target_file: str, content: str) -> None:
        target_path = Path(target_file)
        fd, tmp_path = tempfile.mkstemp(
            dir=str(target_path.parent),
            prefix=f".{target_path.name}.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, str(target_path))
        except Exception:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except Exception:
                pass
            raise

    @classmethod
    def _format_commit_message(cls, relative_file: str, error_type: str) -> str:
        """Commit message contains ONLY the repaired file name and error type."""
        rel_posix = relative_file.replace("\\", "/")
        return f"fix(self-healing): repair {rel_posix} ({error_type})"

    @classmethod
    def extract_error_details(cls, exc: Exception, tb=None) -> Dict[str, Any]:
        """
        Parses the exception and traceback frames to locate the topmost
        project workspace source file responsible for the failure.
        """
        if tb is None:
            tb = exc.__traceback__

        tb_lines = traceback.format_exception(type(exc), exc, tb)
        tb_text = "".join(tb_lines)

        base_dir = str(settings.BASE_DIR)
        extracted_frames = traceback.extract_tb(tb) if tb else []

        offending_file = None
        offending_line = 0
        func_name = ""
        code_context = ""

        # Scan frames from bottom (most recent) to top to find the project file
        for frame in reversed(extracted_frames):
            fname = frame.filename
            if fname.startswith(base_dir):
                rel = os.path.relpath(fname, base_dir)
                # Ignore virtualenvs, hidden files, and test files if possible
                if not any(part in rel for part in ('env/', 'venv/', '.venv/', 'site-packages/', '<string>', '<stdin>')):
                    offending_file = fname
                    offending_line = frame.lineno
                    func_name = frame.name
                    break

        # Fallback if all frames were in site-packages
        if not offending_file and extracted_frames:
            for frame in extracted_frames:
                fname = frame.filename
                if fname.startswith(base_dir):
                    offending_file = fname
                    offending_line = frame.lineno
                    func_name = frame.name
                    break

        if not offending_file:
            return {
                "error_type": exc.__class__.__name__,
                "error_message": str(exc),
                "traceback": tb_text,
                "offending_file": None,
                "relative_file": None,
                "offending_line": 0,
                "func_name": "",
                "code_context": "",
            }

        rel_path = os.path.relpath(offending_file, base_dir)

        # Read context lines from the offending file
        try:
            with open(offending_file, 'r', encoding='utf-8', errors='ignore') as f:
                lines = f.readlines()
                start = max(0, offending_line - 20)
                end = min(len(lines), offending_line + 20)
                code_context = "".join(lines[start:end])
        except Exception:
            code_context = ""

        return {
            "error_type": exc.__class__.__name__,
            "error_message": str(exc),
            "traceback": tb_text,
            "offending_file": offending_file,
            "relative_file": rel_path,
            "offending_line": offending_line,
            "func_name": func_name,
            "code_context": code_context,
        }

    @classmethod
    def is_safe_to_heal(cls, timeout_seconds: float = 3.0) -> bool:
        """
        Safety gate verifying:
        1. No active background code generation jobs are in progress (Job.status='running').
        2. No other user requests are in flight (draining in-flight requests).
        """
        start_wait = time.time()
        while time.time() - start_wait < timeout_seconds:
            try:
                from chat.models import Job
                active_jobs = Job.objects.filter(status='running').exists()
                if active_jobs:
                    logger.info("[SELF-HEALING SAFETY] Active background generation job in progress. Waiting for completion...")
                    remaining = timeout_seconds - (time.time() - start_wait)
                    if remaining <= 0:
                        return False
                    time.sleep(min(0.5, remaining))
                    continue
            except Exception:
                pass

            try:
                from core.middleware import SelfHealingMiddleware
                active_reqs = SelfHealingMiddleware.get_active_requests_count()
                # If only the current stuck request is active, it is safe
                if active_reqs <= 1:
                    return True
                logger.info("[SELF-HEALING SAFETY] %d active requests in-flight. Waiting for quiet window...", active_reqs)
                remaining = timeout_seconds - (time.time() - start_wait)
                if remaining <= 0:
                    return False
                time.sleep(min(0.3, remaining))
            except Exception:
                return True

        return False

    @classmethod
    def trigger_healing(
        cls,
        exc: Exception,
        request=None,
        target_file: Optional[str] = None,
        offending_line: Optional[int] = None,
        run_async: bool = True
    ) -> Optional[Dict[str, Any]]:
        """
        Entry point called when an unhandled exception is caught.
        Records the incident in SQLite and dispatches the autonomous repair loop.
        """
        if not getattr(settings, 'SELF_HEALING_ENABLED', False):
            return None

        error_info = cls.extract_error_details(exc)
        if target_file is not None:
            validated_target = cls.validate_target_file(target_file)
            if not validated_target:
                logger.warning("[SELF-HEALING] Rejected invalid target_file: %s", target_file)
                return None
            error_info["offending_file"] = validated_target
            error_info["relative_file"] = os.path.relpath(validated_target, settings.BASE_DIR)
            if offending_line:
                error_info["offending_line"] = offending_line

        if not error_info.get("offending_file"):
            logger.info("[SELF-HEALING] No project file found in traceback for %s; skipping healing.", error_info["error_type"])
            return None

        req_path = getattr(request, 'path', '/') if request else "/"

        # If a healing cycle is already running, reuse its active incident instead of creating duplicates
        if cls._healing_lock.locked():
            logger.info("[SELF-HEALING] Healing pipeline already active; subsuming %s at %s.", error_info["error_type"], req_path)
            active = cls.get_status().get("active_incident") or {}
            return {
                "incident_id": active.get("id", int(time.time())),
                "error_type": error_info["error_type"],
                "error_message": error_info["error_message"],
                "offending_file": error_info["relative_file"],
                "offending_line": error_info["offending_line"],
                "request_path": req_path,
            }

        logger.warning(
            "[SELF-HEALING TRIGGERED] %s: %s in %s:%d (Path: %s)",
            error_info["error_type"],
            error_info["error_message"],
            error_info["relative_file"],
            error_info["offending_line"],
            req_path
        )

        # Record Incident in SQLite
        incident = None
        try:
            from chat.models import SelfHealingIncident
            incident = SelfHealingIncident.objects.create(
                error_type=error_info["error_type"],
                error_message=error_info["error_message"][:2000],
                offending_file=error_info["relative_file"],
                offending_line=error_info["offending_line"],
                traceback_text=error_info["traceback"][:5000],
                request_path=req_path[:255],
                status='investigating'
            )
        except Exception as e:
            logger.error("[SELF-HEALING] Failed to record incident in DB: %s", e)

        incident_id = incident.id if incident else int(time.time())

        cls.update_state(
            status="diagnosing",
            step="fault_isolation",
            message=f"Intercepted {error_info['error_type']} in {error_info['relative_file']}",
            active_incident={
                "id": incident_id,
                "error_type": error_info["error_type"],
                "error_message": error_info["error_message"],
                "file": error_info["relative_file"],
                "line": error_info["offending_line"],
                "path": req_path
            }
        )

        if run_async:
            repair_thread = threading.Thread(
                target=cls._run_healing_pipeline,
                args=(error_info, incident, req_path),
                daemon=True,
                name="SelfHealingWorker"
            )
            repair_thread.start()
        else:
            cls._run_healing_pipeline(error_info, incident, req_path)

        return {
            "incident_id": incident_id,
            "error_type": error_info["error_type"],
            "error_message": error_info["error_message"],
            "offending_file": error_info["relative_file"],
            "offending_line": error_info["offending_line"],
            "request_path": req_path
        }

    @classmethod
    def _run_healing_pipeline(cls, error_info: Dict[str, Any], incident_obj, request_path: str) -> bool:
        """
        Executes the autonomous healing lifecycle under the thread lock:
        1. Reject protected paths and check safety gate.
        2. Fetch origin and create an isolated temporary git worktree outside BASE_DIR.
        3. Synthesize, syntax-check, and run the full test suite inside the worktree
           (never modifying live files before tests pass).
        4. When SELF_HEALING_AUTO_PUSH is True and eligible, commit only the repaired file
           and push to origin HEAD:<branch> (retrying once with fetch+rebase+retest on reject,
           never using --force).
        5. Persist final incident status/commit/push metadata BEFORE updating live code.
        6. Apply the verified fix to the live repo (fast-forward merge if clean on push branch,
           otherwise atomic file write) and always remove the temporary worktree.
        """
        if not cls._healing_lock.acquire(blocking=False):
            logger.info("[SELF-HEALING] Healing pipeline already running. Subsuming error into active cycle.")
            return False

        target_file = error_info["offending_file"]
        relative_file = (error_info.get("relative_file") or "").replace("\\", "/")
        repo_root = str(Path(settings.BASE_DIR).resolve())
        worktree_dir = None
        success = False

        def _mark_incident_failed():
            if incident_obj:
                try:
                    incident_obj.status = 'failed'
                    incident_obj.save(update_fields=['status'])
                except Exception:
                    pass

        try:
            # 0. Protected path guard
            if cls.is_protected_path(relative_file):
                logger.warning("[SELF-HEALING] Refusing to auto-repair protected path: %s", relative_file)
                cls.update_state("failed", "protected_path", f"Protected file cannot be auto-repaired: {relative_file}")
                _mark_incident_failed()
                return False

            # 1. Safety Check
            cls.update_state("diagnosing", "safety_check", "Verifying active jobs and request quiet window...")
            if not cls.is_safe_to_heal(timeout_seconds=4.0):
                logger.warning("[SELF-HEALING] Safety gate timed out. Aborting healing pipeline.")
                cls.update_state("failed", "safety_gate_timeout", "Aborted: active jobs or in-flight requests did not drain in time.")
                _mark_incident_failed()
                return False

            if not os.path.exists(target_file):
                logger.error("[SELF-HEALING] Target file %s does not exist on disk.", target_file)
                cls.update_state("failed", "target_missing", f"File {target_file} not found.")
                _mark_incident_failed()
                return False

            with open(target_file, 'r', encoding='utf-8') as f:
                original_code = f.read()

            base_branch = (getattr(settings, 'SELF_HEALING_BASE_BRANCH', 'main') or 'main').strip()
            push_branch = (getattr(settings, 'SELF_HEALING_PUSH_BRANCH', 'main') or 'main').strip()
            auto_push = bool(getattr(settings, 'SELF_HEALING_AUTO_PUSH', False))
            auto_commit = bool(getattr(settings, 'SELF_HEALING_AUTO_COMMIT', False))
            origin_ref = f"origin/{base_branch}"

            # 2. Fetch origin and prepare isolated temporary worktree from origin/<base_branch>
            cls.update_state("diagnosing", "worktree_setup", f"Fetching origin and creating isolated worktree for {origin_ref}...")
            fetch_res = cls._run_git(['fetch', 'origin'], cwd=repo_root)
            origin_available = False
            if fetch_res.returncode == 0:
                verify_origin = cls._run_git(['rev-parse', '--verify', origin_ref], cwd=repo_root)
                origin_available = (verify_origin.returncode == 0)
            else:
                logger.warning("[SELF-HEALING GIT] git fetch origin failed: %s", (fetch_res.stderr or fetch_res.stdout).strip())

            has_unpushed_local_changes = False
            skip_push_reason = ""
            if origin_available:
                origin_blob = cls._run_git(['show', f"{origin_ref}:{relative_file}"], cwd=repo_root)
                if origin_blob.returncode != 0 or origin_blob.stdout != original_code:
                    has_unpushed_local_changes = True
                    skip_push_reason = (
                        f"Live file {relative_file} differs from {origin_ref}; "
                        "healing locally and skipping push to preserve unpushed work."
                    )
                    logger.info("[SELF-HEALING GIT] %s", skip_push_reason)
            else:
                has_unpushed_local_changes = True
                skip_push_reason = f"Remote ref {origin_ref} unavailable; healing locally without pushing."
                logger.info("[SELF-HEALING GIT] %s", skip_push_reason)

            worktree_dir = tempfile.mkdtemp(prefix='devdialogue_heal_wt_')
            # Remove the empty dir so git worktree add can create it cleanly
            os.rmdir(worktree_dir)

            base_ref = origin_ref if (origin_available and not has_unpushed_local_changes) else 'HEAD'
            wt_add = cls._run_git(['worktree', 'add', '--detach', worktree_dir, base_ref], cwd=repo_root)
            if wt_add.returncode != 0:
                logger.error("[SELF-HEALING GIT] Failed to create worktree from %s: %s", base_ref, (wt_add.stderr or wt_add.stdout).strip())
                cls.update_state("failed", "worktree_failed", "Failed to create temporary git worktree.")
                _mark_incident_failed()
                return False

            wt_target_file = os.path.join(worktree_dir, *relative_file.split('/'))
            os.makedirs(os.path.dirname(wt_target_file), exist_ok=True)
            if has_unpushed_local_changes:
                # Test against the live unpushed file content inside the isolated worktree
                with open(wt_target_file, 'w', encoding='utf-8') as f:
                    f.write(original_code)
            wt_baseline_code = original_code

            # 3. AI Repair & Full Test Verification Loop (inside worktree ONLY)
            candidate_code = None
            last_error = ""

            for attempt in range(1, cls.MAX_HEALING_ATTEMPTS + 1):
                cls.update_state(
                    status="repairing",
                    step=f"attempt_{attempt}",
                    message=f"Synthesizing autonomous AI code patch (Attempt {attempt}/{cls.MAX_HEALING_ATTEMPTS})...",
                    attempts=attempt
                )

                if incident_obj:
                    try:
                        incident_obj.status = 'repairing'
                        incident_obj.repair_attempts = attempt
                        incident_obj.save(update_fields=['status', 'repair_attempts'])
                    except Exception:
                        pass

                candidate_code = cls._generate_ai_fix(
                    error_info=error_info,
                    original_code=original_code,
                    attempt=attempt,
                    previous_failure=last_error
                )

                if not candidate_code:
                    last_error = "LLM returned empty, invalid, or non-matching edit payload."
                    continue

                if candidate_code == original_code:
                    logger.warning("[SELF-HEALING] Attempt %d left %s unchanged; rejecting.", attempt, relative_file)
                    last_error = "Candidate edit left the file unchanged."
                    continue

                # Verification Step 1: AST & Compilation
                cls.update_state("verifying", "ast_syntax_check", "Executing AST validation and bytecode compilation...")
                syntax_ok, syntax_err = cls._verify_syntax(candidate_code, relative_file, original_code=original_code)
                if not syntax_ok:
                    logger.warning("[SELF-HEALING] Attempt %d AST syntax check failed: %s", attempt, syntax_err)
                    last_error = f"SyntaxError in generated code: {syntax_err}"
                    continue

                # Verification Step 2: Write candidate in worktree ONLY and run full test suite
                cls.update_state("verifying", "regression_tests", "Executing full automated test suite in isolated worktree...")
                test_ok = False
                test_err = ""
                try:
                    with open(wt_target_file, 'w', encoding='utf-8') as f:
                        f.write(candidate_code)
                    test_ok, test_err = cls._run_full_tests(worktree_dir)
                except Exception as ex:
                    test_ok = False
                    test_err = str(ex)
                finally:
                    if not test_ok:
                        with open(wt_target_file, 'w', encoding='utf-8') as f:
                            f.write(wt_baseline_code)

                if not test_ok:
                    logger.warning("[SELF-HEALING] Attempt %d test suite failed: %s", attempt, test_err)
                    last_error = f"Automated test regression: {test_err}"
                    continue

                success = True
                logger.info("[SELF-HEALING] Code patch verified with 0 errors in worktree on attempt %d!", attempt)
                break

            if not success:
                logger.error("[SELF-HEALING] All %d repair attempts failed. Live file untouched.", cls.MAX_HEALING_ATTEMPTS)
                cls.update_state("failed", "repair_exhausted", f"Failed after {cls.MAX_HEALING_ATTEMPTS} attempts: {last_error}")
                _mark_incident_failed()
                return False

            if incident_obj:
                try:
                    incident_obj.status = 'verified'
                    incident_obj.save(update_fields=['status'])
                except Exception:
                    pass

            # 4. Version Control: Commit in worktree and optionally auto-push to origin
            git_commit_hash = ""
            git_pushed = False
            commit_msg = cls._format_commit_message(relative_file, error_info["error_type"])

            can_push = auto_push
            if can_push and has_unpushed_local_changes:
                can_push = False
                logger.info("[SELF-HEALING PUSH SKIPPED] %s", skip_push_reason)
            if can_push:
                leaked_secret = cls._contains_environment_secrets(candidate_code)
                if leaked_secret:
                    can_push = False
                    skip_push_reason = f"Push blocked: candidate code contains sensitive value ({leaked_secret})."
                    logger.warning("[SELF-HEALING PUSH BLOCKED] %s", skip_push_reason)
            if can_push:
                daily_pushes = cls._daily_auto_push_count()
                if daily_pushes >= cls.MAX_DAILY_AUTO_PUSHES:
                    can_push = False
                    skip_push_reason = f"Daily auto-push cap ({cls.MAX_DAILY_AUTO_PUSHES}) reached ({daily_pushes} today)."
                    logger.warning("[SELF-HEALING PUSH BLOCKED] %s", skip_push_reason)

            if can_push:
                if push_branch != base_branch:
                    date_str = timezone.now().strftime('%Y%m%d')
                    inc_id = incident_obj.id if (incident_obj and getattr(incident_obj, 'id', None)) else int(time.time())
                    target_push_branch = f"{push_branch}-{date_str}-{inc_id}"
                else:
                    target_push_branch = push_branch
                cls.update_state("reloading", "git_version_control", f"Committing and pushing verified patch to origin/{target_push_branch}...")
                git_commit_hash, git_pushed = cls._commit_and_push_in_worktree(
                    worktree_dir=worktree_dir,
                    relative_file=relative_file,
                    commit_msg=commit_msg,
                    push_branch=target_push_branch,
                    base_branch=base_branch,
                )

            # 5. Persist final incident status, commit hash, and git_pushed BEFORE updating the live file
            # (because updating live code triggers server reload!)
            if incident_obj:
                try:
                    incident_obj.git_committed = bool(git_commit_hash)
                    incident_obj.git_pushed = git_pushed
                    incident_obj.git_commit_hash = git_commit_hash or ''
                    incident_obj.status = 'resolved'
                    incident_obj.resolved_at = timezone.now()
                    incident_obj.save(update_fields=['git_committed', 'git_pushed', 'git_commit_hash', 'status', 'resolved_at'])
                except Exception as db_err:
                    logger.warning("[SELF-HEALING] Failed to save final incident metadata before live update: %s", db_err)

            # 6. Update live code LAST (fast-forward merge only when pushed directly to base_branch
            # and live repo is clean on that branch; otherwise atomic file write)
            cls.update_state("reloading", "apply_live_fix", f"Applying verified fix to {relative_file}...")
            applied_via_ff = False
            if git_pushed and push_branch == base_branch:
                status_proc = cls._run_git(['status', '--porcelain'], cwd=repo_root)
                branch_proc = cls._run_git(['rev-parse', '--abbrev-ref', 'HEAD'], cwd=repo_root)
                live_clean = (status_proc.returncode == 0 and not status_proc.stdout.strip())
                on_push_branch = (branch_proc.returncode == 0 and branch_proc.stdout.strip() == push_branch)
                if live_clean and on_push_branch:
                    cls._run_git(['fetch', 'origin'], cwd=repo_root)
                    ff_proc = cls._run_git(['merge', '--ff-only', origin_ref], cwd=repo_root)
                    if ff_proc.returncode == 0:
                        applied_via_ff = True
                        logger.info("[SELF-HEALING LIVE] Fast-forward merged %s into live repo.", origin_ref)
                    else:
                        logger.warning("[SELF-HEALING LIVE] Fast-forward merge failed (%s); falling back to atomic write.", (ff_proc.stderr or ff_proc.stdout).strip())

            if not applied_via_ff:
                cls._atomic_write_file(target_file, candidate_code)
                logger.info("[SELF-HEALING LIVE] Atomically wrote verified fix to %s.", relative_file)
                if auto_commit and not git_pushed:
                    local_hash, _ = cls._commit_fix(
                        target_file=target_file,
                        relative_file=relative_file,
                        error_type=error_info["error_type"],
                        attempt=cls._current_state.get("attempts", 1),
                    )
                    if local_hash and incident_obj:
                        try:
                            incident_obj.git_committed = True
                            incident_obj.git_commit_hash = local_hash
                            incident_obj.save(update_fields=['git_committed', 'git_commit_hash'])
                            git_commit_hash = local_hash
                        except Exception:
                            pass

            # 7. Hot-Reload Application Server
            cls.update_state("reloading", "hot_reload", "Triggering application worker hot-reload...")
            cls._trigger_server_reload()

            cls.update_state(
                status="restored",
                step="restored",
                message=f"Autonomously repaired {relative_file} ({git_commit_hash[:7] if git_commit_hash else 'verified'}). Services restored.",
                last_incident=cls._current_state.get("active_incident")
            )
            return True

        except Exception as e:
            logger.exception("[SELF-HEALING PIPELINE CRASH] %s", str(e))
            cls.update_state("failed", "pipeline_exception", str(e))
            _mark_incident_failed()
            return False
        finally:
            if worktree_dir:
                try:
                    cls._run_git(['worktree', 'remove', '--force', worktree_dir], cwd=repo_root)
                except Exception:
                    pass
                shutil.rmtree(worktree_dir, ignore_errors=True)
                try:
                    cls._run_git(['worktree', 'prune'], cwd=repo_root)
                except Exception:
                    pass
            cls._healing_lock.release()

    @classmethod
    def _build_file_context_for_prompt(
        cls,
        relative_file: str,
        original_code: str,
        offending_line: int = 0,
        func_name: str = "",
        large_file_threshold: int = 4000,
    ) -> str:
        """
        For small files, returns the full file content.
        For large files (e.g. chat/views.py), returns top-level imports plus the
        enclosing failing function/class and nearby lines so the prompt stays compact.
        """
        if len(original_code) <= large_file_threshold:
            return f"[CURRENT FILE CONTENT: {relative_file}]\n{original_code}"

        lines = original_code.splitlines(keepends=True)
        total_lines = len(lines)

        # 1. Collect top-level imports
        import_lines = []
        try:
            tree = ast.parse(original_code)
            for node in tree.body:
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    s = max(1, getattr(node, 'lineno', 1))
                    e = getattr(node, 'end_lineno', s)
                    import_lines.extend(lines[s - 1:e])
        except SyntaxError:
            for ln in lines[:80]:
                stripped = ln.lstrip()
                if stripped.startswith(('import ', 'from ')):
                    import_lines.append(ln)

        # 2. Locate enclosing function/class around offending_line (or matching func_name)
        focus_start = max(1, (offending_line or 1) - 30)
        focus_end = min(total_lines, (offending_line or 1) + 40)
        try:
            tree = ast.parse(original_code)
            best_node = None
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    n_start = getattr(node, 'lineno', 0)
                    n_end = getattr(node, 'end_lineno', n_start)
                    if offending_line and n_start <= offending_line <= n_end:
                        if best_node is None or (n_end - n_start) < (
                            getattr(best_node, 'end_lineno', 0) - getattr(best_node, 'lineno', 0)
                        ):
                            best_node = node
                    elif not offending_line and func_name and node.name == func_name and best_node is None:
                        best_node = node
            if best_node is not None:
                n_start = getattr(best_node, 'lineno', focus_start)
                n_end = getattr(best_node, 'end_lineno', focus_end)
                # Include decorators if present
                if getattr(best_node, 'decorator_list', None):
                    n_start = min(n_start, best_node.decorator_list[0].lineno)
                if (n_end - n_start) <= 180:
                    focus_start = max(1, n_start - 10)
                    focus_end = min(total_lines, n_end + 10)
                else:
                    focus_start = max(n_start, (offending_line or n_start) - 45)
                    focus_end = min(n_end, (offending_line or n_start) + 45)
        except SyntaxError:
            pass

        imports_block = "".join(import_lines).strip()
        focus_block = "".join(lines[focus_start - 1:focus_end])

        parts = []
        if imports_block:
            parts.append(f"[FILE IMPORTS: {relative_file}]\n{imports_block}")
        parts.append(
            f"[FAILING FUNCTION & NEARBY CODE: {relative_file} (lines {focus_start}-{focus_end} of {total_lines})]\n"
            f"{focus_block}"
        )
        return "\n\n".join(parts)

    @classmethod
    def _apply_edit_response(
        cls,
        raw_response: str,
        relative_file: str,
        original_code: str,
    ) -> Tuple[Optional[str], str]:
        """
        Parses a JSON edit response and applies replace_in_file operation(s) to
        relative_file using EditProtocolEngine. Rejects ambiguous matches, invalid
        targets, and edits that leave the file unchanged.
        """
        from generator.protocol import EditProtocolEngine, ProtocolValidationError

        if not raw_response or not raw_response.strip():
            return None, "Empty AI response."

        rel_posix = relative_file.replace("\\", "/")
        try:
            payload = EditProtocolEngine.parse_payload(raw_response)
        except ProtocolValidationError as err:
            return None, str(err)

        # Normalize shorthand {"old": ..., "new": ...} or {"edits": [...]} into EditProtocolEngine schema
        if "operations" not in payload:
            if "old" in payload and "new" in payload:
                payload = {
                    "operations": [
                        {
                            "op": "replace_in_file",
                            "path": rel_posix,
                            "old": payload["old"],
                            "new": payload["new"],
                        }
                    ]
                }
            elif isinstance(payload.get("edits"), list):
                payload = {
                    "operations": [
                        {
                            "op": "replace_in_file",
                            "path": e.get("path") or rel_posix,
                            "old": e.get("old"),
                            "new": e.get("new"),
                        }
                        for e in payload["edits"]
                        if isinstance(e, dict)
                    ]
                }

        ops = payload.get("operations")
        if not isinstance(ops, list) or not ops:
            return None, "Payload must contain at least one replace_in_file operation."

        normalized_ops = []
        for idx, op in enumerate(ops):
            if not isinstance(op, dict):
                return None, f"Operation #{idx + 1} must be a JSON object."
            op_type = op.get("op", "replace_in_file")
            if op_type != "replace_in_file":
                return None, f"Only 'replace_in_file' operations are allowed (got '{op_type}')."
            op_path = (op.get("path") or rel_posix).replace("\\", "/")
            if op_path != rel_posix:
                return None, f"Operation #{idx + 1} targeted '{op_path}' instead of '{rel_posix}'."
            if not op.get("old"):
                return None, f"Operation #{idx + 1} has empty 'old' text."
            normalized_ops.append({
                "op": "replace_in_file",
                "path": rel_posix,
                "old": op["old"],
                "new": op.get("new"),
            })

        try:
            validated_ops = EditProtocolEngine.validate_operations(
                {"operations": normalized_ops},
                {rel_posix: original_code},
            )
            updated_files = EditProtocolEngine.apply_operations_atomically(
                validated_ops,
                {rel_posix: original_code},
            )
        except ProtocolValidationError as err:
            return None, str(err)

        updated_code = updated_files.get(rel_posix, original_code)
        if updated_code == original_code:
            return None, "Edit left the file unchanged."

        return updated_code, ""

    @classmethod
    def _generate_ai_fix(
        cls,
        error_info: Dict[str, Any],
        original_code: str,
        attempt: int,
        previous_failure: str = ""
    ) -> Optional[str]:
        """
        Prompts LLMRouter with the exception context and either the full file (small files)
        or imports + failing function/nearby code (large files), requesting small JSON
        replace_in_file edits validated via EditProtocolEngine.
        """
        from llm_engine.router import LLMRouter

        relative_file = (error_info.get('relative_file') or '').replace("\\", "/")

        system_prompt = (
            "You are DevDialogue AI's Autonomous Codebase Self-Healing Engine.\n"
            "An internal server runtime exception occurred in the DevDialogue AI Django application.\n"
            "Your objective is to diagnose the root cause and return MINIMAL, targeted JSON edits "
            "for the target file.\n\n"
            "Return ONLY a valid JSON object matching this exact schema:\n"
            "{\n"
            '  "operations": [\n'
            '    {"op": "replace_in_file", "path": "<relative_file>", "old": "<exact existing snippet>", "new": "<fixed snippet>"}\n'
            "  ]\n"
            "}\n\n"
            "Rules:\n"
            "1. Output ONLY valid JSON (no prose or explanation).\n"
            "2. Each 'old' snippet must match the existing file verbatim and EXACTLY ONCE (include enough surrounding lines to be unique).\n"
            "3. Keep edits minimal and preserve all other existing classes, functions, routes, and imports.\n"
            "4. Never return an edit that leaves the file unchanged."
        )

        feedback_section = ""
        if previous_failure:
            feedback_section = (
                f"\n\n[PREVIOUS ATTEMPT VERIFICATION FAILURE]\n"
                f"{previous_failure}\n"
                f"Please correct the above failure while resolving the original defect."
            )

        file_context = cls._build_file_context_for_prompt(
            relative_file=relative_file,
            original_code=original_code,
            offending_line=error_info.get('offending_line', 0),
            func_name=error_info.get('func_name', ''),
        )

        prompt = (
            f"[INTERNAL RUNTIME EXCEPTION]\n"
            f"Exception Type: {error_info['error_type']}\n"
            f"Exception Message: {error_info['error_message']}\n"
            f"Offending File: {relative_file} (Line {error_info['offending_line']} in '{error_info['func_name']}')\n\n"
            f"[TRACEBACK]\n"
            f"{error_info['traceback']}\n"
            f"{feedback_section}\n\n"
            f"{file_context}\n\n"
            f"Return ONLY the JSON edit payload targeting '{relative_file}'."
        )

        try:
            raw_response = LLMRouter.generate(
                prompt=prompt,
                system_prompt=system_prompt,
                purpose='self_healing'
            )
            updated_code, err = cls._apply_edit_response(raw_response, relative_file, original_code)
            if err:
                logger.warning("[SELF-HEALING EDIT REJECTED] Attempt %d: %s", attempt, err)
                return None
            return updated_code
        except Exception as e:
            logger.error("[SELF-HEALING AI CALL FAILED] %s", str(e))
            return None

    @classmethod
    def _clean_code_response(cls, text: str) -> str:
        """
        Extracts clean python code from LLM response, stripping code blocks if present.
        """
        if not text:
            return ""
        
        # If wrapped in ```python ... ```
        match = re.search(r'```(?:python)?\s*\n([\s\S]*?)\n```', text)
        if match:
            return match.group(1).strip() + "\n"

        # If wrapped in generic backticks
        if text.startswith('```') and text.endswith('```'):
            lines = text.splitlines()
            return "\n".join(lines[1:-1]).strip() + "\n"

        return text.strip() + "\n"

    @classmethod
    def _verify_syntax(cls, code: str, relative_path: str, original_code: str = "") -> Tuple[bool, str]:
        """
        Checks AST validity, compilation, and structural sanity.
        """
        if not code or not code.strip():
            return False, "Candidate code is empty."

        try:
            ast.parse(code, filename=relative_path)
            compile(code, relative_path, 'exec')
        except SyntaxError as e:
            return False, f"Line {e.lineno}: {e.msg}"
        except Exception as e:
            return False, str(e)

        # Structural sanity check:
        # If original code defines functions or classes, candidate replacement must preserve them
        if original_code:
            orig_defs = len(re.findall(r'^\s*(?:def|class)\s+\w+', original_code, re.MULTILINE))
            cand_defs = len(re.findall(r'^\s*(?:def|class)\s+\w+', code, re.MULTILINE))
            if orig_defs >= 3 and cand_defs == 0:
                return False, f"Candidate code dropped all {orig_defs} function/class definitions."
            if len(code) < min(100, len(original_code) * 0.2):
                return False, f"Candidate code is suspiciously truncated ({len(code)} bytes vs original {len(original_code)} bytes)."

        return True, ""

    @classmethod
    def _run_full_tests(cls, worktree_dir: str) -> Tuple[bool, str]:
        """
        Executes the full Django test suite inside the isolated worktree.
        Uses SELF_HEALING_TEST_TIMEOUT (default 600s).
        """
        timeout_seconds = int(getattr(settings, 'SELF_HEALING_TEST_TIMEOUT', 600))
        cmd = [sys.executable, 'manage.py', 'test']
        logger.info("[SELF-HEALING TEST] Running full test suite in %s (timeout=%ds)", worktree_dir, timeout_seconds)

        env = dict(os.environ)
        env.pop('DEVDIALOGUE_HEALING_VERIFICATION', None)
        env['SELF_HEALING_ENABLED'] = 'False'
        env['SELF_HEALING_AUTO_COMMIT'] = 'False'
        env['SELF_HEALING_AUTO_PUSH'] = 'False'

        try:
            proc = subprocess.run(
                cmd,
                cwd=worktree_dir,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
            )
            if proc.returncode == 0:
                return True, ""
            return False, (proc.stderr or proc.stdout)[-800:]
        except subprocess.TimeoutExpired:
            return False, f"Full test suite timed out after {timeout_seconds}s"
        except Exception as e:
            logger.warning("[SELF-HEALING TEST EXECUTION ERROR] %s", e)
            return False, f"Test execution failed: {str(e)}"

    @classmethod
    def _run_app_tests(cls, relative_file: str, worktree_dir: Optional[str] = None) -> Tuple[bool, str]:
        """Backward-compatible wrapper that runs the full test suite."""
        return cls._run_full_tests(worktree_dir or str(settings.BASE_DIR))

    @classmethod
    def _is_non_fast_forward_push_error(cls, output: str) -> bool:
        """Returns True only when git push failed because origin moved ahead (non-fast-forward / fetch first)."""
        lower = (output or "").lower()
        return any(
            marker in lower
            for marker in (
                'non-fast-forward',
                'fetch first',
                'contains work that you do',
                'tip of your current branch is behind',
            )
        )

    @classmethod
    def _commit_and_push_in_worktree(
        cls,
        worktree_dir: str,
        relative_file: str,
        commit_msg: str,
        push_branch: str,
        base_branch: Optional[str] = None,
    ) -> Tuple[str, bool]:
        """
        Commits ONLY the repaired file in the worktree and pushes HEAD:refs/heads/<push_branch>
        to origin with GIT_TERMINAL_PROMPT=0 and a 60s timeout.
        If push is rejected because origin moved, fetches, rebases, reruns the full
        test suite, and retries the push once (never uses --force).
        """
        commit_hash = ""
        pushed = False
        rebase_target = f"origin/{push_branch}"
        fallback_rebase = f"origin/{base_branch}" if base_branch else rebase_target

        add_res = cls._run_git(['add', '--', relative_file], cwd=worktree_dir)
        if add_res.returncode != 0:
            logger.error("[SELF-HEALING GIT] git add failed: %s", (add_res.stderr or add_res.stdout).strip())
            return "", False

        commit_res = cls._run_git(['commit', '--only', '-m', commit_msg, '--', relative_file], cwd=worktree_dir)
        if commit_res.returncode != 0:
            logger.info("[SELF-HEALING GIT COMMIT NOTE] %s", (commit_res.stdout or commit_res.stderr).strip())
            return "", False

        hash_res = cls._run_git(['rev-parse', 'HEAD'], cwd=worktree_dir)
        commit_hash = hash_res.stdout.strip() if hash_res.returncode == 0 else ""

        push_refspec = f"HEAD:refs/heads/{push_branch}"
        push_res = cls._run_git(['push', 'origin', push_refspec], cwd=worktree_dir)
        if push_res.returncode == 0:
            logger.info("[SELF-HEALING GIT] Pushed %s to origin/%s.", commit_hash[:7], push_branch)
            return commit_hash, True

        push_err_output = (push_res.stderr or push_res.stdout or "").strip()
        if not cls._is_non_fast_forward_push_error(push_err_output):
            logger.error(
                "[SELF-HEALING GIT] Push to origin/%s failed (not a non-fast-forward rejection; skipping retry): %s",
                push_branch,
                push_err_output[:300],
            )
            return commit_hash, False

        logger.warning(
            "[SELF-HEALING GIT] Initial push to origin/%s rejected because origin moved (%s). Fetching, rebasing, retesting, and retrying once...",
            push_branch,
            push_err_output[:300],
        )

        # Retry once: fetch -> rebase -> rerun full tests -> push (never --force)
        fetch_res = cls._run_git(['fetch', 'origin'], cwd=worktree_dir)
        if fetch_res.returncode != 0:
            logger.error("[SELF-HEALING GIT] Retry fetch failed: %s", (fetch_res.stderr or fetch_res.stdout).strip())
            return commit_hash, False

        verify_target = cls._run_git(['rev-parse', '--verify', rebase_target], cwd=worktree_dir)
        actual_rebase_ref = rebase_target if verify_target.returncode == 0 else fallback_rebase
        rebase_res = cls._run_git(['rebase', actual_rebase_ref], cwd=worktree_dir)
        if rebase_res.returncode != 0:
            logger.error("[SELF-HEALING GIT] Rebase onto %s failed; aborting rebase.", actual_rebase_ref)
            cls._run_git(['rebase', '--abort'], cwd=worktree_dir)
            return commit_hash, False

        retest_ok, retest_err = cls._run_full_tests(worktree_dir)
        if not retest_ok:
            logger.error("[SELF-HEALING GIT] Full test suite failed after rebase: %s", retest_err)
            return commit_hash, False

        hash_res2 = cls._run_git(['rev-parse', 'HEAD'], cwd=worktree_dir)
        if hash_res2.returncode == 0:
            commit_hash = hash_res2.stdout.strip()

        retry_push = cls._run_git(['push', 'origin', push_refspec], cwd=worktree_dir)
        if retry_push.returncode == 0:
            logger.info("[SELF-HEALING GIT] Retry push succeeded (%s -> origin/%s).", commit_hash[:7], push_branch)
            pushed = True
        else:
            logger.error("[SELF-HEALING GIT] Retry push failed: %s", (retry_push.stderr or retry_push.stdout).strip()[:300])

        return commit_hash, pushed

    @classmethod
    def _commit_fix(
        cls,
        target_file: str,
        relative_file: str,
        error_type: str,
        attempt: int
    ) -> Tuple[str, bool]:
        """
        Creates a local git commit containing ONLY the repaired file when
        SELF_HEALING_AUTO_COMMIT is enabled. Does not push.
        """
        if not getattr(settings, 'SELF_HEALING_AUTO_COMMIT', False):
            return "", False

        base_dir = str(settings.BASE_DIR)
        commit_hash = ""

        try:
            commit_msg = cls._format_commit_message(relative_file, error_type)
            res = cls._run_git(
                ['commit', '--only', '-m', commit_msg, '--', target_file],
                cwd=base_dir,
            )
            if res.returncode == 0:
                logger.info("[SELF-HEALING GIT] Successfully committed fix locally: %s", commit_msg)
                hash_proc = cls._run_git(['rev-parse', 'HEAD'], cwd=base_dir)
                commit_hash = hash_proc.stdout.strip()
            else:
                logger.info("[SELF-HEALING GIT COMMIT NOTE] %s", res.stdout or res.stderr)
        except Exception as e:
            logger.error("[SELF-HEALING GIT ERROR] %s", str(e))

        return commit_hash, False

    @classmethod
    def _trigger_server_reload(cls) -> None:
        """
        Touches manage.py and config/wsgi.py to trigger Django runserver / Gunicorn reloader.
        """
        base_dir = Path(settings.BASE_DIR)
        targets = [base_dir / 'manage.py', base_dir / 'config' / 'wsgi.py']
        for p in targets:
            if p.exists():
                try:
                    os.utime(str(p), None)
                    logger.info("[SELF-HEALING RELOAD] Touched %s to trigger server hot-reload.", p.name)
                except Exception as e:
                    logger.warning("[SELF-HEALING RELOAD NOTICE] %s: %s", p.name, e)


def render_self_healing_response(request, incident_data: Optional[Dict[str, Any]] = None, status_code: int = 503):
    """
    Renders either a JSON error payload for API/SSE endpoints, or the styled
    self_healing.html maintenance screen for browser page requests.
    Technical exception details (error message, file name, line number) are only
    shown to authenticated staff/superuser accounts.
    """
    path = getattr(request, 'path', '/')
    headers = getattr(request, 'headers', {})
    accept = headers.get('accept', '') if hasattr(headers, 'get') else ''
    user = getattr(request, 'user', None)
    is_staff = bool(
        user
        and getattr(user, 'is_authenticated', False)
        and (getattr(user, 'is_staff', False) or getattr(user, 'is_superuser', False))
    )

    is_api = (
        path.startswith('/api/') or
        'application/json' in accept or
        headers.get('x-requested-with') == 'XMLHttpRequest' or
        'text/event-stream' in accept
    )

    if is_staff:
        safe_incident = incident_data or {}
    else:
        safe_incident = {"incident_id": incident_data.get("incident_id")} if incident_data and incident_data.get("incident_id") else {}

    if is_api:
        from django.http import JsonResponse
        return JsonResponse({
            "status": "self_healing",
            "healing": True,
            "message": "DevDialogue AI autonomous self-healing in progress. The internal system issue is being resolved.",
            "incident": safe_incident,
        }, status=status_code)

    from django.shortcuts import render
    ctx = {
        "original_path": path,
        "show_technical_details": is_staff,
        "incident_id": incident_data.get("incident_id") if incident_data else "",
        "error_type": incident_data.get("error_type") if (is_staff and incident_data) else "",
        "error_message": incident_data.get("error_message") if (is_staff and incident_data) else "",
        "offending_file": incident_data.get("offending_file") if (is_staff and incident_data) else "",
        "offending_line": incident_data.get("offending_line") if (is_staff and incident_data) else 0,
        "request_path": path,
    }
    return render(request, 'self_healing.html', ctx, status=status_code)

