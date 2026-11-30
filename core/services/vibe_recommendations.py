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
CANDIDATE_LIMIT = 40
PREFETCH_TARGET = 12     # Analysed candidates a venue should have available.
PREFETCH_ANALYSES = 6    # Previews analysed per prefetch run, about 1 s each.


def _candidates(venue):
    """Playable songs worth scoring, best-known first: references, then venue history, then the catalog."""
    recent = timezone.now() - RECENT_WINDOW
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


def recommend(venue, count):
    """Up to `count` songs the venue's vibe accepts, best fit first."""
    songs, bonus = _candidates(venue)
    scored = []
    for song in songs:
        decision = evaluate_request(venue, song, analyze=False, preview=True)
        if decision.outcome == ACCEPT:
            score = decision.inputs.get('score')
            scored.append(((.6 if score is None else score) + bonus.get(song.pk, 0), song.pk, song, decision))
    scored.sort(key=lambda item: (-item[0], item[1]))
    picked, titles = [], set()
    for _, _, song, decision in scored:
        # One version per song: "Blinding Lights" and "Blinding Lights (Remix)" count as the same.
        title = re.sub(r'\s*[(\[].*$', '', song.title).strip().casefold()
        if title in titles:
            continue
        titles.add(title)
        picked.append((song, decision))
        if len(picked) == count:
            break
    return picked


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
    added = []
    for song, decision in recommend(venue, needed):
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
    songs, _ = _candidates(venue)
    if sum(1 for song in songs if hasattr(song, 'analysis') and song.analysis.status == 'done') >= PREFETCH_TARGET:
        return 0
    adapter = ADAPTERS.get('itunes')
    if adapter is not None:
        for query in VenueVibe.PRESET_SEARCHES.get(vibe.preset, VenueVibe.PRESET_SEARCHES['custom'])[:2]:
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


def start_prefetch(venue):
    """Prefetch and fill after the current transaction, in the background unless disabled."""
    if getattr(settings, 'VIBE_PREFETCH_IN_BACKGROUND', True):
        transaction.on_commit(lambda: threading.Thread(
            target=_in_background, args=(venue.pk,), name='vibe-prefetch', daemon=True).start())
    else:
        transaction.on_commit(lambda: _prefetch_then_fill(venue.pk))
