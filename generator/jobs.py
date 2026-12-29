import logging
import time
from chat.models import Job, JobEvent, Session, ProjectFile
from chat.state_machine import SessionStateMachine
from generator.planner import PlanGenerator
from generator.code_builder import CodeBuilder
from generator.repair import CodeRepairEngine
from generator.verifier import StaticVerifier
from generator.harmonizer import UniversalProjectHarmonizer

logger = logging.getLogger('generator.jobs')

class JobConcurrencyError(ValueError):
    """Raised when a job is created while another job is active for the same session."""
    pass

class JobExecutionEngine:
    @classmethod
    def create_job(cls, session, user, job_type: str) -> Job:
        """
        Creates a new Job instance after verifying no active job exists for the session.
        Clears stale jobs (>10 mins without update) and raises JobConcurrencyError if a job is actively running.
        """
        from django.utils import timezone
        from datetime import timedelta

        # Scope stale cleanup to this session's jobs, NOT all jobs across the database!
        stale_cutoff = timezone.now() - timedelta(minutes=10)
        stale_jobs = session.jobs.filter(status__in=['queued', 'running'], updated_at__lt=stale_cutoff)
        for sj in stale_jobs:
            sj.status = 'failed'
            sj.error_message = "Job timed out after 10 minutes of inactivity."
            sj.updated_at = timezone.now()
            sj.save(update_fields=['status', 'error_message', 'updated_at'])
            try:
                if sj.session.status == 'generating':
                    sj.session.status = 'needs_attention'
                    sj.session.save(update_fields=['status'])
            except Exception as cleanup_err:
                logger.warning("[JOB CLEANUP] Failed to update session status for stale job #%s: %s", sj.id, cleanup_err)

        active_jobs = session.jobs.filter(status__in=['queued', 'running'])
        if active_jobs.exists():
            raise JobConcurrencyError("A job is already actively running or queued for this session.")

        from django.conf import settings
        max_user_jobs = getattr(settings, 'MAX_CONCURRENT_JOBS_PER_USER', 2)
        if user and getattr(user, 'is_authenticated', False):
            # Also clear any stale jobs for this user so abandoned jobs don't block user's budget
            user_stale = Job.objects.filter(user=user, status__in=['queued', 'running'], updated_at__lt=stale_cutoff)
            for uj in user_stale:
                uj.status = 'failed'
                uj.error_message = "Job timed out after 10 minutes of inactivity."
                uj.updated_at = timezone.now()
                uj.save(update_fields=['status', 'error_message', 'updated_at'])

            user_active = Job.objects.filter(user=user, status__in=['queued', 'running']).count()
            if user_active >= max_user_jobs:
                raise JobConcurrencyError(f"User has reached the maximum allowed concurrent background jobs ({max_user_jobs}).")

        job = Job.objects.create(
            session=session,
            user=user,
            job_type=job_type,
            status='queued',
            progress_current=0,
            progress_total=100
        )
        logger.info("[JOB CREATED] Job #%s (%s) created for Session #%s | User: %s", job.id, job_type, session.id, user)
        return job


    @classmethod
    def mark_job_cancelled(cls, job: Job, reason: str = "Job cancelled by user.") -> Job:
        """
        Shared helper that marks a job as cancelled and moves its session out of
        an active build state ('generating', 'verifying', 'repairing') back to 'srs_ready'.
        """
        from django.utils import timezone
        job.status = 'cancelled'
        job.cancel_requested = True
        job.updated_at = timezone.now()
        job.save(update_fields=['status', 'cancel_requested', 'updated_at'])
        job.log_event('info', reason)

        session = job.session
        session.refresh_from_db()
        if session.status in ('generating', 'verifying', 'repairing'):
            session.status = 'srs_ready'
            session.save(update_fields=['status'])
        return job

    @classmethod
    def run_job(cls, job_id: int, provider_name: str = None) -> Job:
        """
        Executes the job pipeline based on job_type.
        Supports clean cancellation checks between execution phases.
        """
        from django.utils import timezone
        try:
            job = Job.objects.get(id=job_id)
        except Job.DoesNotExist:
            raise ValueError(f"Job #{job_id} not found.")

        job.status = 'running'
        job.updated_at = timezone.now()
        job.save(update_fields=['status', 'updated_at'])
        job.log_event('info', f"Started background job #{job.id} [{job.job_type}].")
        logger.info("[JOB STARTED] Job #%s (%s) executing for Session #%s...", job.id, job.job_type, job.session_id)

        try:
            if job.job_type == 'plan':
                cls._execute_plan_job(job, provider_name)
            elif job.job_type in ('generate', 'repair', 'feedback_edit'):
                cls._execute_generation_job(job, provider_name)
            else:
                job.status = 'succeeded'
                job.updated_at = timezone.now()
                job.save(update_fields=['status', 'updated_at'])
        except Exception as e:
            job.status = 'failed'
            job.error_message = str(e)
            job.updated_at = timezone.now()
            job.save(update_fields=['status', 'error_message', 'updated_at'])
            job.log_event('error', f"Job execution failed: {str(e)}")
            try:
                if job.session.status == 'generating':
                    SessionStateMachine.transition_to(job.session, 'needs_attention')
            except Exception:
                job.session.status = 'needs_attention'
                job.session.save(update_fields=['status'])

        return job

    @classmethod
    def _execute_plan_job(cls, job: Job, provider_name: str = None):
        from django.utils import timezone
        session = job.session
        SessionStateMachine.transition_to(session, 'plan_draft')

        job.progress_current = 20
        job.updated_at = timezone.now()
        job.save(update_fields=['progress_current', 'updated_at'])
        job.log_event('info', "Generating architecture plan contract...")

        # Fetch latest SRS summary from messages
        srs_msgs = session.messages.filter(role='assistant', content__contains="Project Requirements Summary")
        srs_summary = srs_msgs.last().content if srs_msgs.exists() else "Standard web application"

        # Check cancellation
        job.refresh_from_db()
        if job.cancel_requested:
            cls.mark_job_cancelled(job, "Job cancelled by user.")
            return

        plan_obj = PlanGenerator.generate_plan(srs_summary, session, provider_name=provider_name)
        job.progress_current = 100
        job.status = 'succeeded'
        job.result_summary = f"Plan v{plan_obj.version} generated successfully with {len(plan_obj.generation_order)} target files."
        job.updated_at = timezone.now()
        job.save(update_fields=['progress_current', 'status', 'result_summary', 'updated_at'])

        job.log_event('info', f"Architecture plan v{plan_obj.version} created.", data=plan_obj.plan_data)

    @classmethod
    def _execute_generation_job(cls, job: Job, provider_name: str = None):
        import re
        from django.utils import timezone
        session = job.session
        SessionStateMachine.transition_to(session, 'generating')

        # Collect current workspace files
        existing_files = {pf.path: pf.content for pf in session.project_files.all()}

        # Fetch latest SRS summary from messages or session
        srs_msgs = session.messages.filter(role='assistant')
        srs_summary = ""
        for m in reversed(list(srs_msgs)):
            if re.search(r'#+\s*(?:Project\s+)?Requirements\s+Summary', m.content, re.IGNORECASE):
                srs_summary = m.content
                break
        if not srs_summary:
            srs_summary = session.summary_text or "Standard web application"

        # Fetch latest plan or generate on-the-fly
        plan_obj = session.plans.filter(status__in=['approved', 'draft']).first()
        if not plan_obj and srs_summary:
            try:
                plan_obj = PlanGenerator.generate_plan(srs_summary, session, provider_name=provider_name)
            except Exception:
                plan_obj = None

        plan_data = plan_obj.plan_data if plan_obj else None
        gen_order = plan_obj.generation_order if plan_obj else []

        if not gen_order and existing_files:
            gen_order = list(existing_files.keys())

        if not gen_order:
            from generator.file_planner import FilePlanner
            gen_order = FilePlanner.get_module_list(srs_summary, provider_name=provider_name)

        total_files = len(gen_order)
        job.progress_total = total_files * 10
        job.updated_at = timezone.now()
        job.save(update_fields=['progress_total', 'updated_at'])
        logger.info("[CODEGEN START] Session #%s | Generating %d files: %s", session.id, total_files, gen_order)

        generated_files = dict(existing_files)
        empty_failed_files = []

        for idx, file_path in enumerate(gen_order):
            # Check cancellation between files
            job.refresh_from_db()
            if job.cancel_requested:
                cls.mark_job_cancelled(job, f"Job cancelled by user while writing '{file_path}'.")
                logger.warning("[CODEGEN CANCELLED] User cancelled while writing '%s'", file_path)
                return

            job.log_event('file_started', f"Writing file ({idx+1}/{total_files}): '{file_path}'...")
            logger.info("[WRITING FILE] (%d/%d) '%s'...", idx + 1, total_files, file_path)
            
            # Generate code module with cross-file awareness, skipping AI for empty-allowed files with no exports
            # and retrying up to 2 times on unexpected empty replies.
            code_content, had_empty_issue = CodeBuilder.generate_code_with_retries(
                module_name=file_path,
                requirements_summary=srs_summary,
                all_files=gen_order,
                existing_files=generated_files,
                provider_name=provider_name,
                session=session,
                user=job.user,
                plan_data=plan_data,
                max_empty_retries=2,
            )
            generated_files[file_path] = code_content
            file_status = 'has_issues' if had_empty_issue else 'generated'
            if had_empty_issue:
                empty_failed_files.append(file_path)
                logger.warning("[FILE EMPTY AFTER RETRIES] '%s' marked has_issues; continuing.", file_path)
            else:
                logger.info("[FILE GENERATED] '%s' (%d lines)", file_path, len(code_content.splitlines()))

            # Save / version ProjectFile
            pf, created = ProjectFile.objects.get_or_create(
                session=session,
                path=file_path,
                defaults={'content': code_content, 'status': file_status, 'current_version': 1}
            )
            if not created:
                pf.create_new_version(code_content, source='generate')
                if pf.status != file_status:
                    pf.status = file_status
                    pf.save(update_fields=['status'])


            job.progress_current = (idx + 1) * 10
            job.updated_at = timezone.now()
            job.save(update_fields=['progress_current', 'updated_at'])
            job.log_event('file_done', f"Completed '{file_path}'." if not had_empty_issue else f"'{file_path}' returned empty after retries (marked has_issues).")

        # Generate complete runner, build manifests and asset directories before verification
        from exporter.harness_agent import AIHarnessPackager
        from exporter.archiver import ZipArchiver
        project_name = ZipArchiver.get_project_name(session)
        had_user_readme = 'README.md' in generated_files
        harness_files = AIHarnessPackager.generate_harness(session, generated_files, project_name)
        for hpath, hcontent in harness_files.items():
            if hpath not in generated_files:
                generated_files[hpath] = hcontent
                ProjectFile.objects.get_or_create(
                    session=session,
                    path=hpath,
                    defaults={'content': hcontent, 'status': 'verified', 'current_version': 1}
                )

        # Pre-flight asset directories from pubspec.yaml into ProjectFiles
        pubspec_content = generated_files.get('pubspec.yaml', '')
        if pubspec_content:
            for line in pubspec_content.splitlines():
                m = re.match(r'^\s*-\s*(assets/[a-zA-Z0-9_\-\./]+)', line)
                if m:
                    asset_dir = m.group(1).rstrip('/')
                    gitkeep_path = f"{asset_dir}/.gitkeep"
                    if gitkeep_path not in generated_files:
                        generated_files[gitkeep_path] = ""
                        ProjectFile.objects.get_or_create(
                            session=session,
                            path=gitkeep_path,
                            defaults={'content': '', 'status': 'verified', 'current_version': 1}
                        )

        # Check cancellation before verification phase
        job.refresh_from_db()
        if job.cancel_requested:
            cls.mark_job_cancelled(job, "Job cancelled by user before verification.")
            logger.warning("[CODEGEN CANCELLED] User cancelled before verification phase.")
            return

        # Verification & Automated Self-Repair Loop Phase
        UniversalProjectHarmonizer.harmonize(generated_files, project_name)
        SessionStateMachine.transition_to(session, 'verifying')
        job.updated_at = timezone.now()
        job.save(update_fields=['updated_at'])
        job.log_event('info', "Running pre-flight compiler verification and repair loop...")
        logger.info("[VERIFICATION PHASE] Starting pre-flight verification & repair loop for Session #%s (%d files)...", session.id, len(generated_files))

        repair_res = CodeRepairEngine.run_repair_loop(
            session=session,
            files_dict=generated_files,
            plan_data=plan_data,
            max_attempts=4,
            provider_name=provider_name,
            job=job
        )

        if repair_res.get('status') == 'cancelled':
            cls.mark_job_cancelled(job, "Job cancelled by user during repair loop.")
            logger.warning("[CODEGEN CANCELLED] User cancelled during repair loop.")
            return

        # Sync all repaired files back into ProjectFile records
        for r_path, r_content in repair_res['files'].items():
            pf = session.project_files.filter(path=r_path).first()
            if pf:
                if pf.content != r_content:
                    pf.create_new_version(r_content, source='repair')
            else:
                ProjectFile.objects.create(session=session, path=r_path, content=r_content, status='verified', current_version=1)

        # Ensure files that remained empty after retries stay marked has_issues and prevent reporting 'passed'
        final_status = repair_res['status']
        final_message = repair_res['honest_message']
        if empty_failed_files:
            still_empty = [
                p for p in empty_failed_files
                if not (repair_res['files'].get(p) or '').strip()
            ]
            if still_empty:
                session.project_files.filter(path__in=still_empty).update(status='has_issues')
                final_status = 'needs_attention'
                empty_list = "\n".join(f"- {p}: empty reply from AI after retries" for p in still_empty)
                # Strip any misleading "passed" wording when empty files remain
                breakdown_part = ""
                if "- **Checked with a compiler/analyzer**" in final_message:
                    breakdown_part = "\n\n" + final_message[final_message.index("- **Checked with a compiler/analyzer**"):]
                final_message = (
                    f"{len(repair_res['files'])} files generated. "
                    f"{len(still_empty)} file(s) could not be generated (empty AI response) and were marked has_issues:\n"
                    f"{empty_list}{breakdown_part}"
                )

        # Rewrite harness-generated README.md from the final verification result so it matches chat
        if not had_user_readme:
            final_files = dict(repair_res['files'])
            final_stack = 'subprojects' if AIHarnessPackager._detect_subprojects(final_files) else AIHarnessPackager.detect_stack(final_files)
            final_readme = AIHarnessPackager._build_turnkey_readme(
                display_title=project_name.replace('_', ' '),
                all_files=final_files,
                stack=final_stack,
                verification_summary=final_message,
                has_errors=(final_status == 'needs_attention'),
            )
            readme_pf = session.project_files.filter(path='README.md').first()
            if readme_pf:
                if readme_pf.content != final_readme:
                    readme_pf.create_new_version(final_readme, source='repair')
            else:
                ProjectFile.objects.create(session=session, path='README.md', content=final_readme, status='verified', current_version=1)

        if final_status in ('verified', 'verified_with_warnings'):
            SessionStateMachine.transition_to(session, 'ready')
        else:
            SessionStateMachine.transition_to(session, 'needs_attention')

        job.status = 'succeeded'
        job.progress_current = job.progress_total
        job.result_summary = final_message
        job.updated_at = timezone.now()
        job.save(update_fields=['status', 'progress_current', 'result_summary', 'updated_at'])
        logger.info("[JOB FINISHED] Job #%s completed | Session #%s status: %s | %s", job.id, session.id, session.status, final_message)

        job.log_event('verify_result', final_message, data=repair_res['verification'])
