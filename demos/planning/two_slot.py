"""Two-slot worked example from the collection sheet."""

from pygbif.planning import CollectionSheet
from pygbif.planning.model import Package, Quotas, Requirement, Station


def two_slot_sheet(known=None):
    known = known or {}

    def dwca(pid, rows, stations, pre, release, fields=("occurrenceID", "decimalLatitude", "decimalLongitude")):
        return Package(
            id=pid,
            predicate={
                "type": "in",
                "key": "OCCURRENCE_ID",
                "values": [f"obs-{r}" for r in sorted(rows)],
            },
            format="DWCA",
            rows=frozenset(str(r) for r in rows),
            fields=frozenset(fields),
            stations=frozenset(stations),
            pre_stations=frozenset(pre),
            release=release,
        )

    release_north = {"station": frozenset(["north"])}
    release_south = {"station": frozenset(["south"])}

    packages = {
        "A": dwca("A", {1, 2, 4}, ["station"], ["station"], {}),
        "B": dwca("B", {1, 3, 4}, ["station"], ["station"], {}),
        "H": dwca("H", {1, 4}, ["station"], ["station"], {}),
        "N": dwca("N", {2, 6, 7}, ["station"], [], release_north),
        "S": dwca("S", {3, 8, 9}, ["station"], [], release_south),
    }
    station = Station(
        id="station",
        outcomes=("north", "south"),
        review_day=2,
        requirements=(
            Requirement("station", frozenset(["1"]), "occurrenceID", 1, "obs-1"),
            Requirement("station", frozenset(["2"]), "decimalLatitude", 3, "obs-2", frozenset(["north"])),
            Requirement("station", frozenset(["4"]), "decimalLatitude", 3, "obs-4", frozenset(["north"])),
            Requirement("station", frozenset(["3"]), "decimalLatitude", 3, "obs-3", frozenset(["south"])),
            Requirement("station", frozenset(["4"]), "decimalLatitude", 3, "obs-4", frozenset(["south"])),
        ),
        pre_packages=("A", "B", "H"),
        post_packages={"north": ("N",), "south": ("S",)},
    )
    return CollectionSheet(
        stations={"station": station},
        packages=packages,
        quotas=Quotas(max_requests=2, max_rows=5),
        known_replies=known,
        current_day=1,
        horizon=3,
        name="two-slot",
    )
