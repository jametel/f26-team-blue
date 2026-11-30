"""Record only staff, owner and player actions as feedback."""
from core.models import SongRequest, VenueVibe, VibeFeedback
from core.services.genres import genre_family
from core.services.song_signals import resolve_profile

Source = VibeFeedback.Source
TRANSITIONS = {
    SongRequest.APPROVED: (Source.APPROVED, 1, 1),
    SongRequest.REJECTED: (Source.REJECTED, -1, 1),
    SongRequest.REMOVED: (Source.REMOVED, -1, 1),
}
OWNER_ACTIONS = {
    Source.REFERENCE: (1, 2),
    Source.NEVER: (-1, 2),
    Source.BLOCKED: (-1, 2),
}


def _profile(song):
    resolved = resolve_profile(song)
    data = {name: resolved[name].value_num for name in ('tempo', 'energy') if name in resolved}
    if 'genre' in resolved:
        data['genre_family'] = genre_family(resolved['genre'].value_text)
    return data


def record_transition(request, user, *, reason='', playback_completed=False):
    if request.status == SongRequest.PLAYED and playback_completed:
        source, label, weight = Source.PLAYED, 1, .3
    elif request.status in TRANSITIONS:
        source, label, weight = TRANSITIONS[request.status]
    else:
        return
    if label == 1 or reason not in dict(VibeFeedback.REASONS):
        reason = ''
    decision = request.decisions.order_by('-created_at', '-pk').first()
    inputs = decision.inputs if decision else _profile(request.song_id)
    VibeFeedback.objects.create(
        venue=request.venue_id, song=request.song_id, request=request, user=user, source=source,
        label=label, weight=weight, reason=reason, score_at_time=inputs.get('score'),
        vibe_version=inputs.get('vibe_version'), inputs=inputs,
    )


def record_owner_feedback(venue, song, user, source):
    label, weight = OWNER_ACTIONS[source]
    version = VenueVibe.objects.filter(venue=venue).values_list('version', flat=True).first()
    VibeFeedback.objects.create(
        venue=venue, song=song, user=user, source=source, label=label, weight=weight,
        vibe_version=version, inputs=_profile(song),
    )
