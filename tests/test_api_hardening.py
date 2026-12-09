"""Regression tests for the API paths that used to answer 500 or let bad data in."""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from airports.models import City, Country, Flight
from tickets.models import Order, Payment, Ticket


@pytest.fixture
def admin_user(db):
    return get_user_model().objects.create_superuser(
        email="admin@example.com", password="admin-pass-123"
    )


@pytest.fixture
def buyer_client(api_client, user):
    api_client.force_authenticate(user)
    return api_client


@pytest.fixture
def admin_client(api_client, admin_user):
    api_client.force_authenticate(admin_user)
    return api_client


def _order_payload(flight, *seats):
    return {"tickets": [{"flight": flight.id, "seat": seat.id} for seat in seats]}


# --- orders and tickets ---------------------------------------------------


@pytest.mark.django_db
def test_order_with_the_same_seat_twice_is_rejected(buyer_client, flight, airplane):
    seat = airplane.seats.first()

    response = buyer_client.post(
        reverse("tickets:order-list"), _order_payload(flight, seat, seat), format="json"
    )

    assert response.status_code == 400
    assert not Order.objects.exists()


@pytest.mark.django_db
def test_order_for_departed_flight_is_rejected(buyer_client, flight, airplane):
    flight.departure = timezone.now() - timedelta(hours=1)
    flight.arrival = flight.departure + timedelta(hours=2)
    flight.save(update_fields=["departure", "arrival"])

    response = buyer_client.post(
        reverse("tickets:order-list"),
        _order_payload(flight, airplane.seats.first()),
        format="json",
    )

    assert response.status_code == 400
    assert "flight" in str(response.data)


@pytest.mark.django_db
def test_model_validation_error_becomes_400_not_500(buyer_client, flight, airplane):
    """base_price is only checked by Ticket.clean(), deep inside create()."""
    flight.base_price = 0
    flight.save(update_fields=["base_price"])

    response = buyer_client.post(
        reverse("tickets:order-list"),
        _order_payload(flight, airplane.seats.first()),
        format="json",
    )

    assert response.status_code == 400
    assert not Order.objects.exists()


@pytest.mark.django_db
def test_order_can_be_created(buyer_client, flight, airplane):
    response = buyer_client.post(
        reverse("tickets:order-list"),
        _order_payload(flight, airplane.seats.first()),
        format="json",
    )

    assert response.status_code == 201
    order = Order.objects.get()
    assert order.booked_until is not None
    assert order.tickets.get().price == flight.base_price


@pytest.mark.django_db
def test_tickets_cannot_be_created_or_edited_directly(buyer_client, flight, airplane, user, order):
    ticket = Ticket.objects.create(
        user=user, flight=flight, seat=airplane.seats.first(), order=order
    )
    other_seat = airplane.seats.last()

    create = buyer_client.post(
        reverse("tickets:ticket-list"),
        {"flight": flight.id, "seat": other_seat.id},
        format="json",
    )
    edit = buyer_client.patch(
        reverse("tickets:ticket-detail", args=[ticket.id]),
        {"seat": other_seat.id},
        format="json",
    )

    assert create.status_code == 405
    assert edit.status_code == 405
    ticket.refresh_from_db()
    assert ticket.seat_id != other_seat.id


@pytest.mark.django_db
def test_orders_cannot_be_edited_or_deleted(buyer_client, order):
    url = reverse("tickets:order-detail", args=[order.id])

    assert buyer_client.patch(url, {}, format="json").status_code == 405
    assert buyer_client.delete(url).status_code == 405
    assert Order.objects.filter(pk=order.pk).exists()


@pytest.mark.django_db
def test_pending_order_can_be_cancelled_once(buyer_client, flight, airplane, user, order):
    Ticket.objects.create(user=user, flight=flight, seat=airplane.seats.first(), order=order)
    url = reverse("tickets:order-cancel", args=[order.id])

    first = buyer_client.post(url)
    second = buyer_client.post(url)

    assert first.status_code == 200
    assert first.data["status"] == Order.Status.CANCELLED
    assert all(t["status"] == Ticket.Status.CANCELLED for t in first.data["tickets"])
    assert second.status_code == 400


@pytest.mark.django_db
def test_cannot_cancel_someone_elses_order(api_client, other_user, order):
    api_client.force_authenticate(other_user)

    response = api_client.post(reverse("tickets:order-cancel", args=[order.id]))

    assert response.status_code == 404
    order.refresh_from_db()
    assert order.status == Order.Status.PENDING


# --- Stripe webhook --------------------------------------------------------


@pytest.fixture
def payment(db, user, order, flight, airplane):
    Ticket.objects.create(user=user, flight=flight, seat=airplane.seats.first(), order=order)
    return Payment.objects.create(
        order=order,
        stripe_session_id="cs_test_hardening",
        stripe_payment_intent="",
        amount=Decimal("120.00"),
        currency="usd",
        status=Payment.Status.PENDING,
    )


def _post_event(api_client, event_type):
    event = {
        "id": "evt_test",
        "type": event_type,
        "data": {"object": {"id": "cs_test_hardening", "payment_intent": "pi_1"}},
    }
    with patch("stripe.Webhook.construct_event", return_value=event):
        return api_client.post(
            reverse("payments-webhook"), data="{}", content_type="application/json"
        )


@pytest.mark.django_db
def test_expired_checkout_releases_the_seats(api_client, payment):
    response = _post_event(api_client, "checkout.session.expired")

    assert response.status_code == 200
    statuses = set(payment.order.tickets.values_list("status", flat=True))
    assert statuses == {Ticket.Status.CANCELLED}


@pytest.mark.django_db
def test_replayed_completed_event_sends_one_email(api_client, payment):
    with patch("tickets.views.send_payment_confirmation_email") as send_mail:
        _post_event(api_client, "checkout.session.completed")
        _post_event(api_client, "checkout.session.completed")

    assert send_mail.call_count == 1


# --- expiry sweep ------------------------------------------------------------


@pytest.mark.django_db
def test_expire_orders_releases_abandoned_holds_only(flight, airplane, user):
    from tickets.management.commands.expire_orders import expire_stale_orders

    first, second = airplane.seats.order_by("seat_number")
    past = timezone.now() - timedelta(minutes=1)

    abandoned = Order.objects.create(user=user, booked_until=past)
    Ticket.objects.create(user=user, flight=flight, seat=first, order=abandoned)

    paying = Order.objects.create(user=user, booked_until=past)
    Ticket.objects.create(user=user, flight=flight, seat=second, order=paying)
    Payment.objects.create(
        order=paying, stripe_session_id="cs_open", stripe_payment_intent="",
        amount=Decimal("120.00"), status=Payment.Status.PENDING,
    )

    fresh = Order.objects.create(user=user, booked_until=timezone.now() + timedelta(minutes=5))

    assert expire_stale_orders() == 1

    abandoned.refresh_from_db()
    paying.refresh_from_db()
    fresh.refresh_from_db()
    assert abandoned.status == Order.Status.CANCELLED
    assert set(abandoned.tickets.values_list("status", flat=True)) == {Ticket.Status.CANCELLED}
    assert paying.status == Order.Status.PENDING
    assert fresh.status == Order.Status.PENDING


# --- flights ---------------------------------------------------------------


@pytest.mark.django_db
def test_cancelled_ticket_does_not_show_its_seat_as_taken(buyer_client, flight, airplane, user, order):
    first, second = airplane.seats.order_by("seat_number")
    Ticket.objects.create(user=user, flight=flight, seat=first, order=order)
    cancelled = Ticket.objects.create(user=user, flight=flight, seat=second, order=order)
    cancelled.status = Ticket.Status.CANCELLED
    cancelled.save(update_fields=["status"])

    response = buyer_client.get(reverse("airports:flight-detail", args=[flight.id]))

    assert response.status_code == 200
    assert response.data["taken_seats"] == [first.seat_number]
    assert response.data["tickets_taken"] == 1


@pytest.mark.django_db
def test_partial_flight_update_is_validated_against_stored_values(admin_client, flight):
    url = reverse("airports:flight-detail", args=[flight.id])

    bad_arrival = admin_client.patch(
        url, {"arrival": (flight.departure - timedelta(hours=1)).isoformat()}, format="json"
    )
    same_airport = admin_client.patch(
        url, {"to_airport": flight.from_airport.code}, format="json"
    )
    new_price = admin_client.patch(url, {"base_price": 5000}, format="json")

    assert bad_arrival.status_code == 400
    assert same_airport.status_code == 400
    assert new_price.status_code == 200
    flight.refresh_from_db()
    assert flight.base_price == 5000


# --- airplanes and airports -------------------------------------------------


@pytest.mark.django_db
def test_bad_seat_type_filter_is_a_400(buyer_client, airplane):
    response = buyer_client.get(reverse("airports:airplane-list"), {"seat_type": "abc"})

    assert response.status_code == 400


@pytest.mark.django_db
def test_seat_layout_cannot_be_changed_after_creation(admin_client, airplane):
    response = admin_client.patch(
        reverse("airports:airplane-detail", args=[airplane.id]),
        {"seat_type": [{"seat_class": "ECONOMY", "num_seats": 4, "num_rows": 2, "seats_in_row": 2}]},
        format="json",
    )

    assert response.status_code == 400
    assert airplane.seats.count() == 2


@pytest.mark.django_db
def test_airport_city_must_be_in_the_given_country(admin_client, country):
    poland = Country.objects.create(name="Poland", code="PL")
    City.objects.create(name="Warsaw", country=poland)

    response = admin_client.post(
        reverse("airports:airport-list"),
        {"code": "WAW", "city": "Warsaw", "country": country.name},
        format="json",
    )

    assert response.status_code == 400
    assert "city" in response.data
