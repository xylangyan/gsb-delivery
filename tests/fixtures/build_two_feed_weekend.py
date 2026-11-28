"""Build a deterministic two-feed, weekend cross-midnight fixture.

Feed A (MetroRail) runs a Saturday service whose last trip reaches
West Station at 24:08:00 (next-day 00:08).  Feed B (CityBus) runs a
Sunday service with an express and a local onward from West Station.

The fixture is intentionally small and encodes the conditions named in
the task: a 24:xx arrival, a same pass used for two consecutive rides,
an express that only continues an existing pass, a local that can be
bought but breaks the daily cap, a cross-feed free-transfer window that
expires on the earlier first leg, one express trip with no fare rule,
and a trip_id ("T900") that exists in both feeds.
"""
import csv
import os

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "two-feed-weekend")


def write(path, header, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def build_feed_a(root):
    write(
        os.path.join(root, "agency.txt"),
        ["agency_id", "agency_name", "agency_url", "agency_timezone"],
        [["METRO", "MetroRail", "https://example.invalid/metrorail", "America/Los_Angeles"]],
    )
    write(
        os.path.join(root, "stops.txt"),
        ["stop_id", "stop_name", "stop_lat", "stop_lon", "zone_id"],
        [
            ["A_RIVERSIDE", "Riverside", "47.7000", "-122.3000", "Z1"],
            ["A_RIVERSIDE_N", "Riverside North", "47.7050", "-122.3000", "Z1"],
            ["A_WEST", "West Station", "47.6500", "-122.3200", "Z2"],
        ],
    )
    write(
        os.path.join(root, "routes.txt"),
        ["route_id", "agency_id", "route_short_name", "route_long_name", "route_type"],
        [["A_R1", "METRO", "L1", "Riverside - West Station", "2"]],
    )
    write(
        os.path.join(root, "trips.txt"),
        ["route_id", "service_id", "trip_id", "trip_headsign", "direction_id"],
        [
            ["A_R1", "A_SAT", "T900", "West Station", "0"],
            ["A_R1", "A_SAT", "T901", "West Station", "0"],
            ["A_R1", "A_SAT", "T902", "West Station", "0"],
        ],
    )
    write(
        os.path.join(root, "stop_times.txt"),
        ["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence"],
        [
            ["T900", "23:48:00", "23:48:00", "A_RIVERSIDE", "1"],
            ["T900", "24:00:00", "24:00:00", "A_WEST", "2"],
            ["T901", "23:55:00", "23:55:00", "A_RIVERSIDE", "1"],
            ["T901", "24:08:00", "24:08:00", "A_WEST", "2"],
            ["T902", "24:00:00", "24:00:00", "A_RIVERSIDE_N", "1"],
            ["T902", "24:18:00", "24:18:00", "A_WEST", "2"],
        ],
    )
    write(
        os.path.join(root, "calendar.txt"),
        ["service_id", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
         "start_date", "end_date"],
        [["A_SAT", "0", "0", "0", "0", "0", "1", "0", "20261101", "20261231"]],
    )
    write(
        os.path.join(root, "calendar_dates.txt"),
        ["service_id", "date", "exception_type"],
        [],
    )
    write(
        os.path.join(root, "fare_attributes.txt"),
        ["fare_id", "price", "currency_type", "payment_method", "transfers", "transfer_duration"],
        [
            ["F_PASS2", "5.00", "USD", "0", "1", "1500"],
            ["F_SINGLE", "3.50", "USD", "0", "0", ""],
        ],
    )
    write(
        os.path.join(root, "fare_rules.txt"),
        ["fare_id", "route_id", "origin_id", "destination_id"],
        [
            ["F_PASS2", "A_R1", "Z1", "Z2"],
            ["F_SINGLE", "A_R1", "Z1", "Z2"],
        ],
    )


def build_feed_b(root):
    write(
        os.path.join(root, "agency.txt"),
        ["agency_id", "agency_name", "agency_url", "agency_timezone"],
        [["CITYBUS", "CityBus", "https://example.invalid/citybus", "America/Los_Angeles"]],
    )
    write(
        os.path.join(root, "stops.txt"),
        ["stop_id", "stop_name", "stop_lat", "stop_lon", "zone_id"],
        [
            ["B_WEST", "West Station", "47.6500", "-122.3200", "Z1"],
            ["B_HARBOR", "Harbor", "47.6000", "-122.3300", "Z3"],
        ],
    )
    write(
        os.path.join(root, "routes.txt"),
        ["route_id", "agency_id", "route_short_name", "route_long_name", "route_type"],
        [
            ["B_EXPRESS", "CITYBUS", "X1", "West Station - Harbor Express", "3"],
            ["B_LOCAL", "CITYBUS", "L2", "West Station - Harbor Local", "3"],
            ["B_EXPRESS_NF", "CITYBUS", "X2", "West Station - Harbor Express (no fare rule)", "3"],
        ],
    )
    write(
        os.path.join(root, "trips.txt"),
        ["route_id", "service_id", "trip_id", "trip_headsign", "direction_id"],
        [
            ["B_EXPRESS", "B_SUN", "B_X1", "Harbor", "0"],
            ["B_LOCAL", "B_SUN", "T900", "Harbor", "0"],
            ["B_EXPRESS_NF", "B_SUN", "B_X2", "Harbor", "0"],
        ],
    )
    write(
        os.path.join(root, "stop_times.txt"),
        ["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence"],
        [
            ["B_X1", "00:20:00", "00:20:00", "B_WEST", "1"],
            ["B_X1", "00:45:00", "00:45:00", "B_HARBOR", "2"],
            ["T900", "00:15:00", "00:15:00", "B_WEST", "1"],
            ["T900", "01:10:00", "01:10:00", "B_HARBOR", "2"],
            ["B_X2", "00:18:00", "00:18:00", "B_WEST", "1"],
            ["B_X2", "00:40:00", "00:40:00", "B_HARBOR", "2"],
        ],
    )
    write(
        os.path.join(root, "calendar.txt"),
        ["service_id", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
         "start_date", "end_date"],
        [["B_SUN", "0", "0", "0", "0", "0", "0", "1", "20261101", "20261231"]],
    )
    # Temporary weekend cancellation: B's Sunday service is dropped on 2026-12-06.
    write(
        os.path.join(root, "calendar_dates.txt"),
        ["service_id", "date", "exception_type"],
        [["B_SUN", "20261206", "2"]],
    )
    write(
        os.path.join(root, "fare_attributes.txt"),
        ["fare_id", "price", "currency_type", "payment_method", "transfers", "transfer_duration"],
        [
            ["F_PASS2", "5.00", "USD", "0", "1", "1500"],
            ["F_SINGLE", "3.50", "USD", "0", "0", ""],
        ],
    )
    write(
        os.path.join(root, "fare_rules.txt"),
        ["fare_id", "route_id", "origin_id", "destination_id"],
        [
            ["F_PASS2", "B_EXPRESS", "Z1", "Z3"],
            ["F_SINGLE", "B_LOCAL", "Z1", "Z3"],
        ],
    )

def build():
    build_feed_a(os.path.join(OUT, "A"))
    build_feed_b(os.path.join(OUT, "B"))
    print("wrote", OUT)


if __name__ == "__main__":
    build()
