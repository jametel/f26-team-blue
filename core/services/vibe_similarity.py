"""Vibe components from optional CLAP embeddings and mood signals."""
from math import sqrt

from core.models import SongEmbedding
from core.services.audio_model import MODEL_SOURCE


def cosine(left, right):
    scale = sqrt(sum(x*x for x in left) * sum(y*y for y in right))
    if not scale:
        return 0
    return max(-1, min(1, sum(x*y for x, y in zip(left, right)) / scale))


# CLAP cosine between two songs: about .3 for unrelated tracks, .6-.9 for the same
# artist or style. Map that band onto 0-1 so an unrelated song doesn't look half similar.
SIMILAR_FLOOR = .25
SIMILAR_CEILING = .75


def closeness(left, right):
    return max(0, min(1, (cosine(left, right) - SIMILAR_FLOOR) / (SIMILAR_CEILING - SIMILAR_FLOOR)))


def model_components(vibe, song, profile):
    from django.conf import settings

    if not settings.VIBE_MOOD_ENABLED:
        return {}
    components = {}
    if vibe.moods:
        pairs = [(profile[f'mood_{tag}'], weight) for tag, weight in vibe.moods.items()
                 if f'mood_{tag}' in profile and weight > 0]
        confidence = sum(item.confidence * weight for item, weight in pairs) / (sum(vibe.moods.values()) or 1)
        # How strongly the song carries the venue's moods, weighted by their importance.
        # (Cosine would ignore strength: a single mood would always score 1.)
        total = sum(weight for _, weight in pairs)
        fit = sum(item.value_num * weight for item, weight in pairs) / total if pairs else None
        components['mood'] = dict(value=fit, fit=fit, confidence=confidence, source=MODEL_SOURCE)
    refs = dict(vibe.venue.vibe_references.values_list('song_id', 'kind'))
    if refs:
        vectors = dict(SongEmbedding.objects.filter(song_id__in={song.pk, *refs}, model=MODEL_SOURCE)
                       .values_list('song_id', 'vector'))
        target = vectors.get(song.pk)
        fit = None
        if target:
            positives = [closeness(target, vector) for key, vector in vectors.items() if refs.get(key) == 'reference']
            negatives = [closeness(target, vector) for key, vector in vectors.items() if refs.get(key) == 'never']
            # Which kinds exist decides the formula, never the size of a similarity.
            if positives and negatives:
                fit = .5 + .5 * (max(positives) - max(negatives))
            elif positives:
                fit = max(positives)
            elif negatives:
                fit = 1 - max(negatives)
        components['similarity'] = dict(value=fit, fit=fit, confidence=.65 if fit is not None else 0, source=MODEL_SOURCE)
    return components
