"""Audius search and streaming for the venue player.

Audius serves search and full-track audio from the same track ID, so the app
does not have to match a MusicBrainz recording to another provider. Read-only
endpoints work without credentials. Only tracks that Audius reports as freely
streamable are returned; gated, restricted and very long tracks are skipped.
"""
import logging
import re
from urllib.parse import quote

import requests


logger = logging.getLogger(__name__)

TRACK_ID_PATTERN = re.compile(r'[A-Za-z0-9]{1,28}')


class AudiusError(Exception):
    pass


class AudiusClient:
    BASE_URL = 'https://api.audius.co/v1'
    # Search returns DJ mixes that run for hours. They do not fit a request queue.
    MAX_DURATION_SECONDS = 600
    RESULT_LIMIT = 10

    def search_tracks(self, query):
        try:
            resp = requests.get(
                f'{self.BASE_URL}/tracks/search',
                # Ask for extra results because unplayable tracks are filtered out.
                params={'query': query, 'limit': self.RESULT_LIMIT * 2},
                timeout=5,
            )
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, dict) or not isinstance(data.get('data', []), list):
                raise ValueError('Invalid Audius response')
        except (requests.RequestException, ValueError) as error:
            logger.warning('Audius search failed: %s', type(error).__name__)
            raise AudiusError('Playable song search is temporarily unavailable') from error
        tracks = [self._normalize(item) for item in data.get('data', [])]
        return [track for track in tracks if track][:self.RESULT_LIMIT]

    @staticmethod
    def stream_url(track_id):
        """The API redirects to a signed audio URL, so resolve it at play time."""
        return f'{AudiusClient.BASE_URL}/tracks/{quote(track_id, safe="")}/stream'

    @classmethod
    def _normalize(cls, track):
        if not isinstance(track, dict) or not cls._is_playable(track):
            return None
        track_id, title = track.get('id'), track.get('title')
        if not isinstance(track_id, str) or not TRACK_ID_PATTERN.fullmatch(track_id):
            return None
        if not isinstance(title, str) or not title.strip():
            return None
        user = track.get('user') if isinstance(track.get('user'), dict) else {}
        artist = user.get('name')
        genre = track.get('genre')
        warning = track.get('parental_warning_type')
        return {
            'id': track_id,
            'title': title.strip()[:255],
            'artist': artist.strip()[:255] if isinstance(artist, str) and artist.strip() else 'Unknown Artist',
            'genre': genre.strip()[:100] if isinstance(genre, str) else '',
            'duration': track['duration'],
            'is_explicit': isinstance(warning, str) and warning.casefold() == 'explicit',
        }

    @classmethod
    def _is_playable(cls, track):
        stream = track.get('stream')
        access = track.get('access')
        duration = track.get('duration')
        return (
            track.get('is_streamable') is True
            and isinstance(stream, dict) and bool(stream.get('url'))
            and not track.get('is_stream_gated')
            and not track.get('stream_conditions')
            and not track.get('allowed_api_keys')
            and not track.get('is_delete')
            and not track.get('is_unlisted')
            and track.get('is_available') is not False
            and (not isinstance(access, dict) or access.get('stream') is not False)
            and isinstance(duration, (int, float)) and not isinstance(duration, bool)
            and 0 < duration <= cls.MAX_DURATION_SECONDS
        )
