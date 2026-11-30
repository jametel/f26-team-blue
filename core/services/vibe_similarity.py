"""Vibe components from optional CLAP embeddings and mood signals."""
from math import sqrt

from core.models import SongEmbedding
from core.services.audio_model import MODEL_SOURCE


def cosine(left, right):
    scale = sqrt(sum(x*x for x in left) * sum(y*y for y in right))
    if not scale:
        return 0
    return max(-1, min(1, sum(x*y for x, y in zip(left, right)) / scale))


def model_components(vibe, song, profile):
    from django.conf import settings

    if not settings.VIBE_MOOD_ENABLED:
        return {}
    components = {}
    if vibe.moods:
        pairs = [(profile[f'mood_{tag}'], weight) for tag, weight in vibe.moods.items()
                 if f'mood_{tag}' in profile and weight > 0]
        confidence = sum(item.confidence * weight for item, weight in pairs) / (sum(vibe.moods.values()) or 1)
        fit = cosine([item.value_num for item, _ in pairs], [weight for _, weight in pairs]) if pairs else None
        components['mood'] = dict(value=fit, fit=fit, confidence=confidence, source=MODEL_SOURCE)
    refs = dict(vibe.venue.vibe_references.values_list('song_id', 'kind'))
    if refs:
        vectors = dict(SongEmbedding.objects.filter(song_id__in={song.pk, *refs}, model=MODEL_SOURCE)
                       .values_list('song_id', 'vector'))
        target = vectors.get(song.pk)
        fit = None
        if target and any(key in vectors for key in refs):
            positive = max((max(0, cosine(target, vector)) for key, vector in vectors.items()
                            if refs.get(key) == 'reference'), default=0)
            negative = max((max(0, cosine(target, vector)) for key, vector in vectors.items()
                            if refs.get(key) == 'never'), default=0)
            fit = (.5 + .5 * (positive - negative)) if negative else positive
        components['similarity'] = dict(value=fit, fit=fit, confidence=.65 if fit is not None else 0, source=MODEL_SOURCE)
    return components
