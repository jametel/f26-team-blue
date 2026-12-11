from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model, login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import UserCreationForm
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.db.models import Count, Prefetch, Q
from django.http import Http404, HttpResponse, HttpResponseBadRequest, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST
from urllib.parse import urlsplit
import hashlib
import re
import requests

from core import roles
from core.decorators import role_required
from core.models import Queue, Song, SongDecision, SongRequest, UserProfile, Venue, VibeFeedback
from core.owner_views import owner_context
from core.services import playback
from core.services.audius import AudiusClient, AudiusError
from core.services.catalog import ADAPTERS, CatalogError, save_catalog_track
from core.services.musicbrainz import MusicBrainzClient, MusicBrainzError
from core.services.queue import move_queue_entry, set_queue_priority, update_request_status
from core.services.vibe_recommendations import fill_queue
from core.services.vibe_engine import evaluate_request, prepare_song, record_decision, spot_check
from core.services.venue_qr import venue_public_url, venue_qr_png
from core.services.venue import lock_venue
from core.venue_context import current_venue
from core.services.priority_ui import priority_context


def home(request):
    return render(request, 'core/home.html', {'venues': Venue.objects.order_by('name')})


def select_venue(request, venue_slug):
    venue = current_venue(request, venue_slug)
    return redirect('venue_song_search', venue_slug=venue.slug)


@role_required([roles.STAFF, roles.OWNER])
def venue_qr(request, venue_slug):
    venue = get_object_or_404(Venue, slug=venue_slug)
    if not roles.can_manage_venue(request.user, venue):
        return HttpResponseForbidden('You cannot manage this venue.')
    try:
        public_url = venue_public_url(venue)
    except ImproperlyConfigured as error:
        return render(request, 'core/venue_qr.html', {'venue': venue, 'configuration_error': str(error)})
    return render(request, 'core/venue_qr.html', {'venue': venue, 'public_url': public_url})


@role_required([roles.STAFF, roles.OWNER])
def venue_qr_image(request, venue_slug):
    venue = get_object_or_404(Venue, slug=venue_slug)
    if not roles.can_manage_venue(request.user, venue):
        return HttpResponseForbidden('You cannot manage this venue.')
    try:
        image = venue_qr_png(venue)
    except ImproperlyConfigured:
        return HttpResponse('Venue QR code is not configured.', status=503, content_type='text/plain')
    response = HttpResponse(image, content_type='image/png')
    if request.GET.get('download') == '1':
        response['Content-Disposition'] = f'attachment; filename="{venue.slug}-qr.png"'
    return response


EXPLICITNESS_LABELS = {"explicit": "Explicit", "cleaned": "Clean version"}


def _song_to_result(song):
    if song.playback_provider == Song.PlaybackProvider.ITUNES:
        id_label = "Apple Music track"
    elif song.playback_provider == Song.PlaybackProvider.AUDIUS:
        id_label = "Audius track"
    elif str(song.id).isdigit():
        id_label = "Local song ID"
    else:
        id_label = "MusicBrainz recording"
    details = [song.album, str(song.release_year or ""), song.duration_display]
    return {
        "id": song.id,
        "id_label": id_label,
        "title": song.title,
        "artist": song.artist,
        "recording_details": song.recording_details,
        "genre": song.genre,
        "is_explicit": song.is_explicit,
        "explicitness_label": EXPLICITNESS_LABELS.get(song.explicitness, ""),
        "details": " · ".join(part for part in details if part),
        "artwork_url": song.artwork_url,
        "stream_url": playback.stream_url(song),
        "is_preview": playback.is_preview(song),
    }


def _provider_scope(providers):
    """Saved songs from search providers that are switched off stay out of results."""
    playable = [p for p in providers if p in ADAPTERS or p == Song.PlaybackProvider.AUDIUS]
    scope = Q(playback_provider__in=playable)
    if "musicbrainz" in providers:
        scope |= Q(playback_provider="")
    return scope


def song_search(request, venue_slug=None):
    venue = current_venue(request, venue_slug)
    query = request.GET.get("q", "").strip()
    providers = settings.SEARCH_PROVIDERS
    results = []
    search_error = False
    playable_search_error = False
    if query:
        # Match all terms across title and artist among saved songs.
        matches = Song.objects.filter(_provider_scope(providers))
        for term in query.split():
            matches = matches.filter(Q(title__icontains=term) | Q(artist__icontains=term))
        local = list(matches.order_by("-id")[:10])
        # Playable providers are searched every time, in their own relevance order.
        playable = []
        playable_ids = set()
        for name in providers:
            try:
                if name in ADAPTERS:
                    tracks = ADAPTERS[name]().search(query)
                    save = save_catalog_track
                elif name == 'audius':
                    tracks = AudiusClient().search_tracks(query)
                    save = playback.save_audius_song
                else:
                    continue
            except (CatalogError, AudiusError):
                playable_search_error = True
                continue
            for track in tracks:
                song = save(track)
                if song.pk not in playable_ids:
                    playable_ids.add(song.pk)
                    playable.append(song)
        local = [song for song in local if song.pk not in playable_ids]
        seen_ids = playable_ids | {song.pk for song in local}
        # MusicBrainz has no audio; it fills gaps when nothing is saved or on request.
        if "musicbrainz" in providers and (not local or request.GET.get("more") == "1"):
            try:
                songs = MusicBrainzClient().search_songs(query)
            except MusicBrainzError:
                songs = []
                search_error = True
            cached_by_id = {song.pk: song for song in local}
            for item in songs:
                mb_id = item.get("id")
                if not mb_id:
                    continue
                if mb_id in seen_ids:
                    cached = cached_by_id.get(mb_id)
                    details = item.get("recording_details", "")
                    if cached and details and not cached.recording_details:
                        cached.recording_details = details
                        cached.save(update_fields=["recording_details"])
                    continue
                seen_ids.add(mb_id)
                song, _ = Song.objects.get_or_create(
                    id=mb_id,
                    defaults={
                        "title": item["title"],
                        "artist": item["artist"],
                        "genre": item["genre"] or "",
                        "recording_details": item.get("recording_details", ""),
                        "is_explicit": item["is_explicit"],
                    },
                )
                local.append(song)
        results = [_song_to_result(s) for s in playable + local]
        # Songs the venue player can stream come first; sorting is stable within each group.
        results.sort(key=lambda item: item["stream_url"] is None)
        counts = {}
        for item in results:
            key = (item["title"].casefold(), item["artist"].casefold())
            counts[key] = counts.get(key, 0) + 1
        for item in results:
            key = (item["title"].casefold(), item["artist"].casefold())
            item["show_recording_id"] = counts[key] > 1
    return render(request, "core/song_search.html", {
        "query": query,
        "results": results,
        "venue": venue,
        "search_error": search_error,
        "playable_search_error": playable_search_error,
        "searched_provider": request.GET.get("more") == "1",
        "can_search_more": "musicbrainz" in providers,
        "uses_previews": "itunes" in providers,
        "uses_audius": "audius" in providers,
    })


# ---------------------------------------------------------------------------
# Authentication (#8)
# ---------------------------------------------------------------------------

def register(request):
    """Customer self-registration. New accounts always get the Customer role."""
    if request.user.is_authenticated:
        return redirect("dashboard")
    form = UserCreationForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        user = form.save()
        roles.set_role(user, roles.CUSTOMER)
        login(request, user)
        messages.success(request, "Welcome to RhythmiQ! Your account has been created.")
        return redirect("dashboard")
    return render(request, "core/register.html", {"form": form})


@login_required
def dashboard(request):
    """Open the role dashboard, or help the user choose an accessible venue."""
    role = roles.get_role(request.user)
    venue = current_venue(request)
    if venue and role in (roles.OWNER, roles.STAFF):
        if roles.can_manage_venue(request.user, venue):
            return redirect("staff_dashboard")
        venue = None
    if venue:
        return redirect("customer_dashboard")

    venues = _managed_venues(request.user) if role in (roles.OWNER, roles.STAFF) else Venue.objects.order_by('name')
    return render(request, "core/dashboard_venues.html", {"venues": venues})


def _managed_venues(user):
    """Venues whose dashboard this account can open: all for superusers, else owned or staffed."""
    venues = Venue.objects.order_by('name')
    return venues if user.is_superuser else venues.filter(Q(owner=user) | Q(staff=user)).distinct()


@login_required
def select_dashboard_venue(request, venue_slug):
    venue = get_object_or_404(Venue, slug=venue_slug)
    role = roles.get_role(request.user)
    if role in (roles.OWNER, roles.STAFF) and not roles.can_manage_venue(request.user, venue):
        return HttpResponseForbidden("You cannot manage this venue.")
    request.session['venue_slug'] = venue.slug
    return redirect('dashboard')


# ---------------------------------------------------------------------------
# Customer (#7): no login needed. Patrons are identified by their session.
# ---------------------------------------------------------------------------

# Per guest and venue: pending requests plus their songs still waiting in the queue.
MAX_PENDING_PER_PATRON = 5


def _patron_requests(request, venue):
    """Requests belonging to this visitor: their session, or their account."""
    query = Q(session_key=request.session.session_key) if request.session.session_key else Q(pk__in=[])
    if request.user.is_authenticated:
        query |= Q(requested_by=request.user)
    return SongRequest.objects.filter(query, venue_id=venue)


def customer_dashboard(request, venue_slug=None):
    venue = current_venue(request, venue_slug)
    if not venue:
        messages.info(request, "Choose a venue to see your requests.")
        return redirect('home')
    my_requests = (
        _patron_requests(request, venue).select_related("song_id")
        .prefetch_related(Prefetch('decisions', queryset=SongDecision.objects.order_by('-created_at'),
                                   to_attr='vibe_decisions'))
        .order_by("-created_at")
    )
    return render(request, "core/customer_dashboard.html", priority_context(request, venue, my_requests))


@require_POST
def request_song(request, song_id, venue_slug=None):
    venue = current_venue(request, venue_slug)
    if not venue:
        messages.info(request, "Choose a venue before requesting a song.")
        return redirect('home')
    song = get_object_or_404(Song, pk=song_id)
    if not request.session.session_key:
        request.session.create()
    # Slow preview analysis happens here, before the venue lock below.
    prepare_song(venue, song)

    with transaction.atomic():
        # Keep the limit checks and request creation under the queue's venue lock.
        venue = lock_venue(venue)
        # Accepted songs skip review, so queued songs count toward the limit as well as pending ones.
        waiting = _patron_requests(request, venue).filter(status__in=[SongRequest.PENDING, SongRequest.APPROVED])
        if not venue.requests_enabled:
            messages.info(request, "Song requests are currently unavailable at this venue.")
        elif waiting.filter(song_id=song, status=SongRequest.PENDING).exists():
            messages.info(request, f"You already have a pending request for \"{song.title}\".")
        elif waiting.filter(song_id=song).exists():
            messages.info(request, f"\"{song.title}\" is already in the queue from your request.")
        elif waiting.count() >= MAX_PENDING_PER_PATRON:
            messages.error(
                request,
                f"You have {MAX_PENDING_PER_PATRON} pending requests or songs in the queue. "
                "Wait for some to be reviewed or played before adding more.",
            )
        else:
            decision = evaluate_request(venue, song, analyze=False)
            if decision.inputs.get('score_decline'):
                decision = spot_check(venue, song, decision, request.session.session_key)
            # Declined songs are saved as Rejected so the guest and staff can see what happened.
            song_request = SongRequest.objects.create(
                song_id=song,
                venue_id=venue,
                session_key=request.session.session_key,
                requested_by=request.user if request.user.is_authenticated else None,
                user_id=UserProfile.objects.get_or_create(user=request.user)[0]
                if request.user.is_authenticated else None,
                status=SongRequest.REJECTED if decision.outcome == SongDecision.Outcome.REJECT
                else SongRequest.PENDING,
            )
            recorded = record_decision(venue, song, decision, song_request)
            reasons = "; ".join(recorded.reason_labels)
            if decision.outcome == SongDecision.Outcome.REJECT:
                messages.error(request, f"{song.title} does not meet this venue's music settings: {reasons}.")
            elif decision.outcome == SongDecision.Outcome.REVIEW:
                messages.info(request, f"{song.title} needs staff review: {reasons}.")
            else:
                # A song that meets the venue's rules joins the queue without staff review.
                update_request_status(venue, song_request.pk, SongRequest.APPROVED)
                messages.success(request, f"\"{song.title}\" was accepted and is in the queue.")
    return redirect("venue_customer_dashboard", venue_slug=venue.slug)


@role_required([roles.STAFF, roles.OWNER])
@require_POST
def set_request_availability(request, venue_slug):
    venue = get_object_or_404(Venue, slug=venue_slug)
    if not roles.can_manage_venue(request.user, venue):
        return HttpResponseForbidden("You cannot manage this venue.")
    value = request.POST.get('enabled')
    if value not in ('true', 'false'):
        return HttpResponseBadRequest('Invalid request availability.')
    with transaction.atomic():
        venue = lock_venue(venue)
        venue.requests_enabled = value == 'true'
        venue.save(update_fields=['requests_enabled'])
    messages.success(request, 'Request availability updated.')
    return redirect('venue_staff_dashboard', venue_slug=venue.slug)


# ---------------------------------------------------------------------------
# Venue dashboard (#7): staff review the queue; owners also get owner-only panels
# ---------------------------------------------------------------------------

@role_required([roles.STAFF, roles.OWNER])
def staff_dashboard(request, venue_slug=None):
    venue = current_venue(request, venue_slug)
    if not venue:
        messages.info(request, "Choose a venue to manage requests.")
        return redirect('home')
    if not roles.can_manage_venue(request.user, venue):
        return HttpResponseForbidden("You cannot manage this venue.")
    fill_queue(venue)
    song_requests = (
        SongRequest.objects.filter(venue_id=venue)
        .select_related("song_id", "requested_by")
        .prefetch_related(Prefetch('decisions', queryset=SongDecision.objects.order_by('-created_at'),
                                   to_attr='vibe_decisions'))
    )
    queue = list(_venue_queue(venue))
    for entry in queue:
        song = entry.song_request_id.song_id
        entry.playable = playback.stream_url(song) is not None
        entry.is_preview = playback.is_preview(song)
    counts = _status_counts(venue)
    is_venue_owner = roles.can_own_venue(request.user, venue)
    context = {
        # Oldest first, so guests are served in the order they asked.
        "needs_review": song_requests.filter(status=SongRequest.PENDING).order_by("created_at"),
        "history": song_requests.exclude(status=SongRequest.PENDING).order_by("-created_at")[:HISTORY_SHOWN],
        "history_shown": HISTORY_SHOWN,
        "queue": queue,
        "counts": counts,
        "feedback_reasons": VibeFeedback.REASONS,
        "signature": _dashboard_signature(venue, counts),
        "is_venue_owner": is_venue_owner,
        "managed_venues": list(_managed_venues(request.user)),
    }
    if is_venue_owner:
        context.update(owner_context(venue))
    return render(request, "core/staff_dashboard.html", context)


# Most recent handled requests listed under Recent requests on the venue dashboard.
HISTORY_SHOWN = 25


def _status_counts(venue):
    counts = dict(SongRequest.objects.filter(venue_id=venue).values_list("status").annotate(n=Count("id")))
    return {status: counts.get(status, 0) for status, _ in SongRequest._meta.get_field("status").choices}


def _dashboard_signature(venue, counts):
    """Changes when a request arrives, changes status, or the queue order changes."""
    latest = SongRequest.objects.filter(venue_id=venue).order_by("-pk").values_list("pk", flat=True).first()
    order = list(_venue_queue(venue).values_list("pk", "priority"))
    raw = f"{latest}|{sorted(counts.items())}|{order}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


@role_required([roles.STAFF, roles.OWNER])
def venue_dashboard_status(request, venue_slug):
    """Polled by an open dashboard so staff know when to refresh."""
    venue = get_object_or_404(Venue, slug=venue_slug)
    if not roles.can_manage_venue(request.user, venue):
        return JsonResponse({'error': 'You cannot manage this venue.'}, status=403)
    counts = _status_counts(venue)
    return JsonResponse({'signature': _dashboard_signature(venue, counts), 'pending': counts[SongRequest.PENDING]})


def _venue_queue(venue):
    """Approved queue in play order: higher priority first, then position."""
    return (
        Queue.objects.filter(venue_id=venue, song_request_id__venue_id=venue)
        .select_related('song_request_id__song_id').order_by('-priority', 'position', 'pk')
    )


@role_required([roles.STAFF, roles.OWNER])
@require_POST
def update_request(request, request_id, venue_slug=None):
    venue = current_venue(request, venue_slug)
    if not venue or not roles.can_manage_venue(request.user, venue):
        return HttpResponseForbidden("You cannot manage this venue.")
    song_request = get_object_or_404(SongRequest, pk=request_id, venue_id=venue)
    new_status = request.POST.get("status")
    try:
        update_request_status(venue, song_request.pk, new_status, staff_user=request.user,
                              reason=request.POST.get('reason', ''))
        messages.success(request, f"\"{song_request.song_id.title}\" marked {new_status.lower()}.")
    except ValueError as error:
        messages.error(request, str(error))
    except SongRequest.DoesNotExist:
        raise Http404('Request not found.')
    return redirect("venue_staff_dashboard", venue_slug=venue.slug)


def _spotify_track_id(value):
    """Accept Spotify track links only, including links with share parameters."""
    value = (value or '').strip()
    if value.startswith('spotify:track:'):
        track_id = value[len('spotify:track:'):]
    else:
        try:
            parts = urlsplit(value)
        except ValueError:
            return None
        if parts.scheme != 'https' or parts.netloc != 'open.spotify.com':
            return None
        match = re.fullmatch(r'/track/([A-Za-z0-9]{1,64})/?', parts.path)
        track_id = match.group(1) if match else ''
    return track_id if re.fullmatch(r'[A-Za-z0-9]{1,64}', track_id) else None


def _render_spotify_player(request, song, back_url):
    """Resolve a match or accept a track link without changing request status."""
    from core.services.music_streaming import SpotifyClient

    supplied = request.POST.get('spotify_track', '').strip()
    track_id = _spotify_track_id(supplied) if supplied else None
    match = None
    error = ''
    if supplied and not track_id:
        error = 'Enter a valid Spotify track link.'
    elif not supplied:
        try:
            match = SpotifyClient().resolve_song({
                'id': '' if str(song.pk).isdigit() else str(song.pk),
                'title': song.title, 'artist': song.artist,
            })
            track_id = _spotify_track_id(match.get('external_url', '') if match else '')
        except (ValueError, RuntimeError, requests.RequestException, KeyError, TypeError):
            track_id = None
        if not track_id:
            error = 'Spotify lookup is unavailable or no match was found. You can paste a Spotify track link below.'
    return render(request, 'core/playback_match.html', {
        'song': song, 'back_url': back_url, 'track_id': track_id, 'error': error,
        'matched_title': match.get('matched_title', '') if match else '',
        'matched_artists': match.get('matched_artists', '') if match else '',
        'manual_match': bool(supplied and track_id),
    })


@require_POST
def play_song(request, song_id):
    song = get_object_or_404(Song, pk=song_id)
    venue = current_venue(request)
    back_url = reverse('venue_song_search', args=[venue.slug]) if venue else reverse('song_search')
    return _render_spotify_player(request, song, back_url)


@role_required([roles.STAFF, roles.OWNER])
@require_POST
def resolve_queue_playback(request, venue_slug, entry_id):
    venue = get_object_or_404(Venue, slug=venue_slug)
    if not roles.can_manage_venue(request.user, venue):
        return HttpResponseForbidden('You cannot manage this venue.')
    entry = get_object_or_404(
        Queue.objects.select_related('song_request_id__song_id'),
        pk=entry_id, venue_id=venue, song_request_id__venue_id=venue,
        song_request_id__status=SongRequest.APPROVED,
    )
    return _render_spotify_player(
        request, entry.song_request_id.song_id,
        reverse('venue_staff_dashboard', args=[venue.slug]),
    )


# ---------------------------------------------------------------------------
# Venue player (#45): plays the approved queue and advances when a song ends
# ---------------------------------------------------------------------------

def _managed_venue(request, venue_slug):
    venue = get_object_or_404(Venue, slug=venue_slug)
    if not roles.can_manage_venue(request.user, venue):
        return venue, JsonResponse({'error': 'You cannot manage this venue.'}, status=403)
    return venue, None


@role_required([roles.STAFF, roles.OWNER])
def venue_player(request, venue_slug):
    venue = get_object_or_404(Venue, slug=venue_slug)
    if not roles.can_manage_venue(request.user, venue):
        return HttpResponseForbidden('You cannot manage this venue.')
    return render(request, 'core/venue_player.html', {'venue': venue})


@role_required([roles.STAFF, roles.OWNER])
def venue_player_next(request, venue_slug):
    """Return the first playable queue entry and list entries it had to pass over."""
    venue, denied = _managed_venue(request, venue_slug)
    if denied:
        return denied
    # Keep the venue's recommended songs waiting, so the music never runs out.
    fill_queue(venue)
    # The page excludes songs that failed to play so it does not retry them in a loop.
    exclude = {int(value) for value in request.GET.get('exclude', '').split(',') if value.isdigit()}
    unplayable = []
    for entry in _venue_queue(venue).filter(song_request_id__status=SongRequest.APPROVED):
        if entry.pk in exclude:
            continue
        song = entry.song_request_id.song_id
        url = playback.stream_url(song)
        if not url:
            unplayable.append({'entry_id': entry.pk, 'title': song.title, 'artist': song.artist})
            continue
        return JsonResponse({
            'entry': {
                'entry_id': entry.pk, 'title': song.title, 'artist': song.artist,
                'provider': song.get_playback_provider_display(), 'stream_url': url,
                'finished_url': reverse('venue_player_finished', args=[venue.slug, entry.pk]),
                'artwork_url': song.artwork_url, 'album': song.album,
                'is_preview': playback.is_preview(song),
            },
            'unplayable': unplayable,
        })
    return JsonResponse({'entry': None, 'unplayable': unplayable})


@role_required([roles.STAFF, roles.OWNER])
@require_POST
def venue_player_finished(request, venue_slug, entry_id):
    """Mark a request played only after the player reports that its audio ended."""
    venue, denied = _managed_venue(request, venue_slug)
    if denied:
        return denied
    entry = (
        Queue.objects.filter(pk=entry_id, venue_id=venue, song_request_id__venue_id=venue)
        .select_related('song_request_id__song_id').first()
    )
    if entry is None:
        return JsonResponse({'error': 'This song is no longer in the queue.'}, status=409)
    if not playback.stream_url(entry.song_request_id.song_id):
        return JsonResponse({'error': 'This song cannot play in the venue player.'}, status=400)
    try:
        update_request_status(venue, entry.song_request_id_id, SongRequest.PLAYED,
                              staff_user=request.user, playback_completed=True)
    except (ValueError, SongRequest.DoesNotExist):
        return JsonResponse({'error': 'This song is no longer approved.'}, status=409)
    return JsonResponse({'status': SongRequest.PLAYED})


@role_required([roles.STAFF, roles.OWNER])
@require_POST
def change_queue(request, venue_slug, entry_id):
    venue = current_venue(request, venue_slug)
    if not roles.can_manage_venue(request.user, venue):
        return HttpResponseForbidden("You cannot manage this venue.")
    entry = get_object_or_404(Queue, pk=entry_id, venue_id=venue, song_request_id__venue_id=venue)
    action = request.POST.get('action')
    try:
        if action in ('up', 'down'):
            move_queue_entry(venue, entry.pk, action)
        elif action == 'priority':
            try:
                priority = int(request.POST.get('priority', ''))
            except ValueError:
                raise ValueError('Priority must be a number between -10 and 10.') from None
            set_queue_priority(venue, entry.pk, priority)
        elif action == 'remove':
            update_request_status(venue, entry.song_request_id_id, SongRequest.REMOVED,
                                  staff_user=request.user, reason=request.POST.get('reason', ''))
        else:
            raise ValueError('Invalid queue action.')
    except ValueError as error:
        messages.error(request, str(error))
    except (Queue.DoesNotExist, SongRequest.DoesNotExist):
        raise Http404('Queue entry not found.')
    return redirect('venue_staff_dashboard', venue_slug=venue.slug)


# ---------------------------------------------------------------------------
# Owner (#7): role management. Other owner controls are in owner_views.py.
# ---------------------------------------------------------------------------

@role_required([roles.OWNER])
def owner_dashboard(request, venue_slug=None):
    """Keep old owner links working: the owner panels are on the venue dashboard."""
    venue = current_venue(request, venue_slug)
    if not venue:
        messages.info(request, "Choose a venue to manage it.")
        return redirect('home')
    if not roles.can_own_venue(request.user, venue):
        return HttpResponseForbidden("You do not own this venue.")
    return redirect("venue_staff_dashboard", venue_slug=venue.slug)


@role_required([roles.OWNER])
@require_POST
def set_user_role(request, user_id, venue_slug=None):
    venue = current_venue(request, venue_slug)
    if not venue or not (request.user.is_superuser or venue.owner_id == request.user.pk):
        return HttpResponseForbidden("You do not own this venue.")
    target = get_object_or_404(get_user_model(), pk=user_id)
    new_role = request.POST.get("role")
    if not venue.staff.filter(pk=target.pk).exists():
        return HttpResponseForbidden("This user is not staff at this venue.")
    if target.staff_venues.exclude(pk=venue.pk).exists() or target.owned_venues.exists():
        return HttpResponseForbidden("This user also belongs to another venue.")
    if new_role not in (roles.CUSTOMER, roles.STAFF):
        messages.error(request, "Invalid role.")
    elif target == request.user:
        messages.error(request, "You can't change your own role.")
    elif target.is_superuser:
        messages.error(request, "Superuser roles are managed in the admin site.")
    else:
        roles.set_role(target, new_role)
        messages.success(request, f"{target.username} is now {new_role}.")
    return redirect("venue_staff_dashboard", venue_slug=venue.slug)
