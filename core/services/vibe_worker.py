"""Database-backed mood analysis with leases for interrupted workers."""
from datetime import timedelta
from math import isfinite

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from core.models import SongEmbedding, SongMoodJob
from core.services.audio_model import MODEL_SOURCE, MOODS, describe_preview
from core.services.song_signals import write_signal

LEASE = timedelta(minutes=10)
MAX_ATTEMPTS = 3


def queue_mood_analysis(song):
    if settings.VIBE_MOOD_ENABLED and song.playback_provider == 'itunes' and song.preview_url:
        SongMoodJob.objects.get_or_create(song=song, model=MODEL_SOURCE)


@transaction.atomic
def claim_job():
    cutoff = timezone.now() - LEASE
    expired = SongMoodJob.objects.filter(status='running', started_at__lt=cutoff)
    expired.filter(attempts__gte=MAX_ATTEMPTS).update(status='failed', last_error='Worker lease expired')
    job = (SongMoodJob.objects.select_for_update(skip_locked=True)
           .filter(Q(status='pending') | Q(status='running', started_at__lt=cutoff),
                   model=MODEL_SOURCE, attempts__lt=MAX_ATTEMPTS)
           .order_by('pk').first())
    if job is not None:
        job.status = 'running'
        job.started_at = timezone.now()
        job.attempts += 1
        job.save(update_fields=['status', 'started_at', 'attempts'])
    return job


def process_job(job):
    try:
        vector, moods = describe_preview(job.song.preview_url)
        if len(vector) != 512 or not all(isfinite(value) for value in vector):
            raise ValueError('Invalid audio embedding')
        if set(moods) != set(MOODS) or not all(0 <= value <= 1 for value in moods.values()):
            raise ValueError('Invalid mood values')
    except Exception as exc:
        SongMoodJob.objects.filter(pk=job.pk, started_at=job.started_at).update(
            status='failed' if job.attempts >= MAX_ATTEMPTS else 'pending',
            last_error=type(exc).__name__,
        )
        return False
    with transaction.atomic():
        owned = SongMoodJob.objects.select_for_update().filter(pk=job.pk, started_at=job.started_at).first()
        if owned is None:
            return False
        SongEmbedding.objects.update_or_create(song=job.song, model=job.model, defaults={'vector': vector})
        for tag, value in moods.items():
            write_signal(job.song, f'mood_{tag}', job.model, number=value, confidence=.65)
        owned.status, owned.last_error = 'done', ''
        owned.save(update_fields=['status', 'last_error'])
    return True
