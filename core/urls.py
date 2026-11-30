from django.urls import path
from django.contrib.auth import views as auth_views
from . import views, payment_views, owner_views

urlpatterns = [
    path("", views.home, name="home"),
    path("venues/<slug:venue_slug>/", views.select_venue, name="select_venue"),
    path("venues/<slug:venue_slug>/search/", views.song_search, name="venue_song_search"),
    path("venues/<slug:venue_slug>/my-requests/", views.customer_dashboard, name="venue_customer_dashboard"),
    path("venues/<slug:venue_slug>/requests/new/<str:song_id>/", views.request_song, name="venue_request_song"),
    path("venues/<slug:venue_slug>/staff/", views.staff_dashboard, name="venue_staff_dashboard"),
    path("venues/<slug:venue_slug>/owner/", views.owner_dashboard, name="venue_owner_dashboard"),
    path("venues/<slug:venue_slug>/qr/", views.venue_qr, name="venue_qr"),
    path("venues/<slug:venue_slug>/qr/image/", views.venue_qr_image, name="venue_qr_image"),
    path("venues/<slug:venue_slug>/requests/<int:request_id>/status/", views.update_request, name="venue_update_request"),
    path("venues/<slug:venue_slug>/users/<int:user_id>/role/", views.set_user_role, name="venue_set_user_role"),
    path("venues/<slug:venue_slug>/team/add/", owner_views.add_staff, name="venue_add_staff"),
    path("venues/<slug:venue_slug>/team/<int:user_id>/remove/", owner_views.remove_staff, name="venue_remove_staff"),
    path("venues/<slug:venue_slug>/settings/vibe/", owner_views.venue_vibe, name="venue_vibe"),
    path("venues/<slug:venue_slug>/settings/music/", owner_views.update_music_rules, name="venue_music_rules"),
    path("venues/<slug:venue_slug>/settings/genres/", owner_views.update_genre_rules, name="venue_genre_rules"),
    path("venues/<slug:venue_slug>/settings/blocked-songs/", owner_views.update_blocked_songs,
         name="venue_blocked_songs"),
    path("venues/<slug:venue_slug>/queue/<int:entry_id>/playback/", views.resolve_queue_playback, name="venue_queue_playback"),
    path("venues/<slug:venue_slug>/queue/<int:entry_id>/", views.change_queue, name="venue_change_queue"),
    path("venues/<slug:venue_slug>/dashboard/status/", views.venue_dashboard_status, name="venue_dashboard_status"),
    path("venues/<slug:venue_slug>/player/", views.venue_player, name="venue_player"),
    path("venues/<slug:venue_slug>/player/next/", views.venue_player_next, name="venue_player_next"),
    path("venues/<slug:venue_slug>/player/<int:entry_id>/finished/", views.venue_player_finished, name="venue_player_finished"),
    path("venues/<slug:venue_slug>/requests/availability/", views.set_request_availability, name="venue_request_availability"),
    path("search/", views.song_search, name="song_search"),
    path("songs/<str:song_id>/play/", views.play_song, name="play_song"),
     # Authentication
    path(
        "login/",
        auth_views.LoginView.as_view(template_name="core/login.html"),
        name="login"
    ),
    path(
        "logout/",
        auth_views.LogoutView.as_view(),
        name="logout"
    ),

    path("register/", views.register, name="register"),

    # Role dashboards
    path("dashboard/", views.dashboard, name="dashboard"),
    path("dashboard/venues/<slug:venue_slug>/", views.select_dashboard_venue, name="select_dashboard_venue"),
    path("my-requests/", views.customer_dashboard, name="customer_dashboard"),
    path("staff/", views.staff_dashboard, name="staff_dashboard"),
    path("owner/", views.owner_dashboard, name="owner_dashboard"),

    # Actions
    path("requests/new/<str:song_id>/", views.request_song, name="request_song"),
    path("requests/<int:request_id>/status/", views.update_request, name="update_request"),
    path("owner/users/<int:user_id>/role/", views.set_user_role, name="set_user_role"),

    #payment priority boost
    path(
        "venues/<slug:venue_slug>/requests/<int:request_id>/priority-checkout/",
        payment_views.create_priority_checkout,
        name="venue_priority_checkout"
    ),

    path(
    "venues/<slug:venue_slug>/priority-demo/",
    payment_views.priority_demo,
    name="venue_priority_demo",
),

    path(
        "payments/stripe/webhook/",
        payment_views.stripe_webhook,
        name="stripe_webhook",
),
]
