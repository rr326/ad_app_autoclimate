import datetime as dt
from typing import Optional, Tuple

import pytz
from adplus import Hass


def climate_name(entity):
    # climate.my_thermostat ==> my_thermostat
    return entity.split(".")[1]


def is_someone_here(hass, sensors) -> Tuple[str, Optional[dt.datetime]]:
    """("occupied", None), ("empty", since when) or ("<sensor> unavailable", None).

    Any one sensor seeing someone means occupied. Empty means every sensor says
    so, since the last one cleared. HA restarting, or a sensor dropping out and
    coming back, restarts "since when", which errs towards leaving things on.
    """
    states = {s: hass.get_state(s, attribute="all") or {} for s in sensors}
    if any(state.get("state") == "on" for state in states.values()):
        return "occupied", None
    for sensor, state in states.items():
        if state.get("state") != "off":
            return f"{sensor} unavailable", None
    return "empty", max(as_datetime(s["last_changed"]) for s in states.values())


def as_datetime(value) -> dt.datetime:
    # AppDaemon gives some dates as datetimes and some as text.
    return value if isinstance(value, dt.datetime) else dt.datetime.fromisoformat(value)


def hours_between(start: dt.datetime, end: dt.datetime) -> float:
    return (end - start).total_seconds() / (60 * 60)


def in_inactive_period(hass: Hass, inactive_period) -> bool:
    if inactive_period is None:
        return False

    try:
        now = hass.get_now()  # type: dt.datetime
        tzinfo = pytz.timezone(str(hass.get_timezone()))
        year = now.year
        ip = inactive_period
        start = dt.datetime(year, ip[0][0], ip[0][1], tzinfo=tzinfo)
        end = dt.datetime(year, ip[1][0], ip[1][1], tzinfo=tzinfo)
        return start <= now < end
    except Exception as err:
        hass.log(f"Error testing inactive period. err: {err}, ip: {ip}")
        return False
