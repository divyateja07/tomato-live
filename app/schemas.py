"""Validated wire schemas, with aliases for common coordinate spellings."""
from decimal import Decimal
from typing import Literal, Any
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator


class Coordinate(BaseModel):
    lat: float = Field(ge=-90, le=90, allow_inf_nan=False, validation_alias=AliasChoices("lat", "latitude"))
    lng: float = Field(ge=-180, le=180, allow_inf_nan=False, validation_alias=AliasChoices("lng", "lon", "longitude"))


class OrderCreate(BaseModel):
    model_config = ConfigDict(extra="allow")
    restaurant_id: str = Field(min_length=1, max_length=128, validation_alias=AliasChoices("restaurant_id", "restaurantId"))
    customer_id: str | None = Field(default=None, max_length=128, validation_alias=AliasChoices("customer_id", "customerId"))
    total: Decimal = Field(gt=0, le=1_000_000, max_digits=9, decimal_places=2, validation_alias=AliasChoices("total", "amount"))
    pickup: Coordinate | None = Field(default=None, validation_alias=AliasChoices("pickup", "restaurant_location", "pickup_location"))
    dropoff: Coordinate | None = Field(default=None, validation_alias=AliasChoices("dropoff", "delivery_location", "dropoff_location", "customer_location", "destination", "delivery"))
    items: list[dict[str, Any]] = Field(default_factory=list, max_length=100)

    @model_validator(mode="before")
    @classmethod
    def flat_coordinates(cls, value):
        if not isinstance(value, dict):
            return value
        data = dict(value)
        for target, prefixes in [("pickup", ("pickup", "restaurant")), ("dropoff", ("dropoff", "delivery", "customer"))]:
            for prefix in prefixes:
                a, b = prefix + "_lat", prefix + "_lng"
                if a in data or b in data:
                    data.setdefault(target, {"lat": data.get(a), "lng": data.get(b)})
                    data.pop(a, None)
                    data.pop(b, None)
                    break
        return data


Status = Literal["PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]


class StatusUpdate(BaseModel):
    status: Status = Field(validation_alias=AliasChoices("status", "new_status", "newStatus"))

    @field_validator("status", mode="before")
    @classmethod
    def normalize(cls, value):
        if isinstance(value, str):
            result = value.strip().upper().replace("-", "_").replace(" ", "_")
            return "CANCELLED" if result == "CANCELED" else result
        return value


class RiderPing(Coordinate):
    pass


class EvalActors(BaseModel):
    riders: int = Field(default=0, ge=0, le=1000)
    restaurants: int = Field(default=0, ge=0, le=1000)
    customers: int = Field(default=0, ge=0, le=1000)
    near: Coordinate
    rider_capacity: int = Field(default=2, ge=1, le=10)


class PaymentData(BaseModel):
    order_id: str = Field(min_length=1, max_length=128)
    amount: Decimal = Field(gt=0, le=1_000_000, max_digits=9, decimal_places=2)


class PaymentEvent(BaseModel):
    id: str = Field(min_length=1, max_length=128)
    type: Literal["payment.succeeded"]
    data: PaymentData


class SupportQuestion(BaseModel):
    order_id: str | None = Field(default=None, max_length=128, validation_alias=AliasChoices("order_id", "orderId"))
    question: str = Field(min_length=1, max_length=1000, validation_alias=AliasChoices("question", "message", "query"))


class Login(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=256)


# Response schemas make the OpenAPI contract useful to API clients.
class OrderResponse(BaseModel):
    id: str
    status: Status
    total: float
    customer_id: str
    restaurant_id: str
    rider_id: str | None
    payment_status: Literal["PENDING", "SUCCEEDED"]
    paid: bool
    pickup: Coordinate
    dropoff: Coordinate
    items: list[dict[str, Any]]
    created_at: float
    updated_at: float
    ready_at: float | None
    assigned_at: float | None
    picked_up_at: float | None
    delivered_at: float | None


class EvalIdentity(BaseModel):
    id: str
    token: str


class EvalRider(EvalIdentity):
    capacity: int


class EvalResponse(BaseModel):
    riders: list[EvalRider]
    restaurants: list[EvalIdentity]
    customers: list[EvalIdentity]


class OfferResponse(BaseModel):
    offer_id: str
    order_id: str


class OffersResponse(BaseModel):
    offers: list[OfferResponse]


class ErrorBody(BaseModel):
    code: str
    message: str
    details: Any | None = None


class ErrorResponse(BaseModel):
    error: ErrorBody
