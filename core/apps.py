import os
import sys
import threading

from django.apps import AppConfig


def _warm_audio():
    try:
        from core.services.audio_analysis import warm_up
        warm_up()
    except Exception:  # Analysis then warms on first use instead.
        pass


class CoreConfig(AppConfig):
    name = 'core'

    def ready(self):
        # Warm librosa in the process that serves requests, so the first preview
        # analysis fits inside its time limit. RUN_MAIN marks runserver's serving
        # child; --noreload serves from the main process.
        serving = (os.getenv('RUN_MAIN') == 'true' or '--noreload' in sys.argv
                   or 'gunicorn' in os.path.basename(sys.argv[0]))
        if os.getenv('VIBE_WARM_UP') == '1' and serving:
            threading.Thread(target=_warm_audio, name='vibe-warm-up', daemon=True).start()
