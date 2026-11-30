from django import forms

from core.models import VenueConfig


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
