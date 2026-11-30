from time import sleep

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections

from core.services.vibe_worker import claim_job, process_job


class Command(BaseCommand):
    help = 'Run the optional CPU mood analysis queue.'

    def add_arguments(self, parser):
        parser.add_argument('--once', action='store_true')

    def handle(self, *args, **options):
        if not settings.VIBE_MOOD_ENABLED:
            raise CommandError('Set VIBE_MOOD_ENABLED=1 before running mood analysis.')
        while True:
            close_old_connections()
            job = claim_job()
            if job:
                if not process_job(job):
                    self.stderr.write(f'Mood analysis failed for {job.song_id} on attempt {job.attempts}.')
                    if not options['once']:
                        sleep(5)
            elif not options['once']:
                sleep(2)
            if options['once']:
                return
