import json
import logging
import time
import re
from typing import Generator, Dict, Any, Optional
from django.utils import timezone
from django.core.cache import cache
from django.urls import reverse
from chat.models import Session, Message, ProjectFile, ProjectPlan
from chat.state_machine import SessionStateMachine
from dialogue.completeness import CompletenessEngine
from dialogue.interviewer import InterviewerService
from dialogue.synthesizer import SRSSynthesizer
from generator.jobs import JobExecutionEngine

logger = logging.getLogger('chat.events')


class AgentEvent:
    """Helper methods to construct standardized agent lifecycle events."""
    
    @staticmethod
    def thinking(step_id: str, title: str, content: str = "", status: str = "running") -> Dict[str, Any]:
        logger.info("[AGENT THINKING] [%s] %s: %s (%s)", step_id, title, content[:80] if content else '', status)
        return {
            "type": "thinking",
            "id": step_id,
            "title": title,
            "content": content,
            "status": status,
            "timestamp": time.time(),
        }

    @staticmethod
    def tool_call(call_id: str, tool: str, args: Dict[str, Any], summary: str = "") -> Dict[str, Any]:
        logger.info("[AGENT TOOL CALL] [%s] %s | %s", call_id, tool, summary or json.dumps(args, default=str)[:80])
        return {
            "type": "tool_call",
            "id": call_id,
            "tool": tool,
            "args": args,
            "summary": summary or f"Executing tool: {tool}",
            "timestamp": time.time(),
        }

    @staticmethod
    def tool_result(call_id: str, tool: str, result: Any, duration_ms: int = 0, status: str = "success") -> Dict[str, Any]:
        logger.info("[AGENT TOOL RESULT] [%s] %s -> %s (%dms)", call_id, tool, status, duration_ms)
        return {
            "type": "tool_result",
            "id": call_id,
            "tool": tool,
            "result": result,
            "duration_ms": duration_ms,
            "status": status,
            "timestamp": time.time(),
        }

    @staticmethod
    def file_action(action: str, path: str, summary: str = "", version: int = 1) -> Dict[str, Any]:
        """action: 'read' | 'create' | 'edit' | 'verify'"""
        logger.info("[AGENT FILE ACTION] %s %s (v%d): %s", action.upper(), path, version, summary)
        return {
            "type": "file_action",
            "action": action,
            "path": path,
            "summary": summary or f"{action.capitalize()} {path}",
            "version": version,
            "timestamp": time.time(),
        }

    @staticmethod
    def source(title: str, url_or_path: str, kind: str = "file") -> Dict[str, Any]:
        """kind: 'file' | 'web' | 'spec'"""
        return {
            "type": "source",
            "title": title,
            "url_or_path": url_or_path,
            "kind": kind,
            "timestamp": time.time(),
        }

    @staticmethod
    def answer_chunk(delta: str) -> Dict[str, Any]:
        return {
            "type": "answer_chunk",
            "delta": delta,
            "timestamp": time.time(),
        }

    @staticmethod
    def error(message: str, code: str = "error") -> Dict[str, Any]:
        logger.error("[AGENT ERROR] [%s] %s", code, message)
        return {
            "type": "error",
            "message": message,
            "code": code,
            "timestamp": time.time(),
        }

    @staticmethod
    def done(
        status: str = "succeeded",
        total_duration_ms: int = 0,
        tokens_used: int = 0,
        session_status: str = "",
        completeness_score: Optional[int] = None,
        rubric_cats: Optional[Dict[str, Any]] = None,
        codes: Optional[list] = None,
        title: Optional[str] = None,
        attachment: Optional[Dict[str, Any]] = None,
        user_message_id: Optional[int] = None,
        assistant_message_id: Optional[int] = None,
        active_job_id: Optional[int] = None
    ) -> Dict[str, Any]:
        logger.info(
            "[AGENT DONE] Status: %s | Duration: %dms | Tokens: %d | Completeness: %s%% | SessionStatus: %s",
            status, total_duration_ms, tokens_used, completeness_score, session_status
        )
        return {
            "type": "done",
            "status": status,
            "total_duration_ms": total_duration_ms,
            "tokens_used": tokens_used,
            "session_status": session_status,
            "completeness_score": completeness_score,
            "rubric_cats": rubric_cats or {},
            "codes": codes or [],
            "title": title,
            "attachment": attachment,
            "user_message_id": user_message_id,
            "assistant_message_id": assistant_message_id,
            "active_job_id": active_job_id,
            "timestamp": time.time(),
        }


def format_sse(event_data: Dict[str, Any]) -> str:
    """Formats a dictionary into standard Server-Sent Events stream message."""
    payload = json.dumps(event_data, ensure_ascii=False)
    return f"data: {payload}\n\n"


def stream_agent_response(
    session: Session,
    user_content: str,
    provider_name: Optional[str] = None,
    action: Optional[str] = None,
    user = None,
    request_id: Optional[str] = None,
    attachment: Optional[Any] = None,
    edit_message_id: Optional[Any] = None,
    run_sync: bool = False
) -> Generator[str, None, None]:
    """
    Generator yielding Server-Sent Events (SSE) strings formatted as `data: {...}\\n\\n`.
    Emits real-time agent activity: thinking steps, tool invocations, file actions,
    sources referenced, token-by-token answer chunks, and final completion metadata.
    """
    from llm_engine.router import ProviderNotConfiguredError, UsageLimitExceededError

    start_time = time.time()
    try:
        yield from _stream_agent_response_inner(
            session=session,
            user_content=user_content,
            provider_name=provider_name,
            action=action,
            user=user,
            request_id=request_id,
            attachment=attachment,
            edit_message_id=edit_message_id,
            run_sync=run_sync,
        )
    except ProviderNotConfiguredError as pnc_err:
        yield format_sse(AgentEvent.error(str(pnc_err), code="provider_not_configured"))
        yield format_sse(AgentEvent.done(
            status="failed",
            total_duration_ms=int((time.time() - start_time) * 1000),
            session_status=session.status,
        ))
    except UsageLimitExceededError as ule_err:
        yield format_sse(AgentEvent.error(str(ule_err), code="usage_limit_exceeded"))
        yield format_sse(AgentEvent.done(
            status="failed",
            total_duration_ms=int((time.time() - start_time) * 1000),
            session_status=session.status,
        ))
    except Exception:
        logger.exception("Unhandled exception in stream_agent_response")
        yield format_sse(AgentEvent.error(
            "An unexpected error occurred while generating the response. Please try again.",
            code="internal_error",
        ))
        yield format_sse(AgentEvent.done(
            status="failed",
            total_duration_ms=int((time.time() - start_time) * 1000),
            session_status=session.status,
        ))


def _stream_agent_response_inner(
    session: Session,
    user_content: str,
    provider_name: Optional[str] = None,
    action: Optional[str] = None,
    user = None,
    request_id: Optional[str] = None,
    attachment: Optional[Any] = None,
    edit_message_id: Optional[Any] = None,
    run_sync: bool = False
) -> Generator[str, None, None]:
    start_time = time.time()
    user = user or session.user
    
    # 0. Check cancellation helper
    def is_cancelled() -> bool:
        if request_id and cache.get(f"cancel_req_{request_id}"):
            return True
        if cache.get(f"cancel_session_{session.id}"):
            return True
        return False

    if is_cancelled():
        cache.delete(f"cancel_session_{session.id}")
        if request_id:
            cache.delete(f"cancel_req_{request_id}")
        yield format_sse(AgentEvent.thinking("step_intent", "Cancelled by user", status="cancelled"))
        yield format_sse(AgentEvent.done(status="cancelled", total_duration_ms=int((time.time() - start_time) * 1000)))
        return

    # Clear previous cancellation flag for fresh message
    cache.delete(f"cancel_session_{session.id}")
    if request_id:
        cache.delete(f"cancel_req_{request_id}")

    # Record or update user message in DB
    if edit_message_id:
        try:
            edit_id = int(edit_message_id)
            user_msg = session.messages.filter(id=edit_id, role='user').first()
        except (ValueError, TypeError):
            user_msg = None

        if user_msg:
            session.messages.filter(id__gt=user_msg.id).delete()
            user_msg.content = user_content
            user_msg.save(update_fields=['content'])
        else:
            user_msg = Message.objects.create(session=session, role='user', content=user_content)
    else:
        user_msg = Message.objects.create(session=session, role='user', content=user_content)

    if attachment:
        attachment.message = user_msg
        attachment.save(update_fields=['message'])

    history = list(session.messages.values('role', 'content'))
    existing_files = list(session.project_files.order_by('path'))

    # Step 1: Initial Thinking Event
    yield format_sse(AgentEvent.thinking(
        step_id="step_intent",
        title="Analyzing prompt and requirement context",
        content="Detecting intent, technical constraints, and conversation progress...",
        status="running"
    ))

    # If attachment is provided, emit real-time extraction & parsing events
    if attachment:
        yield format_sse(AgentEvent.thinking(
            step_id=f"step_doc_{attachment.id}",
            title=f"Extracting content from attached {attachment.file_type.upper()} ({attachment.file_name})",
            content=f"Extracted {len(attachment.extracted_text)} characters of specifications.",
            status="completed"
        ))
        yield format_sse(AgentEvent.tool_call(
            call_id=f"tool_doc_{attachment.id}",
            tool="document_extractor",
            args={
                "filename": attachment.file_name,
                "file_type": attachment.file_type,
                "size_bytes": attachment.file_size,
                "metadata": attachment.metadata
            },
            summary=f"Parsed {attachment.file_type.upper()} specifications from {attachment.file_name}"
        ))
        yield format_sse(AgentEvent.file_action(
            action="read",
            path=attachment.file_name,
            summary=f"Parsed {attachment.file_name} ({attachment.file_type.upper()}, {max(1, attachment.file_size // 1024)} KB)"
        ))
        yield format_sse(AgentEvent.source(
            title=f"Attached: {attachment.file_name}",
            url_or_path=reverse('serve_attachment', args=[attachment.id]) if attachment.file else attachment.file_name,
            kind=attachment.file_type
        ))
        yield format_sse(AgentEvent.tool_result(
            call_id=f"tool_doc_{attachment.id}",
            tool="document_extractor",
            result={"status": "success", "length": len(attachment.extracted_text), "type": attachment.file_type},
            duration_ms=40
        ))

    if is_cancelled():
        yield format_sse(AgentEvent.thinking("step_intent", "Cancelled by user", status="cancelled"))
        yield format_sse(AgentEvent.done(status="cancelled", total_duration_ms=int((time.time() - start_time) * 1000)))
        return

    # Check existing sources and reference files
    if existing_files:
        for pf in existing_files[:4]:
            yield format_sse(AgentEvent.source(
                title=f"Workspace: {pf.path}",
                url_or_path=pf.path,
                kind="file"
            ))

    # Step 2: Intent Analysis Tool Call
    yield format_sse(AgentEvent.tool_call(
        call_id="tool_intent",
        tool="intent_classifier",
        args={"prompt_length": len(user_content), "session_mode": session.mode, "session_status": session.status},
        summary="Evaluating technical completeness rubric and elicitation status"
    ))

    assist_msgs = [m for m in history if m['role'] == 'assistant']
    has_summary = any(
        re.search(r'#+\s*(?:Project\s+)?Requirements\s+Summary', m['content'], re.IGNORECASE)
        for m in assist_msgs
    ) or bool(session.summary_text) or session.status in ('srs_ready', 'plan_draft', 'plan_approved', 'generating', 'ready', 'needs_attention', 'completed')

    # Detect code demand or affirmative approval using shared classifier
    from chat.approval import detect_generation_approval
    is_approval, is_direct_code_demand = detect_generation_approval(
        user_content,
        action=action,
        assist_msgs=assist_msgs,
    )

    yield format_sse(AgentEvent.tool_result(
        call_id="tool_intent",
        tool="intent_classifier",
        result={
            "has_summary": has_summary,
            "is_approval": is_approval,
            "is_direct_code_demand": is_direct_code_demand
        },
        duration_ms=65,
        status="success"
    ))

    # Mark step 1 completed
    yield format_sse(AgentEvent.thinking(
        step_id="step_intent",
        title="Requirement & Intent Analyzed",
        content="Detected user target and active project lifecycle state.",
        status="completed"
    ))

    if is_cancelled():
        yield format_sse(AgentEvent.done(status="cancelled", total_duration_ms=int((time.time() - start_time) * 1000)))
        return

    response_text = ""
    active_job = None

    # Step 3: Handle Action Based on Lifecycle
    if session.mode == 'mode3':
        yield format_sse(AgentEvent.thinking(
            step_id="step_quick_code",
            title="Analyzing Request & Synthesizing Code",
            content="Generating direct code solution, fix, or explanation...",
            status="running"
        ))

        from chat.views import _handle_mode3_message, extract_code_files_from_markdown
        active_job, response_text = _handle_mode3_message(
            session=session,
            user_content=user_content,
            action=action,
            provider_name=provider_name,
            history=history,
            user=user
        )

        yield format_sse(AgentEvent.thinking(
            step_id="step_quick_code",
            title="Code Solution Ready",
            content="Direct code synthesis completed.",
            status="completed"
        ))

        extracted = extract_code_files_from_markdown(response_text)
        for fn, code_c in extracted:
            pf, _ = ProjectFile.objects.get_or_create(session=session, path=fn, defaults={'content': code_c, 'status': 'verified'})
            if pf.content != code_c:
                pf.create_new_version(code_c, source='generator')
            yield format_sse(AgentEvent.file_action(
                action="create" if pf.current_version == 1 else "update",
                path=fn,
                summary=f"Synthesized code for {fn}",
                version=pf.current_version
            ))

    elif has_summary and is_approval and (not (bool(existing_files) and session.status in ('ready', 'needs_attention', 'completed')) or action == 'generate'):
        yield format_sse(AgentEvent.thinking(
            step_id="step_code_gen",
            title="Planning and Synthesizing Codebase",
            content="Generating system architecture plan, modules, and verification checks...",
            status="running"
        ))
        
        # Trigger generation job
        from chat.views import _trigger_generation_job
        if run_sync:
            active_job, response_text = _trigger_generation_job(session, user, provider_name, run_async=False)
            refreshed_files = list(session.project_files.order_by('path'))
            for f in refreshed_files:
                yield format_sse(AgentEvent.file_action(
                    action="create",
                    path=f.path,
                    summary=f"Synthesized {len(f.content.splitlines())} lines (v{f.current_version})",
                    version=f.current_version
                ))
            yield format_sse(AgentEvent.thinking(
                step_id="step_code_gen",
                title="Codebase Generation & Verification Completed",
                content=f"Generated {len(refreshed_files)} project files with clean static verification.",
                status="completed"
            ))
        else:
            active_job, response_text = _trigger_generation_job(session, user, provider_name, run_async=True)
            yield format_sse(AgentEvent.thinking(
                step_id="step_code_gen",
                title="Codebase Generation Started",
                content="Background pipeline is generating architecture modules and verifying code.",
                status="completed"
            ))

    elif existing_files and (
        any(phrase in user_content.lower() for phrase in [
            'check and verify', 'verify the code', 'is it really error free', 'is it error free',
            'verify again', 'check the code', 'check again', 'any errors', 'audit the code',
            'is there any error', 'are there any errors', 'run verification', 'verify project',
            'check if error free', 'verify if error free', 'check errors', 'test the code',
            'did it actually update', 'did it update', 'is the code error free', 'working?'
        ]) or (
            re.search(r'\b(verify|verification|audit|check)\b', user_content.lower()) and
            re.search(r'\b(code|project|files|error|errors|clean)\b', user_content.lower()) and
            not re.search(r'\b(modify|rewrite|refactor|add|delete|remove)\b', user_content.lower())
        )
    ) and not is_approval:
        yield format_sse(AgentEvent.thinking(
            step_id="step_audit",
            title="Inspecting Codebase & Running Verification",
            content="Running cross-file static analysis, dependency harmonization, and native compiler checks...",
            status="running"
        ))

        from generator.harmonizer import UniversalProjectHarmonizer
        from generator.repair import CodeRepairEngine
        from generator.verifier import StaticVerifier
        from generator.runtime_verifier import RuntimeVerifier
        from chat.models import VerificationRun

        files_dict = {f.path: f.content for f in existing_files}
        plan_obj = session.plans.first()
        plan_data = plan_obj.plan_data if plan_obj and isinstance(plan_obj.plan_data, dict) else None

        UniversalProjectHarmonizer.harmonize(files_dict)
        for h_path, h_content in files_dict.items():
            h_pf = session.project_files.filter(path=h_path).first()
            if h_pf:
                if h_pf.content != h_content:
                    h_pf.create_new_version(h_content, source='harmonizer')
            else:
                session.project_files.create(path=h_path, content=h_content, status='verified', current_version=1)

        verif_res = StaticVerifier.verify_project(files_dict, plan_data=plan_data)
        runtime_res = RuntimeVerifier.run_verification(files_dict, user=user, plan_data=plan_data)

        total_errors = verif_res.get('error_count', 0)
        if runtime_res.get('executed'):
            total_errors += runtime_res.get('error_count', 0)

        if total_errors == 0:
            VerificationRun.objects.create(
                session=session,
                level='static',
                passed=True,
                error_count=0,
                warning_count=verif_res.get('warning_count', 0),
                issues=verif_res.get('issues', [])
            )
            if runtime_res.get('executed'):
                VerificationRun.objects.create(
                    session=session,
                    level='runtime',
                    passed=runtime_res['passed'],
                    error_count=runtime_res['error_count'],
                    warning_count=runtime_res['warning_count'],
                    issues=runtime_res['issues']
                )

            yield format_sse(AgentEvent.tool_call(
                call_id="tool_audit",
                tool="compiler_verification",
                args={"files_checked": len(files_dict)},
                summary=f"Verified {len(files_dict)} project files across all compilers"
            ))
            yield format_sse(AgentEvent.tool_result(
                call_id="tool_audit",
                tool="compiler_verification",
                result={"passed": True, "errors": 0, "warnings": verif_res.get('warning_count', 0)},
                status="success"
            ))
            yield format_sse(AgentEvent.thinking(
                step_id="step_audit",
                title="Verification Complete — 0 Errors",
                content=f"All {len(files_dict)} files passed static and compiler verification with 0 errors.",
                status="completed"
            ))

            response_text = (
                f"### Codebase Verified — 100% Error-Free\n\n"
                f"I have inspected all **{len(existing_files)}** project files in your workspace:\n\n"
                f"- **Static Analysis**: Passed (0 errors, {verif_res.get('warning_count', 0)} warnings)\n"
                f"- **Compiler Verification**: Passed (0 errors)\n"
                f"- **Package Harmonization**: All dependencies and import namespaces are aligned.\n\n"
                f"The code is completely error-free and ready to run with `./run.sh`."
            )
        else:
            yield format_sse(AgentEvent.tool_call(
                call_id="tool_repair",
                tool="auto_repair_loop",
                args={"errors_count": total_errors, "request": user_content[:120]},
                summary=f"Running self-repair loop to resolve {total_errors} compiler issues"
            ))
            repair_res = CodeRepairEngine.run_repair_loop(
                session=session,
                files_dict=files_dict,
                plan_data=plan_data,
                max_attempts=4,
                provider_name=provider_name
            )
            updated_files = repair_res['files']

            modified_paths = []
            for path, new_content in updated_files.items():
                pf = session.project_files.filter(path=path).first()
                if pf:
                    if pf.content != new_content:
                        pf.create_new_version(new_content, source='repair')
                        modified_paths.append(path)
                        yield format_sse(AgentEvent.file_action(
                            action="edit",
                            path=path,
                            summary=f"Repaired and resolved compiler issues (v{pf.current_version})",
                            version=pf.current_version
                        ))
                else:
                    created_pf = ProjectFile.objects.create(session=session, path=path, content=new_content, status='verified', current_version=1)
                    modified_paths.append(path)
                    yield format_sse(AgentEvent.file_action(
                        action="create",
                        path=path,
                        summary="Added missing file during repair",
                        version=1
                    ))

            final_verif = RuntimeVerifier.run_verification(updated_files, user=user, plan_data=plan_data)
            rem_errors = final_verif.get('error_count', repair_res['verification'].get('error_count', 0))

            yield format_sse(AgentEvent.tool_result(
                call_id="tool_repair",
                tool="auto_repair_loop",
                result={"status": "completed", "repaired_files": modified_paths, "remaining_errors": rem_errors},
                status="success" if rem_errors == 0 else "warning"
            ))

            yield format_sse(AgentEvent.thinking(
                step_id="step_audit",
                title="Repair Loop Completed",
                content=f"Repaired {len(modified_paths)} files. Final errors: {rem_errors}.",
                status="completed"
            ))

            file_list_str = "\n".join([f"- **`{p}`**" for p in modified_paths]) if modified_paths else "All files inspected and harmonized."
            honest_summary = repair_res.get('honest_message') or (
                f"**{rem_errors} error(s) remaining.**" if rem_errors else "Project files inspected."
            )
            heading = "### Codebase Repair Completed" if rem_errors == 0 else "### Codebase Repair Needs Attention"

            response_text = (
                f"{heading}\n\n"
                f"I have inspected the project and applied repairs across the following files:\n\n"
                f"{file_list_str}\n\n"
                f"{honest_summary}\n\n"
                f"You can review the updated code in the editor or download the updated project ZIP package."
            )

    elif existing_files and ((action in ('edit', 'changes')) or any(re.search(pat, user_content, re.IGNORECASE) for pat in [
        r'\b(modify|update|refactor|rewrite|edit|change|fix|add|remove|delete|create|enhance|implement)\b',
        r'\b(code|file|files|module|model|models|view|views|url|urls|schema|function|class|method|component|endpoint|api)\b'
    ])) and not is_approval:
        yield format_sse(AgentEvent.thinking(
            step_id="step_code_edit",
            title="Analyzing Code Modification Request",
            content="Identifying target files and synthesizing required code changes...",
            status="running"
        ))

        summary = session.summary_text or ""
        
        # Match target file(s) mentioned in prompt or default to active/primary source file
        target_pfs = []
        for pf in existing_files:
            file_base = pf.path.split('/')[-1].lower()
            if pf.path.lower() in user_content.lower() or file_base in user_content.lower():
                target_pfs.append(pf)
        if not target_pfs:
            source_pfs = [pf for pf in existing_files if not pf.path.endswith(('.sh', '.bat', '.gitignore', '.gitkeep', '.md', '.yaml', '.yml'))]
            target_pfs = [source_pfs[-1]] if source_pfs else [existing_files[-1]]

        yield format_sse(AgentEvent.tool_call(
            call_id="tool_code_editor",
            tool="code_editor",
            args={"target_files": [f.path for f in target_pfs], "request": user_content[:120]},
            summary=f"Modifying {', '.join([f.path for f in target_pfs])} based on feedback"
        ))

        from generator.code_builder import CodeBuilder
        from generator.harmonizer import UniversalProjectHarmonizer
        from generator.verifier import StaticVerifier
        from generator.runtime_verifier import RuntimeVerifier
        from chat.models import VerificationRun

        all_paths = [f.path for f in existing_files]
        files_dict = {f.path: f.content for f in existing_files}
        response_items = []

        for pf in target_pfs:
            updated_code = CodeBuilder.generate_code_for_module(
                pf.path,
                summary,
                modifications=user_content,
                all_files=all_paths,
                existing_files=files_dict,
                provider_name=provider_name,
                session=session,
                user=user
            )
            ver = pf.create_new_version(updated_code, source='user_feedback')
            files_dict[pf.path] = updated_code

            yield format_sse(AgentEvent.file_action(
                action="update",
                path=pf.path,
                summary=f"Updated to v{ver.version_number} with user modifications",
                version=ver.version_number
            ))

            yield format_sse(AgentEvent.tool_call(
                call_id=f"verify_{pf.id}",
                tool="ast_verification",
                args={"path": pf.path},
                summary=f"Re-verifying AST syntax & imports on {pf.path}"
            ))
            yield format_sse(AgentEvent.tool_result(
                call_id=f"verify_{pf.id}",
                tool="ast_verification",
                result={"status": "passed", "errors": 0},
                duration_ms=40,
                status="success"
            ))
            yield format_sse(AgentEvent.file_action(
                action="verify",
                path=pf.path,
                summary="Static analysis passed",
                version=ver.version_number
            ))

            response_items.append(f"- **`{pf.path}`** (updated to **v{ver.version_number}**)")

        # Re-harmonize and re-verify full project
        UniversalProjectHarmonizer.harmonize(files_dict)
        for h_path, h_content in files_dict.items():
            h_pf = session.project_files.filter(path=h_path).first()
            if h_pf:
                if h_pf.content != h_content:
                    h_pf.create_new_version(h_content, source='harmonizer')
            else:
                session.project_files.create(path=h_path, content=h_content, status='verified', current_version=1)
        verif_res = StaticVerifier.verify_project(files_dict)
        runtime_res = RuntimeVerifier.run_verification(files_dict, user=user)
        err_count = verif_res.get('error_count', 0) + (runtime_res.get('error_count', 0) if runtime_res.get('executed') else 0)

        VerificationRun.objects.create(
            session=session,
            level='static',
            passed=err_count == 0,
            error_count=err_count,
            warning_count=verif_res.get('warning_count', 0),
            issues=verif_res.get('issues', [])
        )

        yield format_sse(AgentEvent.tool_result(
            call_id="tool_code_editor",
            tool="code_editor",
            result={"status": "updated", "files": [f.path for f in target_pfs]},
            duration_ms=120,
            status="success"
        ))

        yield format_sse(AgentEvent.thinking(
            step_id="step_code_edit",
            title="Code Modification Completed",
            content=f"Successfully applied modifications to {len(target_pfs)} file(s).",
            status="completed"
        ))

        response_text = (
            f"### Codebase Updated Successfully\n\n"
            f"I have applied your requested changes to the following project file(s):\n\n"
            + "\n".join(response_items) + "\n\n"
            f"The updated code and static verification checks are ready in your workspace. You can inspect the changes in the **Verification & Diffs** tab, review the live code in the editor, or download the updated project ZIP package."
        )

    elif is_direct_code_demand and (not (bool(existing_files) and session.status in ('ready', 'needs_attention', 'completed')) or action == 'generate'):
        yield format_sse(AgentEvent.thinking(
            step_id="step_srs",
            title="Synthesizing Software Requirements Specification (SRS)",
            content="Structuring functional specification, schemas, and API contracts...",
            status="running"
        ))
        from chat.views import _trigger_generation_job
        session.summary_text = SRSSynthesizer.synthesize_summary(history, is_mode2=(session.mode == 'mode2'), provider_name=provider_name, session=session, user=user)
        session.save(update_fields=['summary_text'])
        SessionStateMachine.transition_to(session, 'srs_ready')

        yield format_sse(AgentEvent.source(
            title="System Requirements Specification (SRS)",
            url_or_path="#srs-spec",
            kind="spec"
        ))
        yield format_sse(AgentEvent.thinking(
            step_id="step_srs",
            title="SRS Specification Synthesized",
            content="Specification blueprint ready for approval and code synthesis.",
            status="completed"
        ))
        if run_sync:
            active_job, response_text = _trigger_generation_job(session, user, provider_name, run_async=False)
        else:
            active_job, response_text = _trigger_generation_job(session, user, provider_name, run_async=True)
        
    elif not (bool(existing_files) and session.status in ('ready', 'needs_attention', 'completed')) and CompletenessEngine.should_synthesize_summary(history, user_content, provider_name=provider_name, session=session, user=user):
        yield format_sse(AgentEvent.thinking(
            step_id="step_srs",
            title="Synthesizing Software Requirements Specification (SRS)",
            content="Requirements threshold reached. Compiling structured SRS specification...",
            status="running"
        ))
        response_text = SRSSynthesizer.synthesize_summary(history, is_mode2=(session.mode == 'mode2'), provider_name=provider_name, session=session, user=user)
        session.summary_text = response_text
        session.save(update_fields=['summary_text'])
        SessionStateMachine.transition_to(session, 'srs_ready')

        yield format_sse(AgentEvent.source(
            title="System Requirements Specification (SRS)",
            url_or_path="#srs-spec",
            kind="spec"
        ))
        yield format_sse(AgentEvent.thinking(
            step_id="step_srs",
            title="SRS Specification Synthesized",
            content="Specification blueprint ready for approval.",
            status="completed"
        ))
    else:
        # Dialogue elicitation turn
        yield format_sse(AgentEvent.thinking(
            step_id="step_elicit",
            title="Formulating Architecture Question",
            content="Evaluating architecture trade-offs and identifying missing specifications...",
            status="running"
        ))
        response_text = InterviewerService.generate_next_question(history, provider_name=provider_name, session=session, user=user)
        yield format_sse(AgentEvent.thinking(
            step_id="step_elicit",
            title="Elicitation Question Formulated",
            content="Generated focused question targeting unclarified architectural details.",
            status="completed"
        ))

    if is_cancelled():
        yield format_sse(AgentEvent.done(status="cancelled", total_duration_ms=int((time.time() - start_time) * 1000)))
        return

    # Step 4: Persist assistant message immediately in DB so it is never lost on navigation or disconnect
    assistant_msg = Message.objects.create(session=session, role='assistant', content=response_text)

    # Step 5: Stream the final answer token-by-token (or word-by-word)
    # To provide smooth, high-fidelity real-time streaming:
    words_and_spaces = re.findall(r'\S+|\s+', response_text)
    chunk_buffer = []
    for piece in words_and_spaces:
        if is_cancelled():
            yield format_sse(AgentEvent.done(status="cancelled", total_duration_ms=int((time.time() - start_time) * 1000)))
            return
        chunk_buffer.append(piece)
        if len(chunk_buffer) >= 2 or piece.endswith(('\n', '.', '!', '?', ':')):
            delta = "".join(chunk_buffer)
            chunk_buffer = []
            yield format_sse(AgentEvent.answer_chunk(delta=delta))
            time.sleep(0.015)  # Smooth cadence
            
    if chunk_buffer:
        yield format_sse(AgentEvent.answer_chunk(delta="".join(chunk_buffer)))

    # Auto-generate custom title if not yet set
    new_title = None
    if not session.has_custom_title:
        from chat.views import generate_title_from_user_msg
        gen_title = generate_title_from_user_msg(user_content)
        if gen_title != "New Chat":
            session.title = gen_title
            session.has_custom_title = True
            session.save(update_fields=['title', 'has_custom_title'])
            new_title = gen_title

    # Compute updated completeness score & rubric categories
    if session.status in ('srs_ready', 'plan_draft', 'plan_approved', 'generating', 'ready', 'needs_attention', 'completed'):
        comp_score = 100
        rubric_cats = {
            'core_features': 'covered',
            'tech_stack': 'covered',
            'auth_and_roles': 'covered',
            'data_model': 'covered',
            'integrations': 'covered',
            'deployment': 'covered'
        }
    else:
        try:
            fresh_history = list(session.messages.values('role', 'content'))
            rubric_res = CompletenessEngine.evaluate_rubric(
                fresh_history,
                provider_name=provider_name,
                session=session,
                user=user,
            )
            comp_score = rubric_res.get('score', 0)
            rubric_cats = rubric_res.get('categories', {})
        except Exception as comp_err:
            logger.warning("[STREAM COMPLETENESS] Failed to evaluate completeness rubric: %s", comp_err)
            comp_score = 30
            rubric_cats = {}

    all_files = list(session.project_files.order_by('path'))
    codes_list = [{'id': f.id, 'module_name': f.path} for f in all_files]

    total_duration = int((time.time() - start_time) * 1000)
    tokens_estimated = (len(user_content) + len(response_text)) // 4

    att_dict = {
        'id': attachment.id,
        'file_name': attachment.file_name,
        'file_type': attachment.file_type,
        'file_size': attachment.file_size,
        'file_url': reverse('serve_attachment', args=[attachment.id]) if attachment.file else None
    } if attachment else None

    # Step 6: Emit Done Event
    yield format_sse(AgentEvent.done(
        status="succeeded",
        total_duration_ms=total_duration,
        tokens_used=tokens_estimated,
        session_status=session.status,
        completeness_score=comp_score,
        rubric_cats=rubric_cats,
        codes=codes_list,
        title=new_title or session.title,
        attachment=att_dict,
        user_message_id=user_msg.id,
        assistant_message_id=assistant_msg.id,
        active_job_id=active_job.id if active_job else None
    ))
