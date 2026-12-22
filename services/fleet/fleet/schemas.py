from typing import Annotated, Any
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    field_validator,
)

Latitude = Annotated[
    float,
    Field(
        ge=-90,
        le=90,
        allow_inf_nan=False,
        description="Широта в градусах WGS 84",
        examples=[55.7558],
    ),
]
Longitude = Annotated[
    float,
    Field(
        ge=-180,
        le=180,
        allow_inf_nan=False,
        description="Долгота в градусах WGS 84",
        examples=[37.6173],
    ),
]
Name = Annotated[str, Field(pattern=r"^[^\x00]*[^\s\x00][^\x00]*$")]
StoredName = Annotated[str, Field(pattern=r"^[^\x00]+$")]
Rate = Annotated[int, Field(ge=0, lt=2**63)]


class Point(BaseModel):
    model_config = ConfigDict(strict=True)

    lat: Latitude
    lon: Longitude


class NearbyQuery(BaseModel):
    lat: Latitude
    lon: Longitude
    radius_m: Annotated[
        int,
        Field(ge=1, le=10000, description="Радиус поиска в метрах", examples=[2000]),
    ]


class TariffInput(BaseModel):
    model_config = ConfigDict(strict=True)

    name: Name
    drive_kopecks_per_min: Annotated[
        Rate,
        Field(description="Копеек за минуту движения", examples=[1190]),
    ]
    wait_kopecks_per_min: Annotated[
        Rate,
        Field(description="Копеек за минуту ожидания", examples=[450]),
    ]


class Tariff(TariffInput):
    model_config = ConfigDict(strict=False)

    name: StoredName
    tariff_id: UUID


class CarInput(BaseModel):
    plate: Name
    model: Name
    tariff_id: UUID
    enabled: StrictBool
    position: Point


class Car(BaseModel):
    car_id: UUID
    plate: str
    model: str
    position: Point
    tariff: Tariff


class ManagedCar(Car):
    enabled: bool
    occupied: bool


class NearbyCar(Car):
    distance_m: Annotated[float, Field(description="Расстояние до автомобиля в метрах")]


class ZoneInput(BaseModel):
    name: Name
    district: Name
    polygon: Annotated[
        list[Point],
        Field(
            min_length=4,
            description="Замкнутое кольцо. Первая и последняя точки совпадают",
        ),
    ]
    enabled: StrictBool

    @field_validator("polygon")
    @classmethod
    def require_closed_ring(cls, points: list[Point]) -> list[Point]:
        if points[0] != points[-1]:
            raise ValueError("Кольцо полигона должно быть замкнуто")
        return points


class Zone(ZoneInput):
    name: StoredName
    district: StoredName
    zone_id: UUID


class FinishInput(BaseModel):
    position: Point


class FinishResult(BaseModel):
    allowed: bool
    zone_id: UUID | None


class RentalTerms(BaseModel):
    enabled: bool
    tariff: Tariff
    pickup_district: str | None


class Items[T](BaseModel):
    items: list[T]


class Occupancy(BaseModel):
    car_id: UUID
    car_version: Annotated[int, Field(strict=True, gt=0, lt=2**63)]
    occupied: StrictBool


class RentalEvent(BaseModel):
    event_id: UUID
    request_id: UUID
    occurred_at: AwareDatetime
    data: dict[str, Any]
