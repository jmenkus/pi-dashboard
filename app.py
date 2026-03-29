from flask import Flask, jsonify, render_template
import requests

app = Flask(__name__)

# --- Config ---
# Fulton St station stop IDs for A/C and 2/3
# A/C: A38N (northbound), A38S (southbound)
# 2/3: 229N (northbound), 229S (southbound)
SUBWAY_STOPS = {
    "A/C": {"N": "A38N", "S": "A32S"},  # southbound: Canal St + ~4min offset (A38S absent from feed)
    "2/3": {"N": "229N", "S": "229S"},
}

# Minutes to add to Canal St southbound times to estimate Fulton St arrival
CANAL_ST_OFFSET = 2

# Open-Meteo — NYC coordinates
LAT, LON = 40.7078, -74.005

WEATHER_URL = (
    "https://api.open-meteo.com/v1/forecast"
    f"?latitude={LAT}&longitude={LON}"
    "&current=temperature_2m,apparent_temperature,weathercode"
    "&daily=temperature_2m_max,temperature_2m_min,uv_index_max"
    "&hourly=temperature_2m,precipitation_probability,uv_index,weathercode"
    "&temperature_unit=fahrenheit&windspeed_unit=mph&timezone=America/New_York"
    "&forecast_days=2"
)

AQI_URL = (
    "https://air-quality-api.open-meteo.com/v1/air-quality"
    f"?latitude={LAT}&longitude={LON}&current=us_aqi"
)

# MTA GTFS-RT feeds — no API key required
MTA_FEEDS = {
    "ACE": "https://api-endpoint.mta.info/Dataservice/mtagtfsfeeds/nyct%2Fgtfs-ace",
    "123": "https://api-endpoint.mta.info/Dataservice/mtagtfsfeeds/nyct%2Fgtfs",
}


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/weather")
def weather():
    from datetime import datetime
    resp = requests.get(WEATHER_URL, timeout=10)
    resp.raise_for_status()
    raw = resp.json()

    current = raw["current"]
    daily = raw["daily"]
    hourly = raw["hourly"]

    # Slice next 24 hours starting from current hour
    now_hour = datetime.now().strftime("%Y-%m-%dT%H:00")
    times = hourly["time"]
    try:
        start = times.index(now_hour)
    except ValueError:
        start = 0
    end = start + 24

    try:
        aqi_resp = requests.get(AQI_URL, timeout=10)
        aqi_resp.raise_for_status()
        aqi = aqi_resp.json()["current"]["us_aqi"]
    except Exception:
        aqi = None

    return jsonify({
        "temp": current["temperature_2m"],
        "feels_like": current["apparent_temperature"],
        "code": current["weathercode"],
        "aqi": aqi,
        "high": daily["temperature_2m_max"][0],
        "low": daily["temperature_2m_min"][0],
        "uv_max": daily["uv_index_max"][0],
        "hourly": {
            "time": times[start:end],
            "temp": hourly["temperature_2m"][start:end],
            "precip_prob": hourly["precipitation_probability"][start:end],
            "uv": hourly["uv_index"][start:end],
            "code": hourly["weathercode"][start:end],
        }
    })


@app.route("/api/subway")
def subway():
    from google.transit import gtfs_realtime_pb2
    from datetime import datetime

    arrivals = {}
    now = datetime.now().timestamp()

    for feed_name, url in MTA_FEEDS.items():
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        feed = gtfs_realtime_pb2.FeedMessage()
        feed.ParseFromString(resp.content)

        for entity in feed.entity:
            if not entity.HasField("trip_update"):
                continue
            route = entity.trip_update.trip.route_id
            if route not in ("A", "C", "2", "3"):
                continue
            for stop_time in entity.trip_update.stop_time_update:
                for line, stops in SUBWAY_STOPS.items():
                    for direction, stop_id in stops.items():
                        if stop_time.stop_id == stop_id:
                            t = stop_time.arrival.time or stop_time.departure.time
                            mins = round((t - now) / 60)
                            if line == "A/C" and direction == "S":
                                mins += CANAL_ST_OFFSET
                            if 0 <= mins <= 30:
                                key = f"{line} {direction}"
                                arrivals.setdefault(key, []).append(mins)

    for key in arrivals:
        arrivals[key] = sorted(arrivals[key])[:6]

    return jsonify(arrivals)


@app.route("/api/debug/stops")
def debug_stops():
    from google.transit import gtfs_realtime_pb2
    stops_seen = {}
    for feed_name, url in MTA_FEEDS.items():
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        feed = gtfs_realtime_pb2.FeedMessage()
        feed.ParseFromString(resp.content)
        for entity in feed.entity:
            if not entity.HasField("trip_update"):
                continue
            route = entity.trip_update.trip.route_id
            if route not in ("A", "C", "2", "3"):
                continue
            for stop_time in entity.trip_update.stop_time_update:
                sid = stop_time.stop_id
                stops_seen.setdefault(route, set()).add(sid)
    return jsonify({k: sorted(v) for k, v in stops_seen.items()})


def haversine_miles(lat1, lon1, lat2, lon2):
    from math import radians, sin, cos, sqrt, atan2
    R = 3958.8
    dlat = radians(lat2 - lat1)
    dlon = radians(lon2 - lon1)
    a = sin(dlat/2)**2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(dlon/2)**2
    return R * 2 * atan2(sqrt(a), sqrt(1 - a))

def calc_bearing(lat1, lon1, lat2, lon2):
    from math import radians, sin, cos, atan2, degrees
    dlon = radians(lon2 - lon1)
    lat1, lat2 = radians(lat1), radians(lat2)
    y = sin(dlon) * cos(lat2)
    x = cos(lat1) * sin(lat2) - sin(lat1) * cos(lat2) * cos(dlon)
    return (degrees(atan2(y, x)) + 360) % 360


@app.route("/api/adsb/debug")
def adsb_debug():
    deg = 0.15
    resp = requests.get(
        "https://opensky-network.org/api/states/all",
        params={"lamin": LAT-deg, "lomin": LON-deg, "lamax": LAT+deg, "lomax": LON+deg},
        timeout=15
    )
    resp.raise_for_status()
    states = resp.json().get("states") or []
    return jsonify([{
        "callsign": s[1],
        "lat": s[6], "lon": s[5],
        "alt_m": s[7],
        "dist_miles": round(haversine_miles(LAT, LON, s[6], s[5]), 2) if s[6] and s[5] else None,
    } for s in states])


@app.route("/api/adsb")
def adsb():
    deg = 0.40
    resp = requests.get(
        "https://opensky-network.org/api/states/all",
        params={"lamin": LAT-deg, "lomin": LON-deg, "lamax": LAT+deg, "lomax": LON+deg},
        timeout=15
    )
    resp.raise_for_status()
    states = resp.json().get("states") or []

    # Fields: [icao24, callsign, origin_country, time_pos, last_contact,
    #          lon, lat, baro_alt, on_ground, velocity, heading, vert_rate,
    #          sensors, geo_alt, squawk, spi, position_source]
    aircraft = []
    for s in states:
        alon, alat = s[5], s[6]
        if alat is None or alon is None:
            continue
        if s[8]:  # on_ground
            continue
        baro_alt_m = s[7]
        if baro_alt_m is None or baro_alt_m < 0:
            continue
        dist = haversine_miles(LAT, LON, alat, alon)
        if dist > 25.0:
            continue
        aircraft.append({
            "flight":   (s[1] or "").strip(),
            "type":     "",
            "operator": s[2] or "",
            "origin":   "",
            "dest":     "",
            "altitude": round(baro_alt_m * 3.28084),
            "speed":    round(s[9] * 1.94384) if s[9] else None,  # m/s to knots
            "distance": round(dist, 2),
            "bearing":  round(calc_bearing(LAT, LON, alat, alon)),
        })


    aircraft.sort(key=lambda a: a["distance"])
    return jsonify(aircraft)


@app.route("/api/date")
def date_info():
    from datetime import date
    today = date.today()
    hebcal_url = (
        f"https://www.hebcal.com/converter"
        f"?cfg=json&gy={today.year}&gm={today.month}&gd={today.day}&g2h=1"
    )
    resp = requests.get(hebcal_url, timeout=10)
    resp.raise_for_status()
    heb = resp.json()
    return jsonify({
        "gregorian": f"{today.strftime('%A, %B')} {today.day}",
        "hebrew": f"{heb['hd']} {heb['hm']} {heb['hy']}",
    })


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080, debug=True)
