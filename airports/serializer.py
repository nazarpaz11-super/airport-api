from rest_framework import serializers
from airports.models import Seat, SeatType, Country, Airport, Airline, Airplane, Flight, City
import logging
from django.db import transaction


logger = logging.getLogger(__name__)


class CountrySerializer(serializers.ModelSerializer):
    class Meta:
        model = Country
        fields = ("id", "name", "code")
        read_only_fields = ("id",)


class CitySerializer(serializers.ModelSerializer):
    country = serializers.SlugRelatedField(
        slug_field="name",
        queryset=Country.objects.all(),
    )

    class Meta:
        model = City
        fields = ("id", "name", "country")
        read_only_fields = ("id",)


class AirportSerializer(serializers.ModelSerializer):

    city = serializers.SlugRelatedField(
        slug_field="name",
        queryset=City.objects.all(),
    )

    country = serializers.SlugRelatedField(
        slug_field="name",
        queryset=Country.objects.all(),
    )

    class Meta:
        model = Airport
        fields = ("id", "city", "code", "country")
        read_only_fields = ("id",)

    def validate(self, data):
        city = data.get("city", getattr(self.instance, "city", None))
        country = data.get("country", getattr(self.instance, "country", None))
        if city and country and city.country_id != country.id:
            raise serializers.ValidationError(
                {"city": f"{city} is not in {country}."}
            )
        return data


class AirlineSerializer(serializers.ModelSerializer):
    airport = serializers.SlugRelatedField(
        slug_field="code",
        queryset=Airport.objects.all(),
        many=True,
    )

    country = serializers.SlugRelatedField(
        slug_field="name",
        queryset=Country.objects.all(),
    )

    class Meta:
        model = Airline
        fields = ("id", "name", "founded_year", "headquarters", "airport", "country")
        read_only_fields = ("id",)


class SeatTypeSerializer(serializers.ModelSerializer):
    class Meta:
        model = SeatType
        fields = ("id", "seat_class", "num_seats", "num_rows", "seats_in_row")
        read_only_fields = ("id",)

    def validate(self, data):
        # Fall back to the stored values so a partial update does not
        # multiply None by None.
        def current(name):
            return data.get(name, getattr(self.instance, name, None))

        num_seats = current("num_seats")
        num_rows = current("num_rows")
        seats_in_row = current("seats_in_row")

        if None in (num_seats, num_rows, seats_in_row):
            return data

        if num_seats != seats_in_row * num_rows:
            raise serializers.ValidationError(
                f"Number of seats {num_seats} must be equal to number of rows * seats in row"
            )
        return data


class ShortSeatTypeSerializer(SeatTypeSerializer):
    class Meta:
        model = SeatType
        fields = ("seat_class", "num_seats")
        read_only_fields = ("id",)


class AirplaneSerializer(serializers.ModelSerializer):
    airline = serializers.SlugRelatedField(
        slug_field="name",
        queryset=Airline.objects.all(),
    )
    seat_type = SeatTypeSerializer(many=True, read_only=False, allow_empty=False)

    class Meta:
        model = Airplane
        fields = ("id", "model", "airline", "reg_number", "seat_type")
        read_only_fields = ("id",)

    @transaction.atomic
    def create(self, validated_data):
        seat_types = validated_data.pop("seat_type")
        airplane = Airplane.objects.create(**validated_data)
        for seat_type in seat_types:
            SeatType.objects.create(airplane=airplane, **seat_type)
        return airplane

    def update(self, instance, validated_data):
        # Seats are generated from the layout once, and tickets point at them.
        # DRF cannot update a nested list in place (it raised an assertion -
        # a 500), and regenerating seats would orphan sold tickets.
        if "seat_type" in validated_data:
            raise serializers.ValidationError(
                {"seat_type": "The seat layout cannot be changed after the airplane is created."}
            )
        return super().update(instance, validated_data)


class AirplaneRetrieveSerializer(AirplaneSerializer):
    seat_type = SeatTypeSerializer(many=True, read_only=True)


class AirplaneListSerializer(AirplaneSerializer):
    seat_type = ShortSeatTypeSerializer(many=True, read_only=True)

 
class FlightSerializer(serializers.ModelSerializer):
    from_airport = serializers.SlugRelatedField(
        slug_field="code",
        queryset=Airport.objects.all(),
    )
    to_airport = serializers.SlugRelatedField(
        slug_field="code",
        queryset=Airport.objects.all(),
    )
    airplane = serializers.SlugRelatedField(
        slug_field="reg_number",
        queryset=Airplane.objects.all(),
    )

    class Meta:
        model = Flight
        fields = (
            "id",
            "status",
            "from_airport",
            "to_airport",
            "departure",
            "arrival",
            "airplane",
            # Without it an admin could not set a fare through the API, and a
            # flight with base_price 0 can never be sold.
            "base_price",
        )
        read_only_fields = ("id",)

    def validate(self, data):
        # On PATCH only the changed fields are in data; compare against the
        # stored values instead of crashing on None.
        def current(name):
            return data.get(name, getattr(self.instance, name, None))

        departure = current("departure")
        arrival = current("arrival")
        if departure and arrival and arrival <= departure:
            logger.warning(
                "Invalid flight dates. Departure=%s, Arrival=%s", departure, arrival
            )
            raise serializers.ValidationError("Arrival must be later than departure.")

        from_airport = current("from_airport")
        to_airport = current("to_airport")
        if from_airport and to_airport and from_airport == to_airport:
            raise serializers.ValidationError(
                "Departure and arrival airports must be different."
            )

        return data


class FlightRetrieveSerializer(FlightSerializer):
    airplane = AirplaneRetrieveSerializer(read_only=True)
    # Only active tickets: a cancelled ticket frees its seat, so counting it
    # showed seats as taken that were in fact for sale.
    taken_seats = serializers.SerializerMethodField()
    tickets_taken = serializers.SerializerMethodField()

    class Meta:
        model = Flight
        fields = (
            "id",
            "status",
            "from_airport",
            "to_airport",
            "departure",
            "arrival",
            "airplane",
            "base_price",
            "taken_seats",
            "tickets_taken",
        )
        read_only_fields = ("id",)

    def _active_tickets(self, flight):
        from tickets.models import Ticket

        return flight.tickets.filter(
            status__in=(Ticket.Status.BOOKED, Ticket.Status.USED)
        )

    def get_taken_seats(self, flight) -> list[int]:
        return list(
            self._active_tickets(flight)
            .exclude(seat__isnull=True)
            .order_by("seat__seat_number")
            .values_list("seat__seat_number", flat=True)
        )

    def get_tickets_taken(self, flight) -> int:
        return self._active_tickets(flight).count()


class SeatSerializer(serializers.ModelSerializer):
    class Meta:
        model = Seat
        fields = ("id", "seat_number", "row", "seat_class", "airplane")
        read_only_fields = ("id",)
