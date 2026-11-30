from django.contrib import admin
from django import forms
from django.utils import timezone

from core.models import (
    Song, SongDecision, SongSignal, SongRequest, UserProfile, Venue, VenueConfig, VenueSongBlacklist,
    venueGenreFilter,
)


class VenueConfigInline(admin.StackedInline):
    model = VenueConfig
    max_num = 1


class VenueGenreInline(admin.TabularInline):
    model = venueGenreFilter
    extra = 0


class VenueBlacklistInline(admin.TabularInline):
    model = VenueSongBlacklist
    extra = 0


@admin.register(Venue)
class VenueAdmin(admin.ModelAdmin):
    list_display = ("name", "slug", "owner", "requests_enabled")
    filter_horizontal = ("staff",)
    inlines = (VenueConfigInline, VenueGenreInline, VenueBlacklistInline)


@admin.register(SongDecision)
class SongDecisionAdmin(admin.ModelAdmin):
    readonly_fields = ('venue', 'song', 'request', 'outcome', 'reasons', 'inputs', 'created_at')

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

admin.site.register(Song)
class VerifiedSongSignalForm(forms.ModelForm):
    evidence_source = forms.CharField(
        max_length=80, label='Evidence source',
        help_text='Describe the source you checked. Leave unknown values blank.',
    )
    confirm_verified = forms.BooleanField(
        label='I verified the supplied values against this source', required=True,
    )

    class Meta:
        model = SongSignal
        fields = ('song', 'name', 'value_num', 'value_text', 'alternatives', 'confidence')

    def clean(self):
        data = super().clean()
        name, number, text = data.get('name'), data.get('value_num'), data.get('value_text')
        if name == 'explicit' and number not in (0, 1):
            raise forms.ValidationError('Use 0 for clean or 1 for explicit.')
        if name == 'tempo' and (number is None or not 30 <= number <= 250):
            raise forms.ValidationError('Enter a tempo from 30 to 250 BPM.')
        if name == 'energy' and (number is None or not 0 <= number <= 1):
            raise forms.ValidationError('Enter energy from 0 to 1.')
        if name == 'genre' and not text:
            raise forms.ValidationError('Enter the verified genre in the text field.')
        if not text and number is None:
            raise forms.ValidationError('Enter a verified value.')
        return data

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk and self.instance.source.startswith('manual-verified:'):
            self.fields['evidence_source'].initial = self.instance.source[len('manual-verified:'):]


@admin.register(SongSignal)
class SongSignalAdmin(admin.ModelAdmin):
    form = VerifiedSongSignalForm
    fields = ('song', 'name', 'value_num', 'value_text', 'alternatives', 'confidence',
              'evidence_source', 'confirm_verified', 'source', 'measured_at')
    readonly_fields = ('source', 'measured_at')
    list_display = ('song', 'source', 'measured_at')

    def save_model(self, request, obj, form, change):
        source = 'manual-verified:' + form.cleaned_data['evidence_source'].strip()
        # Verifying a catalog or audio value adds a manual row beside it instead of
        # converting the automatic row, and re-verifying with the same evidence
        # updates that manual row instead of breaking the one-row-per-source rule.
        existing = SongSignal.objects.filter(song=obj.song, name=obj.name, source=source).exclude(pk=obj.pk).first()
        if existing is not None:
            obj.pk, obj._state.adding = existing.pk, False
        elif change and not obj.source.startswith('manual-verified:'):
            obj.pk, obj._state.adding = None, True
        obj.source = source
        obj.measured_at = timezone.now()
        super().save_model(request, obj, form, change)
admin.site.register(SongRequest)
admin.site.register(UserProfile)
