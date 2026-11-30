from pathlib import Path
from time import monotonic

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from core.models import Song
from core.services.catalog import CatalogError, save_catalog_track
from core.services.itunes import ITunesAdapter
from core.services.audio_analysis import warm_up
from core.services.song_analysis import MAX_ATTEMPTS, ensure_analysis
from core.services.song_signals import ANALYZER_VERSION, resolve_profile


class Command(BaseCommand):
    help = 'Measure tempo and energy from saved iTunes previews; no audio is stored.'

    def add_arguments(self, parser):
        scope = parser.add_mutually_exclusive_group(required=True)
        scope.add_argument('--missing', action='store_true')
        scope.add_argument('--file', type=Path)
        scope.add_argument('--warm-up', action='store_true')
        parser.add_argument('--lookup', action='store_true', help='Refresh catalog details for listed IDs first.')

    def handle(self, *args, **options):
        try:
            warm_up()
        except Exception as exc:
            if options['warm_up']:
                self.stderr.write(f'Audio warm-up unavailable: {type(exc).__name__}')
                return
            raise CommandError(f'Audio warm-up failed: {type(exc).__name__}') from exc
        if options['warm_up']:
            return
        songs = Song.objects.filter(playback_provider=Song.PlaybackProvider.ITUNES)
        missing = set()
        if options['lookup'] and not options['file']:
            raise CommandError('--lookup requires --file.')
        if options['file']:
            try:
                lines = options['file'].read_text(encoding='utf-8-sig').splitlines()
            except OSError as exc:
                raise CommandError(str(exc)) from exc
            ids = {line.strip() for line in lines if line.strip() and not line.startswith('#')}
            ids = {f'itunes:{value}' if value.isdecimal() else value for value in ids}
            if options['lookup']:
                track_ids = sorted(value[7:] for value in ids
                                   if value.startswith('itunes:') and value[7:].isascii() and value[7:].isdigit())
                for start in range(0, len(track_ids), 15):
                    try:
                        for track in ITunesAdapter().lookup(track_ids[start:start + 15]):
                            save_catalog_track(track)
                    except CatalogError as exc:
                        self.stderr.write(str(exc))
            songs = songs.filter(pk__in=ids)
            missing = ids - set(songs.values_list('pk', flat=True))
        else:
            songs = songs.exclude(
                Q(analysis__analyzer_version=ANALYZER_VERSION)
                & (Q(analysis__status='done') | Q(analysis__attempts__gte=MAX_ATTEMPTS))
            )
        outcomes = []
        for song in songs.order_by('pk').iterator():
            started = monotonic()
            job = ensure_analysis(song)
            profile = resolve_profile(song)
            values = ', '.join(f'{name}={profile[name].value_num:.2f}' for name in ('tempo', 'energy') if name in profile)
            status = job.status if job else 'busy'
            outcomes.append(status == 'done')
            detail = values or (job.last_error if job else '')
            self.stdout.write(f'{song.pk} {status} {detail} ({monotonic() - started:.2f}s)')
        for song_id in sorted(missing):
            self.stderr.write(f'{song_id} is not a saved iTunes song.')
        self.stdout.write(f'{sum(outcomes)} done; {len(outcomes) - sum(outcomes) + len(missing)} unavailable.')
