"""Distance and delivery-ETA model. ETA = prep_minutes + travel time (restaurant -> user)."""
from __future__ import annotations

import math

from app.config import PICKUP_BUFFER_MIN, RIDER_SPEED_KMPH, ROAD_FACTOR

# Centroid of each city's restaurants; used when a user has no geocoded address.
CITY_CENTERS: dict[str, tuple[float, float]] = {
    "Bengaluru": (12.9716, 77.5946),
    "Mumbai": (19.0596, 72.8777),
    "Delhi": (28.6139, 77.2090),
    "Hyderabad": (17.3850, 78.4867),
    "Chennai": (13.0827, 80.2707),
    "Pune": (18.5204, 73.8567),
}
CITY_ALIASES = {"bangalore": "Bengaluru", "bengaluru": "Bengaluru", "bombay": "Mumbai", "mumbai": "Mumbai",
                "delhi": "Delhi", "new delhi": "Delhi", "hyderabad": "Hyderabad", "chennai": "Chennai",
                "madras": "Chennai", "pune": "Pune"}


def normalize_city(city: str | None) -> str | None:
    if not city:
        return None
    return CITY_ALIASES.get(city.strip().lower(), city.strip().title())


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def travel_minutes(distance_km: float) -> int:
    """Road distance ~= 1.3x straight line, rider at 20 km/h, plus a fixed pickup buffer."""
    return round(distance_km * ROAD_FACTOR / RIDER_SPEED_KMPH * 60) + PICKUP_BUFFER_MIN


def user_point(user) -> tuple[float, float]:
    if user.lat is not None and user.lng is not None:
        return user.lat, user.lng
    return CITY_CENTERS.get(user.city, CITY_CENTERS["Bengaluru"])


def eta_minutes(prep_minutes: int, distance_km: float) -> int:
    return int(prep_minutes) + travel_minutes(distance_km)
