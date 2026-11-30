"""Where the venue player gets audio for a song.

Each provider stores its own track reference on Song. Add a provider here to
make its songs playable without changing the queue or the player.
"""
from django.db import transaction

from core.models import Song
from core.services.audius import AudiusClient
from core.services.itunes import ITunesFeatures, explicit_flag
from core.services.song_features import get_song_features, refresh_song_features


def stream_url(song):
    """Return a browser-playable audio URL, or None when the song has no source."""
    if song.playback_provider == Song.PlaybackProvider.AUDIUS and song.playback_id:
        return AudiusClient.stream_url(song.playback_id)
    if song.playback_provider == Song.PlaybackProvider.ITUNES and song.preview_url:
        return song.preview_url
    return None


def is_preview(song):
    """True when the player plays a short preview rather than the whole song."""
    return song.playback_provider == Song.PlaybackProvider.ITUNES


def save_audius_song(track):
    """Store an Audius search result under a prefixed ID that cannot collide."""
    song, _ = Song.objects.update_or_create(
        id=f'audius:{track["id"]}',
        defaults={
            'title': track['title'],
            'artist': track['artist'],
            'genre': track['genre'],
            'is_explicit': track['is_explicit'],
            'playback_provider': Song.PlaybackProvider.AUDIUS,
            'playback_id': track['id'],
        },
    )
    return song


@transaction.atomic
def save_itunes_song(track):
    """Store an iTunes result and its genre and explicit details for the Vibe Engine."""
    song, _ = Song.objects.update_or_create(
        id=f'itunes:{track["id"]}',
        defaults={
            'title': track['title'],
            'artist': track['artist'],
            'genre': track['genre'],
            'is_explicit': explicit_flag(track['explicitness']) is True,
            'playback_provider': Song.PlaybackProvider.ITUNES,
            'playback_id': track['id'],
            'preview_url': track['preview_url'],
            'artwork_url': track['artwork_url'],
            'store_url': track['store_url'],
            'album': track['album'],
            'release_year': track['release_year'],
            'duration_ms': track['duration_ms'],
            'explicitness': track['explicitness'],
        },
    )
    features = get_song_features(song)
    # Details a person verified take precedence over catalog data.
    if not (features and features.source.startswith('manual-verified:')):
        refresh_song_features(song, ITunesFeatures(track))
    return song
