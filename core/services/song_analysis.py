"""Persist derived signals and keep the number of attempts per song bounded."""
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from core.models import Song, SongAnalysis
from core.services.audio_analysis import AnalysisBusy, AnalysisError, analyze_preview
from core.services.song_signals import ANALYZER_VERSION, write_signal

from core.services.audio_analysis import audio_available

MAX_ATTEMPTS = 3
RETRY_DELAY = timedelta(minutes=1)


@transaction.atomic
def ensure_analysis(song):
    # A song can be requested at multiple venues. A concurrent venue should
    # proceed with unknown values instead of waiting on the same download.
    if not audio_available():
        return None
    locked = Song.objects.select_for_update(skip_locked=True).filter(pk=song.pk).first()
    if locked is None:
        return
    song = locked
    job, _ = SongAnalysis.objects.get_or_create(song=song, defaults={'analyzer_version': ANALYZER_VERSION})
    if job.analyzer_version != ANALYZER_VERSION:
        job.analyzer_version = ANALYZER_VERSION
        job.attempts = 0
        job.status = SongAnalysis.Status.PENDING
    if job.status == SongAnalysis.Status.DONE or job.attempts >= MAX_ATTEMPTS:
        return job
    if (job.status == SongAnalysis.Status.FAILED and job.analyzed_at
            and timezone.now() - job.analyzed_at < RETRY_DELAY):
        return job
    if song.playback_provider != Song.PlaybackProvider.ITUNES or not song.preview_url:
        job.status = SongAnalysis.Status.NO_PREVIEW
        job.save()
        return job
    try:
        features = analyze_preview(song.preview_url)
    except AnalysisBusy:
        return job
    except AnalysisError as exc:
        job.status = SongAnalysis.Status.FAILED
        job.last_error = str(exc)[:200]
    else:
        if features.tempo is not None:
            write_signal(song, 'tempo', ANALYZER_VERSION, number=features.tempo,
                         alternatives=features.candidates, confidence=features.tempo_confidence)
        write_signal(song, 'energy', ANALYZER_VERSION, number=features.energy, confidence=.8)
        write_signal(song, 'loudness_db', ANALYZER_VERSION, number=features.loudness_db, confidence=.8)
        write_signal(song, 'beat_strength', ANALYZER_VERSION, number=features.beat_strength, confidence=.8)
        job.status = SongAnalysis.Status.DONE
        job.last_error = ''
    job.attempts += 1
    job.analyzed_at = timezone.now()
    job.save()
    return job
