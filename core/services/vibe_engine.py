from dataclasses import dataclass
from hashlib import sha256

from core.models import SongDecision, VenueConfig, VenueReferenceSong, VenueSongBlacklist, VenueVibe, venueGenreFilter
from core.services.genres import genre_family
from core.services.song_analysis import ensure_analysis
from core.services.song_signals import ANALYZER_VERSION, resolve_profile
from core.services.vibe_learning import learned_component
from core.services.vibe_references import REVIEW_COUNT, learning_progress
from core.services.vibe_similarity import model_components
from core.services.vibe_worker import queue_mood_analysis

ACCEPT = SongDecision.Outcome.ACCEPT
REVIEW = SongDecision.Outcome.REVIEW
REJECT = SongDecision.Outcome.REJECT
WEIGHTS = {'tempo': .3, 'energy': .4, 'mood': .3, 'similarity': .2}


@dataclass(frozen=True)
class VibeDecision:
    outcome: str
    reasons: list[str]
    inputs: dict


def _distance(value, low, high):
    return max(0, low - value if low is not None else 0, value - high if high is not None else 0)


def _component(signal, low, high, tolerance, allow_alternatives=False):
    if signal is None or signal.value_num is None:
        return {'value': None, 'fit': None, 'confidence': 0, 'source': None}
    values = [signal.value_num]
    if allow_alternatives:
        values += [value for value in signal.alternatives if isinstance(value, (float, int))]
    value = min(values, key=lambda n: _distance(n, low, high))
    return {
        'value': signal.value_num, 'matched_value': value,
        'fit': max(0, 1 - _distance(value, low, high) / tolerance),
        'confidence': signal.confidence * (.85 if value != signal.value_num else 1),
        'source': signal.source,
    }


def _score(vibe, song, profile, family):
    components = {}
    for key, low, high, tolerance in (
        ('tempo', vibe.min_bpm, vibe.max_bpm, 8),
        ('energy', vibe.min_energy, vibe.max_energy, .15),
    ):
        if low is not None or high is not None:
            components[key] = _component(profile.get(key), low, high, tolerance, key == 'tempo' and vibe.half_time_counts)
    components.update(model_components(vibe, song, profile))
    if any(key in components and components[key]['fit'] is None for key in ('mood', 'similarity')):
        queue_mood_analysis(song)
    learned, model_version = learned_component(vibe, {
        'components': components, 'genre_family': family,
        'tempo': profile['tempo'].value_num if 'tempo' in profile else None,
        'energy': profile['energy'].value_num if 'energy' in profile else None,
    })
    if learned:
        components['learned'] = learned
    weights = {key: item.get('weight', WEIGHTS.get(key)) for key, item in components.items()}
    weight = sum(weights.values())
    covered = sum(weights[key] * item['confidence'] for key, item in components.items())
    fit = sum(weights[key] * item['confidence'] * (item['fit'] or 0) for key, item in components.items())
    return components, fit / covered if covered else None, covered / weight if weight else 1, model_version


FAMILY_PREFIX = 'family:'


def _needs_analysis(song, vibe, config, profile):
    min_bpm = vibe.min_bpm if vibe else config.min_bpm
    max_bpm = vibe.max_bpm if vibe else config.max_bpm
    needs_tempo = min_bpm is not None or max_bpm is not None
    needs_energy = vibe is not None and (vibe.min_energy is not None or vibe.max_energy is not None)
    return bool(song.preview_url and song.playback_provider == 'itunes'
                and ((needs_tempo and 'tempo' not in profile) or (needs_energy and 'energy' not in profile)))


def prepare_song(venue, song):
    """Analyse a song's preview before any venue lock is taken.

    Downloads take up to a few seconds; doing them here keeps other requests,
    staff actions and the player at the venue from waiting on them.
    """
    config = VenueConfig.objects.filter(venue=venue).first() or VenueConfig(venue=venue)
    vibe = VenueVibe.objects.filter(venue=venue).first()
    if _needs_analysis(song, vibe, config, resolve_profile(song)):
        ensure_analysis(song)


def evaluate_request(venue, song, *, vibe=None, analyze=True, preview=False):
    """Decide on a request. `analyze=False` never downloads (use under a venue lock);
    `preview=True` scores without the learning period, for Test a song and recommendations."""
    config = VenueConfig.objects.filter(venue=venue).first() or VenueConfig(venue=venue)
    vibe = vibe if vibe is not None else VenueVibe.objects.filter(venue=venue).first()
    profile = resolve_profile(song)
    genre = profile['genre'].value_text if 'genre' in profile else None
    family = genre_family(genre)
    explicit = bool(profile['explicit'].value_num) if 'explicit' in profile else None
    filters = venueGenreFilter.objects.filter(venue_id=venue).values_list('genre', 'is_allowed')
    # A rule written as "family:electronic" covers the whole family; any other rule
    # matches the catalog genre exactly, as rules always have.
    allowed, blocked = set(), set()
    for name, is_allowed in filters:
        (allowed if is_allowed else blocked).add(name.strip().casefold())
    song_genres = {genre.strip().casefold(), FAMILY_PREFIX + family} if genre else set()
    blacklisted = VenueSongBlacklist.objects.filter(venue_id=venue, song_id=song).exists()
    blacklisted = blacklisted or VenueReferenceSong.objects.filter(
        venue=venue, song=song, kind=VenueReferenceSong.Kind.NEVER,
    ).exists()
    unknown, rejected = [], []
    if blacklisted:
        rejected.append('song_blacklisted')
    if not config.allow_explicit:
        if explicit:
            rejected.append('explicit_content')
        elif explicit is None:
            unknown.append('explicit_unknown')
    if allowed or blocked:
        if not song_genres:
            unknown.append('genre_unknown')
        elif song_genres & blocked or (allowed and not song_genres & allowed):
            rejected.append('genre_not_allowed')

    min_bpm = vibe.min_bpm if vibe else config.min_bpm
    max_bpm = vibe.max_bpm if vibe else config.max_bpm
    needs_tempo = min_bpm is not None or max_bpm is not None
    if analyze and not rejected and _needs_analysis(song, vibe, config, profile):
        ensure_analysis(song)
        profile = resolve_profile(song)
    tempo = profile.get('tempo')
    bpm = tempo.value_num if tempo else None
    components, score, coverage, model_version = (
        _score(vibe, song, profile, family) if vibe and not rejected else ({}, None, 1, None)
    )
    inputs = {
        'allow_explicit': config.allow_explicit, 'min_bpm': min_bpm, 'max_bpm': max_bpm,
        'unknown_policy': config.unknown_policy, 'allowed_genres': sorted(allowed),
        'blocked_genres': sorted(blocked), 'blacklisted': blacklisted, 'genre': genre,
        'genre_family': family, 'bpm': bpm, 'is_explicit': explicit, 'components': components,
        'score': score, 'coverage': coverage, 'vibe_version': vibe.version if vibe else None,
        'model_version': model_version, 'analyzer_version': ANALYZER_VERSION,
        'energy': profile['energy'].value_num if 'energy' in profile else None,
        'signals': {key: {'source': item.source, 'confidence': item.confidence}
                    for key, item in profile.items()},
    }

    # Venues with legacy settings keep their existing BPM boundary until an
    # owner saves a Vibe profile. New profiles use confidence and tolerances.
    if vibe is None and needs_tempo:
        if bpm is None:
            unknown.append('bpm_unknown')
        elif _distance(bpm, min_bpm, max_bpm):
            rejected.append('bpm_out_of_range')
    if rejected:
        return VibeDecision(REJECT, rejected, inputs)
    progress = learning_progress(vibe) if vibe else None
    if not preview and not unknown and progress is not None and progress < REVIEW_COUNT:
        inputs['learning_sample'] = True
        return VibeDecision(REVIEW, ['vibe_learning_period'], inputs)
    if components:
        accept_at, reject_below, min_coverage = vibe.thresholds
        if score is None or coverage < min_coverage:
            missing_reasons = {'tempo': 'bpm_unknown', 'energy': 'energy_unknown'}
            unknown.extend(missing_reasons[key] for key, item in components.items()
                           if key in missing_reasons and item['confidence'] == 0)
            if not unknown:
                unknown.append('vibe_low_coverage')
    if unknown:
        inputs['unknown_policy_applied'] = True
        policy = config.unknown_policy
        return VibeDecision(policy if policy in SongDecision.Outcome.values else REVIEW, unknown, inputs)
    if score is None or score >= accept_at:
        return VibeDecision(ACCEPT, [], inputs)
    if score < reject_below:
        weakest = min((key for key in components if components[key]['confidence']),
                      key=lambda key: components[key]['fit'])
        reason = f'{weakest}_mismatch'
        if weakest == 'energy':
            reason = ('energy_above_range' if vibe.max_energy is not None
                      and components['energy']['value'] > vibe.max_energy else 'energy_below_range')
        inputs['score_decline'] = True
        return VibeDecision(REJECT, [reason], inputs)
    return VibeDecision(REVIEW, ['vibe_borderline'], inputs)


def record_decision(venue, song, decision, song_request=None):
    return SongDecision.objects.create(
        venue=venue, song=song, request=song_request,
        outcome=decision.outcome, reasons=decision.reasons, inputs=decision.inputs,
    )



def spot_check(venue, song, decision, seed):
    vibe = VenueVibe.objects.filter(venue=venue).first()
    if not vibe or vibe.learning_mode == 'off' or decision.inputs.get('unknown_policy_applied'):
        return decision
    key = f'{venue.pk}:{song.pk}:{seed}'
    if int.from_bytes(sha256(key.encode()).digest()[:4]) % 20 == 0:
        return VibeDecision(REVIEW, ['vibe_spot_check'], decision.inputs)
    return decision
