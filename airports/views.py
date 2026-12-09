from rest_framework import viewsets
from rest_framework.exceptions import ValidationError

from airports.models import (
    Country,
    Airport,
    Airline,
    Airplane,
    Flight,
    Seat,
    SeatType,
    City,
)
from config.permissions import IsAdminAllORIsAuthenticatedReadOnly
from airports.serializer import (
    AirplaneListSerializer,
    CitySerializer,
    CountrySerializer,
    AirportSerializer,
    AirlineSerializer, 
    AirplaneSerializer, 
    FlightSerializer,
    SeatSerializer,
    SeatTypeSerializer,
    AirplaneRetrieveSerializer,
    FlightRetrieveSerializer,
)
from rest_framework.pagination import PageNumberPagination


class FlightPagination(PageNumberPagination):
    page_size = 5
    page_size_query_param = "page_size"
    max_page_size = 50


class CountryViewSet(
    viewsets.ModelViewSet,
):
    queryset = Country.objects.all()
    serializer_class = CountrySerializer
    filterset_fields = ["name", "code"]


class AirportViewSet(
    viewsets.ModelViewSet,
):
    queryset = Airport.objects.all()
    serializer_class = AirportSerializer
    filterset_fields = ["code", "city", "country"]


class AirlineViewSet(
    viewsets.ModelViewSet,
):
    queryset = Airline.objects.all()
    serializer_class = AirlineSerializer
    filterset_fields = ["name", "country", "airport"]


class AirplaneViewSet(
    viewsets.ModelViewSet,
):
    queryset = Airplane.objects.all()
    serializer_class = AirplaneSerializer
    permission_classes = (IsAdminAllORIsAuthenticatedReadOnly,)
    search_fields = ['model', 'reg_number', 'airline__name', 'seat_type__num_seats']

    @staticmethod
    def _params_to_ints(query_string):
        """Converts a string of format '1,2,3' to a list of integers [1, 2, 3]"""
        try:
            return [int(str_id) for str_id in query_string.split(",")]
        except ValueError:
            # ?seat_type=abc used to raise ValueError and answer with a 500.
            raise ValidationError(
                {"seat_type": "Expected a comma-separated list of integers."}
            ) from None

    def get_serializer_class(self):
        if self.action == "list":
            return AirplaneListSerializer
        if self.action == "retrieve":
            return AirplaneRetrieveSerializer
        return AirplaneSerializer
    
    def get_queryset(self):
        queryset = self.queryset

        seat_type = self.request.query_params.get("seat_type")
        seat_class = self.request.query_params.get("seat_class")
        if seat_class:
            seat_class_list = seat_class.split(",")
            queryset = queryset.filter(seat_type__seat_class__in=seat_class_list)
        if seat_type:
            seat_type = self._params_to_ints(seat_type)
            queryset = queryset.filter(seat_type__id__in=seat_type)
        if seat_class or seat_type:
            # The join on seat_type returns one row per matching seat type, so
            # an airplane with two matching classes was listed twice.
            queryset = queryset.distinct()

        queryset = queryset.select_related("airline")
        if self.action in ("list", "retrieve"):
            return queryset.prefetch_related("seat_type")

        return queryset


class FlightViewSet(
    viewsets.ModelViewSet,
):
    
    queryset = Flight.objects.select_related(
        "from_airport", "to_airport", "airplane__airline"
    )
    serializer_class = FlightSerializer
    pagination_class = FlightPagination
    filterset_fields = ["status", "from_airport", "to_airport", "airplane"]


    def get_serializer_class(self):
        if self.action == "retrieve":
            return FlightRetrieveSerializer
        return FlightSerializer


class SeatTypeViewSet(viewsets.ReadOnlyModelViewSet):
    """Read-only: seat types are created with their airplane.

    The serializer has no airplane field, so a POST here could only fail
    with an IntegrityError (a 500), and editing a layout would not
    regenerate the seats that were already built from it.
    """

    queryset = SeatType.objects.all()
    serializer_class = SeatTypeSerializer
    filterset_fields = ["seat_class", "airplane"]


class SeatViewSet(
    viewsets.ModelViewSet,
):
    queryset = Seat.objects.all()
    serializer_class = SeatSerializer
    filterset_fields = ["seat_class", "airplane", "row"]


class CityViewSet(
    viewsets.ModelViewSet,
):
    queryset = City.objects.all()
    serializer_class = CitySerializer
    filterset_fields = ["name", "country"]


