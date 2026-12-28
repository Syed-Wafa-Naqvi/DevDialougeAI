import sys
import threading
from django.apps import AppConfig


class ChatConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'chat'

    def ready(self):
        # Mark any stale 'investigating' or 'repairing' self-healing incidents as failed on server startup
        skip_cmds = {'makemigrations', 'migrate', 'collectstatic', 'test', 'check', 'shell'}
        if any(cmd in sys.argv for cmd in skip_cmds):
            return

        def _deferred_cleanup():
            try:
                from django.db import close_old_connections
                from core.self_healing import SelfHealingEngine
                close_old_connections()
                SelfHealingEngine.cleanup_stale_incidents()
                close_old_connections()
            except Exception:
                pass

        threading.Timer(0.5, _deferred_cleanup).start()
