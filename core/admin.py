from django.contrib import admin
from django import forms
from django.utils import timezone

from core.models import (
    Song, SongDecision, SongFeatures, SongRequest, UserProfile, Venue, VenueConfig, VenueSongBlacklist,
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
class VerifiedSongFeaturesForm(forms.ModelForm):
    evidence_source = forms.CharField(
        max_length=80, label='Evidence source',
        help_text='Describe the source you checked. Leave unknown values blank.',
    )
    confirm_verified = forms.BooleanField(
        label='I verified the supplied values against this source', required=True,
    )

    class Meta:
        model = SongFeatures
        fields = ('song', 'genre', 'bpm', 'mood', 'energy', 'is_explicit', 'confidence')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk and self.instance.source.startswith('manual-verified:'):
            self.fields['evidence_source'].initial = self.instance.source[len('manual-verified:'):]


@admin.register(SongFeatures)
class SongFeaturesAdmin(admin.ModelAdmin):
    form = VerifiedSongFeaturesForm
    fields = ('song', 'genre', 'bpm', 'mood', 'energy', 'is_explicit', 'confidence',
              'evidence_source', 'confirm_verified', 'source', 'refreshed_at')
    readonly_fields = ('source', 'refreshed_at')
    list_display = ('song', 'source', 'refreshed_at')

    def save_model(self, request, obj, form, change):
        obj.source = 'manual-verified:' + form.cleaned_data['evidence_source'].strip()
        obj.refreshed_at = timezone.now()
        super().save_model(request, obj, form, change)
admin.site.register(SongRequest)
admin.site.register(UserProfile)
