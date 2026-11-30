"""Resolve individual facts without allowing one provider to overwrite another."""
from datetime import timedelta

from django.conf import settings
from django.db import models, transaction
from django.utils import timezone

from core.models import SongSignal
from core.services.genres import genre_family
from core.services.audio_model import MODEL_SOURCE

ANALYZER_VERSION = 'librosa:1.0.1/rhythmiq:2'
AUDIO_NAMES = ('tempo', 'energy', 'loudness_db', 'beat_strength')
CATALOG_NAMES = ('genre', 'genre_family', 'explicit')


def write_signal(song, name, source, *, number=None, text='', confidence=1, alternatives=(), measured_at=None):
    signal, _ = SongSignal.objects.update_or_create(
        song=song, name=name, source=source,
        defaults=dict(value_num=number, value_text=text, confidence=confidence,
                      alternatives=list(alternatives), measured_at=measured_at or timezone.now()),
    )
    return signal


@transaction.atomic
def write_catalog_signals(song, track):
    """A withdrawn catalog fact must stop being trusted after the next refresh."""
    if track.genre_raw:
        write_signal(song, 'genre', track.provider, text=track.genre_raw, confidence=.9)
        write_signal(song, 'genre_family', track.provider, text=genre_family(track.genre_raw), confidence=.9)
    else:
        SongSignal.objects.filter(song=song, source=track.provider, name__in=('genre', 'genre_family')).delete()
    write_signal(song, 'explicit', track.provider, number=track.explicit, text=track.explicit_raw, confidence=.9)


def resolve_profile(song):
    now = timezone.now()
    cutoff = now - timedelta(days=settings.SONG_FEATURE_MAX_AGE_DAYS)
    trusted_catalogs = settings.TRUSTED_FEATURE_SOURCES
    best = {}
    for signal in song.signals.order_by(models.F('measured_at').desc(nulls_last=True), '-pk'):
        source = signal.source
        fresh = signal.measured_at is not None and cutoff <= signal.measured_at <= now
        if signal.name == 'explicit' and signal.value_num not in (0, 1):
            continue
        if signal.name in ('tempo', 'energy') and signal.value_num is None:
            continue
        if source.startswith('manual-verified:') and fresh:
            rank = 3
        elif source == ANALYZER_VERSION and signal.name in AUDIO_NAMES:
            rank = 2
        elif source == MODEL_SOURCE and signal.name.startswith('mood_'):
            rank = 2
        elif source in trusted_catalogs and fresh:
            rank = 2 if signal.name in CATALOG_NAMES else 1
        else:
            continue
        if signal.name not in best or rank > best[signal.name][0]:
            best[signal.name] = rank, signal
    return {name: signal for name, (_, signal) in best.items()}
