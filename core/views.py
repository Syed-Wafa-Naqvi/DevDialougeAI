import json
import logging
import sys
from django.conf import settings
from django.http import JsonResponse
from django.views.defaults import server_error
from core.self_healing import SelfHealingEngine, render_self_healing_response

logger = logging.getLogger('core.views')


def _is_staff_user(request) -> bool:
    user = getattr(request, 'user', None)
    return bool(
        user
        and getattr(user, 'is_authenticated', False)
        and (getattr(user, 'is_staff', False) or getattr(user, 'is_superuser', False))
    )


def self_healing_status_api(request):
    """
    Returns the real-time operational and remediation status of the self-healing engine.
    Called by the client-side maintenance page and chat interface to poll progress.
    """
    status_data = SelfHealingEngine.get_sanitized_status(is_staff=_is_staff_user(request))
    return JsonResponse(status_data, status=200)


def self_healing_health_api(request):
    """
    Lightweight health check endpoint.
    Returns 200 OK when operational, or 503 if currently actively undergoing hot-patching.
    """
    is_active = SelfHealingEngine.is_healing_active()
    status_code = 503 if is_active else 200
    return JsonResponse({
        "status": "healing" if is_active else "ok",
        "healing_active": is_active,
        "details": SelfHealingEngine.get_sanitized_status(is_staff=_is_staff_user(request))
    }, status=status_code)


def self_healing_trigger_api(request):
    """
    Administrative endpoint to trigger an autonomous self-healing cycle.
    Restricted to authenticated staff/superusers even when DEBUG=True.
    """
    if request.method != 'POST':
        return JsonResponse({"error": "Method not allowed. Use POST."}, status=405)

    if not _is_staff_user(request):
        return JsonResponse({"error": "Unauthorized. Staff privileges required."}, status=403)

    if not getattr(settings, 'SELF_HEALING_ENABLED', False):
        return JsonResponse({"error": "Self-healing is disabled."}, status=503)

    try:
        data = json.loads(request.body.decode('utf-8')) if request.body else {}
    except Exception:
        data = {}

    simulated_err = data.get("error", "Simulated unhandled system exception")
    simulated_file = data.get("file", "chat/views.py")

    if not SelfHealingEngine.validate_target_file(simulated_file):
        return JsonResponse(
            {"error": "Invalid target file. Must be a .py file inside BASE_DIR."},
            status=400
        )

    try:
        simulated_line = int(data.get("line", 10))
    except (TypeError, ValueError):
        return JsonResponse({"error": "Invalid line number."}, status=400)

    class SimulatedSystemError(RuntimeError):
        pass

    exc = SimulatedSystemError(simulated_err)
    incident_data = SelfHealingEngine.trigger_healing(
        exc,
        request=request,
        target_file=simulated_file,
        offending_line=simulated_line,
        run_async=data.get("run_async", True)
    )

    return JsonResponse({
        "status": "triggered",
        "message": "Autonomous self-healing triggered successfully.",
        "incident": incident_data
    }, status=200)


def custom_500_view(request):
    """
    Custom 500 error handler invoked by Django's URL routing when an uncaught exception
    escapes view processing.
    """
    if not getattr(settings, 'SELF_HEALING_ENABLED', False):
        return server_error(request)

    logger.error("[500 HANDLER HIT] Intercepted 500 on path: %s", request.path)
    _, exc_val, _ = sys.exc_info()
    if exc_val is None:
        return server_error(request)

    incident_data = SelfHealingEngine.trigger_healing(exc_val, request=request, run_async=True)
    if incident_data is None:
        return server_error(request)
    return render_self_healing_response(request, incident_data=incident_data, status_code=500)
