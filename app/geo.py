"""Efficient latest-location storage and exact distance after RTree filtering."""
import math
import time

EARTH_KM = 6371.0088


def distance_km(lat1, lng1, lat2, lng2):
    """Haversine great-circle distance; no external maps service."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dlat, dlng = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dlat / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlng / 2) ** 2
    return 2 * EARTH_KM * math.asin(math.sqrt(max(0, min(1, a))))


def upsert_location(conn, rider_id, lat, lng, now=None):
    now = time.time() if now is None else now
    conn.execute(
        """INSERT INTO rider_locations(rider_id,lat,lng,last_seen) VALUES(?,?,?,?)
        ON CONFLICT(rider_id) DO UPDATE SET lat=excluded.lat,lng=excluded.lng,last_seen=excluded.last_seen
        WHERE excluded.last_seen >= rider_locations.last_seen""",
        (rider_id, lat, lng, now),
    )


def available_nearby(conn, lat, lng, radius, now, offline_seconds, order_id):
    """RTree bounding box narrows candidates; SQL excludes offline and reserved riders."""
    delta = math.degrees(radius / EARTH_KM)
    min_lat, max_lat = max(-90, lat - delta), min(90, lat + delta)
    max_abs_lat = max(abs(min_lat), abs(max_lat))
    lng_delta = min(180, delta / max(1e-8, math.cos(math.radians(max_abs_lat))))
    low, high = lng - lng_delta, lng + lng_delta
    # All longitudes only near a pole or dateline; exact distance still applies.
    lng_filter = "AND g.max_lng >= ? AND g.min_lng <= ?" if low >= -180 and high <= 180 else ""
    rows = conn.execute(f"""
        SELECT l.rider_id,l.lat,l.lng,a.capacity,
            (SELECT COUNT(*) FROM orders o
             WHERE o.rider_id=l.rider_id AND o.status IN ('READY','PICKED_UP')) +
            (SELECT COUNT(*) FROM offers f
             WHERE f.rider_id=l.rider_id AND f.state='PENDING' AND f.expires_at>?) AS load,
            (SELECT MAX(f.created_at) FROM offers f
             WHERE f.rider_id=l.rider_id AND f.order_id=?) AS last_offer
        FROM rider_geo g
        JOIN rider_locations l ON l.location_id=g.location_id
        JOIN actors a ON a.id=l.rider_id
        WHERE g.max_lat>=? AND g.min_lat<=? {lng_filter}
          AND l.last_seen>? AND a.role='rider'
    """, [now, order_id, min_lat, max_lat] + ([low, high] if lng_filter else []) + [now-offline_seconds]).fetchall()
    candidates = []
    for row in rows:
        if row["load"] >= row["capacity"]:
            continue
        distance = distance_km(lat, lng, row["lat"], row["lng"])
        if distance <= radius:
            candidates.append((row, distance))
    # Try fresh riders in nearest-first order; then revisit previously tried riders
    # in least-recently-offered order if everyone in range has already been tried.
    candidates.sort(key=lambda item: (
        item[0]["last_offer"] is not None,
        item[0]["last_offer"] or 0,
        item[1], item[0]["rider_id"],
    ))
    return candidates
