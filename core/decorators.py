from functools import wraps
from django.shortcuts import get_object_or_404, redirect
from django.http import HttpResponseForbidden
from django.views.decorators.http import require_POST

from core.models import Venue
from core.roles import OWNER, can_own_venue, get_role


def role_required(allowed_roles):
    """
    Restricts a page to users whose role is one of the allowed roles.

    A user's role is the highest of Owner > Staff > Customer (superusers count
    as Owner), so Owner is always allowed wherever Staff is.

    Example:
        @role_required(["Staff", "Owner"])
        def staff_dashboard(request):
            ...
    """

    def decorator(view_function):

        @wraps(view_function)
        def wrapper(request, *args, **kwargs):

            # User must be logged in
            if not request.user.is_authenticated:
                return redirect(f"{redirect_login_url()}?next={request.path}")

            if get_role(request.user) not in allowed_roles:
                return HttpResponseForbidden(
                    "You do not have permission to access this page."
                )

            return view_function(request, *args, **kwargs)

        return wrapper

    return decorator


def venue_owner_action(view_function):
    """
    Restrict a venue POST action to that venue's owner or a superuser.

    The wrapped view receives the Venue in place of its slug.
    """

    @wraps(view_function)
    def wrapper(request, venue_slug, *args, **kwargs):
        venue = get_object_or_404(Venue, slug=venue_slug)
        if not can_own_venue(request.user, venue):
            return HttpResponseForbidden("You do not own this venue.")
        return view_function(request, venue, *args, **kwargs)

    return role_required([OWNER])(require_POST(wrapper))


def redirect_login_url():
    from django.urls import reverse
    return reverse("login")
