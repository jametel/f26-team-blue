"""Where the venue player gets audio for a song.

Each provider stores its own track reference on Song. Add a provider here to
make its songs playable without changing the queue or the player.
"""
from core.models import Song
from core.services.audius import AudiusClient
from core.services.catalog import save_catalog_track
from core.services.itunes import ITunesAdapter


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


def save_itunes_song(track):
    return save_catalog_track(ITunesAdapter._track(track))
