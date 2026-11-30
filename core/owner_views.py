"""Owner-only controls shown on the venue dashboard: team and music rules."""

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.db import models, transaction
from django.db.models import Count, Q
from django.http import Http404, HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from core import roles
from core.decorators import venue_owner_action
from core.forms import VenueConfigForm, VenueVibeForm
from core.models import Song, SongDecision, SongRequest, VenueConfig, VenueSongBlacklist, VenueVibe, VibeFeedback, venueGenreFilter
from core.services.venue import lock_venue
from core.services.song_analysis import ensure_analysis
from core.services.vibe_engine import evaluate_request
from core.services.vibe_feedback import record_owner_feedback
from core.services.vibe_worker import queue_mood_analysis
from core.services.vibe_learning import apply_suggestion, suggestion_for, undo_suggestion
from core.services.vibe_references import REVIEW_COUNT, learning_progress, suggest_ranges


def owner_context(venue):
    """Data for the owner-only dashboard panels. Callers must check ownership first."""
    User = get_user_model()
    status_counts = dict(
        SongRequest.objects.filter(venue_id=venue).values_list("status").annotate(n=Count("id"))
    )
    members = User.objects.filter(Q(pk=venue.owner_id) | Q(staff_venues=venue)).distinct().order_by("username")
    config = VenueConfig.objects.filter(venue=venue).first() or VenueConfig(venue=venue)
    vibe = get_vibe(venue, config)
    return {
        "status_counts": status_counts,
        "total_requests": sum(status_counts.values()),
        "users": [{"user": u, "role": roles.get_role(u)} for u in members],
        "assignable_roles": [roles.CUSTOMER, roles.STAFF],
        "music_form": VenueConfigForm(instance=config),
        "vibe_form": VenueVibeForm(instance=vibe),
        "vibe_references": venue.vibe_references.select_related('song').order_by('created_at'),
        "vibe_sources": VenueVibe.objects.filter(venue__owner_id=venue.owner_id).exclude(venue=venue)
        .select_related('venue').order_by('venue__name') if venue.owner_id else [],
        "vibe_suggestion": suggestion_for(vibe),
        "can_undo_vibe": vibe.pk and vibe.adjustments.filter(version=vibe.version, undone_at__isnull=True).exists(),
        "learning_progress": learning_progress(vibe),
        "learning_total": REVIEW_COUNT,
        "genre_rules": venueGenreFilter.objects.filter(venue_id=venue).order_by("genre"),
        "blocked_songs": (
            VenueSongBlacklist.objects.filter(venue_id=venue)
            .select_related("song_id").order_by("song_id__title")
        ),
        # Owners block songs from those guests have already requested here.
        "blockable_songs": (
            Song.objects.filter(songrequest__venue_id=venue)
            .exclude(venuesongblacklist__venue_id=venue)
            .distinct().order_by("title", "artist")
        ),
    }


def _back_to_dashboard(venue):
    return redirect("venue_staff_dashboard", venue_slug=venue.slug)


def _posted_id(request, name):
    value = request.POST.get(name, "")
    if not (value.isascii() and value.isdigit()):
        raise Http404("Not found.")
    return int(value)


@venue_owner_action
def add_staff(request, venue):
    """Give an existing account the Staff role at this venue."""
    username = request.POST.get("username", "").strip()
    with transaction.atomic():
        venue = lock_venue(venue)
        target = get_user_model().objects.filter(username=username, is_active=True).first()
        if target is None:
            messages.error(request, f"No account named \"{username}\". Ask them to register first.")
        elif target == request.user:
            messages.error(request, "You can't change your own role.")
        elif roles.get_role(target) == roles.OWNER or target.owned_venues.exists():
            messages.error(request, "Owner and administrator accounts are managed in the admin site.")
        elif target.staff_venues.exclude(pk=venue.pk).exists():
            messages.error(request, "This user also belongs to another venue. Ask an administrator to add them.")
        else:
            venue.staff.add(target)
            roles.set_role(target, roles.STAFF)
            messages.success(request, f"{target.username} is now Staff at {venue.name}.")
    return _back_to_dashboard(venue)


@venue_owner_action
def remove_staff(request, venue, user_id):
    """Remove someone from this venue's team."""
    with transaction.atomic():
        venue = lock_venue(venue)
        target = venue.staff.filter(pk=user_id).first()
        if target is None or target == request.user or target.is_superuser or target.pk == venue.owner_id:
            return HttpResponseForbidden("This user cannot be removed from the team.")
        venue.staff.remove(target)
        # The role is account-wide, so keep it while they still belong to a venue.
        if (roles.get_role(target) == roles.STAFF
                and not target.staff_venues.exists() and not target.owned_venues.exists()):
            roles.set_role(target, roles.CUSTOMER)
        messages.success(request, f"{target.username} was removed from the team.")
    return _back_to_dashboard(venue)


@venue_owner_action
def update_music_rules(request, venue):
    with transaction.atomic():
        venue = lock_venue(venue)
        config = VenueConfig.objects.filter(venue=venue).first() or VenueConfig(venue=venue)
        values = request.POST.copy()
        for field in ('min_bpm', 'max_bpm'):
            if field not in values and getattr(config, field) is not None:
                values[field] = getattr(config, field)
        form = VenueConfigForm(values, instance=config)
        if form.is_valid():
            form.save()
            messages.success(request, "Music rules saved.")
        else:
            field, errors = next(iter(form.errors.items()))
            label = form.fields[field].label + ": " if field in form.fields else ""
            messages.error(request, f"Music rules not saved. {label}{errors[0]}")
    return _back_to_dashboard(venue)


@venue_owner_action
def update_genre_rules(request, venue):
    action = request.POST.get("action")
    if action not in ("add", "remove"):
        return HttpResponseBadRequest("Invalid genre action.")
    with transaction.atomic():
        venue = lock_venue(venue)
        rules = venueGenreFilter.objects.filter(venue_id=venue)
        if action == "remove":
            rule = rules.filter(pk=_posted_id(request, "rule_id")).first()
            if rule is None:
                raise Http404("Genre rule not found.")
            rule.delete()
            messages.success(request, f"Removed the rule for {rule.genre}.")
            return _back_to_dashboard(venue)
        genre = request.POST.get("genre", "").strip()
        choice = request.POST.get("rule")
        max_length = venueGenreFilter._meta.get_field("genre").max_length
        if choice not in ("allow", "block"):
            return HttpResponseBadRequest("Invalid genre rule.")
        if not genre or len(genre) > max_length:
            messages.error(request, f"Enter a genre of up to {max_length} characters.")
            return _back_to_dashboard(venue)
        # Genres are matched without regard to case, so keep one rule per genre.
        rule = rules.filter(genre__iexact=genre).first() or venueGenreFilter(venue_id=venue, genre=genre)
        rule.is_allowed = choice == "allow"
        rule.save()
        messages.success(request, f"{rule.genre} is now {'allowed' if rule.is_allowed else 'blocked'}.")
    return _back_to_dashboard(venue)


@venue_owner_action
def update_blocked_songs(request, venue):
    action = request.POST.get("action")
    if action not in ("add", "remove"):
        return HttpResponseBadRequest("Invalid blocked song action.")
    with transaction.atomic():
        venue = lock_venue(venue)
        if action == "remove":
            entry = (VenueSongBlacklist.objects.select_related("song_id")
                     .filter(venue_id=venue, pk=_posted_id(request, "entry_id")).first())
            if entry is None:
                raise Http404("Blocked song not found.")
            entry.delete()
            messages.success(request, f"Unblocked \"{entry.song_id.title}\".")
        else:
            requested = SongRequest.objects.filter(
                venue_id=venue, song_id=request.POST.get("song_id", ""),
            ).select_related("song_id").first()
            if requested is None:
                messages.error(request, "Choose a song that has been requested at this venue.")
            else:
                _, created = VenueSongBlacklist.objects.get_or_create(venue_id=venue, song_id=requested.song_id)
                if created:
                    record_owner_feedback(venue, requested.song_id, request.user, VibeFeedback.Source.BLOCKED)
                messages.success(request, f"Blocked \"{requested.song_id.title}\" from new requests.")
    return _back_to_dashboard(venue)



def get_vibe(venue, config=None):
    vibe = VenueVibe.objects.filter(venue=venue).first()
    if vibe is not None:
        return vibe
    config = config or VenueConfig.objects.filter(venue=venue).first() or VenueConfig(venue=venue)
    return VenueVibe(venue=venue, version=0, min_bpm=config.min_bpm, max_bpm=config.max_bpm)


@venue_owner_action
def venue_vibe(request, venue):
    action = request.POST.get('action')
    if action in ('apply_suggestion', 'undo_suggestion'):
        with transaction.atomic():
            venue = lock_venue(venue)
            vibe = get_object_or_404(VenueVibe, venue=venue)
            changed = apply_suggestion(vibe) if action == 'apply_suggestion' else undo_suggestion(vibe)
            if changed:
                messages.success(request, 'Vibe threshold updated.')
            else:
                messages.info(request, 'This suggestion is no longer available.')
        return _back_to_dashboard(venue)
    if action in ('reference_ranges', 'copy'):
        vibe = get_vibe(venue)
        if action == 'copy':
            source = get_object_or_404(VenueVibe.objects.select_related('venue'), pk=_posted_id(request, 'source'))
            if not roles.can_own_venue(request.user, source.venue):
                return HttpResponseForbidden("You do not own the source venue.")
            initial = {name: getattr(source, name) for name in VenueVibeForm.Meta.fields if name != "mood_weights"}
        else:
            initial = suggest_ranges(venue)
            if not initial:
                messages.info(request, 'Add at least three reference songs with reliable audio measurements.')
                return _back_to_dashboard(venue)
        return render(request, 'core/vibe_preview.html', {
            'venue': venue, 'vibe_form': VenueVibeForm(instance=vibe, initial=initial),
        })
    if action == 'preset':
        vibe = get_vibe(venue)
        preset = request.POST.get('preset')
        if preset not in VenueVibe.PRESETS:
            return HttpResponseBadRequest('Choose a named preset.')
        names = ('min_bpm', 'max_bpm', 'min_energy', 'max_energy', 'strictness')
        moods = {
            'cafe': {'chill': .6, 'acoustic': .5},
            'lounge': {'chill': .6, 'romantic': .3, 'upbeat': .4},
            'bar': {'upbeat': .6, 'party': .5},
            'club': {'party': .8, 'upbeat': .6},
            'gym': {'upbeat': .7, 'aggressive': .4},
        }
        initial = dict(zip(names, VenueVibe.PRESETS[preset]), preset=preset, half_time_counts=True, moods=moods[preset],
                       accept_threshold=None, reject_threshold=None, min_coverage=None)
        return render(request, 'core/vibe_preview.html',
                      {'venue': venue, 'vibe_form': VenueVibeForm(instance=vibe, initial=initial)})
    if action == 'save':
        with transaction.atomic():
            venue = lock_venue(venue)
            form = VenueVibeForm(request.POST, instance=get_vibe(venue))
            if form.is_valid():
                vibe = form.save(commit=False)
                if vibe.pk is None and not SongRequest.objects.filter(venue_id=venue).exists():
                    vibe.learning_started_at = timezone.now()
                vibe.version += 1
                vibe.save()
                messages.success(request, 'Vibe settings saved.')
                return _back_to_dashboard(venue)
        return render(request, 'core/vibe_preview.html', {'venue': venue, 'vibe_form': form}, status=400)
    if action in ('reference', 'never', 'remove_reference'):
        return change_reference(request, venue, action)
    if action != 'test':
        return HttpResponseBadRequest('Unknown Vibe action.')
    form = VenueVibeForm(request.POST, instance=get_vibe(venue))
    context = {'venue': venue, 'vibe_form': form}
    if not form.is_valid():
        return render(request, 'core/vibe_preview.html', context, status=400)
    song_id = request.GET.get('song', request.POST.get('song_id', '')).strip()
    song = Song.objects.filter(pk=song_id).first()
    if song is None:
        query = Song.objects.all()
        for term in song_id.split():
            query = query.filter(Q(title__icontains=term) | Q(artist__icontains=term))
        context['matches'] = list(query.order_by('title', 'artist', 'pk')[:15]) if song_id else []
        context['searched'] = True
    else:
        context['song'] = song
        result = evaluate_request(venue, song, vibe=form.save(commit=False))
        context['result'] = result
        context['reason_labels'] = SongDecision(reasons=result.reasons).reason_labels
    return render(request, 'core/vibe_preview.html', context)



def change_reference(request, venue, action):
    song = get_object_or_404(Song, pk=request.POST.get('reference_id'))
    with transaction.atomic():
        venue = lock_venue(venue)
        references = venue.vibe_references
        if action == 'remove_reference':
            references.filter(song=song).delete()
        else:
            if action == 'reference' and references.filter(kind='reference').exclude(song=song).count() >= 10:
                messages.error(request, 'A venue can have up to ten reference songs.')
                return _back_to_dashboard(venue)
            old = references.filter(song=song).values_list('kind', flat=True).first()
            references.update_or_create(song=song, defaults={'kind': action, 'added_by': request.user})
            if old != action:
                source = VibeFeedback.Source.REFERENCE if action == 'reference' else VibeFeedback.Source.NEVER
                record_owner_feedback(venue, song, request.user, source)
        VenueVibe.objects.filter(venue=venue).update(version=models.F('version') + 1)
    if action == 'reference' and song.preview_url:
        ensure_analysis(song)
    if action in ('reference', 'never'):
        queue_mood_analysis(song)
    messages.success(request, 'Reference songs updated.')
    return _back_to_dashboard(venue)
