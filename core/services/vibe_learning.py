"""Train venue models and suggest bounded tuning changes from observed actions."""
from collections import defaultdict
from datetime import timedelta
from math import exp, sqrt
from statistics import median

from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from core.models import VenueVibe, VenueVibeAdjustment, VenueVibeModel, VibeFeedback
from core.services.genres import FAMILIES
from core.services.venue import lock_venue

COMPONENTS = ('tempo', 'energy', 'mood', 'similarity')
WEEK = timedelta(days=7)


def _observations(inputs):
    components = inputs.get('components', {})
    tempo = components.get('tempo', {}).get('value', inputs.get('bpm', inputs.get('tempo')))
    energy = components.get('energy', {}).get('value', inputs.get('energy'))
    return {'tempo': tempo / 250 if tempo is not None else None, 'energy': energy}


def _decayed_weight(row, now):
    return row.weight * 2 ** (-(now - row.created_at).total_seconds() / (30 * 86400))


def _centroids(rows, now):
    grouped = {1: defaultdict(list), -1: defaultdict(list)}
    for row in rows:
        weight = _decayed_weight(row, now)
        for key, value in _observations(row.inputs).items():
            if value is not None:
                grouped[row.label][key].append((value, weight))
    return {
        str(label): {key: sum(value * weight for value, weight in data) / sum(weight for _, weight in data)
                     for key, data in by_key.items() if sum(weight for _, weight in data) > 0}
        for label, by_key in grouped.items()
    }


def _vector(inputs):
    parts = inputs.get('components', {})
    fit = [parts.get(name, {}).get('fit') for name in COMPONENTS]
    return ([value if value is not None else .5 for value in fit]
            + [int(value is not None) for value in fit]
            + [int(inputs.get('genre_family') == name) for name in FAMILIES])


def _predict_logistic(params, inputs):
    x = _vector(inputs)
    value = params['intercept'] + sum(weight * number for weight, number in zip(params['coef'], x))
    return 1 / (1 + exp(-max(-50, min(50, value))))


def _fit_logistic(rows, now):
    from sklearn.linear_model import LogisticRegression

    if {row.label for row in rows} != {-1, 1}:
        return None
    model = LogisticRegression(C=.5)
    model.fit([_vector(row.inputs) for row in rows], [row.label for row in rows],
              sample_weight=[_decayed_weight(row, now) for row in rows])
    return {'coef': model.coef_[0].tolist(), 'intercept': float(model.intercept_[0])}


def _predict(kind, params, inputs):
    if kind == 'logistic':
        return .8 * _predict_logistic(params['local'], inputs) + .2 * _predict_logistic(params['prior'], inputs)
    observed = _observations(inputs)
    positive, negative = params['1'], params['-1']
    keys = [key for key, value in observed.items() if value is not None and key in positive and key in negative]
    if not keys:
        return None

    def distance(center):
        return sqrt(sum((observed[key] - center[key]) ** 2 for key in keys) / len(keys))

    return .5 + .5 * (distance(negative) - distance(positive))


def _baseline(inputs):
    parts = [part for name, part in inputs.get('components', {}).items()
             if name != 'learned' and part['fit'] is not None]
    confidence = sum(part['confidence'] for part in parts)
    return sum(part['fit'] * part['confidence'] for part in parts) / confidence if confidence else .5


def _brier(rows, predict):
    return sum((predict(row.inputs) - (row.label == 1)) ** 2 for row in rows) / len(rows)


@transaction.atomic
def train_venue_model(venue):
    venue = lock_venue(venue)
    vibe = VenueVibe.objects.filter(venue=venue).first()
    if not vibe or vibe.learning_mode == 'off':
        return None
    rows = list(venue.vibe_feedback.order_by('created_at', 'pk'))
    if len(rows) < 30:
        return None
    now = timezone.now()
    current = venue.vibe_models.filter(active=True).first()
    kind, params, metrics = 'centroid', _centroids(rows, now), {}
    if not params['1'] or not params['-1']:
        return current
    if len(rows) >= 150:
        split = len(rows) * 4 // 5
        training, holdout = rows[:split], rows[split:]
        local = _fit_logistic(training, now)
        others = list(VibeFeedback.objects.exclude(venue=venue).filter(
            venue__vibe__learning_mode__in=('suggest', 'auto'), created_at__lt=holdout[0].created_at,
        ).order_by('created_at', 'pk'))
        prior = _fit_logistic(training + others, now) if local else None
        if local and prior and {row.label for row in holdout} == {-1, 1}:
            proposed = {'local': local, 'prior': prior}
            proposed_error = _brier(holdout, lambda data: _predict('logistic', proposed, data))
            # A prior logistic version may already have seen newer labels.
            if current and holdout[0].created_at <= current.created_at:
                holdout = [row for row in holdout if row.created_at > current.created_at]
                if len(holdout) < 30 or {row.label for row in holdout} != {-1, 1}:
                    return current
                local = _fit_logistic([row for row in rows if row.created_at < holdout[0].created_at], now)
                if not local:
                    return current
                proposed['local'] = local
                proposed_error = _brier(holdout, lambda data: _predict('logistic', proposed, data))

            def baseline(data):
                prediction = _predict(current.kind, current.params, data) if current else None
                return _baseline(data) if prediction is None else prediction

            baseline_error = _brier(holdout, baseline)
            if proposed_error < baseline_error:
                kind, params = 'logistic', proposed
                metrics = dict(brier=proposed_error, baseline_brier=baseline_error, holdout=len(holdout))
    if current and (current.kind == 'logistic' and kind == 'centroid'
                    or (current.kind == kind and current.params == params and current.label_count == len(rows))):
        return current
    version = (venue.vibe_models.aggregate(last=Max('version'))['last'] or 0) + 1
    venue.vibe_models.filter(active=True).update(active=False)
    return VenueVibeModel.objects.create(
        venue=venue, version=version, kind=kind, params=params, label_count=len(rows), metrics=metrics, active=True,
    )


def learned_component(vibe, inputs):
    if vibe.learning_mode == 'off':
        return None, None
    model = vibe.venue.vibe_models.filter(active=True).first()
    if not model:
        return None, None
    fit = _predict(model.kind, model.params, inputs)
    if fit is None:
        return None, model.version
    return {
        'value': fit, 'fit': fit, 'confidence': 1, 'source': model.kind,
        'weight': min(.4, model.label_count / 100),
    }, model.version


def suggestion_for(vibe):
    if not vibe.pk or vibe.learning_mode == 'off':
        return None
    feedback = vibe.venue.vibe_feedback
    if feedback.count() < 10:
        return None
    accept, reject, _ = vibe.thresholds
    candidates = feedback.filter(score_at_time__gte=max(0, accept - .10), score_at_time__lt=accept,
                                 source__in=('approved', 'rejected', 'removed'), vibe_version=vibe.version)
    approved = candidates.filter(source='approved').values('song_id').distinct().count()
    declined = candidates.exclude(source='approved').values('song_id').distinct().count()
    threshold = round(max(reject + .01, accept - .05), 8)
    if approved >= 8 and approved / (approved + declined) >= .8 and threshold < accept:
        return {
            'message': f'Staff approved {approved} of {approved + declined} distinct songs just below acceptance.',
            'action': f'Lower accept threshold to {threshold:g}',
            'changes': {'accept_threshold': threshold},
        }
    low, high = vibe.min_energy, vibe.max_energy
    if low is None or high is None or low >= high:
        return None
    supporting = feedback.filter(source='approved', vibe_version=vibe.version).order_by('-created_at', '-pk')
    energies = {}
    for row in supporting:
        value = _observations(row.inputs)['energy']
        if value is not None:
            energies.setdefault(row.song_id, value)
    for field, values, bound in (
        ('min_energy', [value for value in energies.values() if value < low], low),
        ('max_energy', [value for value in energies.values() if value > high], high),
    ):
        if len(values) < 8:
            continue
        direction = -1 if field == 'min_energy' else 1
        limit = bound + direction * (high - low) * .10
        target = max(limit, median(values)) if direction == -1 else min(limit, median(values))
        target = min(1, max(0, target))
        if target != bound:
            return {
                'message': f'Staff approved {len(values)} distinct songs outside this energy limit.',
                'action': f'Set {"minimum" if direction == -1 else "maximum"} energy to {target:.3g}',
                'changes': {field: target},
            }
    return None


def apply_suggestion(vibe, *, automatic=False):
    if automatic:
        if vibe.learning_mode != 'auto':
            return False
        if vibe.adjustments.filter(automatic=True, created_at__gte=timezone.now() - WEEK).exists():
            return False
    suggestion = suggestion_for(vibe)
    if suggestion is None:
        return False
    changes = suggestion['changes']
    before = {field: getattr(vibe, field) for field in changes}
    for field, value in changes.items():
        setattr(vibe, field, value)
    vibe.version += 1
    vibe.save(update_fields=[*changes, 'version'])
    VenueVibeAdjustment.objects.create(vibe=vibe, before=before, after=changes,
                                       automatic=automatic, version=vibe.version)
    return True


def undo_suggestion(vibe):
    change = vibe.adjustments.filter(version=vibe.version, undone_at__isnull=True).first()
    if change is None:
        return False
    for field, value in change.before.items():
        setattr(vibe, field, value)
    vibe.version += 1
    vibe.save(update_fields=[*change.before, 'version'])
    change.undone_at = timezone.now()
    change.save(update_fields=['undone_at'])
    return True
