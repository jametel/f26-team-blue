from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from tempfile import NamedTemporaryFile
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from datetime import timedelta
from django.urls import reverse
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, Lock
from unittest import skipUnless
from unittest.mock import patch
from io import BytesIO
from urllib.parse import urlsplit
import requests
from PIL import Image

try:
    import zxingcpp
except ImportError:
    zxingcpp = None

from core import roles
from core.models import (Queue, Song, SongDecision, SongSignal, SongRequest, Venue, VenueConfig, VenueVibe,
                         VenueSongBlacklist, venueGenreFilter)
from core.services.queue import move_queue_entry, set_queue_priority, update_request_status
from core.services.audius import AudiusClient, AudiusError
from core.services.itunes import ITunesClient, ITunesError
from django.core.cache import cache
from core.services.musicbrainz import MusicBrainzClient, MusicBrainzError
from core.services.song_signals import ANALYZER_VERSION, resolve_profile, write_signal
from core.services.vibe_engine import evaluate_request
from core.services.venue import lock_venue

User = get_user_model()
PASSWORD = "pw-12345"


def make_user(username, role=None):
    user = User.objects.create_user(username=username, password=PASSWORD)
    if role:
        roles.set_role(user, role)
    return user


def choose_venue(client, venue):
    session = client.session
    session['venue_slug'] = venue.slug
    session.save()


# Song search calls external catalogs. This patches the shared requests.get so every provider
# gets an empty result; tests that need catalog data patch the call or the search method again.
_offline_audius_http = patch('core.services.audius.requests.get')
# Most search tests below were written for MusicBrainz and Audius results. iTunes tests opt in
# with override_settings(SEARCH_PROVIDERS=['itunes']), the app's default.
_legacy_search_providers = override_settings(SEARCH_PROVIDERS=['audius', 'musicbrainz'])


def setUpModule():
    _offline_audius_http.start().return_value.json.return_value = {'data': [], 'results': []}
    _legacy_search_providers.enable()


def tearDownModule():
    _legacy_search_providers.disable()
    _offline_audius_http.stop()


class RoleGroupTests(TestCase):
    def test_groups_exist_after_migrations(self):
        names = set(Group.objects.filter(name__in=roles.ROLES).values_list("name", flat=True))
        self.assertEqual(names, set(roles.ROLES))

    def test_get_role_picks_highest(self):
        user = make_user("both", roles.STAFF)
        user.groups.add(Group.objects.get(name=roles.OWNER))
        self.assertEqual(roles.get_role(user), roles.OWNER)

    def test_superuser_is_owner(self):
        admin = User.objects.create_superuser("root", password=PASSWORD)
        self.assertEqual(roles.get_role(admin), roles.OWNER)


class AuthTests(TestCase):
    def test_register_creates_customer_and_logs_in(self):
        resp = self.client.post(reverse("register"), {
            "username": "newbie",
            "password1": "a-Strong-pass-77",
            "password2": "a-Strong-pass-77",
        })
        self.assertRedirects(resp, reverse("dashboard"), fetch_redirect_response=False)
        user = User.objects.get(username="newbie")
        self.assertEqual(roles.get_role(user), roles.CUSTOMER)
        self.assertEqual(int(self.client.session["_auth_user_id"]), user.pk)

    def test_login_redirects_to_role_dashboard(self):
        venue = Venue.objects.create(name='Login venue')
        cases = {
            roles.CUSTOMER: "customer_dashboard",
            roles.STAFF: "staff_dashboard",
            roles.OWNER: "staff_dashboard",
        }
        for role, target in cases.items():
            with self.subTest(role=role):
                user = make_user(f"u_{role}", role)
                if role == roles.OWNER:
                    venue.owner = user
                    venue.save()
                elif role == roles.STAFF:
                    venue.staff.add(user)
                choose_venue(self.client, venue)
                resp = self.client.post(
                    reverse("login"),
                    {"username": f"u_{role}", "password": PASSWORD},
                    follow=True,
                )
                self.assertEqual(resp.redirect_chain[-1][0], reverse(target))
                self.assertEqual(resp.status_code, 200)
                self.client.logout()

    def test_login_honours_next(self):
        make_user("nexty", roles.STAFF)
        resp = self.client.post(
            reverse("login") + "?next=" + reverse("song_search"),
            {"username": "nexty", "password": PASSWORD},
        )
        self.assertRedirects(resp, reverse("song_search"), fetch_redirect_response=False)

    def test_logout(self):
        make_user("bye", roles.CUSTOMER)
        self.client.login(username="bye", password=PASSWORD)
        self.client.post(reverse("logout"))
        self.assertNotIn("_auth_user_id", self.client.session)


class AccessControlTests(TestCase):
    def test_anonymous_redirected_to_login(self):
        for name in ("staff_dashboard", "owner_dashboard"):
            resp = self.client.get(reverse(name))
            self.assertEqual(resp.status_code, 302, name)
            self.assertIn(reverse("login"), resp["Location"])

    def test_role_matrix(self):
        venue = Venue.objects.create(name='Role venue')
        allowed = {
            roles.CUSTOMER: {"customer_dashboard"},
            roles.STAFF: {"customer_dashboard", "staff_dashboard"},
            roles.OWNER: {"customer_dashboard", "staff_dashboard", "owner_dashboard"},
        }
        pages = ["customer_dashboard", "staff_dashboard", "owner_dashboard"]
        for role, ok in allowed.items():
            self.client.logout()
            user = make_user(f"m_{role}", role)
            if role == roles.OWNER:
                venue.owner = user
                venue.save()
            elif role == roles.STAFF:
                venue.staff.add(user)
            self.client.login(username=f"m_{role}", password=PASSWORD)
            choose_venue(self.client, venue)
            for page in pages:
                with self.subTest(role=role, page=page):
                    status = self.client.get(reverse(page)).status_code
                    # The old owner link redirects owners to the combined venue dashboard.
                    success = 302 if page == "owner_dashboard" else 200
                    self.assertEqual(status, success if page in ok else 403)

    def test_user_without_role_cannot_use_staff_pages(self):
        make_user("norole")
        self.client.login(username="norole", password=PASSWORD)
        self.assertEqual(self.client.get(reverse("staff_dashboard")).status_code, 403)

    def test_menu_shows_only_permitted_links(self):
        make_user("menu_c", roles.CUSTOMER)
        self.client.login(username="menu_c", password=PASSWORD)
        choose_venue(self.client, Venue.objects.create(name='Menu venue'))
        html = self.client.get(reverse("customer_dashboard")).content.decode()
        self.assertIn("My Requests", html)
        self.assertNotIn(reverse("staff_dashboard"), html)
        self.assertNotIn(reverse("owner_dashboard"), html)


class NavigationTests(TestCase):
    def test_home_lists_venues_and_guest_can_open_requests(self):
        venue = Venue.objects.create(name='Navigation venue')
        home = self.client.get(reverse('home'))
        self.assertContains(home, reverse('select_venue', args=[venue.slug]))
        self.assertContains(home, 'An account is optional')
        self.client.get(reverse('select_venue', args=[venue.slug]))
        search = self.client.get(reverse('venue_song_search', args=[venue.slug]))
        self.assertContains(search, reverse('venue_customer_dashboard', args=[venue.slug]))
        self.assertEqual(self.client.get(reverse('venue_customer_dashboard', args=[venue.slug])).status_code, 200)

    def test_account_button_routes_users_to_their_dashboard(self):
        owner = make_user('nav_owner', roles.OWNER)
        staff = make_user('nav_staff', roles.STAFF)
        customer = make_user('nav_customer', roles.CUSTOMER)
        venue = Venue.objects.create(name='Team venue', owner=owner)
        venue.staff.add(staff)
        for user, target in ((owner, 'staff_dashboard'), (staff, 'staff_dashboard'),
                             (customer, 'customer_dashboard')):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                choose_venue(self.client, venue)
                home = self.client.get(reverse('home'))
                self.assertContains(home, f'href="{reverse("dashboard")}"')
                self.assertContains(home, f'Logged in as {user.username}')
                self.assertRedirects(self.client.get(reverse('dashboard')), reverse(target))
                self.client.logout()

    def test_admin_link_and_no_venue_prompt(self):
        admin = User.objects.create_superuser('nav_admin', password=PASSWORD)
        self.client.force_login(admin)
        home = self.client.get(reverse('home'))
        self.assertContains(home, reverse('admin:index'))
        self.assertContains(home, reverse('admin:core_venue_add'))
        response = self.client.get(reverse('dashboard'), follow=True)
        self.assertContains(response, 'Choose a venue')
        self.assertContains(response, 'Your account')
        self.assertContains(response, reverse('admin:core_venue_add'))
        venue = Venue.objects.create(name='Admin venue', owner=admin)
        response = self.client.get(reverse('venue_owner_dashboard', args=[venue.slug]), follow=True)
        self.assertContains(response, reverse('admin:core_venue_change', args=[venue.pk]))

    def test_account_venue_picker_opens_the_correct_dashboard(self):
        owner = make_user('picker_owner', roles.OWNER)
        venue = Venue.objects.create(name='Owner venue', owner=owner)
        other = Venue.objects.create(name='Other venue')
        self.client.force_login(owner)
        page = self.client.get(reverse('dashboard'))
        self.assertContains(page, reverse('select_dashboard_venue', args=[venue.slug]))
        self.assertNotContains(page, reverse('select_dashboard_venue', args=[other.slug]))
        self.assertEqual(self.client.get(reverse('select_dashboard_venue', args=[other.slug])).status_code, 403)
        response = self.client.get(reverse('select_dashboard_venue', args=[venue.slug]), follow=True)
        self.assertContains(response, 'Owner view')

    def test_customer_can_choose_venue_from_account_page(self):
        customer = make_user('picker_customer', roles.CUSTOMER)
        venue = Venue.objects.create(name='Customer venue')
        self.client.force_login(customer)
        response = self.client.get(reverse('select_dashboard_venue', args=[venue.slug]), follow=True)
        self.assertContains(response, 'My Song Requests')

    def test_staff_account_with_unmanaged_venue_is_sent_to_venue_picker(self):
        staff = make_user('other_nav_staff', roles.STAFF)
        self.client.force_login(staff)
        choose_venue(self.client, Venue.objects.create(name='Unmanaged venue'))
        response = self.client.get(reverse('dashboard'), follow=True)
        self.assertContains(response, 'Choose a venue you manage')
        self.assertNotContains(response, 'Venue Dashboard')


@override_settings(PUBLIC_BASE_URL='https://music.example.test')
class VenueQRTests(TestCase):
    def setUp(self):
        self.owner = make_user('qr_owner', roles.OWNER)
        self.staff = make_user('qr_staff', roles.STAFF)
        self.other = make_user('qr_other', roles.STAFF)
        self.venue = Venue.objects.create(name='QR Venue', owner=self.owner)
        self.venue.staff.add(self.staff)

    def test_venue_managers_can_view_and_download_their_qr_code(self):
        for user in (self.owner, self.staff):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                page = self.client.get(reverse('venue_qr', args=[self.venue.slug]))
                self.assertContains(page, f'https://music.example.test/venues/{self.venue.slug}/')
                image = self.client.get(reverse('venue_qr_image', args=[self.venue.slug]), {'download': '1'})
                self.assertEqual(image['Content-Type'], 'image/png')
                self.assertIn('attachment;', image['Content-Disposition'])

    @skipUnless(zxingcpp is not None, 'Install requirements-test.txt to decode QR codes')
    def test_generated_image_scans_to_the_correct_public_venue(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse('venue_qr_image', args=[self.venue.slug]))
        result = zxingcpp.read_barcode(Image.open(BytesIO(response.content)))
        self.assertIsNotNone(result)
        self.assertEqual(result.text, f'https://music.example.test/venues/{self.venue.slug}/')
        guest = self.client_class()
        entry = guest.get(reverse('select_venue', args=[self.venue.slug]), follow=True)
        self.assertEqual(entry.status_code, 200)
        self.assertContains(entry, self.venue.name)

    def test_other_users_cannot_access_qr_management(self):
        url = reverse('venue_qr', args=[self.venue.slug])
        image_url = reverse('venue_qr_image', args=[self.venue.slug])
        self.assertEqual(self.client.get(url).status_code, 302)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.get(image_url).status_code, 403)

    def test_invalid_public_origin_is_reported_without_using_the_request_host(self):
        self.client.force_login(self.owner)
        for origin in ('', 'https://user:password@example.test', 'https://example.test/path', 'javascript:bad'):
            with self.subTest(origin=origin), self.settings(PUBLIC_BASE_URL=origin):
                page = self.client.get(reverse('venue_qr', args=[self.venue.slug]))
                self.assertContains(page, 'Set PUBLIC_BASE_URL')
                self.assertEqual(self.client.get(reverse('venue_qr_image', args=[self.venue.slug])).status_code, 503)


class RequestAvailabilityTests(TestCase):
    def setUp(self):
        self.owner = make_user('availability_owner', roles.OWNER)
        self.staff = make_user('availability_staff', roles.STAFF)
        self.other = make_user('availability_other', roles.STAFF)
        self.venue = Venue.objects.create(name='Availability venue', owner=self.owner)
        self.venue.staff.add(self.staff)
        self.song = Song.objects.create(title='Available song', artist='Artist', id='available-song')
        self.url = reverse('venue_request_availability', args=[self.venue.slug])
        self.request_url = reverse('venue_request_song', args=[self.venue.slug, self.song.pk])

    def test_owner_and_assigned_staff_can_change_availability(self):
        for user in (self.owner, self.staff):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                self.assertEqual(self.client.post(self.url, {'enabled': 'false'}).status_code, 302)
                self.venue.refresh_from_db()
                self.assertFalse(self.venue.requests_enabled)
                self.client.post(self.url, {'enabled': 'true'})
                self.venue.refresh_from_db()
                self.assertTrue(self.venue.requests_enabled)

    def test_other_users_cannot_change_availability(self):
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(self.url, {'enabled': 'false'}).status_code, 403)
        self.venue.refresh_from_db()
        self.assertTrue(self.venue.requests_enabled)

    def test_disabled_venue_rejects_direct_post_and_preserves_existing_data(self):
        existing = SongRequest.objects.create(venue_id=self.venue, song_id=self.song, status=SongRequest.APPROVED)
        entry = Queue.objects.create(venue_id=self.venue, song_request_id=existing, position=1)
        self.venue.requests_enabled = False
        self.venue.save(update_fields=['requests_enabled'])
        page = self.client.get(reverse('venue_song_search', args=[self.venue.slug]))
        self.assertContains(page, 'Song requests are currently unavailable')
        response = self.client.post(self.request_url, follow=True)
        self.assertContains(response, 'Song requests are currently unavailable')
        self.assertEqual(list(SongRequest.objects.values_list('pk', flat=True)), [existing.pk])
        self.assertFalse(SongDecision.objects.exists())
        self.assertEqual(list(Queue.objects.values_list('pk', flat=True)), [entry.pk])

    def test_new_venue_accepts_requests_by_default_without_config(self):
        self.assertTrue(self.venue.requests_enabled)
        self.client.post(self.request_url)
        self.assertTrue(SongRequest.objects.filter(venue_id=self.venue).exists())

    def test_invalid_availability_is_rejected(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.post(self.url, {'enabled': 'invalid'}).status_code, 400)
        self.venue.refresh_from_db()
        self.assertTrue(self.venue.requests_enabled)


class RequestFlowTests(TestCase):
    def setUp(self):
        self.song = Song.objects.create(title="Song A", artist="Artist", id="mb-1")
        self.customer = make_user("cust", roles.CUSTOMER)
        self.staff = make_user("staffer", roles.STAFF)
        self.venue = Venue.objects.create(name='Request venue')
        self.venue.staff.add(self.staff)
        choose_venue(self.client, self.venue)

    def test_guest_can_request_without_login(self):
        url = reverse("request_song", args=[self.song.id])
        resp = self.client.post(url)
        self.assertRedirects(resp, reverse("venue_customer_dashboard", args=[self.venue.slug]), fetch_redirect_response=False)
        req = SongRequest.objects.get()
        self.assertIsNone(req.requested_by)
        self.assertTrue(req.session_key)
        self.assertContains(self.client.get(reverse("customer_dashboard")), "Song A")

    def test_duplicate_pending_is_ignored(self):
        url = reverse("request_song", args=[self.song.id])
        self.client.post(url)
        self.client.post(url)
        self.assertEqual(SongRequest.objects.count(), 1)

    def test_pending_cap_per_session(self):
        from core.views import MAX_PENDING_PER_PATRON

        for i in range(MAX_PENDING_PER_PATRON + 2):
            song = Song.objects.create(title=f"S{i}", artist="A", id=f"id-{i}")
            self.client.post(reverse("request_song", args=[song.id]))
        self.assertEqual(SongRequest.objects.count(), MAX_PENDING_PER_PATRON)

    def test_sessions_do_not_see_each_others_requests(self):
        self.client.post(reverse("request_song", args=[self.song.id]))
        other = self.client_class()
        self.assertNotContains(other.get(reverse("venue_customer_dashboard", args=[self.venue.slug])), "Song A")

    def test_get_not_allowed(self):
        resp = self.client.get(reverse("request_song", args=[self.song.id]))
        self.assertEqual(resp.status_code, 405)

    def test_logged_in_request_records_user(self):
        self.client.login(username="cust", password=PASSWORD)
        self.client.post(reverse("request_song", args=[self.song.id]))
        self.assertEqual(SongRequest.objects.get().requested_by, self.customer)

    def test_staff_can_update_status_customer_cannot(self):
        req = SongRequest.objects.create(song_id=self.song, venue_id=self.venue, requested_by=self.customer)
        url = reverse("update_request", args=[req.id])

        self.client.login(username="cust", password=PASSWORD)
        self.assertEqual(self.client.post(url, {"status": "Approved"}).status_code, 403)
        req.refresh_from_db()
        self.assertEqual(req.status, SongRequest.PENDING)

        self.client.logout()
        self.client.login(username="staffer", password=PASSWORD)
        choose_venue(self.client, self.venue)
        self.client.post(url, {"status": "APPROVED"})
        req.refresh_from_db()
        self.assertEqual(req.status, SongRequest.APPROVED)

        self.client.post(url, {"status": "Bogus"})
        req.refresh_from_db()
        self.assertEqual(req.status, SongRequest.APPROVED)

    def test_staff_cannot_mark_pending_request_played(self):
        req = SongRequest.objects.create(song_id=self.song, venue_id=self.venue)
        self.client.login(username="staffer", password=PASSWORD)
        self.client.post(reverse("update_request", args=[req.id]), {"status": "PLAYED"})
        req.refresh_from_db()
        self.assertEqual(req.status, SongRequest.PENDING)

    @patch("core.views.MusicBrainzClient.search_songs")
    def test_search_can_save_song_with_unknown_features(self, search):
        search.return_value = [{
            "title": "New song", "artist": "Artist", "id": "new-id", "genre": None, "is_explicit": False,
        }]
        response = self.client.get(reverse("song_search"), {"q": "New song"})
        self.assertContains(response, "New song")
        song = Song.objects.get(id="new-id")
        self.assertEqual(resolve_profile(song), {})


class OwnerRoleManagementTests(TestCase):
    def setUp(self):
        self.owner = make_user("boss", roles.OWNER)
        self.target = make_user("target", roles.CUSTOMER)
        self.venue = Venue.objects.create(name='Owner venue', owner=self.owner)
        self.venue.staff.add(self.target)
        choose_venue(self.client, self.venue)

    def test_owner_can_promote_user(self):
        self.client.login(username="boss", password=PASSWORD)
        self.client.post(reverse("set_user_role", args=[self.target.id]), {"role": roles.STAFF})
        self.assertEqual(roles.get_role(self.target), roles.STAFF)

    def test_owner_cannot_change_own_role(self):
        self.client.login(username="boss", password=PASSWORD)
        self.client.post(reverse("set_user_role", args=[self.owner.id]), {"role": roles.CUSTOMER})
        self.assertEqual(roles.get_role(self.owner), roles.OWNER)

    def test_staff_cannot_change_roles(self):
        make_user("st", roles.STAFF)
        self.client.login(username="st", password=PASSWORD)
        resp = self.client.post(reverse("set_user_role", args=[self.target.id]), {"role": roles.OWNER})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(roles.get_role(self.target), roles.CUSTOMER)

    def test_invalid_role_rejected(self):
        self.client.login(username="boss", password=PASSWORD)
        self.client.post(reverse("set_user_role", args=[self.target.id]), {"role": "Admin"})
        self.assertEqual(roles.get_role(self.target), roles.CUSTOMER)


class VenuePolicyTests(TestCase):
    def setUp(self):
        self.owner = make_user('venue_owner', roles.OWNER)
        self.staff = make_user('venue_staff', roles.STAFF)
        self.other = make_user('other_staff', roles.STAFF)
        self.venue = Venue.objects.create(name='Coffee House', owner=self.owner)
        self.venue.staff.add(self.staff)

    def test_slug_is_unique_for_venues_with_the_same_name(self):
        other_venue = Venue.objects.create(name='Coffee House')
        self.assertTrue(self.venue.slug.startswith('coffee-house-'))
        self.assertNotEqual(self.venue.slug, other_venue.slug)

    def test_venue_access_requires_ownership_or_staff_membership(self):
        self.assertTrue(roles.can_manage_venue(self.owner, self.venue))
        self.assertTrue(roles.can_manage_venue(self.staff, self.venue))
        self.assertFalse(roles.can_manage_venue(self.other, self.venue))
        other_venue = Venue.objects.create(name='Another venue', owner=self.other)
        self.assertFalse(roles.can_manage_venue(self.staff, other_venue))
        customer = make_user('venue_customer', roles.CUSTOMER)
        self.venue.staff.add(customer)
        self.assertFalse(roles.can_manage_venue(customer, self.venue))

    def test_default_unknown_policy_requires_staff_review(self):
        config = VenueConfig.objects.create(venue=self.venue)
        self.assertEqual(config.unknown_policy, VenueConfig.UnknownPolicy.REVIEW)
        self.assertFalse(config.allow_explicit)

    def test_database_rejects_invalid_bpm_range(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            VenueConfig.objects.create(venue=self.venue, min_bpm=120, max_bpm=80)


class ManualMetadataAdminTests(TestCase):
    def test_manual_values_require_confirmation_and_save_provenance(self):
        from django.contrib import admin
        from core.admin import SongSignalAdmin, VerifiedSongSignalForm
        song = Song.objects.create(id='manual-form-test', title='Manual', artist='Artist')
        values = {'song': song.pk, 'name': 'tempo', 'value_num': 100, 'confidence': 1,
                  'evidence_source': 'Venue records'}
        form = VerifiedSongSignalForm(data=values)
        self.assertFalse(form.is_valid())
        self.assertIn('confirm_verified', form.errors)
        values['confirm_verified'] = 'on'
        form = VerifiedSongSignalForm(data=values)
        self.assertTrue(form.is_valid(), form.errors)
        instance = form.save(commit=False)
        SongSignalAdmin(SongSignal, admin.site).save_model(None, instance, form, False)
        self.assertEqual(instance.source, 'manual-verified:Venue records')
        self.assertIsNotNone(instance.measured_at)


class VenueRequestIsolationTests(TestCase):
    def setUp(self):
        self.owner = make_user('owner_a', roles.OWNER)
        self.staff = make_user('staff_a', roles.STAFF)
        self.venue = Venue.objects.create(name='Venue A', owner=self.owner)
        self.venue.staff.add(self.staff)
        self.other = Venue.objects.create(name='Venue B')
        self.song = Song.objects.create(title='A song', artist='Artist', id='venue-song')

    def test_guest_requests_follow_the_venue_in_the_url(self):
        first = reverse('venue_request_song', args=[self.venue.slug, self.song.pk])
        second = reverse('venue_request_song', args=[self.other.slug, self.song.pk])
        self.client.post(first)
        self.client.post(second)
        self.assertEqual(SongRequest.objects.filter(venue_id=self.venue).count(), 1)
        self.assertEqual(SongRequest.objects.filter(venue_id=self.other).count(), 1)
        page = self.client.get(reverse('venue_customer_dashboard', args=[self.venue.slug]))
        self.assertEqual(len(page.context['requests']), 1)

    def test_staff_cannot_view_or_change_another_venue(self):
        other_request = SongRequest.objects.create(song_id=self.song, venue_id=self.other)
        self.client.login(username='staff_a', password=PASSWORD)
        response = self.client.get(reverse('venue_staff_dashboard', args=[self.other.slug]))
        self.assertEqual(response.status_code, 403)
        response = self.client.post(
            reverse('venue_update_request', args=[self.venue.slug, other_request.pk]),
            {'status': SongRequest.APPROVED},
        )
        self.assertEqual(response.status_code, 404)
        other_request.refresh_from_db()
        self.assertEqual(other_request.status, SongRequest.PENDING)

    def test_new_request_must_have_a_venue(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            SongRequest.objects.create(song_id=self.song)
        legacy = SongRequest.objects.create(song_id=self.song, legacy_unassigned=True)
        self.assertIsNone(legacy.venue_id)

    def test_request_without_a_venue_is_not_created(self):
        response = self.client.post(reverse('request_song', args=[self.song.pk]))
        self.assertRedirects(response, reverse('home'))
        self.assertFalse(SongRequest.objects.exists())

    def test_owner_cannot_change_staff_from_another_venue(self):
        outsider = make_user('staff_b', roles.STAFF)
        self.other.staff.add(outsider)
        self.client.login(username='owner_a', password=PASSWORD)
        response = self.client.post(
            reverse('venue_set_user_role', args=[self.venue.slug, outsider.pk]),
            {'role': roles.CUSTOMER},
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(roles.get_role(outsider), roles.STAFF)


class VibeEngineTests(TestCase):
    def setUp(self):
        self.venue = Venue.objects.create(name='Vibe venue')
        self.config = VenueConfig.objects.create(venue=self.venue, min_bpm=80, max_bpm=120)
        self.song = Song.objects.create(title='Vibe song', artist='Artist', id='vibe-song')
        self.bpm = write_signal(self.song, 'tempo', 'manual-verified:test', number=80)
        self.genre = write_signal(self.song, 'genre', 'manual-verified:test', text='Jazz')
        self.explicit = write_signal(self.song, 'explicit', 'manual-verified:test', number=0)
        self.signals = [self.bpm, self.genre, self.explicit]
        venueGenreFilter.objects.create(venue_id=self.venue, genre='Jazz', is_allowed=True)

    def test_matching_song_and_bpm_boundaries_are_accepted(self):
        self.assertEqual(evaluate_request(self.venue, self.song).outcome, 'ACCEPT')
        self.bpm.value_num = 120
        self.bpm.save()
        self.assertEqual(evaluate_request(self.venue, self.song).outcome, 'ACCEPT')

    def test_blacklist_genre_explicit_and_bpm_rules_reject(self):
        VenueSongBlacklist.objects.create(venue_id=self.venue, song_id=self.song)
        self.genre.value_text = 'Rock'
        self.bpm.value_num = 121
        self.explicit.value_num = 1
        for signal in self.signals:
            signal.save()
        result = evaluate_request(self.venue, self.song)
        self.assertEqual(result.outcome, 'REJECT')
        self.assertEqual(set(result.reasons), {
            'song_blacklisted', 'genre_not_allowed', 'bpm_out_of_range', 'explicit_content',
        })

    def test_unknown_values_follow_each_venue_policy(self):
        self.song.signals.all().delete()
        self.assertEqual(evaluate_request(self.venue, self.song).outcome, 'REVIEW')
        self.config.unknown_policy = VenueConfig.UnknownPolicy.ACCEPT
        self.config.save()
        self.assertEqual(evaluate_request(self.venue, self.song).outcome, 'ACCEPT')
        self.config.unknown_policy = VenueConfig.UnknownPolicy.REJECT
        self.config.save()
        result = evaluate_request(self.venue, self.song)
        self.assertEqual(result.outcome, 'REJECT')
        self.assertEqual(set(result.reasons), {'explicit_unknown', 'genre_unknown', 'bpm_unknown'})

    def test_unverified_provider_values_are_unknown(self):
        self.song.signals.update(source='unverified-provider')
        self.assertEqual(evaluate_request(self.venue, self.song).outcome, 'REVIEW')

    def test_stale_and_unverified_metadata_require_review(self):
        self.song.signals.update(measured_at=timezone.now() - timedelta(days=91))
        self.assertEqual(evaluate_request(self.venue, self.song).outcome, 'REVIEW')
        self.song.signals.update(measured_at=timezone.now(), source='unverified-provider')
        self.assertEqual(evaluate_request(self.venue, self.song).outcome, 'REVIEW')

    def test_missing_verification_timestamp_requires_review(self):
        self.song.signals.update(measured_at=None)
        self.assertEqual(evaluate_request(self.venue, self.song).outcome, 'REVIEW')

    def test_legacy_features_are_not_treated_as_verified(self):
        self.song.signals.update(source='legacy-unverified')
        self.assertEqual(evaluate_request(self.venue, self.song).outcome, 'REVIEW')

    def test_request_records_review_or_rejection(self):
        self.song.signals.filter(name='explicit').delete()
        url = reverse('venue_request_song', args=[self.venue.slug, self.song.pk])
        self.client.post(url)
        decision = SongDecision.objects.get()
        self.assertEqual(decision.outcome, 'REVIEW')
        self.assertIsNotNone(decision.request)
        self.assertIn('explicit_unknown', decision.reasons)
        other = Venue.objects.create(name='Other venue')
        VenueSongBlacklist.objects.create(venue_id=other, song_id=self.song)
        self.client.post(reverse('venue_request_song', args=[other.slug, self.song.pk]))
        rejected = SongDecision.objects.get(venue=other)
        self.assertEqual(rejected.outcome, 'REJECT')
        # Declined attempts are kept as Rejected requests so guests and staff can see them.
        self.assertEqual(rejected.request.status, SongRequest.REJECTED)
        self.assertFalse(Queue.objects.filter(venue_id=other).exists())


class QueueTests(TestCase):
    def setUp(self):
        self.staff = make_user('queue_staff', roles.STAFF)
        self.venue = Venue.objects.create(name='Queue venue')
        self.venue.staff.add(self.staff)
        self.requests = []
        for index in range(3):
            song = Song.objects.create(title=f'Song {index}', artist='Artist', id=f'queue-{index}')
            self.requests.append(SongRequest.objects.create(song_id=song, venue_id=self.venue))

    def test_approval_order_priority_and_staff_reordering(self):
        for request in self.requests:
            update_request_status(self.venue, request.pk, SongRequest.APPROVED)
        entries = list(Queue.objects.filter(venue_id=self.venue).order_by('position'))
        move_queue_entry(self.venue, entries[1].pk, 'up')
        ordered = list(Queue.objects.filter(venue_id=self.venue).order_by('-priority', 'position'))
        self.assertEqual([item.pk for item in ordered], [entries[1].pk, entries[0].pk, entries[2].pk])
        set_queue_priority(self.venue, entries[2].pk, 1)
        self.assertEqual(Queue.objects.filter(venue_id=self.venue).order_by('-priority', 'position').first().pk, entries[2].pk)

    def test_played_and_removed_requests_leave_the_queue(self):
        for request in self.requests[:2]:
            update_request_status(self.venue, request.pk, SongRequest.APPROVED)
        update_request_status(self.venue, self.requests[0].pk, SongRequest.PLAYED)
        update_request_status(self.venue, self.requests[1].pk, SongRequest.REMOVED)
        self.assertFalse(Queue.objects.filter(venue_id=self.venue).exists())
        self.requests[1].refresh_from_db()
        self.assertEqual(self.requests[1].status, SongRequest.REMOVED)

    def test_rejected_decision_cannot_be_queued(self):
        SongDecision.objects.create(
            venue=self.venue, song=self.requests[0].song_id, request=self.requests[0],
            outcome=SongDecision.Outcome.REJECT, reasons=['song_blacklisted'],
        )
        with self.assertRaises(ValueError):
            update_request_status(self.venue, self.requests[0].pk, SongRequest.APPROVED)
        self.assertFalse(Queue.objects.exists())

    def test_staff_cannot_change_another_venue_queue(self):
        other = Venue.objects.create(name='Other queue')
        request = SongRequest.objects.create(song_id=self.requests[0].song_id, venue_id=other)
        update_request_status(other, request.pk, SongRequest.APPROVED)
        entry = Queue.objects.get(song_request_id=request)
        self.client.login(username='queue_staff', password=PASSWORD)
        response = self.client.post(
            reverse('venue_change_queue', args=[self.venue.slug, entry.pk]), {'action': 'remove'},
        )
        self.assertEqual(response.status_code, 404)
        self.assertTrue(Queue.objects.filter(pk=entry.pk).exists())

    def test_invalid_priority_shows_a_readable_error(self):
        update_request_status(self.venue, self.requests[0].pk, SongRequest.APPROVED)
        entry = Queue.objects.get(song_request_id=self.requests[0])
        self.client.login(username='queue_staff', password=PASSWORD)
        response = self.client.post(
            reverse('venue_change_queue', args=[self.venue.slug, entry.pk]),
            {'action': 'priority', 'priority': 'invalid'}, follow=True,
        )
        self.assertContains(response, 'Priority must be a number between -10 and 10.')
        entry.refresh_from_db()
        self.assertEqual(entry.priority, 0)


class QueuePlaybackTests(TestCase):
    def setUp(self):
        self.staff = make_user('playback_staff', roles.STAFF)
        self.venue = Venue.objects.create(name='Playback venue')
        self.venue.staff.add(self.staff)
        self.song = Song.objects.create(id='playback-song', title='Requested', artist='Artist')
        self.request = SongRequest.objects.create(song_id=self.song, venue_id=self.venue)
        update_request_status(self.venue, self.request.pk, SongRequest.APPROVED)
        self.entry = Queue.objects.get(song_request_id=self.request)
        self.url = reverse('venue_queue_playback', args=[self.venue.slug, self.entry.pk])
        self.client.force_login(self.staff)

    @patch('core.services.music_streaming.SpotifyClient')
    def test_resolved_match_requires_confirmation_and_preserves_queue(self, client):
        client.return_value.resolve_song.return_value = {
            'external_url': 'https://open.spotify.com/track/abc123',
            'matched_title': 'Matched title', 'matched_artists': 'Matched artist',
        }
        response = self.client.post(self.url)
        self.assertContains(response, 'Matched title')
        self.assertContains(response, 'https://open.spotify.com/embed/track/abc123')
        self.request.refresh_from_db()
        self.assertEqual(self.request.status, SongRequest.APPROVED)
        self.assertTrue(Queue.objects.filter(pk=self.entry.pk).exists())

    @patch('core.services.music_streaming.SpotifyClient')
    def test_provider_failure_and_bad_urls_leave_queue_unchanged(self, client):
        for url in ('https://example.com/track/abc', None):
            client.return_value.resolve_song.return_value = {'external_url': url}
            response = self.client.post(self.url, follow=True)
            self.assertContains(response, 'Spotify lookup is unavailable')
            self.assertTrue(Queue.objects.filter(pk=self.entry.pk).exists())

    @patch('core.services.music_streaming.SpotifyClient')
    def test_another_venue_cannot_resolve_the_queue_entry(self, client):
        other = Venue.objects.create(name='Other playback venue')
        self.assertEqual(self.client.post(reverse('venue_queue_playback', args=[other.slug, self.entry.pk])).status_code, 403)
        client.assert_not_called()


class SpotifyPlayerTests(TestCase):
    def setUp(self):
        self.song = Song.objects.create(id='player-test-song', title='Rock & Roll', artist='Artist Name')
        self.url = reverse('play_song', args=[self.song.pk])

    def test_search_offers_player_without_external_link(self):
        response = self.client.get(reverse('song_search'), {'q': 'Rock'})
        self.assertContains(response, 'Play here')
        self.assertContains(response, self.url)
        self.assertNotContains(response, 'open.spotify.com/search')

    def test_manual_track_link_loads_in_embedded_player(self):
        response = self.client.post(self.url, {'spotify_track': 'https://open.spotify.com/track/abc123?si=example'})
        self.assertContains(response, 'https://open.spotify.com/embed/track/abc123')
        self.assertContains(response, 'Confirm it matches your selection')

    def test_rejects_other_hosts_and_invalid_urls(self):
        for value in ('https://example.com/track/abc', 'https://open.spotify.com.evil.test/track/abc', 'https://[broken'):
            response = self.client.post(self.url, {'spotify_track': value})
            self.assertContains(response, 'Enter a valid Spotify track link')
            self.assertNotContains(response, '<iframe')

    @patch('core.services.music_streaming.SpotifyClient', side_effect=ValueError('missing credentials'))
    def test_missing_credentials_shows_manual_option(self, client):
        response = self.client.post(self.url)
        self.assertContains(response, 'Spotify lookup is unavailable')
        self.assertContains(response, 'Spotify track link')


class SearchReliabilityTests(TestCase):
    def test_matching_titles_show_distinct_recording_ids(self):
        Song.objects.create(id='recording-one', title='Happier', artist='Guster')
        Song.objects.create(id='recording-two', title='Happier', artist='Guster')
        response = self.client.get(reverse('song_search'), {'q': 'Happier'})
        self.assertContains(response, 'MusicBrainz recording: recording-one')
        self.assertContains(response, 'MusicBrainz recording: recording-two')

    def test_legacy_numeric_ids_are_not_labeled_as_musicbrainz_ids(self):
        Song.objects.create(id='75', title='Happier', artist='Guster')
        Song.objects.create(id='76', title='Happier', artist='Guster')
        response = self.client.get(reverse('song_search'), {'q': 'Happier'})
        self.assertContains(response, 'Local song ID: 75')
        self.assertNotContains(response, 'MusicBrainz recording: 75')

    @patch('core.views.MusicBrainzClient.search_songs')
    def test_search_more_combines_cached_and_provider_recordings(self, search):
        Song.objects.create(id='cached-id', title='Happier', artist='Guster')
        search.return_value = [
            {'id': 'cached-id', 'title': 'Happier', 'artist': 'Guster', 'genre': None, 'is_explicit': False, 'recording_details': 'album version'},
            {'id': 'other-id', 'title': 'Happier', 'artist': 'Guster', 'genre': None, 'is_explicit': False, 'recording_details': 'live version'},
        ]
        response = self.client.get(reverse('song_search'), {'q': 'Happier', 'more': '1'})
        self.assertContains(response, 'MusicBrainz recording: cached-id')
        self.assertContains(response, 'MusicBrainz recording: other-id')
        self.assertContains(response, 'live version')
        self.assertContains(response, 'album version')
        self.assertEqual(Song.objects.get(pk='cached-id').recording_details, 'album version')
        self.assertEqual(Song.objects.get(pk='other-id').recording_details, 'live version')
        self.assertEqual(Song.objects.count(), 2)
        search.assert_called_once_with('Happier')

    @patch('core.views.MusicBrainzClient.search_songs', side_effect=MusicBrainzError())
    def test_search_more_keeps_cached_results_when_provider_fails(self, search):
        Song.objects.create(id='cached-id', title='Happier', artist='Guster')
        response = self.client.get(reverse('song_search'), {'q': 'Happier', 'more': '1'})
        self.assertContains(response, 'Happier')
        self.assertContains(response, 'Showing saved results')

    @patch('core.views.MusicBrainzClient.search_songs')
    def test_combined_terms_match_title_and_artist_in_cache(self, search):
        Song.objects.create(title='Dreams', artist='Fleetwood Mac', id='dreams-match')
        Song.objects.create(title='Dreams', artist='Other Artist', id='dreams-other')
        venue = Venue.objects.create(name='Search venue')
        response = self.client.get(reverse('venue_song_search', args=[venue.slug]), {'q': '  DREAM fleetwood  '})
        self.assertContains(response, 'Fleetwood Mac')
        self.assertNotContains(response, 'Other Artist')
        self.assertContains(response, reverse('venue_request_song', args=[venue.slug, Song.objects.get(id='dreams-match').pk]))
        search.assert_not_called()

    @patch('core.views.MusicBrainzClient.search_songs')
    def test_duplicate_provider_recordings_appear_once(self, search):
        recording = {'title': 'A unique recording', 'artist': 'Artist', 'id': 'duplicate-result', 'genre': None, 'is_explicit': False}
        search.return_value = [recording, recording]
        response = self.client.get(reverse('song_search'), {'q': 'provider query'})
        self.assertContains(response, 'A unique recording', count=1)
        self.assertEqual(Song.objects.filter(id='duplicate-result').count(), 1)

    @patch('core.views.MusicBrainzClient.search_songs', return_value=[])
    def test_no_matches_is_distinct_from_provider_failure(self, search):
        response = self.client.get(reverse('song_search'), {'q': 'no such recording'})
        self.assertContains(response, 'No matches found')
        self.assertNotContains(response, 'Search unavailable')

    @patch('core.views.MusicBrainzClient.search_songs')
    def test_search_by_artist_uses_local_cache(self, search):
        Song.objects.create(title='A song', artist='A unique artist', id='artist-cached')
        response = self.client.get(reverse('song_search'), {'q': 'unique artist'})
        self.assertContains(response, 'A song')
        search.assert_not_called()

    @patch('core.views.MusicBrainzClient.search_songs')
    def test_provider_results_are_shown_even_if_query_is_not_in_title(self, search):
        search.return_value = [{'title': 'Song', 'artist': 'Artist', 'id': 'provider-match', 'genre': None, 'is_explicit': False}]
        response = self.client.get(reverse('song_search'), {'q': 'a provider match'})
        self.assertContains(response, 'Song')
        self.assertTrue(Song.objects.filter(id='provider-match').exists())

    @patch('core.services.musicbrainz.requests.get', side_effect=requests.Timeout())
    def test_timeout_is_reported_as_provider_error(self, get):
        with self.assertRaises(MusicBrainzError):
            MusicBrainzClient().search_songs('song')

    @patch('core.services.musicbrainz.requests.get')
    def test_http_failure_is_reported_as_provider_error(self, get):
        get.return_value.raise_for_status.side_effect = requests.HTTPError()
        with self.assertRaises(MusicBrainzError):
            MusicBrainzClient().search_songs('song')

    @patch('core.services.musicbrainz.requests.get')
    def test_malformed_response_is_reported_as_provider_error(self, get):
        get.return_value.json.return_value = {'recordings': 'invalid'}
        with self.assertRaises(MusicBrainzError):
            MusicBrainzClient().search_songs('song')

    @patch('core.views.MusicBrainzClient.search_songs', side_effect=MusicBrainzError())
    def test_search_shows_unavailable_instead_of_no_matches(self, search):
        response = self.client.get(reverse('song_search'), {'q': 'unavailable'})
        self.assertContains(response, 'Search unavailable')
        self.assertNotContains(response, 'No matches found')

    @patch('core.views.MusicBrainzClient.search_songs', side_effect=MusicBrainzError())
    def test_cached_results_are_available_without_the_provider(self, search):
        Song.objects.create(title='Cached song', artist='Artist', id='cached')
        response = self.client.get(reverse('song_search'), {'q': 'Cached'})
        self.assertContains(response, 'Cached song')
        search.assert_not_called()

    @patch('core.services.musicbrainz.requests.get')
    def test_incomplete_recordings_are_skipped_safely(self, get):
        get.return_value.json.return_value = {'recordings': [
            None, {'id': 'valid', 'title': 'Song', 'artist-credit': None}, {'title': 'No ID'},
        ]}
        results = MusicBrainzClient().search_songs('song')
        self.assertEqual(results, [{'id': 'valid', 'title': 'Song', 'artist': 'Unknown Artist', 'genre': None, 'BPM': None, 'vibe_characteristics': None, 'is_explicit': False, 'recording_details': ''}])


class RequestIntegrationTests(TestCase):
    @override_settings(PUBLIC_BASE_URL='https://music.example.test')
    @skipUnless(zxingcpp is not None, 'Install requirements-test.txt to decode QR codes')
    def test_guest_flow_from_qr_to_queue_and_disabled_requests(self):
        owner = make_user('flow_owner', roles.OWNER)
        venue = Venue.objects.create(name='Flow venue', owner=owner)
        first_song = Song.objects.create(title='Flow song', artist='Artist', id='flow-song')
        second_song = Song.objects.create(title='Other song', artist='Artist', id='flow-other')
        self.client.force_login(owner)
        image = self.client.get(reverse('venue_qr_image', args=[venue.slug]))
        decoded = zxingcpp.read_barcode(Image.open(BytesIO(image.content)))
        self.assertIsNotNone(decoded)

        guest = self.client_class()
        self.assertEqual(guest.get(urlsplit(decoded.text).path, follow=True).status_code, 200)
        search = guest.get(reverse('venue_song_search', args=[venue.slug]), {'q': 'Flow song'})
        self.assertContains(search, reverse('venue_request_song', args=[venue.slug, first_song.pk]))
        guest.post(reverse('venue_request_song', args=[venue.slug, first_song.pk]))
        song_request = SongRequest.objects.get(venue_id=venue, song_id=first_song)
        self.client.post(reverse('venue_update_request', args=[venue.slug, song_request.pk]), {'status': 'APPROVED'})
        self.assertTrue(Queue.objects.filter(venue_id=venue, song_request_id=song_request).exists())

        self.client.post(reverse('venue_request_availability', args=[venue.slug]), {'enabled': 'false'})
        blocked = guest.post(reverse('venue_request_song', args=[venue.slug, second_song.pk]), follow=True)
        self.assertContains(blocked, 'Song requests are currently unavailable')
        self.assertEqual(SongRequest.objects.filter(venue_id=venue).count(), 1)
        self.assertTrue(Queue.objects.filter(venue_id=venue, song_request_id=song_request).exists())

    def test_guest_review_approval_and_status_are_scoped_to_the_session(self):
        staff = make_user('review_staff', roles.STAFF)
        venue = Venue.objects.create(name='Review venue')
        venue.staff.add(staff)
        song = Song.objects.create(id='review-flow-song', title='Review flow song', artist='Artist')
        guest = self.client_class()
        guest.get(reverse('select_venue', args=[venue.slug]))
        response = guest.post(reverse('venue_request_song', args=[venue.slug, song.pk]), follow=True)
        self.assertContains(response, 'needs staff review')
        request = SongRequest.objects.get(venue_id=venue, song_id=song)
        self.assertEqual(request.decisions.get().outcome, SongDecision.Outcome.REVIEW)
        self.assertFalse(Queue.objects.filter(song_request_id=request).exists())

        outsider = self.client_class()
        response = outsider.post(reverse('venue_update_request', args=[venue.slug, request.pk]), {'status': 'APPROVED'})
        self.assertNotEqual(response.status_code, 200)
        self.assertFalse(Queue.objects.filter(song_request_id=request).exists())
        staff_client = self.client_class()
        staff_client.force_login(staff)
        staff_client.post(reverse('venue_update_request', args=[venue.slug, request.pk]), {'status': 'APPROVED'})
        self.assertTrue(Queue.objects.filter(venue_id=venue, song_request_id=request).exists())
        self.assertContains(guest.get(reverse('venue_customer_dashboard', args=[venue.slug])), 'Approved')
        self.assertNotContains(outsider.get(reverse('venue_customer_dashboard', args=[venue.slug])), 'Review flow song')

    def test_guest_request_reaches_the_staff_queue(self):
        staff = make_user('integration_staff', roles.STAFF)
        venue = Venue.objects.create(name='Integration venue')
        venue.staff.add(staff)
        VenueConfig.objects.create(venue=venue, min_bpm=80, max_bpm=120)
        song = Song.objects.create(title='Integration song', artist='Artist', id='integration')
        write_signal(song, 'tempo', 'manual-verified:test', number=100)
        write_signal(song, 'explicit', 'manual-verified:test', number=0)

        self.client.get(reverse('select_venue', args=[venue.slug]))
        search = self.client.get(reverse('venue_song_search', args=[venue.slug]), {'q': 'Integration'})
        self.assertContains(search, 'Integration song')
        self.assertContains(search, reverse('venue_request_song', args=[venue.slug, song.pk]))
        response = self.client.post(reverse('venue_request_song', args=[venue.slug, song.pk]), follow=True)
        self.assertContains(response, 'was accepted and is in the queue')
        song_request = SongRequest.objects.get(venue_id=venue)
        self.assertEqual(song_request.decisions.get().outcome, SongDecision.Outcome.ACCEPT)
        # A song that meets every rule joins the queue without staff review.
        self.assertEqual(song_request.status, SongRequest.APPROVED)
        self.assertTrue(Queue.objects.filter(venue_id=venue, song_request_id=song_request).exists())
        self.assertContains(self.client.get(reverse('venue_customer_dashboard', args=[venue.slug])), 'Approved')

        staff_client = self.client_class()
        staff_client.login(username='integration_staff', password=PASSWORD)
        dashboard = staff_client.get(reverse('venue_staff_dashboard', args=[venue.slug]))
        self.assertContains(dashboard, 'Accepted: added to the queue automatically')
        staff_client.post(reverse('venue_update_request', args=[venue.slug, song_request.pk]), {'status': 'PLAYED'})
        song_request.refresh_from_db()
        self.assertEqual(song_request.status, SongRequest.PLAYED)
        self.assertFalse(Queue.objects.filter(song_request_id=song_request).exists())


@skipUnless(connection.vendor == 'postgresql', 'Request concurrency requires PostgreSQL')
class RequestSubmissionConcurrencyTests(TransactionTestCase):
    def setUp(self):
        for role in roles.ROLES:
            Group.objects.get_or_create(name=role)
        self.venue = Venue.objects.create(name='Concurrent requests')
        self.songs = [Song.objects.create(title=f'Concurrent {i}', artist='Artist', id=f'limit-{i}') for i in range(7)]

    def guest_clients(self):
        first = self.client_class()
        session = first.session
        session.save()
        second = self.client_class()
        second.cookies[settings.SESSION_COOKIE_NAME] = session.session_key
        return first, second, session.session_key

    def submit_together(self, submissions):
        start = Barrier(len(submissions))
        first_evaluation = Event()
        both_attempted = Event()
        release = Event()
        counter_lock = Lock()
        attempts = 0

        def track_lock(venue):
            nonlocal attempts
            with counter_lock:
                attempts += 1
                if attempts == len(submissions):
                    both_attempted.set()
            return lock_venue(venue)

        def pause_first(venue, song, **options):
            if not first_evaluation.is_set():
                first_evaluation.set()
                if not release.wait(10):
                    raise TimeoutError('Concurrent requests were not released')
            return evaluate_request(venue, song, **options)

        def submit(client, venue, song):
            from django.db import connections
            try:
                start.wait(timeout=10)
                return client.post(reverse('venue_request_song', args=[venue.slug, song.pk])).status_code
            finally:
                connections.close_all()

        with patch('core.views.lock_venue', side_effect=track_lock), patch('core.views.evaluate_request', side_effect=pause_first):
            with ThreadPoolExecutor(max_workers=len(submissions)) as executor:
                futures = [executor.submit(submit, *submission) for submission in submissions]
                try:
                    self.assertTrue(first_evaluation.wait(10))
                    self.assertTrue(both_attempted.wait(10))
                finally:
                    release.set()
                self.assertEqual([future.result(timeout=20) for future in futures], [302] * len(submissions))

    def test_simultaneous_duplicate_guest_requests_create_one_pending_request(self):
        first, second, session_key = self.guest_clients()
        self.submit_together([(first, self.venue, self.songs[0]), (second, self.venue, self.songs[0])])
        requests = SongRequest.objects.filter(venue_id=self.venue, session_key=session_key, status=SongRequest.PENDING)
        self.assertEqual(requests.count(), 1)
        self.assertEqual(SongDecision.objects.filter(venue=self.venue).count(), 1)

    def test_simultaneous_guest_requests_cannot_take_the_same_last_slot(self):
        first, second, session_key = self.guest_clients()
        for song in self.songs[:4]:
            SongRequest.objects.create(venue_id=self.venue, song_id=song, session_key=session_key)
        self.submit_together([(first, self.venue, self.songs[4]), (second, self.venue, self.songs[5])])
        self.assertEqual(SongRequest.objects.filter(venue_id=self.venue, session_key=session_key, status=SongRequest.PENDING).count(), 5)
        self.assertEqual(SongDecision.objects.filter(venue=self.venue).count(), 1)

    def test_account_limit_applies_across_separate_sessions(self):
        user = make_user('concurrent_customer', roles.CUSTOMER)
        first, second = self.client_class(), self.client_class()
        first.force_login(user)
        second.force_login(user)
        for song in self.songs[:4]:
            SongRequest.objects.create(venue_id=self.venue, song_id=song, requested_by=user)
        self.submit_together([(first, self.venue, self.songs[4]), (second, self.venue, self.songs[5])])
        self.assertEqual(SongRequest.objects.filter(venue_id=self.venue, requested_by=user, status=SongRequest.PENDING).count(), 5)

    def test_different_visitors_and_venues_do_not_share_limits(self):
        first, _, first_key = self.guest_clients()
        second, _, second_key = self.guest_clients()
        other_venue = Venue.objects.create(name='Another concurrent venue')
        self.submit_together([(first, self.venue, self.songs[0]), (second, self.venue, self.songs[0])])
        self.assertEqual(SongRequest.objects.filter(venue_id=self.venue, session_key__in=[first_key, second_key]).count(), 2)
        self.assertEqual(first.post(reverse('venue_request_song', args=[other_venue.slug, self.songs[0].pk])).status_code, 302)
        self.assertTrue(SongRequest.objects.filter(venue_id=other_venue, session_key=first_key).exists())

    def test_same_guest_can_request_the_same_song_at_two_venues(self):
        first, second, session_key = self.guest_clients()
        other_venue = Venue.objects.create(name='Independent venue')
        self.submit_together([(first, self.venue, self.songs[0]), (second, other_venue, self.songs[0])])
        self.assertEqual(SongRequest.objects.filter(session_key=session_key, song_id=self.songs[0]).count(), 2)

    def test_disabled_requests_create_no_partial_records(self):
        self.venue.requests_enabled = False
        self.venue.save(update_fields=['requests_enabled'])
        self.client.post(reverse('venue_request_song', args=[self.venue.slug, self.songs[0].pk]))
        self.assertFalse(SongRequest.objects.filter(venue_id=self.venue).exists())
        self.assertFalse(SongDecision.objects.filter(venue=self.venue).exists())

    def test_failed_decision_recording_rolls_back_the_request(self):
        with patch('core.views.record_decision', side_effect=RuntimeError('test failure')):
            with self.assertRaises(RuntimeError):
                self.client.post(reverse('venue_request_song', args=[self.venue.slug, self.songs[0].pk]))
        self.assertFalse(SongRequest.objects.filter(venue_id=self.venue).exists())
        self.assertFalse(SongDecision.objects.filter(venue=self.venue).exists())


@skipUnless(connection.vendor == 'postgresql', 'Request concurrency requires PostgreSQL')
class AvailabilityConcurrencyTests(TransactionTestCase):
    def test_disable_waits_for_in_progress_request(self):
        for role in roles.ROLES:
            Group.objects.get_or_create(name=role)
        owner = make_user('concurrent_owner', roles.OWNER)
        venue = Venue.objects.create(name='Concurrent availability', owner=owner)
        song = Song.objects.create(title='Concurrent song', artist='Artist', id='concurrent-availability')
        guest = self.client_class()
        owner_client = self.client_class()
        owner_client.force_login(owner)
        evaluating = Event()
        finish_request = Event()
        toggle_attempted = Event()

        def track_lock(venue_arg):
            if evaluating.is_set():
                toggle_attempted.set()
            return lock_venue(venue_arg)

        def paused_evaluation(venue_arg, song_arg, **options):
            evaluating.set()
            if not finish_request.wait(10):
                raise TimeoutError('Request was not released')
            return evaluate_request(venue_arg, song_arg, **options)

        def submit():
            from django.db import connections
            try:
                return guest.post(reverse('venue_request_song', args=[venue.slug, song.pk])).status_code
            finally:
                connections.close_all()

        def disable():
            from django.db import connections
            try:
                return owner_client.post(reverse('venue_request_availability', args=[venue.slug]), {'enabled': 'false'}).status_code
            finally:
                connections.close_all()

        with patch('core.views.evaluate_request', side_effect=paused_evaluation), patch('core.views.lock_venue', side_effect=track_lock):
            with ThreadPoolExecutor(max_workers=2) as executor:
                request_future = executor.submit(submit)
                self.assertTrue(evaluating.wait(10))
                toggle_future = executor.submit(disable)
                self.assertTrue(toggle_attempted.wait(10))
                self.assertFalse(toggle_future.done())
                finish_request.set()
                self.assertEqual(request_future.result(timeout=20), 302)
                self.assertEqual(toggle_future.result(timeout=20), 302)
        venue.refresh_from_db()
        self.assertFalse(venue.requests_enabled)
        self.assertEqual(SongRequest.objects.filter(venue_id=venue).count(), 1)
        guest.post(reverse('venue_request_song', args=[venue.slug, song.pk]))
        self.assertEqual(SongRequest.objects.filter(venue_id=venue).count(), 1)


@skipUnless(connection.vendor == 'postgresql', 'Queue concurrency requires PostgreSQL')
class QueueConcurrencyTests(TransactionTestCase):
    def test_concurrent_approvals_receive_distinct_positions(self):
        venue = Venue.objects.create(name='Concurrent venue')
        requests = []
        for index in range(2):
            song = Song.objects.create(title=f'Song {index}', artist='Artist', id=f'concurrent-{index}')
            requests.append(SongRequest.objects.create(song_id=song, venue_id=venue))
        barrier = Barrier(2)

        def approve(request_id):
            from django.db import connections
            try:
                barrier.wait(timeout=10)
                update_request_status(venue, request_id, SongRequest.APPROVED)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(approve, request.pk) for request in requests]
            for future in futures:
                future.result(timeout=20)
        self.assertEqual(list(Queue.objects.filter(venue_id=venue).order_by('position').values_list('position', flat=True)), [1, 2])


class SongIdentifierRecoveryTests(TransactionTestCase):
    def test_recovery_dry_run_and_apply_preserve_request(self):
        song = Song.objects.create(id='1', title='Legacy', artist='Artist')
        venue = Venue.objects.create(name='Recovery venue')
        request = SongRequest.objects.create(song_id=song, venue_id=venue)
        with NamedTemporaryFile(mode='w', suffix='.csv', encoding='utf-8', delete=False) as mapping:
            mapping.write('old_id,musicbrainz_id\n1,recording-one\n')
            path = mapping.name
        try:
            call_command('restore_song_identifiers', path, verbosity=0)
            self.assertTrue(Song.objects.filter(pk='1').exists())
            call_command('restore_song_identifiers', path, apply=True, verbosity=0)
            request.refresh_from_db()
            self.assertEqual(request.song_id_id, 'recording-one')
        finally:
            from pathlib import Path
            Path(path).unlink()


    def test_recovery_can_swap_existing_song_identifiers(self):
        first = Song.objects.create(id='1', title='First', artist='Artist')
        second = Song.objects.create(id='2', title='Second', artist='Artist')
        venue = Venue.objects.create(name='Swap venue')
        request = SongRequest.objects.create(song_id=first, venue_id=venue)
        with NamedTemporaryFile(mode='w', suffix='.csv', encoding='utf-8', delete=False) as mapping:
            mapping.write('old_id,musicbrainz_id\n1,2\n2,1\n')
            path = mapping.name
        try:
            call_command('restore_song_identifiers', path, apply=True, verbosity=0)
            request.refresh_from_db()
            self.assertEqual(request.song_id_id, '2')
            self.assertEqual(Song.objects.get(pk='2').title, 'First')
            self.assertEqual(Song.objects.get(pk='1').title, 'Second')
        finally:
            from pathlib import Path
            Path(path).unlink()

    def test_invalid_or_colliding_mapping_leaves_data_unchanged(self):
        Song.objects.create(id='1', title='First', artist='Artist')
        Song.objects.create(id='existing', title='Second', artist='Artist')
        with NamedTemporaryFile(mode='w', suffix='.csv', encoding='utf-8', delete=False) as mapping:
            mapping.write('old_id,musicbrainz_id\n1,existing\n')
            path = mapping.name
        try:
            with self.assertRaises(CommandError):
                call_command('restore_song_identifiers', path, apply=True, verbosity=0)
            self.assertEqual(set(Song.objects.values_list('pk', flat=True)), {'1', 'existing'})
        finally:
            from pathlib import Path
            Path(path).unlink()


class RequestMigrationTests(TransactionTestCase):
    def migrate_to(self, target, replace_migrations=True):
        executor = MigrationExecutor(connection)
        if not replace_migrations:
            executor.loader = MigrationLoader(connection, replace_migrations=False)
        executor.migrate([('core', target)])
        return executor.loader.project_state([('core', target)]).apps

    def tearDown(self):
        # Return to the newest migration so later tests run against the current schema.
        self.migrate_to(MigrationLoader(connection).graph.leaf_nodes('core')[0][1])
        super().tearDown()

    def test_playback_upgrade_preserves_existing_song_and_queue(self):
        old = self.migrate_to('0021_song_recording_details')
        venue = old.get_model('core', 'Venue').objects.create(name='Existing venue', slug='existing-playback')
        song = old.get_model('core', 'Song').objects.create(id='existing-recording', title='Existing', artist='Artist')
        request = old.get_model('core', 'SongRequest').objects.create(song_id=song, venue_id=venue, status='APPROVED')
        old.get_model('core', 'Queue').objects.create(venue_id=venue, song_request_id=request, position=1)
        old.get_model('core', 'SongFeatures').objects.create(song=song, source='manual-verified:test', bpm=95)

        current = self.migrate_to('0023_song_catalog_details')
        restored = current.get_model('core', 'Song').objects.get(pk=song.pk)
        self.assertEqual((restored.title, restored.playback_provider, restored.playback_id), ('Existing', '', ''))
        self.assertEqual(restored.preview_url, '')
        self.assertEqual(current.get_model('core', 'SongFeatures').objects.get(song_id=song.pk).bpm, 95)
        self.assertTrue(current.get_model('core', 'Queue').objects.filter(song_request_id_id=request.pk).exists())

    def test_song_identifiers_and_related_records_survive_0019(self):
        old = self.migrate_to('0018_venue_requests_enabled')
        venue = old.get_model('core', 'Venue').objects.create(name='Migration venue', slug='migration-venue')
        song = old.get_model('core', 'Song').objects.create(title='Old', artist='Artist', musicbrainz_id='recording-one')
        other = old.get_model('core', 'Song').objects.create(title='Other', artist='Artist', musicbrainz_id='recording-two')
        request = old.get_model('core', 'SongRequest').objects.create(song_id=song, venue_id=venue, status='APPROVED')
        old.get_model('core', 'Queue').objects.create(venue_id=venue, song_request_id=request, position=1)
        old.get_model('core', 'SongFeatures').objects.create(song=song, source='manual')
        old.get_model('core', 'VenueSongBlacklist').objects.create(venue_id=venue, song_id=other)
        old.get_model('core', 'SongDecision').objects.create(venue=venue, song=song, request=request, outcome='ACCEPT')
        current = self.migrate_to('0019_remove_song_musicbrainz_id_song_bpm_song_genre_and_more')
        self.assertEqual(current.get_model('core', 'SongRequest').objects.get(pk=request.pk).song_id_id, 'recording-one')
        self.assertTrue(current.get_model('core', 'SongFeatures').objects.filter(song_id='recording-one').exists())
        self.assertTrue(current.get_model('core', 'SongDecision').objects.filter(song_id='recording-one', request_id=request.pk).exists())
        self.assertTrue(current.get_model('core', 'VenueSongBlacklist').objects.filter(song_id_id='recording-two').exists())
        self.assertTrue(current.get_model('core', 'Queue').objects.filter(song_request_id_id=request.pk).exists())

    def test_request_availability_upgrade_keeps_existing_venues_enabled(self):
        old = self.migrate_to('0017_queue_constraints')
        venue = old.get_model('core', 'Venue').objects.create(name='Existing venue', slug='existing-venue')
        current = self.migrate_to('0018_venue_requests_enabled')
        self.assertTrue(current.get_model('core', 'Venue').objects.get(pk=venue.pk).requests_enabled)

    def test_upgrade_from_0004_preserves_request_identity(self):
        old = self.migrate_to('0004_songrequest_session_key')
        user = old.get_model('auth', 'User').objects.create(username='legacy')
        song = old.get_model('core', 'Song').objects.create(
            title='Old song', artist='Artist', musicbrainz_id='legacy-song'
        )
        request = old.get_model('core', 'SongRequest').objects.create(
            song=song, requested_by=user, session_key='legacy-session', status='Approved'
        )
        guest = old.get_model('core', 'SongRequest').objects.create(
            song=song, session_key='guest-session', status='Pending'
        )
        created_at = request.requested_at

        current = self.migrate_to('0007_restore_request_identity')
        restored = current.get_model('core', 'SongRequest').objects.get(pk=request.pk)
        restored_song = current.get_model('core', 'Song').objects.get(pk=song.pk)
        self.assertEqual(restored.requested_by_id, user.pk)
        self.assertEqual(restored.session_key, 'legacy-session')
        self.assertEqual(restored.status, 'APPROVED')
        self.assertEqual(restored.created_at, created_at)
        self.assertIsNone(restored.venue_id_id)
        self.assertIsNone(restored_song.BPM)
        self.assertIsNone(restored_song.is_explicit)
        restored_guest = current.get_model('core', 'SongRequest').objects.get(pk=guest.pk)
        self.assertIsNone(restored_guest.requested_by_id)
        self.assertEqual(restored_guest.session_key, 'guest-session')
        self.assertEqual(restored_guest.status, 'PENDING')
        scoped = self.migrate_to('0010_request_venue_constraint')
        legacy = scoped.get_model('core', 'SongRequest').objects.get(pk=guest.pk)
        self.assertTrue(legacy.legacy_unassigned)
        self.assertIsNone(legacy.venue_id_id)

    def test_existing_original_0005_upgrades_without_replaying_it(self):
        self.migrate_to('0004_songrequest_session_key')
        old = self.migrate_to('0005_userprofile_venue_and_more', replace_migrations=False)
        user = old.get_model('auth', 'User').objects.create(username='existing')
        profile = old.get_model('core', 'UserProfile').objects.create(user_id=user.pk)
        venue = old.get_model('core', 'Venue').objects.create(name='Existing venue')
        song = old.get_model('core', 'Song').objects.create(
            title='Existing', artist='Artist', musicbrainz_id='existing-song', genre='Jazz', BPM=90
        )
        request = old.get_model('core', 'SongRequest').objects.create(
            song_id=song, user_id=profile, venue_id=venue, status='PENDING'
        )

        current = self.migrate_to('0007_restore_request_identity')
        restored = current.get_model('core', 'SongRequest').objects.get(pk=request.pk)
        self.assertEqual(restored.venue_id_id, venue.pk)
        self.assertEqual(restored.user_id_id, profile.pk)
        self.assertIsNone(restored.requested_by_id)

    def test_existing_venue_receives_a_public_slug(self):
        old = self.migrate_to('0007_restore_request_identity')
        venue = old.get_model('core', 'Venue').objects.create(name='Old venue')
        current = self.migrate_to('0008_venue_policies')
        restored = current.get_model('core', 'Venue').objects.get(pk=venue.pk)
        self.assertEqual(restored.slug, f'old-venue-{venue.pk}')
        self.assertIsNone(restored.owner_id)

    def test_existing_metadata_is_preserved_as_unverified(self):
        old = self.migrate_to('0010_request_venue_constraint')
        song = old.get_model('core', 'Song').objects.create(
            title='Legacy', artist='Artist', musicbrainz_id='legacy-features',
            genre='Jazz', BPM=95, is_explicit=False,
        )
        current = self.migrate_to('0013_remove_song_metadata')
        features = current.get_model('core', 'SongFeatures').objects.get(song_id=song.pk)
        self.assertEqual(features.genre, 'Jazz')
        self.assertEqual(features.bpm, 95)
        self.assertFalse(features.is_explicit)
        self.assertEqual(features.source, 'legacy-unverified')

    def test_existing_approved_requests_are_added_to_queue(self):
        old = self.migrate_to('0014_song_decision')
        venue = old.get_model('core', 'Venue').objects.create(name='Old queue', slug='old-queue')
        song = old.get_model('core', 'Song').objects.create(title='Old song', artist='Artist', musicbrainz_id='old-queue-song')
        first = old.get_model('core', 'SongRequest').objects.create(song_id=song, venue_id=venue, status='APPROVED')
        second = old.get_model('core', 'SongRequest').objects.create(song_id=song, venue_id=venue, status='APPROVED')
        old.get_model('core', 'Queue').objects.create(venue_id=venue, song_request_id=first)
        current = self.migrate_to('0017_queue_constraints')
        entries = current.get_model('core', 'Queue').objects.order_by('position')
        self.assertEqual(list(entries.values_list('song_request_id_id', flat=True)), [first.pk, second.pk])
        self.assertEqual(list(entries.values_list('position', flat=True)), [1, 2])


def audius_track(track_id='abc12', **overrides):
    """A raw Audius API track that is freely streamable unless overridden."""
    track = {
        'id': track_id, 'title': 'Playable song', 'genre': 'Electronic', 'duration': 200,
        'is_streamable': True, 'is_stream_gated': False, 'stream_conditions': None,
        'access': {'stream': True, 'download': False}, 'stream': {'url': 'https://audio.example.test/x'},
        'user': {'name': 'Audius Artist'}, 'parental_warning_type': None,
    }
    track.update(overrides)
    return track


class AudiusClientTests(SimpleTestCase):
    @patch('core.services.audius.requests.get')
    def test_search_returns_only_freely_streamable_tracks(self, get):
        get.return_value.json.return_value = {'data': [
            audius_track('ok1'),
            audius_track('nostream', is_streamable=False),
            audius_track('nourl', stream=None),
            audius_track('gated', is_stream_gated=True, stream_conditions={'usdc_purchase': {}}),
            audius_track('restricted', allowed_api_keys=['some-key']),
            audius_track('noaccess', access={'stream': False}),
            audius_track('djmix', duration=10940),
            audius_track('bad id!'),
            audius_track('notitle', title='  '),
            'not a track',
        ]}
        tracks = AudiusClient().search_tracks('song')
        self.assertEqual([track['id'] for track in tracks], ['ok1'])
        self.assertEqual(tracks[0]['artist'], 'Audius Artist')
        self.assertFalse(tracks[0]['is_explicit'])

    @patch('core.services.audius.requests.get')
    def test_explicit_warning_and_missing_artist(self, get):
        get.return_value.json.return_value = {'data': [audius_track(parental_warning_type='explicit', user=None)]}
        track = AudiusClient().search_tracks('song')[0]
        self.assertTrue(track['is_explicit'])
        self.assertEqual(track['artist'], 'Unknown Artist')

    @patch('core.services.audius.requests.get')
    def test_provider_failures_raise_audius_error(self, get):
        get.side_effect = requests.Timeout()
        with self.assertRaises(AudiusError):
            AudiusClient().search_tracks('song')
        get.side_effect = None
        for payload in (['not', 'a', 'dict'], {'data': 'not a list'}):
            get.return_value.json.return_value = payload
            with self.assertRaises(AudiusError):
                AudiusClient().search_tracks('song')
        get.return_value.json.side_effect = ValueError('bad json')
        with self.assertRaises(AudiusError):
            AudiusClient().search_tracks('song')

    def test_stream_url_is_resolved_by_the_api_at_play_time(self):
        self.assertEqual(AudiusClient.stream_url('abc12'), 'https://api.audius.co/v1/tracks/abc12/stream')


class AudiusSearchTests(TestCase):
    def setUp(self):
        self.track = AudiusClient._normalize(audius_track())

    @patch('core.views.MusicBrainzClient.search_songs')
    @patch('core.views.AudiusClient.search_tracks')
    def test_playable_results_are_saved_and_listed_first(self, audius, musicbrainz):
        audius.return_value = [self.track]
        musicbrainz.return_value = [{'id': 'mb-id', 'title': 'Playable song', 'artist': 'Someone',
                                     'genre': None, 'is_explicit': False}]
        response = self.client.get(reverse('song_search'), {'q': 'Playable song'})
        song = Song.objects.get(pk='audius:abc12')
        self.assertEqual((song.playback_provider, song.playback_id), (Song.PlaybackProvider.AUDIUS, 'abc12'))
        self.assertEqual([item['id'] for item in response.context['results']], ['audius:abc12', 'mb-id'])
        self.assertContains(response, 'https://api.audius.co/v1/tracks/abc12/stream')
        self.assertContains(response, 'Song information only')
        self.assertContains(response, reverse('play_song', args=['mb-id']))
        self.assertNotContains(response, reverse('play_song', args=['audius:abc12']))

    @patch('core.views.MusicBrainzClient.search_songs', return_value=[])
    @patch('core.views.AudiusClient.search_tracks')
    def test_repeat_search_does_not_duplicate_cached_audius_song(self, audius, musicbrainz):
        audius.return_value = [self.track]
        self.client.get(reverse('song_search'), {'q': 'Playable'})
        response = self.client.get(reverse('song_search'), {'q': 'Playable'})
        self.assertEqual([item['id'] for item in response.context['results']], ['audius:abc12'])
        self.assertEqual(Song.objects.filter(pk__startswith='audius:').count(), 1)

    @patch('core.views.MusicBrainzClient.search_songs', return_value=[])
    @patch('core.views.AudiusClient.search_tracks')
    def test_guest_can_request_an_audius_song(self, audius, musicbrainz):
        audius.return_value = [self.track]
        venue = Venue.objects.create(name='Audius venue')
        choose_venue(self.client, venue)
        self.client.get(reverse('venue_song_search', args=[venue.slug]), {'q': 'Playable'})
        self.client.post(reverse('venue_request_song', args=[venue.slug, 'audius:abc12']))
        self.assertEqual(SongRequest.objects.get().song_id_id, 'audius:abc12')

    @patch('core.views.AudiusClient.search_tracks', side_effect=AudiusError('down'))
    def test_audius_failure_keeps_song_information_results(self, audius):
        Song.objects.create(id='cached-info', title='Cached tune', artist='Artist')
        response = self.client.get(reverse('song_search'), {'q': 'Cached'})
        self.assertContains(response, 'Playable song search is temporarily unavailable')
        self.assertContains(response, 'Cached tune')

    def test_playback_source_must_name_provider_and_track(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Song.objects.create(id='half-source', title='T', artist='A', playback_provider=Song.PlaybackProvider.AUDIUS)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Song.objects.create(id='half-source', title='T', artist='A', playback_id='abc12')


class VenuePlayerTests(TestCase):
    def setUp(self):
        self.staff = make_user('player_staff', roles.STAFF)
        self.venue = Venue.objects.create(name='Player venue')
        self.venue.staff.add(self.staff)
        self.client.force_login(self.staff)
        self.next_url = reverse('venue_player_next', args=[self.venue.slug])

    def approve(self, song_id, title, playable=True):
        song = Song.objects.create(
            id=song_id, title=title, artist='Artist',
            playback_provider=Song.PlaybackProvider.AUDIUS if playable else '',
            playback_id=song_id.removeprefix('audius:') if playable else '',
        )
        song_request = SongRequest.objects.create(song_id=song, venue_id=self.venue)
        update_request_status(self.venue, song_request.pk, SongRequest.APPROVED)
        return Queue.objects.get(song_request_id=song_request)

    def finished_url(self, entry):
        return reverse('venue_player_finished', args=[self.venue.slug, entry.pk])

    def status(self, entry):
        return SongRequest.objects.get(pk=entry.song_request_id_id).status

    def test_only_staff_of_the_venue_can_use_the_player(self):
        entry = self.approve('audius:abc12', 'Playable')
        urls = [reverse('venue_player', args=[self.venue.slug]), self.next_url]
        self.client.logout()
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 302)
        self.client.force_login(make_user('player_customer', roles.CUSTOMER))
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(make_user('other_staff', roles.STAFF))
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(self.finished_url(entry)).status_code, 403)
        self.assertEqual(self.status(entry), SongRequest.APPROVED)

    def test_dashboard_links_player_and_labels_sources(self):
        self.approve('audius:abc12', 'Playable')
        self.approve('mb-only', 'Info only', playable=False)
        response = self.client.get(reverse('venue_staff_dashboard', args=[self.venue.slug]))
        self.assertContains(response, reverse('venue_player', args=[self.venue.slug]))
        self.assertContains(response, 'Plays in the venue player (Audius)')
        self.assertContains(response, 'No playable source')

    def test_opening_the_player_and_loading_a_song_do_not_change_status(self):
        entry = self.approve('audius:abc12', 'Playable')
        response = self.client.get(reverse('venue_player', args=[self.venue.slug]))
        self.assertContains(response, 'Start')
        self.assertContains(response, self.next_url)
        data = self.client.get(self.next_url).json()
        self.assertEqual(data['entry']['stream_url'], 'https://api.audius.co/v1/tracks/abc12/stream')
        self.assertEqual(data['entry']['finished_url'], self.finished_url(entry))
        self.assertEqual(self.status(entry), SongRequest.APPROVED)
        self.assertTrue(Queue.objects.filter(pk=entry.pk).exists())

    def test_next_passes_over_unplayable_songs_and_lists_them(self):
        info_only = self.approve('mb-only', 'Info only', playable=False)
        self.approve('audius:abc12', 'Playable')
        data = self.client.get(self.next_url).json()
        self.assertEqual(data['entry']['title'], 'Playable')
        self.assertEqual(data['unplayable'], [{'entry_id': info_only.pk, 'title': 'Info only', 'artist': 'Artist'}])
        self.assertEqual(self.status(info_only), SongRequest.APPROVED)

    def test_next_follows_priority_and_excludes_failed_songs(self):
        first = self.approve('audius:first', 'First')
        boosted = self.approve('audius:boosted', 'Boosted')
        set_queue_priority(self.venue, boosted.pk, 5)
        self.assertEqual(self.client.get(self.next_url).json()['entry']['entry_id'], boosted.pk)
        data = self.client.get(self.next_url, {'exclude': f'{boosted.pk},junk'}).json()
        self.assertEqual(data['entry']['entry_id'], first.pk)
        data = self.client.get(self.next_url, {'exclude': f'{boosted.pk},{first.pk}'}).json()
        self.assertIsNone(data['entry'])

    def test_finished_song_is_marked_played_and_the_queue_advances(self):
        first = self.approve('audius:first', 'First')
        second = self.approve('audius:second', 'Second')
        response = self.client.post(self.finished_url(first))
        self.assertEqual(response.json(), {'status': SongRequest.PLAYED})
        self.assertEqual(self.status(first), SongRequest.PLAYED)
        self.assertFalse(Queue.objects.filter(pk=first.pk).exists())
        self.assertEqual(self.client.get(self.next_url).json()['entry']['entry_id'], second.pk)
        self.client.post(self.finished_url(second))
        self.assertIsNone(self.client.get(self.next_url).json()['entry'])

    def test_finished_requires_post_and_a_playable_source(self):
        playable = self.approve('audius:abc12', 'Playable')
        info_only = self.approve('mb-only', 'Info only', playable=False)
        self.assertEqual(self.client.get(self.finished_url(playable)).status_code, 405)
        self.assertEqual(self.client.post(self.finished_url(info_only)).status_code, 400)
        self.assertEqual(self.status(playable), SongRequest.APPROVED)
        self.assertEqual(self.status(info_only), SongRequest.APPROVED)

    def test_finishing_a_song_staff_already_removed_is_a_conflict(self):
        entry = self.approve('audius:abc12', 'Playable')
        update_request_status(self.venue, entry.song_request_id_id, SongRequest.REMOVED)
        self.assertEqual(self.client.post(self.finished_url(entry)).status_code, 409)
        self.assertEqual(self.status(entry), SongRequest.REMOVED)

    def test_another_venue_cannot_finish_this_venues_song(self):
        entry = self.approve('audius:abc12', 'Playable')
        other = Venue.objects.create(name='Other player venue')
        other.staff.add(self.staff)
        url = reverse('venue_player_finished', args=[other.slug, entry.pk])
        self.assertEqual(self.client.post(url).status_code, 409)
        self.assertEqual(self.status(entry), SongRequest.APPROVED)


class VenueDashboardOwnerControlTests(TestCase):
    def setUp(self):
        self.owner = make_user('dash_owner', roles.OWNER)
        self.staff = make_user('dash_staff', roles.STAFF)
        self.venue = Venue.objects.create(name='Dashboard venue', owner=self.owner)
        self.venue.staff.add(self.staff)
        self.other_owner = make_user('dash_other_owner', roles.OWNER)
        self.other = Venue.objects.create(name='Other dashboard venue', owner=self.other_owner)
        self.song = Song.objects.create(id='dash-song', title='Dash song', artist='Artist')
        self.dashboard = reverse('venue_staff_dashboard', args=[self.venue.slug])

    def post(self, name, data=None, *args):
        return self.client.post(reverse(name, args=[self.venue.slug, *args]), data or {}, follow=True)

    def owner_actions(self):
        return [
            ('venue_add_staff', {'username': 'dash_new'}, ()),
            ('venue_remove_staff', {}, (self.staff.pk,)),
            ('venue_music_rules', {'unknown_policy': 'ACCEPT', 'allow_explicit': 'on'}, ()),
            ('venue_genre_rules', {'action': 'add', 'genre': 'Jazz', 'rule': 'block'}, ()),
            ('venue_blocked_songs', {'action': 'add', 'song_id': self.song.pk}, ()),
        ]

    def test_owner_panels_are_shown_only_to_the_venue_owner(self):
        admin = User.objects.create_superuser('dash_admin', password=PASSWORD)
        # Request counts are shown to all staff now; owners also get the Venue settings section.
        owner_only = ['Venue settings', 'Users &amp; Roles', 'Music rules',
                      reverse('venue_add_staff', args=[self.venue.slug]),
                      reverse('venue_music_rules', args=[self.venue.slug])]
        # Having the Owner role does not make someone the owner of a venue they only staff.
        self.venue.staff.add(self.other_owner)
        for user, is_owner in ((self.owner, True), (admin, True), (self.staff, False), (self.other_owner, False)):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                page = self.client.get(self.dashboard)
                self.assertContains(page, 'Approved queue')
                for text in owner_only:
                    check = self.assertContains if is_owner else self.assertNotContains
                    check(page, text)
                if not is_owner:
                    self.assertNotIn('users', page.context)

    def test_only_the_venue_owner_can_use_owner_actions(self):
        make_user('dash_new', roles.CUSTOMER)
        SongRequest.objects.create(song_id=self.song, venue_id=self.venue)
        for user in (self.staff, self.other_owner):
            self.client.force_login(user)
            for name, data, args in self.owner_actions():
                with self.subTest(user=user.username, action=name):
                    self.assertEqual(self.post(name, data, *args).status_code, 403)
        self.client.logout()
        for name, data, args in self.owner_actions():
            response = self.client.post(reverse(name, args=[self.venue.slug, *args]), data)
            self.assertIn(reverse('login'), response['Location'])
        self.assertEqual(list(self.venue.staff.all()), [self.staff])
        self.assertFalse(VenueConfig.objects.exists())
        self.assertFalse(venueGenreFilter.objects.exists())
        self.assertFalse(VenueSongBlacklist.objects.exists())

    def test_owner_actions_require_post(self):
        self.client.force_login(self.owner)
        for name, _, args in self.owner_actions():
            with self.subTest(action=name):
                self.assertEqual(self.client.get(reverse(name, args=[self.venue.slug, *args])).status_code, 405)

    def test_owner_can_add_an_existing_account_as_staff(self):
        newcomer = make_user('dash_new', roles.CUSTOMER)
        self.client.force_login(self.owner)
        self.post('venue_add_staff', {'username': 'dash_new'})
        self.assertTrue(self.venue.staff.filter(pk=newcomer.pk).exists())
        self.assertEqual(roles.get_role(newcomer), roles.STAFF)

    def test_owner_cannot_add_protected_or_unknown_accounts(self):
        elsewhere = make_user('dash_elsewhere', roles.CUSTOMER)
        self.other.staff.add(elsewhere)
        User.objects.create_superuser('dash_root', password=PASSWORD)
        self.client.force_login(self.owner)
        for username in ('nobody', 'dash_owner', 'dash_other_owner', 'dash_root', 'dash_elsewhere'):
            with self.subTest(username=username):
                self.post('venue_add_staff', {'username': username})
        self.assertEqual(list(self.venue.staff.all()), [self.staff])
        self.assertEqual(roles.get_role(self.other_owner), roles.OWNER)
        self.assertEqual(roles.get_role(elsewhere), roles.CUSTOMER)

    def test_removing_staff_ends_access_without_affecting_other_venues(self):
        shared = make_user('dash_shared', roles.STAFF)
        self.venue.staff.add(shared)
        self.other.staff.add(shared)
        self.client.force_login(self.owner)
        self.post('venue_remove_staff', None, self.staff.pk)
        self.post('venue_remove_staff', None, shared.pk)
        self.assertFalse(self.venue.staff.exists())
        self.assertEqual(roles.get_role(self.staff), roles.CUSTOMER)
        self.assertEqual(roles.get_role(shared), roles.STAFF)
        self.assertTrue(self.other.staff.filter(pk=shared.pk).exists())
        self.assertEqual(self.post('venue_remove_staff', None, self.owner.pk).status_code, 403)

    def test_owner_can_save_music_rules_and_bad_ranges_are_refused(self):
        self.client.force_login(self.owner)
        self.post('venue_music_rules', {'min_bpm': '80', 'max_bpm': '120', 'allow_explicit': 'on',
                                        'unknown_policy': 'ACCEPT'})
        response = self.post('venue_music_rules', {'min_bpm': '150', 'max_bpm': '90', 'unknown_policy': 'REJECT'})
        self.assertContains(response, 'Minimum BPM cannot be higher than maximum BPM.')
        config = VenueConfig.objects.get(venue=self.venue)
        self.assertEqual((config.min_bpm, config.max_bpm, config.allow_explicit, config.unknown_policy),
                         (80, 120, True, 'ACCEPT'))

    def test_owner_can_manage_genre_rules(self):
        foreign = venueGenreFilter.objects.create(venue_id=self.other, genre='Rock')
        self.client.force_login(self.owner)
        self.post('venue_genre_rules', {'action': 'add', 'genre': 'Jazz', 'rule': 'block'})
        self.post('venue_genre_rules', {'action': 'add', 'genre': ' jazz ', 'rule': 'allow'})
        rule = venueGenreFilter.objects.get(venue_id=self.venue)
        self.assertEqual((rule.genre, rule.is_allowed), ('Jazz', True))
        self.assertEqual(self.post('venue_genre_rules', {'action': 'remove', 'rule_id': foreign.pk}).status_code, 404)
        self.post('venue_genre_rules', {'action': 'remove', 'rule_id': rule.pk})
        self.assertEqual(list(venueGenreFilter.objects.all()), [foreign])

    def test_owner_can_block_and_unblock_requested_songs(self):
        unrequested = Song.objects.create(id='dash-unrequested', title='Never asked', artist='Artist')
        SongRequest.objects.create(song_id=self.song, venue_id=self.venue)
        self.client.force_login(self.owner)
        self.post('venue_blocked_songs', {'action': 'add', 'song_id': unrequested.pk})
        self.assertFalse(VenueSongBlacklist.objects.exists())
        self.post('venue_blocked_songs', {'action': 'add', 'song_id': self.song.pk})
        entry = VenueSongBlacklist.objects.get(venue_id=self.venue, song_id=self.song)
        self.assertEqual(evaluate_request(self.venue, self.song).outcome, SongDecision.Outcome.REJECT)
        self.post('venue_blocked_songs', {'action': 'remove', 'entry_id': entry.pk})
        self.assertFalse(VenueSongBlacklist.objects.exists())


class RuleOutcomeTests(TestCase):
    """What guests and staff see for accepted, reviewed and declined requests."""

    def setUp(self):
        self.staff = make_user('outcome_staff', roles.STAFF)
        self.venue = Venue.objects.create(name='Outcome venue')
        self.venue.staff.add(self.staff)
        VenueConfig.objects.create(venue=self.venue, min_bpm=80, max_bpm=120)
        self.fits = self.song('fits', bpm=100)
        self.too_fast = self.song('too-fast', bpm=160)
        self.unverified = Song.objects.create(id='outcome-unverified', title='Unverified tune', artist='Artist')
        self.client.get(reverse('select_venue', args=[self.venue.slug]))

    def song(self, key, bpm):
        song = Song.objects.create(id=f'outcome-{key}', title=f'{key} tune', artist='Artist')
        write_signal(song, 'tempo', 'manual-verified:test', number=bpm)
        write_signal(song, 'explicit', 'manual-verified:test', number=0)
        return song

    def request(self, song):
        return self.client.post(reverse('venue_request_song', args=[self.venue.slug, song.pk]), follow=True)

    def staff_dashboard(self):
        staff_client = self.client_class()
        staff_client.force_login(self.staff)
        return staff_client.get(reverse('venue_staff_dashboard', args=[self.venue.slug]))

    def test_accepted_song_joins_the_queue_without_review(self):
        self.assertContains(self.request(self.fits), 'was accepted and is in the queue')
        song_request = SongRequest.objects.get(song_id=self.fits)
        self.assertEqual(song_request.status, SongRequest.APPROVED)
        self.assertTrue(Queue.objects.filter(venue_id=self.venue, song_request_id=song_request).exists())

    def test_review_reasons_are_readable_for_guest_and_staff(self):
        self.assertContains(self.request(self.unverified),
                            'needs staff review: Explicit content not verified; Tempo (BPM) not verified')
        self.assertEqual(SongRequest.objects.get(song_id=self.unverified).status, SongRequest.PENDING)
        dashboard = self.staff_dashboard()
        self.assertContains(dashboard, 'Why: Explicit content not verified; Tempo (BPM) not verified')
        self.assertNotContains(dashboard, 'bpm_unknown')

    def test_declined_request_is_kept_and_shown_to_guest_and_staff(self):
        response = self.request(self.too_fast)
        self.assertContains(response, "music settings: Tempo (BPM) is outside the venue&#x27;s range")
        song_request = SongRequest.objects.get(song_id=self.too_fast)
        self.assertEqual(song_request.status, SongRequest.REJECTED)
        self.assertFalse(Queue.objects.filter(song_request_id=song_request).exists())
        mine = self.client.get(reverse('venue_customer_dashboard', args=[self.venue.slug]))
        self.assertContains(mine, 'too-fast tune')
        self.assertContains(mine, "Declined by the venue's music rules: Tempo (BPM) is outside the venue&#x27;s range")
        dashboard = self.staff_dashboard()
        self.assertContains(dashboard, 'Rejected: declined automatically by music rules')
        self.assertNotContains(dashboard, 'bpm_out_of_range')

    def test_declined_request_cannot_be_approved_and_does_not_count_toward_the_limit(self):
        self.request(self.too_fast)
        song_request = SongRequest.objects.get(song_id=self.too_fast)
        with self.assertRaises(ValueError):
            update_request_status(self.venue, song_request.pk, SongRequest.APPROVED)
        self.assertContains(self.request(self.fits), 'was accepted and is in the queue')

    def test_guest_sees_why_a_request_waits_for_review(self):
        self.request(self.unverified)
        mine = self.client.get(reverse('venue_customer_dashboard', args=[self.venue.slug]))
        self.assertContains(mine, 'Waiting for staff review: Explicit content not verified; Tempo (BPM) not verified')

    def test_declined_requests_stay_with_their_venue(self):
        other = Venue.objects.create(name='Other outcome venue')
        VenueConfig.objects.create(venue=other, min_bpm=80, max_bpm=120)
        self.client.post(reverse('venue_request_song', args=[other.slug, self.too_fast.pk]))
        self.assertNotContains(self.staff_dashboard(), 'too-fast tune')

    def test_queued_songs_count_toward_the_limit_and_cannot_be_repeated(self):
        from core.views import MAX_PENDING_PER_PATRON

        self.request(self.fits)
        self.assertContains(self.request(self.fits), 'is already in the queue from your request')
        for i in range(MAX_PENDING_PER_PATRON):
            self.request(self.song(f'extra-{i}', bpm=100))
        waiting = SongRequest.objects.filter(venue_id=self.venue, status__in=[SongRequest.PENDING, SongRequest.APPROVED])
        self.assertEqual(waiting.count(), MAX_PENDING_PER_PATRON)

    def test_my_requests_explains_whose_requests_it_shows(self):
        mine = self.client.get(reverse('venue_customer_dashboard', args=[self.venue.slug]))
        self.assertContains(mine, 'Shows requests sent to Outcome venue from this device.')

    def test_unknown_reason_codes_fall_back_to_plain_words(self):
        decision = SongDecision(reasons=['bpm_unknown', 'new_rule_code'])
        self.assertEqual(decision.reason_labels, ['Tempo (BPM) not verified', 'New rule code'])


class VenueSwitcherTests(TestCase):
    def setUp(self):
        self.owner = make_user('switch_owner', roles.OWNER)
        self.first = Venue.objects.create(name='First club', owner=self.owner)
        self.second = Venue.objects.create(name='Second club', owner=self.owner)
        self.unrelated = Venue.objects.create(name='Unrelated club')

    def dashboard(self, user, venue):
        self.client.force_login(user)
        return self.client.get(reverse('venue_staff_dashboard', args=[venue.slug]))

    def test_owner_can_switch_between_their_venues(self):
        response = self.dashboard(self.owner, self.first)
        self.assertContains(response, 'Your venues:')
        self.assertContains(response, reverse('venue_staff_dashboard', args=[self.second.slug]))
        self.assertContains(response, '<span class="status-pill" aria-current="page">First club</span>', html=True)
        self.assertNotContains(response, 'Unrelated club')

    def test_switching_remembers_the_chosen_venue(self):
        self.dashboard(self.owner, self.second)
        self.assertEqual(self.client.session['venue_slug'], self.second.slug)

    def test_staff_with_one_venue_sees_no_switcher(self):
        staff = make_user('switch_staff', roles.STAFF)
        self.first.staff.add(staff)
        self.assertNotContains(self.dashboard(staff, self.first), 'Your venues:')


def itunes_item(track_id=1001, **overrides):
    """A raw iTunes Search result for a playable song unless overridden."""
    item = {
        'wrapperType': 'track', 'kind': 'song', 'trackId': track_id, 'trackName': 'Clean Song',
        'artistName': 'Catalog Artist', 'collectionName': 'The Album', 'primaryGenreName': 'Pop',
        'trackExplicitness': 'notExplicit', 'trackTimeMillis': 201500, 'releaseDate': '2020-03-27T12:00:00Z',
        'previewUrl': f'https://audio-ssl.itunes.apple.com/itunes-assets/preview/{track_id}.m4a',
        'artworkUrl100': 'https://is1-ssl.mzstatic.com/image/thumb/Music/art/100x100bb.jpg',
        'trackViewUrl': f'https://music.apple.com/us/album/the-album/1?i={track_id}',
    }
    item.update(overrides)
    return item


class ITunesClientTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    @patch('core.services.itunes.requests.get')
    def test_keeps_playable_songs_with_their_details(self, get):
        get.return_value.json.return_value = {'results': [
            itunes_item(1),
            itunes_item(2, kind='music-video'),
            itunes_item(3, previewUrl='http://audio-ssl.itunes.apple.com/x.m4a'),
            itunes_item(4, previewUrl='https://evil.example/itunes.apple.com/x.m4a'),
            itunes_item(5, trackName=' '),
            itunes_item('6'),
            'not a song',
        ]}
        tracks = ITunesClient().search_tracks('song')
        self.assertEqual([t['id'] for t in tracks], ['1'])
        track = tracks[0]
        self.assertEqual((track['album'], track['genre'], track['release_year'], track['duration_ms']),
                         ('The Album', 'Pop', 2020, 201500))
        self.assertTrue(track['artwork_url'].endswith('/300x300bb.jpg'))
        self.assertTrue(track['store_url'].startswith('https://music.apple.com/'))

    @patch('core.services.itunes.requests.get')
    def test_repeat_searches_are_served_from_the_cache(self, get):
        get.return_value.json.return_value = {'results': [itunes_item()]}
        ITunesClient().search_tracks('Clean Song')
        ITunesClient().search_tracks('  clean song ')
        self.assertEqual(get.call_count, 1)

    @patch('core.services.itunes.requests.get')
    def test_rate_limits_and_bad_responses_raise_itunes_error(self, get):
        get.return_value.raise_for_status.side_effect = requests.HTTPError('429')
        with self.assertRaises(ITunesError):
            ITunesClient().search_tracks('limited')
        get.return_value.raise_for_status.side_effect = None
        get.return_value.json.side_effect = ValueError('not json')
        with self.assertRaises(ITunesError):
            ITunesClient().search_tracks('broken')

    def test_explicit_labels_map_to_rule_values(self):
        from core.services.itunes import explicit_flag

        self.assertEqual([explicit_flag(v) for v in ('explicit', 'cleaned', 'notExplicit', '')],
                         [True, False, False, None])


@override_settings(SEARCH_PROVIDERS=['itunes'])
class ITunesSearchTests(TestCase):
    def setUp(self):
        cache.clear()
        self.venue = Venue.objects.create(name='iTunes venue')
        self.client.get(reverse('select_venue', args=[self.venue.slug]))

    def search(self, *items, q='Clean Song'):
        with patch('core.services.itunes.requests.get') as get:
            get.return_value.json.return_value = {'results': list(items)}
            return self.client.get(reverse('venue_song_search', args=[self.venue.slug]), {'q': q})

    def test_results_show_artwork_details_and_preview(self):
        response = self.search(itunes_item(1001))
        song = Song.objects.get(pk='itunes:1001')
        self.assertEqual((song.playback_provider, song.album, song.release_year), ('itunes', 'The Album', 2020))
        self.assertContains(response, song.preview_url)
        self.assertContains(response, song.artwork_url)
        self.assertContains(response, '30-sec preview')
        self.assertContains(response, 'The Album · 2020 · 3:22')
        self.assertNotContains(response, 'music.apple.com')
        self.assertNotContains(response, 'Search more songs')

    def test_catalog_genre_and_explicit_label_are_trusted_features(self):
        self.search(itunes_item(1001, trackExplicitness='cleaned'))
        song = Song.objects.get(pk='itunes:1001')
        profile = resolve_profile(song)
        self.assertEqual((profile['genre'].source, profile['genre'].value_text, profile['explicit'].value_num),
                         ('itunes', 'Pop', 0))
        self.assertEqual(evaluate_request(self.venue, song).outcome, SongDecision.Outcome.ACCEPT)

    def test_manually_verified_details_are_not_overwritten(self):
        song = Song.objects.create(id='itunes:1001', title='Clean Song', artist='Catalog Artist')
        write_signal(song, 'genre', 'manual-verified:liner notes', text='Jazz')
        write_signal(song, 'tempo', 'manual-verified:liner notes', number=90)
        self.search(itunes_item(1001))
        profile = resolve_profile(song)
        self.assertEqual((profile['genre'].source, profile['genre'].value_text, profile['tempo'].value_num),
                         ('manual-verified:liner notes', 'Jazz', 90))

    def test_blocked_genre_is_declined_and_a_fitting_song_is_queued(self):
        venueGenreFilter.objects.create(venue_id=self.venue, genre='hip-hop/rap', is_allowed=False)
        self.search(itunes_item(1, primaryGenreName='Hip-Hop/Rap'), itunes_item(2, trackName='Pop Song'))
        declined = self.client.post(reverse('venue_request_song', args=[self.venue.slug, 'itunes:1']), follow=True)
        self.assertContains(declined, "Genre isn&#x27;t allowed here")
        self.client.post(reverse('venue_request_song', args=[self.venue.slug, 'itunes:2']))
        self.assertEqual(SongRequest.objects.get(song_id='itunes:1').status, SongRequest.REJECTED)
        self.assertTrue(Queue.objects.filter(song_request_id__song_id='itunes:2').exists())

    def test_songs_from_switched_off_providers_are_hidden(self):
        Song.objects.create(id='mb-clean', title='Clean Song', artist='Old MusicBrainz Row')
        response = self.search()
        self.assertNotContains(response, 'Old MusicBrainz Row')

    def test_unreachable_catalog_shows_a_notice_and_saved_songs(self):
        self.search(itunes_item(1001))
        cache.clear()
        with patch('core.services.itunes.requests.get', side_effect=requests.ConnectionError()):
            response = self.client.get(reverse('venue_song_search', args=[self.venue.slug]), {'q': 'Clean Song'})
        self.assertContains(response, 'Playable song search is temporarily unavailable')
        self.assertContains(response, 'Clean Song')

    def test_player_receives_artwork_and_preview_details(self):
        staff = make_user('itunes_staff', roles.STAFF)
        self.venue.staff.add(staff)
        self.search(itunes_item(1001))
        self.client.post(reverse('venue_request_song', args=[self.venue.slug, 'itunes:1001']))
        self.client.force_login(staff)
        entry = self.client.get(reverse('venue_player_next', args=[self.venue.slug])).json()['entry']
        song = Song.objects.get(pk='itunes:1001')
        self.assertEqual(entry['stream_url'], song.preview_url)
        self.assertEqual((entry['artwork_url'], entry['album'], entry['is_preview']), (song.artwork_url, 'The Album', True))
        self.assertEqual(self.client.post(entry['finished_url']).json(), {'status': SongRequest.PLAYED})


class VenueDashboardLayoutTests(TestCase):
    def setUp(self):
        self.staff = make_user('layout_staff', roles.STAFF)
        self.venue = Venue.objects.create(name='Layout venue')
        self.venue.staff.add(self.staff)
        self.client.force_login(self.staff)
        self.url = reverse('venue_staff_dashboard', args=[self.venue.slug])
        self.status_url = reverse('venue_dashboard_status', args=[self.venue.slug])

    def make_request(self, key, status=SongRequest.PENDING):
        song = Song.objects.create(id=f'layout-{key}', title=f'{key} tune', artist='Artist')
        song_request = SongRequest.objects.create(song_id=song, venue_id=self.venue)
        if status == SongRequest.APPROVED:
            update_request_status(self.venue, song_request.pk, SongRequest.APPROVED)
        return song_request

    def test_pending_requests_are_listed_oldest_first_with_counts(self):
        self.make_request('first')
        self.make_request('second')
        self.make_request('queued', SongRequest.APPROVED)
        response = self.client.get(self.url)
        self.assertEqual([r.song_id.title for r in response.context['needs_review']], ['first tune', 'second tune'])
        self.assertEqual(response.context['counts'][SongRequest.PENDING], 2)
        self.assertContains(response, 'Up next')
        self.assertContains(response, 'Pause new requests')

    def test_empty_dashboard_has_friendly_empty_states(self):
        response = self.client.get(self.url)
        self.assertContains(response, 'All caught up')
        self.assertContains(response, 'The queue is empty')

    def test_status_signature_changes_when_requests_or_queue_change(self):
        first = self.client.get(self.status_url).json()['signature']
        song_request = self.make_request('new')
        second = self.client.get(self.status_url).json()['signature']
        update_request_status(self.venue, song_request.pk, SongRequest.APPROVED)
        third = self.client.get(self.status_url).json()['signature']
        self.assertEqual(len({first, second, third}), 3)
        self.assertEqual(self.client.get(self.url).context['signature'], third)

    def test_status_endpoint_is_limited_to_the_venue_team(self):
        self.client.force_login(make_user('layout_outsider', roles.STAFF))
        self.assertEqual(self.client.get(self.status_url).status_code, 403)


class VibeProfileTests(TestCase):
    def setUp(self):
        self.owner = make_user('vibe_settings_owner', roles.OWNER)
        self.venue = Venue.objects.create(name='Listening room', owner=self.owner)
        self.vibe = VenueVibe.objects.create(venue=self.venue, min_bpm=80, max_bpm=110)
        self.song = Song.objects.create(id='profile-song', title='Example', artist='Artist')
        write_signal(self.song, 'explicit', 'itunes', number=0)

    def test_half_time_matches_at_reduced_confidence(self):
        write_signal(self.song, 'tempo', ANALYZER_VERSION, number=172, alternatives=(86, 344), confidence=.8)
        result = evaluate_request(self.venue, self.song)
        self.assertEqual(result.outcome, 'ACCEPT')
        self.assertEqual(result.inputs['components']['tempo']['matched_value'], 86)
        self.assertAlmostEqual(result.inputs['coverage'], .68)
        self.vibe.half_time_counts = False
        self.vibe.save()
        result = evaluate_request(self.venue, self.song)
        self.assertEqual(result.outcome, 'REJECT')
        self.assertEqual(result.inputs['score'], 0)

    def test_energy_distance_and_thresholds_explain_decisions(self):
        self.vibe.min_bpm = self.vibe.max_bpm = None
        self.vibe.max_energy = .6
        self.vibe.save()
        for energy, outcome in ((.5, 'ACCEPT'), (.66, 'REVIEW'), (.9, 'REJECT')):
            write_signal(self.song, 'energy', ANALYZER_VERSION, number=energy)
            result = evaluate_request(self.venue, self.song)
            self.assertEqual(result.outcome, outcome)
        self.assertEqual(result.reasons, ['energy_above_range'])
        self.vibe.strictness = 'relaxed'
        self.vibe.save()
        write_signal(self.song, 'energy', ANALYZER_VERSION, number=.66)
        self.assertEqual(evaluate_request(self.venue, self.song).outcome, 'ACCEPT')

    def test_coverage_and_hard_genre_family_rules(self):
        write_signal(self.song, 'tempo', ANALYZER_VERSION, number=90, confidence=.2)
        self.assertEqual(evaluate_request(self.venue, self.song).reasons, ['vibe_low_coverage'])
        config = VenueConfig.objects.create(venue=self.venue, unknown_policy='ACCEPT')
        self.assertEqual(evaluate_request(self.venue, self.song).outcome, 'ACCEPT')
        config.unknown_policy = 'REJECT'
        config.save()
        self.assertEqual(evaluate_request(self.venue, self.song).outcome, 'REJECT')
        write_signal(self.song, 'tempo', ANALYZER_VERSION, number=90, confidence=.95)
        write_signal(self.song, 'genre', 'itunes', text='Hip-Hop/Rap')
        venueGenreFilter.objects.create(venue_id=self.venue, genre='family:hip-hop', is_allowed=False)
        result = evaluate_request(self.venue, self.song)
        self.assertEqual(result.outcome, 'REJECT')
        self.assertIn('genre_not_allowed', result.reasons)

    def test_profile_priority_and_freshness(self):
        old = timezone.now() - timedelta(days=91)
        write_signal(self.song, 'tempo', 'itunes', number=100)
        write_signal(self.song, 'tempo', 'librosa:old', number=150)
        write_signal(self.song, 'tempo', ANALYZER_VERSION, number=86, measured_at=old)
        write_signal(self.song, 'energy', 'manual-verified:old', number=.1, measured_at=old)
        write_signal(self.song, 'genre', 'itunes', text='Rock', measured_at=old)
        self.assertEqual(resolve_profile(self.song)['tempo'].value_num, 86)
        self.assertNotIn('genre', resolve_profile(self.song))
        self.assertNotIn('energy', resolve_profile(self.song))
        write_signal(self.song, 'tempo', 'manual-verified:tapped', number=94)
        self.assertEqual(resolve_profile(self.song)['tempo'].value_num, 94)

    def test_owner_can_load_preset_test_unsaved_settings_and_save(self):
        url = reverse('venue_vibe', args=[self.venue.slug])
        self.client.force_login(make_user('different_vibe_owner', roles.OWNER))
        self.assertEqual(self.client.post(url, {'action': 'save'}).status_code, 403)
        self.client.force_login(self.owner)
        response = self.client.post(url, {'action': 'preset', 'preset': 'lounge'})
        self.assertEqual(response.context['vibe_form']['min_energy'].value(), .35)
        data = {'preset': 'lounge', 'strictness': 'balanced', 'min_bpm': '85', 'max_bpm': '120',
                'half_time_counts': 'on', 'min_energy': '.35', 'max_energy': '.70'}
        response = self.client.post(url, {**data, 'action': 'test', 'song_id': self.song.pk})
        self.assertContains(response, 'Coverage')
        self.assertFalse(SongRequest.objects.exists())
        self.assertFalse(SongDecision.objects.exists())
        self.assertEqual(self.client.post(url, {**data, 'action': 'save', 'min_energy': '.9'}).status_code, 400)
        self.assertEqual(self.client.post(url, {**data, 'action': 'save'}).status_code, 302)
        self.vibe.refresh_from_db()
        self.assertEqual((self.vibe.version, self.vibe.min_energy, self.vibe.min_bpm), (2, .35, 85))

    @patch('core.services.song_analysis.analyze_preview')
    def test_request_analyzes_and_reuses_a_shared_profile(self, analyzer):
        from core.services.audio_analysis import AudioFeatures
        from core.services.playback import save_itunes_song

        track = ITunesClient._normalize(itunes_item(1001))
        song = save_itunes_song(track)
        analyzer.return_value = AudioFeatures(90, .9, (45, 180), .5, -12, .7)
        self.client.post(reverse('venue_request_song', args=[self.venue.slug, song.pk]))
        request = SongRequest.objects.get(song_id=song)
        self.assertEqual(request.status, SongRequest.APPROVED)
        snapshot = request.decisions.get().inputs
        self.assertEqual(snapshot['score'], 1)
        self.assertEqual(snapshot['vibe_version'], self.vibe.version)
        self.assertEqual(snapshot['analyzer_version'], ANALYZER_VERSION)
        save_itunes_song(track)
        self.assertEqual(resolve_profile(song)['energy'].value_num, .5)
        analyzer.assert_called_once()


class SyntheticAudioTests(SimpleTestCase):
    def test_synthetic_clicks_noise_and_silence(self):
        import numpy as np
        from core.services.audio_analysis import SAMPLE_RATE, analyze_samples
        rng = np.random.default_rng(9)
        sample_count = SAMPLE_RATE * 14
        audio = np.zeros(sample_count, dtype=np.float32)
        for at in range(0, sample_count, SAMPLE_RATE // 2):
            audio[at:at+350] = rng.normal(0, .2, 350)
        clicks = analyze_samples(audio)
        self.assertLess(min(abs(x - 120) for x in (clicks.tempo, *clicks.candidates)), 2)
        self.assertGreater(clicks.tempo_confidence, .5)
        self.assertEqual(len(clicks.candidates), 2)
        noise = analyze_samples(rng.normal(0, .25, sample_count).astype('float32'))
        quiet = analyze_samples((.001 * np.sin(np.arange(sample_count) * .06)).astype('float32'))
        self.assertGreater(noise.energy, quiet.energy)
        self.assertEqual(analyze_samples(np.zeros_like(audio)).energy, 0)

    def test_download_rejects_invalid_inputs(self):
        from time import monotonic
        from core.services.audio_analysis import AnalysisError, MAX_BYTES, download_preview
        with self.assertRaises(AnalysisError):
            download_preview('http://itunes.apple.com/a', monotonic() + 1)
        with self.assertRaises(AnalysisError):
            download_preview('https://itunes.apple.com.example.com/a', monotonic() + 1)
        with patch('core.services.audio_analysis.requests.get') as get:
            response = get.return_value.__enter__.return_value
            for status, content_type, length in ((404, 'audio/x-m4p', 1), (200, 'text/html', 1),
                                                 (200, 'audio/x-m4p', MAX_BYTES + 1)):
                response.status_code = status
                response.headers = {'Content-Type': content_type, 'Content-Length': str(length)}
                with self.assertRaises(AnalysisError):
                    download_preview('https://audio.itunes.apple.com/a', monotonic() + 1)

    def test_request_wait_has_a_deadline(self):
        from threading import Event
        from core.services.audio_analysis import AnalysisError, analyze_preview
        release = Event()
        with patch('core.services.audio_analysis._analyze_preview', side_effect=lambda *args: release.wait(1)):
            try:
                with self.assertRaisesMessage(AnalysisError, 'timed out'):
                    analyze_preview('https://audio.itunes.apple.com/a', limit=.01)
            finally:
                release.set()


class VibeReferenceTests(TestCase):
    def setUp(self):
        self.owner = make_user('ref_owner', roles.OWNER)
        self.venue = Venue.objects.create(name='New reference venue', owner=self.owner)
        self.client.force_login(self.owner)
        self.url = reverse('venue_vibe', args=[self.venue.slug])

    def test_references_suggest_ranges_and_never_play_is_scoped(self):
        from core.services.vibe_references import suggest_ranges

        for index, (tempo, energy) in enumerate(((90, .35), (100, .5), (110, .65))):
            song = Song.objects.create(id=f'reference-{index}', title=f'Reference {index}', artist='Artist')
            write_signal(song, 'tempo', ANALYZER_VERSION, number=tempo)
            write_signal(song, 'energy', ANALYZER_VERSION, number=energy)
            write_signal(song, 'explicit', 'itunes', number=0)
            self.assertEqual(self.client.post(self.url, {'action': 'reference', 'reference_id': song.pk}).status_code, 302)
        self.assertEqual(suggest_ranges(self.venue),
                         {'min_bpm': 87, 'max_bpm': 113, 'min_energy': .35, 'max_energy': .65})
        self.client.post(self.url, {'action': 'never', 'reference_id': song.pk})
        self.assertEqual(evaluate_request(self.venue, song).outcome, 'REJECT')
        self.assertEqual(evaluate_request(Venue.objects.create(name='Elsewhere'), song).outcome, 'ACCEPT')

    def test_initial_review_ends_after_twenty_eligible_requests(self):
        from core.services.vibe_engine import record_decision
        from core.services.vibe_references import learning_progress

        self.client.post(self.url, {'action': 'save', 'preset': 'custom', 'strictness': 'balanced'})
        vibe = VenueVibe.objects.get(venue=self.venue)
        song = Song.objects.create(id='learning-song', title='Song', artist='Artist')
        self.assertNotIn('learning_sample', evaluate_request(self.venue, song).inputs)
        write_signal(song, 'explicit', 'itunes', number=0)
        for index in range(20):
            self.assertEqual(learning_progress(vibe), index)
            decision = evaluate_request(self.venue, song)
            self.assertEqual(decision.reasons, ['vibe_learning_period'])
            record_decision(self.venue, song, decision)
        self.assertEqual(evaluate_request(self.venue, song).outcome, 'ACCEPT')


class VibeFeedbackTests(TestCase):
    def setUp(self):
        self.venue = Venue.objects.create(name='Learning venue')
        self.vibe = VenueVibe.objects.create(venue=self.venue, learning_mode='auto')
        self.staff = make_user('vibe_feedback_staff', roles.STAFF)
        self.venue.staff.add(self.staff)
        self.song = Song.objects.create(id='vibe-feedback', title='Song', artist='Artist')

    def test_staff_actions_and_completed_play_are_feedback(self):
        from core.models import VibeFeedback

        requests_to_approve = [
            SongRequest.objects.create(song_id=self.song, venue_id=self.venue) for _ in range(3)
        ]
        approve, remove, reject = requests_to_approve
        self.client.force_login(self.staff)
        for row in (approve, remove):
            self.client.post(reverse('venue_update_request', args=[self.venue.slug, row.pk]), {'status': 'APPROVED'})
        remove_entry = Queue.objects.get(song_request_id=remove)
        self.client.post(reverse('venue_change_queue', args=[self.venue.slug, remove_entry.pk]),
                         {'action': 'remove', 'reason': 'repetition'})
        self.client.post(reverse('venue_update_request', args=[self.venue.slug, reject.pk]),
                         {'status': 'REJECTED', 'reason': 'energy'})
        update_request_status(self.venue, approve.pk, SongRequest.PLAYED, staff_user=self.staff, playback_completed=True)
        rows = VibeFeedback.objects.order_by('pk').values_list('source', 'label', 'weight', 'reason')
        self.assertEqual(list(rows), [('approved', 1, 1, ''), ('approved', 1, 1, ''),
                                     ('removed', -1, 1, 'repetition'), ('rejected', -1, 1, 'energy'),
                                     ('played', 1, .3, '')])
        automatic = SongRequest.objects.create(song_id=self.song, venue_id=self.venue)
        update_request_status(self.venue, automatic.pk, SongRequest.APPROVED)
        self.assertFalse(VibeFeedback.objects.filter(request=automatic).exists())

    def test_suggestions_need_support_and_can_be_undone(self):
        from core.models import VibeFeedback
        from core.services.vibe_learning import apply_suggestion, suggestion_for, undo_suggestion

        for index in range(10):
            song = Song.objects.create(id=f'vibe-suggestion-{index}', title='Suggestion', artist='Artist')
            VibeFeedback.objects.create(venue=self.venue, song=song, label=1, weight=1, source='approved',
                                       score_at_time=.65, vibe_version=self.vibe.version)
            if index < 9:
                self.assertIsNone(suggestion_for(self.vibe))
        self.assertTrue(apply_suggestion(self.vibe, automatic=True))
        self.assertAlmostEqual(self.vibe.accept_threshold, .65)
        self.assertEqual(self.vibe.version, 2)
        self.assertFalse(apply_suggestion(self.vibe, automatic=True))
        self.assertTrue(undo_suggestion(self.vibe))
        self.assertIsNone(self.vibe.accept_threshold)
        self.assertEqual(self.vibe.version, 3)

    def test_centroid_weights_fade_and_hard_rules_win(self):
        from core.models import VibeFeedback
        from core.services.vibe_learning import learned_component, train_venue_model

        for index in range(30):
            VibeFeedback.objects.create(venue=self.venue, song=self.song, label=1 if index < 15 else -1,
                                       weight=1, source='approved' if index < 15 else 'rejected',
                                       inputs={'energy': .2 if index < 15 else .8, 'tempo': 90})
        earlier = VibeFeedback.objects.filter(label=1).first()
        VibeFeedback.objects.filter(pk=earlier.pk).update(
            inputs={'energy': .9}, created_at=timezone.now() - timedelta(days=300))
        model = train_venue_model(self.venue)
        self.assertEqual(model.kind, 'centroid')
        self.assertLess(model.params['1']['energy'], .21)
        part, version = learned_component(self.vibe, {'energy': .2, 'tempo': 90})
        self.assertEqual(part['weight'], .3)
        self.assertEqual(version, model.version)
        write_signal(self.song, 'explicit', 'itunes', number=1)
        self.assertEqual(evaluate_request(self.venue, self.song).reasons, ['explicit_content'])

    def test_logistic_activation_requires_improvement_on_newest_labels(self):
        from core.models import VibeFeedback
        from core.services.vibe_learning import train_venue_model

        for index in range(150):
            positive = index % 2 == 0
            VibeFeedback.objects.create(
                venue=self.venue, song=self.song, label=1 if positive else -1,
                weight=1, source='approved' if positive else 'rejected',
                inputs={'energy': .5, 'genre_family': 'jazz' if positive else 'rock'},
            )
        model = train_venue_model(self.venue)
        self.assertEqual(model.kind, 'logistic')
        self.assertLess(model.metrics['brier'], model.metrics['baseline_brier'])
        self.assertEqual(model.metrics['holdout'], 30)
        self.assertEqual(train_venue_model(self.venue).pk, model.pk)


@override_settings(VIBE_MOOD_ENABLED=True)
class VibeWorkerTests(TransactionTestCase):
    def test_two_threads_claim_one_job_and_store_results(self):
        from concurrent.futures import ThreadPoolExecutor
        from django.db import connection
        from core.models import SongEmbedding
        from core.services.audio_model import MODEL_SOURCE, MOODS
        from core.services.vibe_worker import claim_job, process_job, queue_mood_analysis

        song = Song.objects.create(id='itunes:10', title='Preview', artist='Artist',
                                   playback_provider='itunes', playback_id='10',
                                   preview_url='https://audio.itunes.apple.com/10.m4a')
        queue_mood_analysis(song)

        def claim_once():
            try:
                return claim_job()
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            claimed = [job for job in pool.map(lambda _: claim_once(), range(2)) if job]
        self.assertEqual(len(claimed), 1)
        vector = [0.01] * 512
        with patch('core.services.vibe_worker.describe_preview', return_value=(vector, dict.fromkeys(MOODS, .6))):
            self.assertTrue(process_job(claimed[0]))
        self.assertEqual(SongEmbedding.objects.get(song=song, model=MODEL_SOURCE).vector, vector)
        self.assertEqual(resolve_profile(song)['mood_chill'].value_num, .6)
        self.assertIsNone(claim_job())

    def test_songs_done_by_the_retired_model_are_queued_again(self):
        from core.models import SongMoodJob
        from core.services.audio_model import MODEL_SOURCE
        from core.services.vibe_worker import queue_mood_analysis

        song = Song.objects.create(id='itunes:11', title='Preview', artist='Artist',
                                   playback_provider='itunes', playback_id='11',
                                   preview_url='https://audio.itunes.apple.com/11.m4a')
        SongMoodJob.objects.create(song=song, model='clap:larger_clap_music/rhythmiq:1', status='done')
        queue_mood_analysis(song)
        self.assertEqual(SongMoodJob.objects.get(song=song, model=MODEL_SOURCE).status, 'pending')


class AudioModelMoodTests(TestCase):
    def setUp(self):
        try:
            import torch  # noqa: F401
        except ImportError:
            self.skipTest('torch is only installed in the mood worker image')

    def test_each_mood_compares_its_two_descriptions(self):
        import torch
        from core.services.audio_model import MOODS, mood_scores

        audio = torch.tensor([1.0, 0.0])
        rows = []
        for tag in MOODS:
            # chill matches its "yes" text, every other mood matches its "no" text.
            rows += [[1.0, 0.0], [0.0, 1.0]] if tag == 'chill' else [[0.0, 1.0], [1.0, 0.0]]
        moods = mood_scores(audio, torch.tensor(rows), scale=20)
        self.assertEqual(set(moods), set(MOODS))
        self.assertGreater(moods['chill'], .99)
        self.assertLess(moods['party'], .01)
        neutral = mood_scores(audio, torch.zeros(len(MOODS) * 2, 2), scale=20)
        self.assertEqual(set(neutral.values()), {.5})


class VibeCatalogAndBackfillTests(TestCase):
    def test_registered_adapter_can_supply_catalog_facts(self):
        from core.services.catalog import ADAPTERS, CatalogTrack

        class Adapter:
            def search(self, query):
                return [CatalogTrack('demo', '42', query, 'Artist', genre_raw='House',
                                     explicit_raw='clean', explicit=False)]

        venue = Venue.objects.create(name='Adapter venue')
        with patch.dict(ADAPTERS, demo=Adapter), override_settings(
            SEARCH_PROVIDERS=['demo'], TRUSTED_FEATURE_SOURCES=('demo',),
        ):
            response = self.client.get(reverse('venue_song_search', args=[venue.slug]), {'q': 'Demo'})
            self.assertContains(response, 'Demo')
            self.assertEqual(resolve_profile(Song.objects.get(pk='demo:42'))['genre_family'].value_text, 'electronic')
            self.client.post(reverse('venue_request_song', args=[venue.slug, 'demo:42']))
        self.assertEqual(SongRequest.objects.get(song_id='demo:42').status, 'APPROVED')

    @patch('core.management.commands.analyze_songs.warm_up')
    @patch('core.services.song_analysis.analyze_preview')
    def test_backfill_file_is_idempotent_and_missing_is_reported(self, analyzer, _):
        from io import StringIO
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from django.core.management import call_command
        from core.services.audio_analysis import AudioFeatures
        from core.services.playback import save_itunes_song

        song = save_itunes_song(ITunesClient._normalize(itunes_item(1001)))
        analyzer.return_value = AudioFeatures(90, .9, (45, 180), .5, -12, .7)
        with TemporaryDirectory() as directory:
            path = Path(directory, 'songs.txt')
            path.write_text('1001\n9999\n', encoding='utf-8')
            output, errors = StringIO(), StringIO()
            call_command('analyze_songs', '--file', str(path), stdout=output, stderr=errors)
            self.assertIn('1 done; 1 unavailable', output.getvalue())
            self.assertIn('itunes:9999', errors.getvalue())
            call_command('analyze_songs', '--missing', stdout=StringIO())
        analyzer.assert_called_once()
        self.assertEqual(resolve_profile(song)['tempo'].value_num, 90)

    @patch('core.services.song_analysis.analyze_preview')
    def test_analysis_failures_stop_retrying_and_requests_finish(self, analyzer):
        from core.models import SongAnalysis
        from core.services.audio_analysis import AnalysisError
        from core.services.playback import save_itunes_song
        from core.services.song_analysis import MAX_ATTEMPTS

        venue = Venue.objects.create(name='Analysis fallback')
        VenueVibe.objects.create(venue=venue, min_bpm=80, max_bpm=110)
        song = save_itunes_song(ITunesClient._normalize(itunes_item(1001)))
        analyzer.side_effect = AnalysisError('timed out')
        for index in range(MAX_ATTEMPTS + 1):
            result = evaluate_request(venue, song)
            self.assertEqual(result.outcome, 'REVIEW')
            SongAnalysis.objects.filter(song=song).update(analyzed_at=timezone.now() - timedelta(hours=1))
        self.assertEqual(analyzer.call_count, MAX_ATTEMPTS)
        self.assertEqual(SongAnalysis.objects.get(song=song).status, 'failed')


class SignalUpgradeTests(TransactionTestCase):
    def test_upgrade_preserves_source_and_false_explicit_value(self):
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor

        executor = MigrationExecutor(connection)
        newest = executor.loader.graph.leaf_nodes()
        target = ('core', '0023_song_catalog_details')
        executor.migrate([target])
        try:
            old = executor.loader.project_state([target]).apps
            song = old.get_model('core', 'Song').objects.create(pk='signal-upgrade', title='Song', artist='Artist')
            timestamp = timezone.now()
            old.get_model('core', 'SongFeatures').objects.create(
                song=song, source='manual-verified:proof', bpm=95, is_explicit=False, refreshed_at=timestamp,
            )
            MigrationExecutor(connection).migrate(newest)
            rows = SongSignal.objects.filter(song_id=song.pk).order_by('name')
            self.assertEqual(list(rows.values_list('name', 'value_num', 'source', 'measured_at')), [
                ('explicit', 0, 'manual-verified:proof', timestamp),
                ('tempo', 95, 'manual-verified:proof', timestamp),
            ])
        finally:
            MigrationExecutor(connection).migrate(newest)


class ReviewFixTests(TestCase):
    """Fixes from the PR #52 review."""

    def setUp(self):
        self.venue = Venue.objects.create(name='Review fix venue')
        self.song = Song.objects.create(id='itunes:9001', title='Fix song', artist='Artist', playback_provider='itunes',
                                        playback_id='9001', preview_url='https://audio-ssl.itunes.apple.com/x.m4a')
        write_signal(self.song, 'explicit', 'itunes', number=0)

    def test_preview_analysis_runs_before_the_venue_lock(self):
        from core import views

        VenueVibe.objects.create(venue=self.venue, min_energy=.2, max_energy=.8)
        events = []
        real_lock = views.lock_venue
        with patch('core.services.vibe_engine.ensure_analysis', side_effect=lambda song: events.append('analysis')),                 patch('core.views.lock_venue', side_effect=lambda venue: events.append('lock') or real_lock(venue)):
            self.client.get(reverse('select_venue', args=[self.venue.slug]))
            self.client.post(reverse('venue_request_song', args=[self.venue.slug, self.song.pk]))
        self.assertEqual(events, ['analysis', 'lock'])

    def test_evaluation_under_the_lock_never_downloads(self):
        VenueVibe.objects.create(venue=self.venue, min_energy=.2, max_energy=.8)
        with patch('core.services.vibe_engine.ensure_analysis') as analysis:
            evaluate_request(self.venue, self.song, analyze=False)
        analysis.assert_not_called()

    def test_genre_rules_match_catalog_names_exactly_unless_a_family_is_named(self):
        write_signal(self.song, 'genre', 'itunes', text='Dance')
        rule = venueGenreFilter.objects.create(venue_id=self.venue, genre='Electronic', is_allowed=False)
        self.assertEqual(evaluate_request(self.venue, self.song).outcome, 'ACCEPT')
        rule.genre = 'family:electronic'
        rule.save()
        self.assertIn('genre_not_allowed', evaluate_request(self.venue, self.song).reasons)

    @override_settings(VIBE_MOOD_ENABLED=True)
    def test_mood_fit_reflects_how_strongly_the_song_has_the_mood(self):
        from core.services.vibe_similarity import model_components

        from core.services.audio_model import MODEL_SOURCE

        vibe = VenueVibe.objects.create(venue=self.venue, moods={'chill': 1})
        write_signal(self.song, 'mood_chill', MODEL_SOURCE, number=.03, confidence=.65)
        fit = model_components(vibe, self.song, resolve_profile(self.song))['mood']['fit']
        self.assertAlmostEqual(fit, .03)

    def test_moods_from_the_retired_clap_model_are_ignored(self):
        # laion/larger_clap_music gave every song about .5 for every mood.
        write_signal(self.song, 'mood_chill', 'clap:larger_clap_music/rhythmiq:1', number=.5, confidence=.65)
        self.assertNotIn('mood_chill', resolve_profile(self.song))

    @override_settings(VIBE_MOOD_ENABLED=True)
    def test_similarity_treats_typical_unrelated_songs_as_not_similar(self):
        from core.models import SongEmbedding, VenueReferenceSong
        from core.services.audio_model import MODEL_SOURCE
        from core.services.vibe_similarity import SIMILAR_CEILING, SIMILAR_FLOOR, model_components

        reference = Song.objects.create(id='itunes:9003', title='Reference', artist='Artist')
        VenueReferenceSong.objects.create(venue=self.venue, song=reference, kind='reference')
        SongEmbedding.objects.create(song=reference, model=MODEL_SOURCE, vector=[1] + [0] * 511)
        vibe = VenueVibe.objects.create(venue=self.venue)

        def fit_at(cos):
            vector = [cos, (1 - cos * cos) ** .5] + [0] * 510
            SongEmbedding.objects.update_or_create(song=self.song, model=MODEL_SOURCE, defaults={'vector': vector})
            return model_components(vibe, self.song, {})['similarity']['fit']

        self.assertEqual(fit_at(SIMILAR_FLOOR - .05), 0)
        self.assertAlmostEqual(fit_at((SIMILAR_FLOOR + SIMILAR_CEILING) / 2), .5)
        self.assertEqual(fit_at(.95), 1)

    @override_settings(VIBE_MOOD_ENABLED=True)
    def test_unlike_every_never_play_song_scores_well(self):
        from core.models import SongEmbedding, VenueReferenceSong
        from core.services.audio_model import MODEL_SOURCE
        from core.services.vibe_similarity import model_components

        never = Song.objects.create(id='itunes:9002', title='Never', artist='Artist')
        VenueReferenceSong.objects.create(venue=self.venue, song=never, kind='never')
        SongEmbedding.objects.create(song=never, model=MODEL_SOURCE, vector=[1] + [0] * 511)
        SongEmbedding.objects.create(song=self.song, model=MODEL_SOURCE, vector=[0, 1] + [0] * 510)
        vibe = VenueVibe.objects.create(venue=self.venue)
        self.assertEqual(model_components(vibe, self.song, {})['similarity']['fit'], 1)

    def test_test_a_song_scores_during_the_learning_period(self):
        vibe = VenueVibe.objects.create(venue=self.venue, min_energy=.2, max_energy=.8,
                                        learning_started_at=timezone.now())
        write_signal(self.song, 'energy', ANALYZER_VERSION, number=.5)
        self.assertEqual(evaluate_request(self.venue, self.song, vibe=vibe).reasons, ['vibe_learning_period'])
        preview = evaluate_request(self.venue, self.song, vibe=vibe, preview=True)
        self.assertEqual(preview.outcome, 'ACCEPT')
        self.assertIsNotNone(preview.inputs['score'])

    def test_admin_verification_keeps_the_automatic_value(self):
        from django.contrib.admin.sites import site
        from core.admin import SongSignalAdmin

        catalog = write_signal(self.song, 'genre', 'itunes', text='Pop')
        admin = SongSignalAdmin(SongSignal, site)
        form = type('Form', (), {'cleaned_data': {'evidence_source': 'label check'}})()
        catalog.value_text = 'Rock'
        admin.save_model(None, catalog, form, change=True)
        self.assertEqual(SongSignal.objects.get(song=self.song, name='genre', source='itunes').value_text, 'Pop')
        manual = SongSignal.objects.get(song=self.song, name='genre', source='manual-verified:label check')
        self.assertEqual(manual.value_text, 'Rock')
        again = SongSignal.objects.get(song=self.song, name='genre', source='itunes')
        again.value_text = 'Jazz'
        admin.save_model(None, again, form, change=True)
        manual.refresh_from_db()
        self.assertEqual(manual.value_text, 'Jazz')
        self.assertEqual(SongSignal.objects.filter(song=self.song, name='genre').count(), 2)


@override_settings(VIBE_PREFETCH_IN_BACKGROUND=False)
class VibeRecommendationTests(TestCase):
    def setUp(self):
        self.owner = make_user('rec_owner', roles.OWNER)
        self.venue = Venue.objects.create(name='Recommendation venue', owner=self.owner)
        self.vibe = VenueVibe.objects.create(venue=self.venue, min_energy=.3, max_energy=.7, autofill_count=2)
        self.songs = [self.make_song(index, energy) for index, energy in enumerate((.5, .55, .6, .95))]

    def make_song(self, index, energy):
        from core.models import SongAnalysis

        song = Song.objects.create(id=f'itunes:7{index}', title=f'Rec {index}', artist='Artist', playback_provider='itunes',
                                   playback_id=f'7{index}', preview_url=f'https://audio-ssl.itunes.apple.com/{index}.m4a')
        write_signal(song, 'explicit', 'itunes', number=0)
        write_signal(song, 'energy', ANALYZER_VERSION, number=energy)
        SongAnalysis.objects.create(song=song, status='done', analyzer_version=ANALYZER_VERSION,
                                    analyzed_at=timezone.now())
        return song

    def queued(self):
        return list(Queue.objects.filter(venue_id=self.venue).select_related('song_request_id')
                    .order_by('-priority', 'position'))

    def test_fill_queue_adds_fitting_songs_below_guest_requests(self):
        from core.services.vibe_recommendations import AUTOFILL_PRIORITY, fill_queue

        guest = SongRequest.objects.create(song_id=self.songs[2], venue_id=self.venue)
        update_request_status(self.venue, guest.pk, SongRequest.APPROVED)
        added = fill_queue(self.venue)
        self.assertEqual(len(added), 1)
        self.assertNotIn(self.songs[3], added)  # Its energy, 0.95, is outside 0.3-0.7.
        entries = self.queued()
        self.assertEqual(entries[0].song_request_id, guest)
        self.assertTrue(entries[1].song_request_id.auto_selected)
        self.assertEqual(entries[1].priority, AUTOFILL_PRIORITY)
        self.assertEqual(fill_queue(self.venue), [])

    def test_blocked_recent_and_disabled_songs_are_never_recommended(self):
        from core.services.vibe_recommendations import fill_queue

        VenueSongBlacklist.objects.create(venue_id=self.venue, song_id=self.songs[0])
        SongRequest.objects.create(song_id=self.songs[1], venue_id=self.venue, status=SongRequest.PLAYED)
        self.assertEqual(fill_queue(self.venue), [self.songs[2]])
        self.vibe.autofill_count = 0
        self.vibe.save()
        Queue.objects.all().delete()
        self.assertEqual(fill_queue(self.venue), [])

    def test_player_and_dashboard_top_up_the_queue(self):
        staff = make_user('rec_staff', roles.STAFF)
        self.venue.staff.add(staff)
        self.client.force_login(staff)
        data = self.client.get(reverse('venue_player_next', args=[self.venue.slug])).json()
        self.assertIsNotNone(data['entry'])
        self.assertEqual(Queue.objects.filter(venue_id=self.venue).count(), 2)
        dashboard = self.client.get(reverse('venue_staff_dashboard', args=[self.venue.slug]))
        self.assertContains(dashboard, 'Recommended by vibe')

    def test_auto_selected_songs_give_feedback_only_from_staff_and_plays(self):
        from core.models import VibeFeedback
        from core.services.vibe_recommendations import fill_queue

        fill_queue(self.venue)
        self.assertFalse(VibeFeedback.objects.exists())
        entry = self.queued()[0]
        update_request_status(self.venue, entry.song_request_id_id, SongRequest.REMOVED, staff_user=self.owner)
        self.assertEqual(VibeFeedback.objects.get().label, -1)

    def test_prefetch_searches_the_preset_and_analyses_new_songs(self):
        from core.models import SongAnalysis
        from core.services.catalog import CatalogTrack
        from core.services.vibe_recommendations import prefetch

        self.vibe.preset = 'club'
        self.vibe.save()
        track = CatalogTrack(provider='itunes', provider_track_id='8801', title='Fresh', artist='DJ',
                             preview_url='https://audio-ssl.itunes.apple.com/fresh.m4a', explicit=False)

        def analyse(song):
            return SongAnalysis.objects.create(song=song, status='done', analyzer_version=ANALYZER_VERSION)

        with patch('core.services.itunes.ITunesAdapter.search', return_value=[track]) as search, \
                patch('core.services.vibe_recommendations.ensure_analysis', side_effect=analyse):
            self.assertEqual(prefetch(self.venue), 1)
        self.assertEqual(search.call_args_list[0].args[0], VenueVibe.PRESET_SEARCHES['club'][0])
        self.assertTrue(Song.objects.filter(pk='itunes:8801').exists())

    def test_saving_a_vibe_starts_prefetch_and_fills_the_queue(self):
        self.client.force_login(self.owner)
        with patch('core.services.vibe_recommendations.prefetch', return_value=0), \
                self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse('venue_vibe', args=[self.venue.slug]), {
                'action': 'save', 'preset': 'custom', 'min_energy': '0.3', 'max_energy': '0.7',
                'strictness': 'balanced', 'half_time_counts': 'on', 'learning_mode': 'suggest', 'autofill_count': '3',
            })
        self.assertEqual(VenueVibe.objects.get(venue=self.venue).autofill_count, 3)
        self.assertEqual(Queue.objects.filter(venue_id=self.venue).count(), 3)

    def test_preset_values_reach_the_dashboard_form(self):
        self.client.force_login(self.owner)
        page = self.client.get(reverse('venue_staff_dashboard', args=[self.venue.slug]))
        self.assertContains(page, 'id="vibe-presets"')
        self.assertContains(page, '"min_bpm": 90')
        preset = self.client.post(reverse('venue_vibe', args=[self.venue.slug]), {'action': 'preset', 'preset': 'bar'})
        self.assertContains(preset, 'value="0.45"')

    def test_only_one_version_of_a_song_is_recommended(self):
        from core.services.vibe_recommendations import fill_queue

        Song.objects.filter(pk=self.songs[1].pk).update(title='Rec 0 (Remix)')
        titles = [song.title for song in fill_queue(self.venue)]
        self.assertEqual(len(titles), 2)
        self.assertEqual(len({title.split(' (')[0] for title in titles}), 2)

    def test_supply_running_low_triggers_a_background_refill(self):
        from core.services import vibe_recommendations

        cache.clear()
        with patch.object(vibe_recommendations, 'start_prefetch') as start:
            vibe_recommendations.fill_queue(self.venue)
            Queue.objects.all().delete()
            vibe_recommendations.fill_queue(self.venue)
        # Only three songs fit, below the reserve, and the cooldown allows one refill.
        self.assertEqual(start.call_count, 1)

    def test_older_plays_are_reused_instead_of_going_silent(self):
        from core.services.vibe_recommendations import fill_queue

        for song in self.songs[:3]:
            played = SongRequest.objects.create(song_id=song, venue_id=self.venue, status=SongRequest.PLAYED)
            SongRequest.objects.filter(pk=played.pk).update(created_at=timezone.now() - timedelta(minutes=45))
        self.assertEqual(len(fill_queue(self.venue)), 2)
        Queue.objects.all().delete()
        SongRequest.objects.filter(auto_selected=True).delete()
        SongRequest.objects.filter(status=SongRequest.PLAYED).update(created_at=timezone.now() - timedelta(minutes=5))
        self.assertEqual(fill_queue(self.venue), [])

    def test_recent_requests_show_who_asked(self):
        from core.services.vibe_recommendations import fill_queue

        fill_queue(self.venue)
        guest = SongRequest.objects.create(song_id=self.songs[3], venue_id=self.venue, status=SongRequest.REJECTED)
        self.client.force_login(self.owner)
        page = self.client.get(reverse('venue_staff_dashboard', args=[self.venue.slug]))
        self.assertContains(page, '<th>From</th>', html=True)
        self.assertContains(page, 'chip-vibe')
        self.assertContains(page, 'Guest request')
        self.assertEqual(guest.auto_selected, False)

    def test_versions_of_a_queued_song_are_not_recommended(self):
        from core.services.vibe_recommendations import fill_queue

        guest = SongRequest.objects.create(song_id=self.songs[0], venue_id=self.venue)
        update_request_status(self.venue, guest.pk, SongRequest.APPROVED)
        Song.objects.filter(pk=self.songs[1].pk).update(title='Rec 0 (Live)')
        added = fill_queue(self.venue)
        self.assertEqual([song.pk for song in added], [self.songs[2].pk])


class DemoReadinessTests(TestCase):
    """Error pages, admin views for the database walkthrough, and queue labels."""

    def setUp(self):
        self.venue = Venue.objects.create(name='Readiness venue')
        self.staff = make_user('ready_staff', roles.STAFF)
        self.venue.staff.add(self.staff)
        self.customer = make_user('ready_customer', roles.CUSTOMER)
        song = Song.objects.create(id='ready-song', title='Ready Song', artist='Ready Artist')
        self.request = SongRequest.objects.create(
            song_id=song, venue_id=self.venue, requested_by=self.customer,
        )
        update_request_status(self.venue, self.request.pk, SongRequest.APPROVED)

    def test_denied_page_is_styled_and_explains_the_reason(self):
        self.client.login(username='ready_customer', password=PASSWORD)
        response = self.client.get(reverse('venue_staff_dashboard', args=[self.venue.slug]))
        self.assertEqual(response.status_code, 403)
        self.assertTemplateUsed(response, '403.html')
        self.assertContains(response, 'Access denied', status_code=403)
        self.assertContains(response, 'You do not have permission to access this page.', status_code=403)

    def test_admin_shows_queue_payments_requests_and_feedback_read_only(self):
        from core.models import Payments, UserProfile
        User.objects.create_superuser('ready_admin', password=PASSWORD)
        profile, _ = UserProfile.objects.get_or_create(user=self.customer)
        Payments.objects.create(user_id=profile, song_request_id=self.request, amount=1)
        self.client.login(username='ready_admin', password=PASSWORD)
        for model in ('queue', 'payments', 'songrequest', 'vibefeedback'):
            with self.subTest(model=model):
                response = self.client.get(reverse(f'admin:core_{model}_changelist'))
                self.assertEqual(response.status_code, 200)
        self.assertContains(self.client.get(reverse('admin:core_queue_changelist')), 'Ready Song')
        self.assertEqual(self.client.get(reverse('admin:core_queue_add')).status_code, 403)

    def test_staff_queue_names_signed_in_requester(self):
        self.client.login(username='ready_staff', password=PASSWORD)
        html = self.client.get(reverse('venue_staff_dashboard', args=[self.venue.slug])).content.decode()
        queue = html[html.index('Approved queue'):html.index('Recent requests')]
        self.assertIn('ready_customer', queue)
        self.assertNotIn('Guest request', queue)
