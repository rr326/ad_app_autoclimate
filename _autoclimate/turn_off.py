# pyright: reportUnusedCoroutine=false

import datetime as dt
import json  # noqa
from typing import Optional

import adplus
from adplus import Hass

adplus.importlib.reload(adplus)
from _autoclimate.laston import Laston
from _autoclimate.schema import SCHEMA
from _autoclimate.utils import (
    as_datetime,
    climate_name,
    hours_between,
    in_inactive_period,
    is_someone_here,
)

# Seconds between setting a permanent hold and setting its temperature.
HOLD_DELAY = 10


class TurnOff:
    def __init__(
        self,
        hass: Hass,
        config: dict,
        inactive_period: Optional[bool],
        poll_frequency: int,
        appname: str,
        climates: list,
        test_mode: bool,
        climate_state: dict,
        turn_on_error_off=False,
    ):
        self.hass = hass
        self.aconfig = config
        self.inactive_period = inactive_period
        self.poll_frequency = poll_frequency
        self.appname = appname
        self.app_state_name = f"app.{self.appname}_state"
        self.test_mode = test_mode
        self.climates = climates
        self.climate_state = climate_state
        self.turn_on_error_off = turn_on_error_off

        self.state: dict = {}
        self._current_temps: dict = {}  # {climate: current_temp}

        self.init_listeners()

        if not self.any_autooff():
            self.hass.log("autooff: Not configured. Will not run.")
        else:
            limits = {
                climate: f"{rule['auto_off_hours']}h"
                for climate, rule in self.aconfig.items()
                if "auto_off_hours" in rule
            }
            self.hass.log(
                f"autooff: On. Limits: {limits}. Checks every {self.poll_frequency}h."
            )
            # The laston sensors it reads are created just after startup.
            self.hass.run_every(
                self.autooff_scheduled_cb,
                self.hass.get_now() + dt.timedelta(minutes=1),
                self.poll_frequency * 60 * 60,
            )

    def init_listeners(self):
        self.hass.listen_event(self.cb_turn_off_all, event=self.event_all_off_name())
        self.hass.log(f"Listening to event: {self.event_all_off_name()}")
        self.hass.listen_event(
            self.cb_turn_off_climate, event=self.event_entity_off_name()
        )
        self.hass.log(f"Listening to event: {self.event_entity_off_name()}")

    def event_all_off_name(self) -> str:
        return f"app.{self.appname}_turn_off_all"

    def event_entity_off_name(self) -> str:
        return f"app.{self.appname}_turn_off_climate"

    def turn_off_climate(
        self, climate: str, config: dict = None, test_mode: bool = False
    ) -> None:
        """
        Turn "off" a climate climate, where "off" is defined by an off rule such as:
        climate.cabin:
            off_state: "away"
            off_temp:  55
        config - if given, will use from self.aconfig. If passed, will use passed config
        """
        if config is None:
            config = self.aconfig[climate]
        else:
            # Config passed in.
            schema = SCHEMA["entity_rules"]["valuesrules"]["schema"]
            try:
                config = adplus.normalized_args(self.hass, schema, config)
            except adplus.ConfigException:
                self.hass.error(
                    f"turn_off_climate called with passed-in config that does not validate: {config}"
                )
                return

        stateobj: dict = self.hass.get_state(climate, attribute="all")  # type: ignore
        attributes = stateobj["attributes"]

        if "temperature" not in attributes:
            self.hass.log(f"{climate} - Offline. Can not turn off.")
            return

        if not config:
            self.hass.error(f"No off_rule for climate: {climate}. Can not turn off.")
            return

        # Set to "off"
        if config["off_state"]["state"] == "off":
            if not test_mode:
                self.hass.call_service("climate/turn_off", entity_id=climate)
            self.hass.lb_log(f"{climate} - Turn off")

        # Set to "away"
        #
        # https://community.home-assistant.io/t/documenting-behavior-of-ecobee-home-assistant-and-preset-holding/504340?u=rr326
        # There is a very odd behavior in the ecobee climate mode.
        # "away_indefinitely" is a special, indefinite AWAY hold controlled by Home Assistant.
        # "away" is the ecobee preset, which will change based on the "hold behavior"
        #       setting. And if that setting is "choose at time", it will actually change at the next scheduled time!
        elif config["off_state"]["state"] == "away":
            if not test_mode:
                self.hass.call_service(
                    "climate/set_preset_mode",
                    entity_id=climate,
                    preset_mode="away_indefinitely",
                )
            self.hass.lb_log(f"{climate} -  Set away mode")

        # Set to "perm_hold"
        elif config["off_state"]["state"] == "perm_hold":
            if not test_mode:
                # Nuheat sends the hold and the target together, filling in the other
                # one from its last reading. That is out of date for about 2 seconds
                # after a change, so wait before the second command.
                self.hass.call_service(
                    "climate/set_preset_mode",
                    entity_id=climate,
                    preset_mode="Permanent Hold",
                )
                self.hass.run_in(
                    self.set_temperature_cb,
                    HOLD_DELAY,
                    climate=climate,
                    temperature=config["off_state"]["temp"],
                )
            self.hass.log(
                f"{climate} - Set Perm Hold to {config['off_state']['temp']}. "
            )

        # Invalid config
        else:
            self.hass.error(f"Programming error. Unexpected off_rule: {config}")

    def set_temperature_cb(self, kwargs):
        self.hass.call_service(
            "climate/set_temperature",
            entity_id=kwargs["climate"],
            temperature=kwargs["temperature"],
        )

    def cb_turn_off_climate(self, event_name, data, kwargs):
        """
        kwargs:
            entity: climate_string
            config: OFF_SCHEMA (see above)
            test_mode: bool (optional)
        """
        climate = data["climate"]
        config = data.get("config")
        test_mode = data.get("test_mode")
        return self.turn_off_climate(climate, config=config, test_mode=test_mode)

    def cb_turn_off_all(self, event_name, data, kwargs):
        test_mode = data.get("test_mode")
        for climate in self.climates:
            config = data["config"].get(climate, {}) if "config" in data else None
            self.turn_off_climate(climate, config=config, test_mode=test_mode)

    def any_autooff(self):
        for climate in self.climates:
            if self.aconfig.get(climate, {}).get("auto_off_hours") != None:
                return True
        return False

    def autooff_scheduled_cb(self, kwargs):
        """
        Turn off any thermostats that have been on too long in an empty room.

        The clock starts when the room emptied or the heat was last
        turned on, whichever is later. So heat turned on remotely gets the full
        limit, but does not stay on forever if nobody comes.
        """
        if in_inactive_period(self.hass, self.inactive_period):
            self.hass.log("autooff check: in inactive_period. Skipped.")
            return

        # One line per check, whatever happens, so the log shows it is running.
        results = []
        for climate, state in self.climate_state.items():
            try:
                result = self.autooff_climate(climate, state["state"])
            except Exception as err:  # One bad room must not stop the others.
                result = f"ERROR {err!r}"
                self.hass.error(f"autooff: {climate}: {err!r}")
            results.append(f"{climate_name(climate)} {result}")
        self.hass.log(f"autooff check: {' | '.join(results)}")

    def autooff_climate(self, climate: str, state: Optional[str]) -> str:
        """Turn off one climate if it is due. Returns what was decided and why."""
        limit = self.aconfig[climate].get("auto_off_hours")
        if limit is None:
            return "has no limit"

        if state == "error_off" and self.turn_on_error_off:
            # Off but should not be
            self.hass.log(f"{climate} is off but should not be! Attempting to turn on.")
            if not self.test_mode:
                self.hass.call_service("climate/turn_on", entity_id=climate)
            self.hass.lb_log(f"{climate} - Turned thermostat on.")
            return "was off but should not be. Turned on"

        if state != "on":
            return f"{state}"

        occupancy, empty_since = is_someone_here(
            self.hass, self.aconfig[climate]["occupancy_sensors"]
        )
        if empty_since is None:
            return f"on, {occupancy}. Leaving on"

        now: dt.datetime = self.hass.get_now()  # type: ignore
        turned_on = self.turned_on(climate)
        clock_start = max(empty_since, turned_on) if turned_on else empty_since
        on_for = f"{hours_between(turned_on, now):.1f}h" if turned_on else "a long time"
        reason = (
            f"on for {on_for}, empty for {hours_between(empty_since, now):.1f}h, "
            f"limit {limit}h"
        )
        if hours_between(clock_start, now) <= limit and not self.test_mode:
            return f"{reason}. Leaving on"

        self.turn_off_climate(climate, test_mode=self.test_mode)
        self.hass.lb_log(f"Autooff - Turned off {climate}: {reason}")
        return f"{reason}. TURNED OFF"

    def turned_on(self, climate: str) -> Optional[dt.datetime]:
        """When the heat was turned on. None if that was before HA's history."""
        value = self.hass.get_state(
            Laston.laston_sensor_name_static(self.appname, climate)
        )
        # HA can show a missing date as "off".
        if value in [None, "None", "off", "unknown", "unavailable"]:
            return None
        return as_datetime(value)
