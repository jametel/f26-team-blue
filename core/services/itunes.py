"""iTunes Search: song search, catalog details and 30-second previews.

The iTunes Search API needs no key and finds mainstream songs. It returns a
30-second preview per track, not the full song. Apple allows roughly 20 calls a
minute from one address, so results are cached by query.

Observed in live testing (November 2026): explicit versions do not appear in
search results; explicit originals come back as their clean edits
("cleaned"). The preview that plays is that clean edit. No BPM, mood or ISRC
is returned.
"""
import hashlib
import logging
import re
from urllib.parse import urlsplit

import requests
from django.core.cache import cache

from core.services.catalog import ADAPTERS, CatalogError, CatalogTrack


logger = logging.getLogger(__name__)

EXPLICITNESS_VALUES = {'explicit', 'cleaned', 'notExplicit'}


class ITunesError(CatalogError):
    pass


def _https_url(value, hosts):
    """Return the URL if it is HTTPS on one of the given domains, else ''."""
    if not isinstance(value, str) or len(value) > 500:
        return ''
    try:
        parts = urlsplit(value)
        host = parts.hostname or ''
        if parts.username or parts.password or parts.port not in (None, 443):
            return ''
    except ValueError:
        return ''
    if parts.scheme != 'https' or not any(host == h or host.endswith('.' + h) for h in hosts):
        return ''
    return value


class ITunesClient:
    SEARCH_URL = 'https://itunes.apple.com/search'
    RESULT_LIMIT = 15
    CACHE_SECONDS = 600
    ARTWORK_SIZE = 300

    def search_tracks(self, query):
        key = 'itunes-search:' + hashlib.sha256(query.strip().casefold().encode()).hexdigest()
        cached = cache.get(key)
        if cached is not None:
            return cached
        try:
            resp = requests.get(
                self.SEARCH_URL,
                params={'term': query, 'media': 'music', 'entity': 'song',
                        'limit': self.RESULT_LIMIT, 'country': 'US'},
                timeout=5,
            )
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, dict) or not isinstance(data.get('results', []), list):
                raise ValueError('Invalid iTunes response')
        except (requests.RequestException, ValueError) as error:
            # 403 and 429 mean Apple is limiting requests from this address.
            logger.warning('iTunes search failed: %s', type(error).__name__)
            raise ITunesError('Song search is busy or unavailable') from error
        tracks = [track for track in map(self._normalize, data.get('results', [])) if track]
        cache.set(key, tracks, self.CACHE_SECONDS)
        return tracks

    @classmethod
    def _normalize(cls, item):
        if not isinstance(item, dict) or item.get('kind') != 'song':
            return None
        track_id = item.get('trackId')
        title, artist = item.get('trackName'), item.get('artistName')
        if not isinstance(track_id, int) or isinstance(track_id, bool) or track_id <= 0:
            return None
        if not all(isinstance(v, str) and v.strip() for v in (title, artist)):
            return None
        preview = _https_url(item.get('previewUrl'), ['itunes.apple.com'])
        if not preview:
            return None
        explicitness = item.get('trackExplicitness')
        genre = item.get('primaryGenreName')
        album = item.get('collectionName')
        duration = item.get('trackTimeMillis')
        release = item.get('releaseDate')
        year = int(release[:4]) if isinstance(release, str) and re.match(r'\d{4}-', release) else None
        artwork = _https_url(item.get('artworkUrl100'), ['mzstatic.com'])
        size = cls.ARTWORK_SIZE
        return {
            'id': str(track_id),
            'title': title.strip()[:255],
            'artist': artist.strip()[:255],
            'album': album.strip()[:255] if isinstance(album, str) else '',
            'genre': genre.strip()[:100] if isinstance(genre, str) else '',
            'explicitness': explicitness.strip()[:20] if isinstance(explicitness, str) else '',
            'duration_ms': duration if type(duration) is int and 0 < duration <= 2_147_483_647 else None,
            'release_year': year if year and 1900 <= year <= 2100 else None,
            'preview_url': preview,
            # Apple serves other sizes when the size in the path changes.
            'artwork_url': artwork.replace('/100x100bb.', f'/{size}x{size}bb.') if artwork else '',
            'store_url': _https_url(item.get('trackViewUrl'), ['music.apple.com', 'itunes.apple.com']),
        }


def explicit_flag(explicitness):
    """Only previews play, and a "cleaned" preview is the clean edit, so it is not explicit."""
    if explicitness == 'explicit':
        return True
    if explicitness in ('cleaned', 'notExplicit'):
        return False
    return None


class ITunesAdapter:
    def search(self, query):
        return [self._track(result) for result in ITunesClient().search_tracks(query)]

    def lookup(self, ids):
        if not ids:
            return []
        try:
            response = requests.get(
                'https://itunes.apple.com/lookup',
                params={'id': ','.join(ids), 'entity': 'song', 'country': 'US'}, timeout=2,
            )
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict) or not isinstance(data.get('results'), list):
                raise ValueError('Invalid iTunes lookup response')
        except (requests.RequestException, ValueError) as exc:
            raise ITunesError('Song lookup is temporarily unavailable') from exc
        return [
            self._track(result) for item in data['results']
            if (result := ITunesClient._normalize(item)) and result['id'] in ids
        ]

    @staticmethod
    def _track(result):
        return CatalogTrack(
            provider='itunes', provider_track_id=result['id'], title=result['title'],
            artist=result['artist'], album=result['album'], release_year=result['release_year'],
            duration_ms=result['duration_ms'], genre_raw=result['genre'],
            explicit_raw=result['explicitness'], explicit=explicit_flag(result['explicitness']),
            preview_url=result['preview_url'], artwork_url=result['artwork_url'], store_url=result['store_url'],
        )


ADAPTERS['itunes'] = ITunesAdapter
