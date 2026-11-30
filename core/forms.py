from django import forms

from core.models import VenueConfig, VenueVibe
from core.services.audio_model import MOODS


class VenueConfigForm(forms.ModelForm):
    """The music rules a venue owner can edit from the dashboard."""

    class Meta:
        model = VenueConfig
        fields = ('min_bpm', 'max_bpm', 'allow_explicit', 'unknown_policy')
        labels = {
            'min_bpm': 'Minimum BPM',
            'max_bpm': 'Maximum BPM',
            'allow_explicit': 'Allow explicit songs',
            'unknown_policy': 'When song details are unknown',
        }

    def clean(self):
        data = super().clean()
        low, high = data.get('min_bpm'), data.get('max_bpm')
        if low is not None and high is not None and low > high:
            raise forms.ValidationError('Minimum BPM cannot be higher than maximum BPM.')
        return data



class VenueVibeForm(forms.ModelForm):
    moods = forms.MultipleChoiceField(
        choices=[(tag, tag.title()) for tag in MOODS], required=False, widget=forms.CheckboxSelectMultiple,
        help_text='Used when the optional mood worker is enabled.',
    )

    mood_weights = forms.JSONField(required=False, widget=forms.HiddenInput)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial['mood_weights'] = self.initial.get('moods', {})
        self.fields['autofill_count'].required = False

    def clean_mood_weights(self):
        weights = self.cleaned_data['mood_weights'] or {}
        if not isinstance(weights, dict) or any(
            key not in MOODS or type(value) not in (int, float) or not 0 < value <= 1
            for key, value in weights.items()
        ):
            raise forms.ValidationError('Invalid mood weights.')
        return weights

    def preset_data(self):
        """Preset values for the dashboard script that fills the form when a preset is picked."""
        return {name: VenueVibe.preset_values(name) for name in VenueVibe.PRESETS}

    learning_mode = forms.ChoiceField(choices=VenueVibe._meta.get_field('learning_mode').choices, required=False)

    class Meta:
        model = VenueVibe
        fields = ('preset', 'min_bpm', 'max_bpm', 'half_time_counts', 'min_energy', 'max_energy',
                  'strictness', 'accept_threshold', 'reject_threshold', 'min_coverage', 'mood_weights', 'moods', 'learning_mode',
                  'autofill_count')
        labels = {
            'min_bpm': 'Minimum tempo (BPM)', 'max_bpm': 'Maximum tempo (BPM)',
            'min_energy': 'Minimum energy', 'max_energy': 'Maximum energy',
            'half_time_counts': 'Try half and double tempo',
            'accept_threshold': 'Accept at or above', 'reject_threshold': 'Decline below',
            'min_coverage': 'Minimum coverage',
            'autofill_count': 'Recommended songs to keep queued (0-3)',
        }

    def clean(self):
        data = super().clean()
        for minimum, maximum, label in (('min_bpm', 'max_bpm', 'tempo'), ('min_energy', 'max_energy', 'energy')):
            low, high = data.get(minimum), data.get(maximum)
            if low is not None and high is not None and low > high:
                self.add_error(maximum, f'Maximum {label} must be at least the minimum.')
        if 'moods' in data:
            weights = data.get('mood_weights', {})
            data['moods'] = {tag: weights.get(tag, self.instance.moods.get(tag, 1)) for tag in data['moods']}
        if not data.get('learning_mode'):
            data['learning_mode'] = self.instance.learning_mode
        if data.get('autofill_count') is None:
            data['autofill_count'] = self.instance.autofill_count
        defaults = VenueVibe.THRESHOLDS.get(data.get('strictness'), VenueVibe.THRESHOLDS['balanced'])
        accept, reject = data.get('accept_threshold'), data.get('reject_threshold')
        if (defaults[1] if reject is None else reject) >= (defaults[0] if accept is None else accept):
            self.add_error('reject_threshold', 'Decline threshold must be below the accept threshold.')
        return data
