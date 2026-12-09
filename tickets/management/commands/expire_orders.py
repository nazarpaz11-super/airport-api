"""Cancel pending orders whose hold has run out and release their seats.

Order.expire() only runs when the buyer opens checkout. An order that is
created and then abandoned never gets there, so without this sweep its seats
stay BOOKED for good. Run it on a schedule (cron, Render cron job), e.g. every
minute: `python manage.py expire_orders`.
"""
from django.core.management.base import BaseCommand
from django.utils import timezone

from tickets.models import Order, Payment
from tickets.services.booking import cancel_reservation


def expire_stale_orders(now=None) -> int:
    """Cancel every pending order past its booked_until. Returns the count."""
    now = now or timezone.now()
    stale = Order.objects.filter(
        status=Order.Status.PENDING,
        booked_until__lt=now,
    ).exclude(
        # Checkout already open: the buyer may be paying right now. Stripe's
        # checkout.session.expired webhook releases those seats if they don't.
        payments__status=Payment.Status.PENDING,
    )
    count = 0
    for order in stale.iterator():
        cancel_reservation(order)
        count += 1
    return count


class Command(BaseCommand):
    help = "Cancel pending orders whose seat hold has expired."

    def handle(self, *args, **options):
        count = expire_stale_orders()
        self.stdout.write(f"Expired {count} pending order(s).")
