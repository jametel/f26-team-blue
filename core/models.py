from uuid import uuid4

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.contrib.auth.models import User
from django.utils.text import slugify

class Song(models.Model):
    class PlaybackProvider(models.TextChoices):
        NONE = "", "No playable source"
        AUDIUS = "audius", "Audius"
        ITUNES = "itunes", "iTunes preview"

    # MusicBrainz recording ID, legacy numeric ID, or a provider-prefixed ID such as "audius:abc12".
    id = models.CharField(primary_key=True, max_length=36)
    title = models.CharField(max_length=255)
    artist = models.CharField(max_length=255)
    genre = models.CharField(max_length=100, blank=True, default="")
    BPM = models.IntegerField(null=True, blank=True)
    vibe_characteristics = models.CharField(max_length=255, blank=True, default="")
    recording_details = models.CharField(max_length=255, blank=True, default="")
    is_explicit = models.BooleanField(default=False)
    playback_provider = models.CharField(max_length=20, choices=PlaybackProvider.choices, blank=True, default="")
    playback_id = models.CharField(max_length=64, blank=True, default="")
    # Details from the provider's catalog, used for display and playback. Blank when unknown.
    preview_url = models.URLField(max_length=500, blank=True, default="")
    artwork_url = models.URLField(max_length=500, blank=True, default="")
    store_url = models.URLField(max_length=500, blank=True, default="")
    album = models.CharField(max_length=255, blank=True, default="")
    release_year = models.PositiveSmallIntegerField(null=True, blank=True)
    duration_ms = models.PositiveIntegerField(null=True, blank=True)
    # The catalog's own label, e.g. "explicit", "cleaned" or "notExplicit" for iTunes.
    explicitness = models.CharField(max_length=20, blank=True, default="")

    @property
    def duration_display(self):
        if not self.duration_ms:
            return ""
        seconds = round(self.duration_ms / 1000)
        return f"{seconds // 60}:{seconds % 60:02d}"

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(playback_provider="", playback_id="")
                | (~models.Q(playback_provider="") & ~models.Q(playback_id="")),
                name="song_playback_source_complete",
            ),
        ]

    def __str__(self):
        return f"{self.title} — {self.artist}"


class SongSignal(models.Model):
    song = models.ForeignKey(Song, on_delete=models.CASCADE, related_name='signals')
    name = models.CharField(max_length=40)
    value_num = models.FloatField(null=True, blank=True)
    value_text = models.CharField(max_length=255, blank=True)
    alternatives = models.JSONField(default=list, blank=True)
    confidence = models.FloatField(default=1, validators=[MinValueValidator(0), MaxValueValidator(1)])
    source = models.CharField(max_length=100)
    measured_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=('song', 'name', 'source'), name='unique_song_signal_source'),
            models.CheckConstraint(condition=models.Q(confidence__range=(0, 1)), name='valid_signal_confidence'),
        ]

    def __str__(self):
        return f'{self.song} · {self.name}'


class SongAnalysis(models.Model):
    class Status(models.TextChoices):
        PENDING = 'pending', 'Pending'
        DONE = 'done', 'Done'
        FAILED = 'failed', 'Failed'
        NO_PREVIEW = 'no_preview', 'No preview'

    song = models.OneToOneField(Song, on_delete=models.CASCADE, related_name='analysis')
    status = models.CharField(max_length=12, choices=Status, default=Status.PENDING)
    attempts = models.PositiveSmallIntegerField(default=0)
    last_error = models.CharField(max_length=200, blank=True)
    analyzer_version = models.CharField(max_length=60)
    analyzed_at = models.DateTimeField(null=True, blank=True)


class SongEmbedding(models.Model):
    song = models.ForeignKey(Song, on_delete=models.CASCADE)
    model = models.CharField(max_length=64)
    vector = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('song', 'model'), name='unique_song_embedding_model')]


class SongMoodJob(models.Model):
    song = models.ForeignKey(Song, on_delete=models.CASCADE)
    model = models.CharField(max_length=64)
    status = models.CharField(max_length=10, default='pending')
    attempts = models.PositiveSmallIntegerField(default=0)
    started_at = models.DateTimeField(null=True)
    last_error = models.CharField(max_length=100, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('song', 'model'), name='unique_song_mood_job')]
        indexes = [models.Index(fields=('model', 'status', 'id'), name='vibe_mood_jobs')]


class VenueVibe(models.Model):
    class Strictness(models.TextChoices):
        RELAXED = 'relaxed', 'Relaxed'
        BALANCED = 'balanced', 'Balanced'
        STRICT = 'strict', 'Strict'

    class Preset(models.TextChoices):
        CUSTOM = 'custom', 'Custom'
        CAFE = 'cafe', 'Cafe'
        LOUNGE = 'lounge', 'Lounge'
        BAR = 'bar', 'Bar'
        CLUB = 'club', 'Club'
        GYM = 'gym', 'Gym'

    venue = models.OneToOneField('Venue', on_delete=models.CASCADE, related_name='vibe')
    preset = models.CharField(max_length=12, choices=Preset, default=Preset.CUSTOM)
    min_bpm = models.PositiveIntegerField(null=True, blank=True, validators=[MinValueValidator(30), MaxValueValidator(250)])
    max_bpm = models.PositiveIntegerField(null=True, blank=True, validators=[MinValueValidator(30), MaxValueValidator(250)])
    min_energy = models.FloatField(null=True, blank=True, validators=[MinValueValidator(0), MaxValueValidator(1)])
    max_energy = models.FloatField(null=True, blank=True, validators=[MinValueValidator(0), MaxValueValidator(1)])
    half_time_counts = models.BooleanField(default=True)
    strictness = models.CharField(max_length=12, choices=Strictness, default=Strictness.BALANCED)
    accept_threshold = models.FloatField(null=True, blank=True, validators=[MinValueValidator(0), MaxValueValidator(1)])
    reject_threshold = models.FloatField(null=True, blank=True, validators=[MinValueValidator(0), MaxValueValidator(1)])
    min_coverage = models.FloatField(null=True, blank=True, validators=[MinValueValidator(0), MaxValueValidator(1)])
    version = models.PositiveIntegerField(default=1)
    moods = models.JSONField(default=dict, blank=True)
    learning_mode = models.CharField(max_length=10, choices=(
        ('off', 'Off'), ('suggest', 'Suggest'), ('auto', 'Automatic within limits'),
    ), default='suggest')
    learning_started_at = models.DateTimeField(null=True, blank=True)
    # Recommended songs kept waiting in the queue so music never stops (0 turns it off).
    autofill_count = models.PositiveSmallIntegerField(default=2, validators=[MaxValueValidator(3)])

    THRESHOLDS = {'relaxed': (.55, .25, .3), 'balanced': (.70, .40, .5), 'strict': (.80, .55, .6)}
    PRESETS = {
        'cafe': (65, 105, .15, .50, 'relaxed'),
        'lounge': (85, 120, .35, .70, 'balanced'),
        'bar': (90, 135, .45, .80, 'balanced'),
        'club': (110, 155, .65, 1, 'strict'),
        'gym': (110, 170, .60, 1, 'balanced'),
    }
    PRESET_MOODS = {
        'cafe': {'chill': .6, 'acoustic': .5},
        'lounge': {'chill': .6, 'romantic': .3, 'upbeat': .4},
        'bar': {'upbeat': .6, 'party': .5},
        'club': {'party': .8, 'upbeat': .6},
        'gym': {'upbeat': .7, 'aggressive': .4},
    }
    # Catalog searches that seed recommendations for a venue with few songs of its own.
    PRESET_SEARCHES = {
        'cafe': ('acoustic coffeehouse', 'indie folk', 'chill acoustic'),
        'lounge': ('lounge', 'smooth jazz', 'chill r&b'),
        'bar': ('pop hits', 'classic rock hits', 'party anthems'),
        'club': ('dance hits', 'house music', 'edm'),
        'gym': ('workout', 'hip hop workout', 'edm workout'),
        'custom': ('top hits', 'feel good hits'),
    }

    @classmethod
    def preset_values(cls, preset):
        min_bpm, max_bpm, min_energy, max_energy, strictness = cls.PRESETS[preset]
        return dict(min_bpm=min_bpm, max_bpm=max_bpm, min_energy=min_energy, max_energy=max_energy,
                    strictness=strictness, half_time_counts=True, moods=cls.PRESET_MOODS[preset])

    @property
    def thresholds(self):
        return tuple(
            custom if custom is not None else fallback
            for custom, fallback in zip(
                (self.accept_threshold, self.reject_threshold, self.min_coverage),
                self.THRESHOLDS[self.strictness],
            )
        )


class VenueReferenceSong(models.Model):
    class Kind(models.TextChoices):
        REFERENCE = 'reference', 'Reference'
        NEVER = 'never', 'Never play'

    venue = models.ForeignKey('Venue', on_delete=models.CASCADE, related_name='vibe_references')
    song = models.ForeignKey(Song, on_delete=models.CASCADE)
    kind = models.CharField(max_length=12, choices=Kind)
    added_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=('venue', 'song'), name='unique_venue_reference_song'),
        ]


class VibeFeedback(models.Model):
    class Source(models.TextChoices):
        APPROVED = 'approved', 'Staff approved'
        REJECTED = 'rejected', 'Staff rejected'
        PLAYED = 'played', 'Played through'
        REMOVED = 'removed', 'Removed from queue'
        REFERENCE = 'reference', 'Owner reference'
        NEVER = 'never', 'Owner never play'
        BLOCKED = 'blocked', 'Owner blocked song'

    REASONS = (
        ('energy', 'Wrong energy'), ('genre', 'Wrong genre'), ('explicit', 'Explicit'),
        ('repetition', 'Played too often'), ('other', 'Other'),
    )

    venue = models.ForeignKey('Venue', on_delete=models.CASCADE, related_name='vibe_feedback')
    song = models.ForeignKey(Song, on_delete=models.CASCADE)
    request = models.ForeignKey('SongRequest', on_delete=models.SET_NULL, null=True, blank=True)
    label = models.SmallIntegerField(choices=((-1, 'Negative'), (1, 'Positive')))
    weight = models.FloatField()
    source = models.CharField(max_length=16, choices=Source)
    reason = models.CharField(max_length=16, choices=REASONS, blank=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    score_at_time = models.FloatField(null=True)
    vibe_version = models.PositiveIntegerField(null=True)
    inputs = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=('venue', '-created_at'), name='vibe_feedback_by_date')]


class VenueVibeModel(models.Model):
    venue = models.ForeignKey('Venue', on_delete=models.CASCADE, related_name='vibe_models')
    version = models.PositiveIntegerField()
    kind = models.CharField(max_length=12, choices=(('centroid', 'Centroid'), ('logistic', 'Logistic')))
    params = models.JSONField()
    label_count = models.PositiveIntegerField()
    metrics = models.JSONField(default=dict)
    active = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=('venue', 'version'), name='unique_venue_vibe_model_version'),
            models.UniqueConstraint(fields=('venue',), condition=models.Q(active=True), name='one_active_vibe_model'),
        ]


class VenueVibeAdjustment(models.Model):
    vibe = models.ForeignKey(VenueVibe, on_delete=models.CASCADE, related_name='adjustments')
    before = models.JSONField()
    after = models.JSONField()
    automatic = models.BooleanField(default=False)
    version = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)
    undone_at = models.DateTimeField(null=True, blank=True)
class UserProfile(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, primary_key=True)
    created_at = models.DateTimeField(auto_now_add=True)
    
    def __str__(self):
        return f"{self.user}"

class Venue(models.Model):
    id = models.AutoField(primary_key=True)
    name = models.CharField(max_length=255)
    slug = models.SlugField(max_length=100, unique=True, blank=True)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
                              null=True, blank=True, related_name="owned_venues")
    staff = models.ManyToManyField(settings.AUTH_USER_MODEL, blank=True, related_name="staff_venues")
    qr_code = models.FileField(upload_to="qr_codes/", null=True, blank=True)
    requests_enabled = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = f"{slugify(self.name)[:80] or 'venue'}-{uuid4().hex[:8]}"
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class VenueConfig(models.Model):
    class UnknownPolicy(models.TextChoices):
        REVIEW = "REVIEW", "Staff review"
        ACCEPT = "ACCEPT", "Accept"
        REJECT = "REJECT", "Reject"

    venue = models.OneToOneField(Venue, on_delete=models.CASCADE, related_name="config")
    min_bpm = models.PositiveIntegerField(null=True, blank=True, validators=[MinValueValidator(1)])
    max_bpm = models.PositiveIntegerField(null=True, blank=True, validators=[MinValueValidator(1)])
    allow_explicit = models.BooleanField(default=False)
    unknown_policy = models.CharField(max_length=10, choices=UnknownPolicy.choices,
                                      default=UnknownPolicy.REVIEW)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(min_bpm__isnull=True) | models.Q(min_bpm__gte=1),
                name="venue_min_bpm_positive",
            ),
            models.CheckConstraint(
                condition=models.Q(max_bpm__isnull=True) | models.Q(max_bpm__gte=1),
                name="venue_max_bpm_positive",
            ),
            models.CheckConstraint(
                condition=models.Q(min_bpm__isnull=True) | models.Q(max_bpm__isnull=True)
                          | models.Q(min_bpm__lte=models.F("max_bpm")),
                name="venue_bpm_range_valid",
            ),
        ]

    def __str__(self):
        return f"Settings for {self.venue}"

class SongRequest(models.Model):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    PLAYED = "PLAYED"
    REMOVED = "REMOVED"
    id = models.AutoField(primary_key=True)
    user_id = models.ForeignKey(UserProfile, on_delete=models.SET_NULL, null=True, blank=True) # Set to null if the user is deleted, but keep the request for tracking.
    venue_id = models.ForeignKey(Venue, on_delete=models.PROTECT, null=True, blank=True) # Protect the venue from deletion if there are requests associated with it.
    song_id = models.ForeignKey(Song, on_delete=models.CASCADE) # The song being requested. If the song is deleted, the request is also deleted.
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
                                     null=True, blank=True, related_name="song_requests") # The user who made the request. If the user is deleted, the request is still kept for tracking.
    session_key = models.CharField(max_length=40, blank=True, db_index=True) # Allows anonymous user to make a request without being logged in. This is used to track requests made by the same session.
    legacy_unassigned = models.BooleanField(default=False) # Indicates if the request is from a legacy system and not assigned to a specific user.
    # Chosen by the Vibe Engine's recommendations rather than requested by a guest.
    auto_selected = models.BooleanField(default=False)
    status = models.CharField(max_length=20, choices=[
        ("PENDING", "Pending"),
        ("APPROVED", "Approved"),
        ("REJECTED", "Rejected"),
        ("PLAYED", "Played"),
        ("REMOVED", "Removed"),
    ], default="PENDING") # Status of the request.
    created_at = models.DateTimeField(auto_now_add=True) # Timestamp when the request was created.

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(venue_id__isnull=False) | models.Q(legacy_unassigned=True), # Ensures that only requests with a venue or marked as legacy unassigned can be created.
                name="request_has_venue_or_is_legacy",
            ),
        ]

    def __str__(self):
        return f"{self.user_id} — {self.song_id} — {self.status}" # String representation of the SongRequest object, showing the user, song, and status.


class SongDecision(models.Model):
    class Outcome(models.TextChoices):
        ACCEPT = 'ACCEPT', 'Accepted'
        REJECT = 'REJECT', 'Rejected'
        REVIEW = 'REVIEW', 'Staff review'

    venue = models.ForeignKey(Venue, on_delete=models.PROTECT, related_name='decisions')
    song = models.ForeignKey(Song, on_delete=models.PROTECT, related_name='decisions')
    request = models.ForeignKey(SongRequest, on_delete=models.SET_NULL, null=True, blank=True,
                                related_name='decisions')
    outcome = models.CharField(max_length=10, choices=Outcome.choices)
    reasons = models.JSONField(default=list)
    inputs = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    # Reason codes are stored for auditing; people see these descriptions.
    REASON_LABELS = {
        'song_blacklisted': 'Blocked by the venue',
        'explicit_content': "Explicit songs aren't allowed here",
        'explicit_unknown': 'Explicit content not verified',
        'genre_not_allowed': "Genre isn't allowed here",
        'genre_unknown': 'Genre not verified',
        'learned_mismatch': 'Similar requests have been rejected at this venue',
        'vibe_spot_check': 'Spot check for staff review',
        'mood_mismatch': 'Mood is outside this venue’s preferences',
        'similarity_mismatch': 'Sound differs from this venue’s reference songs',
        'energy_unknown': 'Energy not verified',
        'energy_above_range': "Energy is higher than this venue's range",
        'energy_below_range': "Energy is lower than this venue's range",
        'tempo_mismatch': "Tempo is outside this venue's preferred range",
        'vibe_learning_period': 'Staff are tuning this venue’s vibe',
        'vibe_borderline': "Song is close to this venue's vibe limits",
        'vibe_low_coverage': 'Not enough reliable audio details',
        'bpm_out_of_range': "Tempo (BPM) is outside the venue's range",
        'bpm_unknown': 'Tempo (BPM) not verified',
    }

    @property
    def reason_labels(self):
        codes = self.reasons if isinstance(self.reasons, list) else []
        return [self.REASON_LABELS.get(code, str(code).replace('_', ' ').capitalize()) for code in codes]

    def __str__(self):
        return f"{self.song.title}: {self.get_outcome_display()}"

class venueGenreFilter(models.Model):
    id = models.AutoField(primary_key=True)
    venue_id = models.ForeignKey(Venue, on_delete=models.CASCADE)
    genre = models.CharField(max_length=100)
    is_allowed = models.BooleanField(default=False)

    class Meta:
        unique_together = ('venue_id', 'genre')

    def __str__(self):
        return f"{self.venue_id} — {self.genre}"

class VenueSongBlacklist(models.Model):
    id = models.AutoField(primary_key=True)
    venue_id = models.ForeignKey(Venue, on_delete=models.CASCADE)
    song_id = models.ForeignKey(Song, on_delete=models.CASCADE)

    class Meta:
        unique_together = ('venue_id', 'song_id')

    def __str__(self):
        return f"{self.venue_id} — {self.song_id}"

class Queue(models.Model):
    id = models.AutoField(primary_key=True)
    venue_id = models.ForeignKey(Venue, on_delete=models.CASCADE) # On deletion of the venue, the queue entries are also deleted.
    song_request_id = models.ForeignKey(SongRequest, on_delete=models.CASCADE) # On deletion of the song request, the queue entry is also deleted.
    added_at = models.DateTimeField(auto_now_add=True)
    position = models.PositiveIntegerField()
    priority = models.SmallIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['venue_id', 'position'], name='unique_venue_queue_position'), # Ensures that each position in the queue is unique for a given venue
            models.UniqueConstraint(fields=['song_request_id'], name='unique_queued_request'), # Ensures that each song request can only be in the queue once
        ]

class Payments(models.Model):
    STATUS_CHOICES = [
        ("PENDING", "Pending"),
        ("COMPLETED", "Completed"),
        ("FAILED", "Failed"),
    ]
    id = models.AutoField(primary_key=True)
    user_id = models.ForeignKey(UserProfile, on_delete=models.CASCADE)
    song_request_id = models.ForeignKey(SongRequest, on_delete=models.CASCADE)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
 # checkout session associated with payment
    stripe_checkout_session_id = models.CharField(
        max_length=255, 
        unique=True, 
        null=True, 
        blank=True
    )
    # stripe transaction ID associated with payment
    stripe_payment_intent_id = models.CharField(
        max_length=255,
        unique=True,
        null=True,
        blank=True
    )

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="PENDING")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Payment#{self.pk} — {self.amount} — {self.status}"
    #to avoid an attribute error when trying to access 
    # the payment_id attribute

class Refunds(models.Model):
    REFUND_STATUS_CHOICES = [
        ("PENDING", "Pending"),
        ("COMPLETED", "Completed"),
        ("FAILED", "Failed"),
    ]
    id = models.AutoField(primary_key=True)
    payment_id = models.ForeignKey(Payments, on_delete=models.CASCADE)
    song_request_id = models.ForeignKey(SongRequest, on_delete=models.CASCADE)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    reason = models.CharField(max_length=255)
    status = models.CharField(max_length=20, choices=REFUND_STATUS_CHOICES, default="PENDING")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Refund#{self.pk} — {self.reason}"

class Overrides(models.Model):
    id = models.AutoField(primary_key=True)
    song_request_id = models.ForeignKey(SongRequest, on_delete=models.CASCADE)
    staff_user_id = models.ForeignKey(UserProfile, on_delete=models.CASCADE)
    reason = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.song_request_id} - {self.staff_user_id} - {self.reason}"
