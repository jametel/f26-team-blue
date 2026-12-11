"""Presentation data for the existing test-mode priority checkout."""
import os
from decimal import Decimal
from django.db.models import Exists, OuterRef
from core.models import Payments, Queue


def priority_context(request, venue, requests):
    queued = Queue.objects.filter(venue_id=venue, song_request_id=OuterRef('pk'))
    requests = requests.annotate(priority_queued=Exists(queued))
    if request.user.is_authenticated:
        payments = Payments.objects.filter(song_request_id=OuterRef('pk'), user_id__user=request.user)
        requests = requests.annotate(
            priority_paid=Exists(payments.filter(status='COMPLETED')),
            priority_pending=Exists(payments.filter(status='PENDING')),
            priority_failed=Exists(payments.filter(status='FAILED')),
        )
    try:
        cents = int(os.environ.get('PRIORITY_BOOST_PRICE_CENTS', '0'))
    except ValueError:
        cents = 0
    return {
        'requests': requests,
        'priority_available': cents > 0 and os.environ.get('STRIPE_SECRET_KEY', '').startswith('sk_test_'),
        'priority_price': Decimal(cents) / 100 if cents > 0 else None,
        'checkout_result': request.GET.get('checkout', ''),
    }
