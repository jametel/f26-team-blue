from django.core.management.base import BaseCommand

from core.models import Venue
from core.services.vibe_recommendations import fill_queue, prefetch


class Command(BaseCommand):
    help = 'Find and analyse songs suited to each venue\'s vibe, then top up recommended songs in its queue.'

    def add_arguments(self, parser):
        parser.add_argument('--venue', help='Limit to this venue slug.')

    def handle(self, *args, **options):
        venues = Venue.objects.filter(vibe__autofill_count__gt=0)
        if options['venue']:
            venues = venues.filter(slug=options['venue'])
        for venue in venues.iterator():
            analysed = prefetch(venue)
            added = fill_queue(venue)
            self.stdout.write(f'{venue.slug}: {analysed} songs analysed; queued {", ".join(s.title for s in added) or "nothing"}')
