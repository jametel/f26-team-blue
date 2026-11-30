"""Owner reference songs and the initial review period for a venue."""
from collections import defaultdict
from statistics import mean, median, quantiles

from core.services.audio_model import MOODS
from core.models import SongDecision, VenueReferenceSong
from core.services.song_signals import resolve_profile

REVIEW_COUNT = 20


def learning_progress(vibe):
    if not vibe.learning_started_at:
        return None
    count = SongDecision.objects.filter(
        venue=vibe.venue, created_at__gte=vibe.learning_started_at,
        inputs__learning_sample=True,
    ).count()
    return min(count, REVIEW_COUNT)


def suggest_ranges(venue):
    tempos, energies = [], []
    moods = defaultdict(list)
    references = VenueReferenceSong.objects.filter(venue=venue, kind='reference').select_related('song')
    for reference in references:
        profile = resolve_profile(reference.song)
        if 'tempo' in profile:
            tempos.append(profile['tempo'].value_num)
        if 'energy' in profile:
            energies.append(profile['energy'].value_num)
        for tag in MOODS:
            signal = profile.get(f'mood_{tag}')
            if signal and signal.value_num is not None:
                moods[tag].append(signal.value_num)
    ranges = {}
    if len(tempos) >= 3:
        low, _, high = quantiles(tempos, method='inclusive')
        ranges.update(min_bpm=int(max(30, low - 8)), max_bpm=round(min(250, high + 8)))
    if len(energies) >= 3:
        center = median(energies)
        ranges.update(min_energy=round(max(0, center - .15), 2), max_energy=round(min(1, center + .15), 2))
    mood_targets = {tag: round(mean(values), 2) for tag, values in moods.items() if len(values) >= 3}
    if mood_targets:
        ranges['moods'] = mood_targets
    return ranges
