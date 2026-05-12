"""Static GTFS loading keeps Berlin's U-Bahn and S-Bahn and nothing else."""

import zipfile
from datetime import date
from pathlib import Path

from headway.config import Settings
from headway.static_gtfs import extract_rail

FILES = {
    "agency.txt": (
        "agency_id,agency_name\n"
        "1,S-Bahn Berlin GmbH\n108,DB Regio AG\n796,Berliner Verkehrsbetriebe\n"
    ),
    "routes.txt": (
        "route_id,agency_id,route_short_name,route_type\n"
        "u2,796,U2,400\ns1,1,S1,109\n"
        "s1-magdeburg,108,S1,109\nre1,108,RE1,100\nu2-bus,796,U2,700\n"
    ),
    "trips.txt": (
        "route_id,service_id,trip_id,direction_id\n"
        "u2,wk,t1,0\ns1,wk,t2,1\ns1-magdeburg,x,t3,0\nre1,x,t4,0\nu2-bus,x,t5,0\n"
    ),
    "stop_times.txt": (
        "trip_id,stop_id,stop_sequence,arrival_time,departure_time\n"
        + "".join(f"t{i},a,0,23:50:00,23:51:00\nt{i},b,1,24:10:00,24:11:00\n" for i in range(1, 6))
    ),
    # Mon 14 to Wed 16 Dec, minus the Tuesday, plus the Saturday.
    "calendar.txt": (
        "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
        "wk,1,1,1,1,1,0,0,20261214,20261216\n"
    ),
    "calendar_dates.txt": "service_id,date,exception_type\nwk,20261215,2\nwk,20261219,1\n",
    "stops.txt": "stop_id,stop_name,stop_lat,stop_lon\na,A,52.5,13.4\nb,B,52.6,13.5\n",
}


def test_defaults_keep_only_berlin_u_and_s_bahn(tmp_path: Path) -> None:
    path = tmp_path / "gtfs.zip"
    with zipfile.ZipFile(path, "w") as zf:
        for name, text in FILES.items():
            zf.writestr(name, text)
    s = Settings(_env_file=None)  # type: ignore[call-arg]

    meta = extract_rail(path, s.route_types, s.agency_names)

    assert {r["route_id"] for r in meta["routes"]} == {"u2", "s1"}
    assert set(meta["trips"]) == {"t1", "t2"}
    assert meta["trip_times"]["t1"] == ("wk", 85860, 87000)  # past midnight stays above 24 h
    assert meta["service_dates"] == [("wk", date(2026, 12, d)) for d in (14, 16, 19)]
    assert {r["route_id"] for r in extract_rail(path, [109])["routes"]} == {"s1", "s1-magdeburg"}
