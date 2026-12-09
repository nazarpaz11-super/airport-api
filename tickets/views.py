import logging

import stripe
from django.conf import settings
from django.db import transaction
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from rest_framework import mixins, serializers, status as http_status, viewsets
from rest_framework.decorators import action
from rest_framework.generics import get_object_or_404
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle, UserRateThrottle
from rest_framework.views import APIView

from tickets.models import Order, Payment, Ticket
from tickets.serializers import (
    OrderIDSerializer,
    OrderRetrieveSerializer,
    OrderSerializer,
    PaymentRetrieveSerializer,
    TicketListSerializer,
)
from tickets.services.booking import cancel_reservation
from tickets.services.checkout import CheckoutError, create_checkout_session
from tickets.services.smtp import send_payment_confirmation_email

logger = logging.getLogger(__name__)

stripe.api_key = settings.STRIPE_SECRET_KEY


class TicketViewSet(viewsets.ReadOnlyModelViewSet):
    """The buyer's own tickets, read-only.

    Tickets are created only as part of an order. A standalone ticket has no
    order, so it could never be paid for and never expired - it held the seat
    for good. Editing was worse: Ticket.save() only prices and validates on
    insert, so a PATCH could move a ticket to another seat or flight unchecked.
    """

    serializer_class = TicketListSerializer
    permission_classes = (IsAuthenticated,)
    filterset_fields = ["status", "seat", "flight", "price"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):  # schema generation, no user
            return Ticket.objects.none()
        return Ticket.objects.filter(user=self.request.user).select_related(
            "seat__airplane",
            "flight__from_airport__city",
            "flight__to_airport__city",
        )


class OrderViewSet(
    mixins.CreateModelMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """Create and read orders; cancel a pending one with POST .../cancel/.

    No PUT/PATCH/DELETE: a nested ticket list cannot be updated in place, and
    deleting a paid order would erase the payment record with it.
    """

    serializer_class = OrderSerializer
    permission_classes = (IsAuthenticated,)

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):  # schema generation, no user
            return Order.objects.none()
        return (
            Order.objects.filter(user=self.request.user)
            .select_related("user")
            .prefetch_related(
                "tickets__seat__airplane",
                "tickets__flight__from_airport__city",
                "tickets__flight__to_airport__city",
            )
        )

    def get_serializer_class(self):
        if self.action == "retrieve":
            return OrderRetrieveSerializer
        return OrderSerializer

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

    @extend_schema(request=None, responses=OrderRetrieveSerializer)
    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        order = self.get_object()
        if order.status != Order.Status.PENDING:
            return Response(
                {"detail": "Only a pending order can be cancelled."},
                status=http_status.HTTP_400_BAD_REQUEST,
            )
        cancel_reservation(order)
        # Re-read: the prefetched tickets still hold their old status.
        return Response(OrderRetrieveSerializer(self.get_object()).data)


class SuccessView(APIView):
    permission_classes = (IsAuthenticated,)

    @extend_schema(
        parameters=[OpenApiParameter("session_id", OpenApiTypes.STR, required=True)],
        responses=PaymentRetrieveSerializer,
    )
    def get(self, request):
        session_id = request.query_params.get("session_id")
        if not session_id:
            return Response({"detail": "Session ID is required."}, status=http_status.HTTP_400_BAD_REQUEST)
        # Scoped to the buyer: a leaked session id must not expose someone
        # else's order.
        payment = get_object_or_404(
            Payment, stripe_session_id=session_id, order__user=request.user
        )
        serializer = PaymentRetrieveSerializer(payment)
        return Response(serializer.data, status=http_status.HTTP_200_OK)
    

class CheckoutRateThrottle(UserRateThrottle):
    scope = "checkout"


class CreateCheckoutSessionView(APIView):
    permission_classes = (IsAuthenticated,)
    throttle_classes = [CheckoutRateThrottle, AnonRateThrottle]

    @extend_schema(
        request=OrderIDSerializer,
        responses={
            201: inline_serializer(
                "CheckoutSession", {"checkout_url": serializers.URLField()}
            )
        },
    )
    def post(self, request):
        serializer = OrderIDSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        order_id = serializer.validated_data["order_id"]
        
        order = Order.objects.filter(id=order_id, user=request.user).first()
        if order is None:
            return Response({"detail": "Order not found."}, status=http_status.HTTP_404_NOT_FOUND)

        try:
            checkout = create_checkout_session(order)
        except CheckoutError as exc:
            return Response(
                {"detail": str(exc)},
                status=exc.status_code,
            )

        return Response(
            {"checkout_url": checkout["checkout_url"]},
            status=http_status.HTTP_201_CREATED,
        )


@extend_schema(exclude=True)  # called by Stripe, not by API clients
class StripeWebhookView(APIView):

    authentication_classes = []
    permission_classes = []
    throttle_classes = []

    def post(self, request):
        
        payload = request.body  # raw bytes: the signature is computed over them
        sig_header = request.META.get("HTTP_STRIPE_SIGNATURE")
        logger.info("Webhook received. Signature present: %s", bool(sig_header))

        try:
            event = stripe.Webhook.construct_event(payload, sig_header, settings.STRIPE_WEBHOOK_SECRET) # event - object that represents the event that occurred in Stripe (e.g., a successful payment, a failed payment, etc.)
        except (ValueError, stripe.error.SignatureVerificationError) as e:
            logger.error("Webhook verification failed: %s", e)
            return Response(status=http_status.HTTP_400_BAD_REQUEST)

        logger.info("Event type: %s", event["type"])

        if event["type"] == "checkout.session.completed":
            handle_checkout_session(
                event,
                payment_status=Payment.Status.SUCCEEDED,
                order_status=Order.Status.COMPLETED,
            )
        elif event["type"] == "checkout.session.expired":
            handle_checkout_session(
                event,
                payment_status=Payment.Status.FAILED,
                order_status=Order.Status.CANCELLED,
            )
        else:
            # Stripe retries every non-2xx response with backoff for days, so an
            # event type we simply do not handle still has to be acknowledged.
            logger.info("Ignoring unhandled event type: %s", event["type"])

        return Response(status=http_status.HTTP_200_OK)

def handle_checkout_session(event, payment_status, order_status):
    session = event["data"]["object"]
    payment = Payment.objects.filter(stripe_session_id=session["id"]).first()

    if not payment:
        logger.error("No payment recorded for Stripe session %s", session["id"])
        return

    if payment.status == payment_status:
        # Stripe delivers events at least once. A replay must not send the
        # confirmation email a second time.
        logger.info("Payment %s already %s; ignoring replay", payment.id, payment_status)
        return

    with transaction.atomic():
        payment.status = payment_status
        # The payment intent does not exist yet when the checkout session is
        # created, so this is the only place it can be recorded.
        payment.stripe_payment_intent = (
            session.get("payment_intent") or payment.stripe_payment_intent
        )
        payment.save(update_fields=["status", "stripe_payment_intent"])

        payment.order.status = order_status
        payment.order.save(update_fields=["status"])
        if order_status == Order.Status.CANCELLED:
            # Otherwise the seats of an abandoned checkout stay BOOKED forever.
            payment.order.tickets.update(status=Ticket.Status.CANCELLED)
        logger.info("Order %s updated to %s", payment.order.id, order_status)

    if payment_status == Payment.Status.SUCCEEDED:
        try:
            send_payment_confirmation_email(payment)
        except Exception:
            # Mail must never fail the webhook: a non-2xx makes Stripe replay a
            # payment that has already been applied.
            logger.exception(
                "Confirmation email failed for payment %s", payment.id
            )
