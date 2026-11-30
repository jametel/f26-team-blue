"""Owner-only controls shown on the venue dashboard: team and music rules."""

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Count, Q
from django.http import Http404, HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import redirect

from core import roles
from core.decorators import venue_owner_action
from core.forms import VenueConfigForm
from core.models import Song, SongRequest, VenueConfig, VenueSongBlacklist, venueGenreFilter
from core.services.venue import lock_venue


def owner_context(venue):
    """Data for the owner-only dashboard panels. Callers must check ownership first."""
    User = get_user_model()
    status_counts = dict(
        SongRequest.objects.filter(venue_id=venue).values_list("status").annotate(n=Count("id"))
    )
    members = User.objects.filter(Q(pk=venue.owner_id) | Q(staff_venues=venue)).distinct().order_by("username")
    config = VenueConfig.objects.filter(venue=venue).first() or VenueConfig(venue=venue)
    return {
        "status_counts": status_counts,
        "total_requests": sum(status_counts.values()),
        "users": [{"user": u, "role": roles.get_role(u)} for u in members],
        "assignable_roles": [roles.CUSTOMER, roles.STAFF],
        "music_form": VenueConfigForm(instance=config),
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
        form = VenueConfigForm(request.POST, instance=config)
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
                VenueSongBlacklist.objects.get_or_create(venue_id=venue, song_id=requested.song_id)
                messages.success(request, f"Blocked \"{requested.song_id.title}\" from new requests.")
    return _back_to_dashboard(venue)
