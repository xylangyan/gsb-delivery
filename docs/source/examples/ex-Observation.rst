Observation examples
********************

Let's define a small helper function::

    def print_me(msg, val):

        print("{}: {}".format(msg, val))

An observatory station declares its own signed UTC offset and the local time
at which its business day starts.  The latitude is positive north; the
longitude follows the PyMeeus convention of positive west from Greenwich::

    from pymeeus.Observation import Station

    station = Station("La Silla", latitude=-29.2617, longitude=70.7346,
                      utc_offset=-3 * 3600, day_start=0)

The archive keeps exact microsecond identities.  The same real instant may be
submitted as UTC and as TT; both credentials resolve to one exposure::

    from datetime import datetime
    from pymeeus.Observation import ObservationArchive

    archive = ObservationArchive([station])
    utc = archive.add_utc("La Silla", "sun", datetime(2020, 1, 1, 0, 0))
    tt = archive.add_tt("La Silla", "sun",
                       datetime(2020, 1, 1, 0, 1, 9, 184000))

    print(utc is tt)  # True

Two microsecond samples that really differ are retained as separate records::

    first = archive.add_utc("La Silla", "sun",
                            datetime(2020, 1, 1, 0, 0, 0, 1))
    second = archive.add_utc("La Silla", "sun",
                             datetime(2020, 1, 1, 0, 0, 0, 2))

    print(first.exposure_id != second.exposure_id)  # True

A schedule window uses half-open day and azimuth intervals.  Azimuth is
displayed from true north (0 degrees), positive towards the east (90 degrees),
and a window such as ``[350, 10)`` crosses the north zero point::

    from pymeeus.Observation import ScheduleWindow

    window = ScheduleWindow(start_day=date(2020, 1, 1),
                            end_day=date(2020, 1, 2),
                            start_azimuth=350, end_azimuth=10,
                            body="sun")

The audit artifact records the actual exposure, business day, displayed
azimuth and hit status::

    for row in archive.audit(window, "La Silla"):
        print_me("Exposure", row["exposure_id"])
        print_me("Business day", row["business_day"])
        print_me("Azimuth", round(row["azimuth"], 3))
        print_me("Status", row["status"])

An old receipt may only be precise to a range.  When that range straddles a
window boundary, the result is ``pending`` rather than a definite hit, and
the proven, excluded and pending ranges remain available::

    receipt = archive.add_utc("La Silla", "sun",
                              datetime(2020, 1, 1, 0, 0), precision=120)

    result = evaluate_exposure(receipt, window)

    print(result.status)  # pending
    print(result.proven_ranges, result.pending_ranges,
          result.excluded_ranges)

Correcting one station's approved window re-evaluates that station only, and
the results retained for every other station are untouched::

    archive.apply_window_correction("La Silla", window)
