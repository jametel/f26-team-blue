"""Recommended songs that keep a venue's queue from running dry.

A venue keeps `VenueVibe.autofill_count` songs (0-3) waiting in its queue. When
fewer are queued, the engine picks songs that it would accept for the venue's
vibe and queues them below guest requests. Picking never touches the network,
so it can run under the venue lock. Prefetching (catalog search plus preview
analysis) runs separately, in the background, so a new venue has analysed songs
to choose from: this is the cold start for recommendations.
"""
import logging
import re
import threading
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import close_old_connections, transaction
from django.db.models import Q
from django.utils import timezone

from core.models import (
    Queue, Song, SongAnalysis, SongRequest, VenueReferenceSong, VenueSongBlacklist, VenueVibe,
)
from core.services.catalog import ADAPTERS, CatalogError, save_catalog_track
import core.services.itunes  # noqa: F401  Registers the iTunes adapter for commands and threads.
from core.services.queue import set_queue_priority, update_request_status
from core.services.song_analysis import ensure_analysis
from core.services.vibe_engine import ACCEPT, evaluate_request, record_decision
from core.services.venue import lock_venue

logger = logging.getLogger(__name__)

AUTOFILL_PRIORITY = -1   # Guest requests (priority 0 and up) play first.
RECENT_WINDOW = timedelta(hours=3)
FALLBACK_WINDOW = timedelta(minutes=20)  # Repeat older plays rather than let the music stop.
CANDIDATE_LIMIT = 40
PREFETCH_TARGET = 12     # Accepted candidates a venue should have in reserve.
PREFETCH_ANALYSES = 8    # Previews analysed per prefetch run, about 1 s each.
PREFETCH_COOLDOWN = 120  # Seconds between automatic prefetches for one venue.


def base_title(title):
    """"Blinding Lights" and "Blinding Lights (Remix)" are versions of the same song."""
    return re.sub(r'\s*[(\[].*$', '', title).strip().casefold()


def _taken_titles(venue, window):
    """Songs already queued, waiting for review, or played recently at the venue."""
    recent = timezone.now() - window
    titles = (SongRequest.objects.filter(venue_id=venue)
              .filter(Q(created_at__gte=recent) | Q(status__in=(SongRequest.PENDING, SongRequest.APPROVED)))
              .values_list('song_id__title', flat=True))
    return {base_title(title) for title in titles}


def _candidates(venue, window=RECENT_WINDOW):
    """Playable songs worth scoring, best-known first: references, then venue history, then the catalog."""
    recent = timezone.now() - window
    excluded = (
        set(SongRequest.objects.filter(venue_id=venue)
            .filter(Q(created_at__gte=recent) | Q(status__in=(SongRequest.PENDING, SongRequest.APPROVED)))
            .values_list('song_id', flat=True))
        | set(VenueSongBlacklist.objects.filter(venue_id=venue).values_list('song_id', flat=True))
        | set(VenueReferenceSong.objects.filter(venue=venue, kind='never').values_list('song_id', flat=True))
    )
    playable = Song.objects.filter(playback_provider__in=ADAPTERS).exclude(preview_url='').exclude(pk__in=excluded)
    references = list(playable.filter(venuereferencesong__venue=venue, venuereferencesong__kind='reference'))
    liked = list(playable.filter(songrequest__venue_id=venue, songrequest__status=SongRequest.PLAYED)
                 .exclude(pk__in=[song.pk for song in references]).distinct()[:CANDIDATE_LIMIT])
    known = {song.pk for song in references + liked}
    analysed = list(playable.filter(analysis__status=SongAnalysis.Status.DONE).exclude(pk__in=known)
                    .order_by('-analysis__analyzed_at')[:CANDIDATE_LIMIT])
    bonus = {song.pk: .1 for song in references} | {song.pk: .05 for song in liked}
    return (references + liked + analysed)[:CANDIDATE_LIMIT], bonus


def recommend(venue, count, window=RECENT_WINDOW):
    """Up to `count` songs the venue's vibe accepts, best fit first, and how many distinct songs qualified."""
    songs, bonus = _candidates(venue, window)
    scored = []
    for song in songs:
        decision = evaluate_request(venue, song, analyze=False, preview=True)
        if decision.outcome == ACCEPT:
            score = decision.inputs.get('score')
            scored.append(((.6 if score is None else score) + bonus.get(song.pk, 0), song.pk, song, decision))
    scored.sort(key=lambda item: (-item[0], item[1]))
    picked, titles, taken = [], set(), _taken_titles(venue, window)
    for _, _, song, decision in scored:
        # One version per song, also against songs already queued or recently played.
        title = base_title(song.title)
        if title in titles or title in taken:
            continue
        titles.add(title)
        if len(picked) < count:
            picked.append((song, decision))
    return picked, len(titles)


@transaction.atomic
def fill_queue(venue):
    """Top the queue up to the venue's recommended count. Returns the songs added."""
    venue = lock_venue(venue)
    vibe = VenueVibe.objects.filter(venue=venue).first()
    if vibe is None or not vibe.autofill_count:
        return []
    waiting = Queue.objects.filter(venue_id=venue, song_request_id__status=SongRequest.APPROVED).count()
    needed = vibe.autofill_count - waiting
    if needed <= 0:
        return []
    picked, available = recommend(venue, needed)
    if len(picked) < needed:
        # Supply ran low: allow songs last played over 20 minutes ago instead of going silent.
        chosen = {song.pk for song, _ in picked}
        fallback, _ = recommend(venue, needed, FALLBACK_WINDOW)
        picked += [item for item in fallback if item[0].pk not in chosen][:needed - len(picked)]
    if available - len(picked) < PREFETCH_TARGET:
        request_prefetch(venue)
    added = []
    for song, decision in picked:
        song_request = SongRequest.objects.create(song_id=song, venue_id=venue, auto_selected=True)
        record_decision(venue, song, decision, song_request)
        update_request_status(venue, song_request.pk, SongRequest.APPROVED)
        entry = Queue.objects.get(song_request_id=song_request)
        set_queue_priority(venue, entry.pk, AUTOFILL_PRIORITY)
        added.append(song)
    return added


def prefetch(venue):
    """Cold start: find and analyse catalog songs that suit a venue that has too few."""
    vibe = VenueVibe.objects.filter(venue=venue).first()
    if vibe is None or not vibe.autofill_count:
        return 0
    if recommend(venue, 0)[1] >= PREFETCH_TARGET:
        return 0
    adapter = ADAPTERS.get('itunes')
    if adapter is not None:
        # Rotate through the preset's searches so each run brings in different songs.
        searches = VenueVibe.PRESET_SEARCHES.get(vibe.preset, VenueVibe.PRESET_SEARCHES['custom'])
        key = f'vibe-prefetch-search:{venue.pk}'
        cache.add(key, 0, None)
        start = cache.incr(key) - 1
        for query in [searches[(start * 2 + offset) % len(searches)] for offset in range(min(2, len(searches)))]:
            try:
                for track in adapter().search(query):
                    save_catalog_track(track)
            except CatalogError:
                logger.warning('Recommendation prefetch search failed')
    analysed = 0
    pending = (Song.objects.filter(playback_provider='itunes').exclude(preview_url='')
               .filter(Q(analysis__isnull=True) | Q(analysis__status=SongAnalysis.Status.PENDING))
               .order_by('-pk')[:PREFETCH_ANALYSES])
    for song in pending:
        job = ensure_analysis(song)
        analysed += bool(job and job.status == SongAnalysis.Status.DONE)
    return analysed


def _prefetch_then_fill(venue_pk):
    from core.models import Venue
    try:
        venue = Venue.objects.get(pk=venue_pk)
        prefetch(venue)
        fill_queue(venue)
    except Exception:
        logger.exception('Recommendation prefetch failed')


def _in_background(venue_pk):
    try:
        _prefetch_then_fill(venue_pk)
    finally:
        close_old_connections()  # This thread's own database connection.


def request_prefetch(venue):
    """Refill the candidate pool in the background, at most once per cooldown per venue."""
    if cache.add(f'vibe-prefetch-cooldown:{venue.pk}', True, PREFETCH_COOLDOWN):
        start_prefetch(venue)


def start_prefetch(venue):
    """Prefetch and fill after the current transaction, in the background unless disabled."""
    if getattr(settings, 'VIBE_PREFETCH_IN_BACKGROUND', True):
        transaction.on_commit(lambda: threading.Thread(
            target=_in_background, args=(venue.pk,), name='vibe-prefetch', daemon=True).start())
    else:
        transaction.on_commit(lambda: _prefetch_then_fill(venue.pk))
