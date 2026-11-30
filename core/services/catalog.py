"""Normalized catalog data and the registry used by song search."""
from dataclasses import dataclass

from django.db import transaction

from core.models import Song
from core.services.song_signals import write_catalog_signals


@dataclass(frozen=True)
class CatalogTrack:
    provider: str
    provider_track_id: str
    title: str
    artist: str
    album: str = ''
    release_year: int | None = None
    duration_ms: int | None = None
    genre_raw: str = ''
    explicit_raw: str = ''
    explicit: bool | None = None
    preview_url: str = ''
    artwork_url: str = ''
    store_url: str = ''


class CatalogError(Exception):
    pass


ADAPTERS = {}


@transaction.atomic
def save_catalog_track(track):
    song, _ = Song.objects.update_or_create(
        id=f'{track.provider}:{track.provider_track_id}',
        defaults=dict(
            title=track.title, artist=track.artist, album=track.album,
            release_year=track.release_year, duration_ms=track.duration_ms,
            genre=track.genre_raw, explicitness=track.explicit_raw,
            is_explicit=track.explicit is True, playback_provider=track.provider,
            playback_id=track.provider_track_id, preview_url=track.preview_url,
            artwork_url=track.artwork_url, store_url=track.store_url,
        ),
    )
    write_catalog_signals(song, track)
    return song
