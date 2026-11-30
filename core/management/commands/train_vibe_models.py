from django.core.management.base import BaseCommand

from core.models import Venue, VenueVibe
from core.services.vibe_learning import apply_suggestion, train_venue_model

from django.db import transaction
from core.services.venue import lock_venue


class Command(BaseCommand):
    help = 'Fit opt-in venue models and apply eligible automatic adjustments.'

    def add_arguments(self, parser):
        parser.add_argument('--venue', help='Limit the update to this venue slug.')

    def handle(self, *args, **options):
        venues = Venue.objects.filter(vibe__learning_mode__in=('suggest', 'auto'))
        if options['venue']:
            venues = venues.filter(slug=options['venue'])
        for venue in venues.iterator():
            model = train_venue_model(venue)
            with transaction.atomic():
                venue = lock_venue(venue)
                changed = apply_suggestion(VenueVibe.objects.get(venue=venue), automatic=True)
            self.stdout.write(f'{venue.slug}: {model.kind if model else "no model"}; '
                              f'{"adjusted threshold" if changed else "threshold unchanged"}')
