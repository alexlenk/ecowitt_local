"""Hardware ID mapping logic for Ecowitt Local integration."""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Set, Tuple

from .const import BATTERY_SENSORS, SENSOR_TYPES

_LOGGER = logging.getLogger(__name__)

# Model shown for a ch_aisle sensor that reports no humidity. The gateway lists
# it as a WH31, and the WN30 (probe thermometer) and WN36 (pool thermometer) both
# use the WN31 channels without humidity, so the live data cannot tell them apart.
TEMP_ONLY_AISLE_MODEL = "wn30/wn36"

# Ecowitt-documented priority order for outdoor measurements when multiple sensors
# share the same common_list hex keys (e.g. 0x02/0x07/0x03 for temp/humidity/dewpoint).
# Higher value = preferred. When both sensors are active (signal > 0), the higher
# priority wins regardless of signal strength; a sensor with signal 0 never blocks an
# active one (#277).
# Source: Ecowitt sensor priority docs referenced in issue #203.
_SENSOR_PRIORITY: Dict[str, int] = {
    "wh26": 4,  # WH26/WN32 outdoor T/H — highest priority per Ecowitt docs
    "wn32": 4,
    "ws90": 3,
    "wh90": 3,
    "ws80": 2,
    "wh80": 2,
    "wh69": 1,
    "wh65": 1,
}


class SensorMapper:
    """Handle mapping between sensor data and hardware IDs.

    This class is responsible for:
    1. Parsing sensor mapping data from the gateway
    2. Matching live data keys to hardware IDs
    3. Generating stable entity IDs based on hardware information
    """

    def __init__(self) -> None:
        """Initialize the sensor mapper."""
        self._hardware_mapping: Dict[str, str] = {}
        self._sensor_info: Dict[str, Dict[str, Any]] = {}
        self._last_mapping_update: Optional[float] = None
        # "Customize Title" names from live data, keyed by unique_id. Kept across
        # mapping refreshes, which rebuild _sensor_info from get_sensors_info.
        self._live_titles: Dict[str, str] = {}
        # WH52 sensors seen in the live data's ch_ec block. get_sensors_info
        # reports a WH52 like a WH51 ("wh51" img and type range), so only the
        # live data tells them apart (issue #279). Kept across mapping refreshes.
        self._ec_devices: Set[str] = set()
        # ch_aisle sensors seen without and with humidity. A sensor seen only
        # without humidity is a temperature-only WN30/WN36 that get_sensors_info
        # reports as WH31; humidity once seen makes it a WH31 for the rest of
        # the run (the sets are not kept across restarts).
        self._aisle_without_humidity: Set[str] = set()
        self._aisle_with_humidity: Set[str] = set()

    def update_mapping(self, sensor_mappings: List[Dict[str, Any]]) -> None:
        """Update the hardware ID mapping from sensor mapping data.

        Args:
            sensor_mappings: List of sensor mapping dictionaries from API
        """
        # Snapshot the previous poll's winners before clearing. Two sensors
        # with genuinely equal signal (e.g. a WH90 and a WH32/WN32 both
        # reporting outdoor temp/humidity/dewpoint) can appear in a different
        # order in get_sensors_info from one poll to the next, which would
        # otherwise flip key ownership every poll and starve both entities
        # of continuous data (issue #197).
        previous_mapping: Dict[str, str] = dict(self._hardware_mapping)

        self._hardware_mapping.clear()
        self._sensor_info.clear()

        # Pre-scan: detect hardware IDs that appear on multiple channels. Two
        # physical sensors with the same hardware ID (e.g. both WN31 units got
        # the same ID from the factory, or after a battery replacement) would
        # silently drop one channel: _sensor_info is keyed by hardware_id, so
        # the second sensor overwrites the first, and both channels end up with
        # the same entity ID — only one appears in HA (issue #211).
        # When a duplicate is found, we use a composite unique_id
        # ("{hardware_id}_ch{channel}") for ALL channels sharing that ID so each
        # channel gets its own device and entity.
        _id_to_channel: Dict[str, str] = {}
        _duplicate_hardware_ids: set[str] = set()
        for _s in sensor_mappings:
            try:
                _hw = _s.get("id", "").strip()
                if not _hw or _hw.upper() in ("FFFFFFFF", "FFFFFFFE"):
                    continue
                _img = _s.get("img", "").strip()
                _ch = self._extract_channel_from_name(
                    _s.get("name", "")
                ) or self._extract_channel_from_type_num(
                    _img.lower(), _s.get("type", "")
                )
                if _hw in _id_to_channel:
                    if _ch and _id_to_channel[_hw] != _ch:
                        if _hw not in _duplicate_hardware_ids:
                            _LOGGER.warning(
                                "Hardware ID %s is shared by channels %s and %s — "
                                "using channel-specific identifiers to prevent entity "
                                "collision (issue #211)",
                                _hw,
                                _id_to_channel[_hw],
                                _ch,
                            )
                        _duplicate_hardware_ids.add(_hw)
                else:
                    _id_to_channel[_hw] = _ch
            except Exception:
                continue

        # Tracks the signal strength and device priority of the sensor that
        # currently owns each mapping key. When two sensor types share live-data
        # keys — most often WH65 (img=wh69) and WH90 both claiming common_list
        # 0x02–0x13 because the gateway still has a stale slot from a previously
        # paired WH65 — the dict-overwrite "last wins" picked an arbitrary owner
        # depending on iteration order, splitting entities across two phantom
        # devices. By preferring the entry with the stronger signal we let the
        # active sensor win (stale slots typically degrade to signal=0). When both
        # sensors are active and their priorities differ, Ecowitt's documented
        # priority order (WN32 > WS90 > WS80 > WS69) determines the winner (#203, #277).
        key_signal: Dict[str, int] = {}
        key_priority: Dict[str, int] = {}

        for sensor in sensor_mappings:
            try:
                hardware_id = sensor.get("id", "").strip()
                img = sensor.get("img", "").strip()
                name = sensor.get("name", "")
                device_model = img
                battery = sensor.get("batt", "")
                signal = sensor.get("signal", "")
                rssi = sensor.get("rssi", "")

                # Extract channel from name (e.g., "Soil moisture CH2" → "2").
                # Fall back to the numeric type field when the name has been
                # customised (e.g., "LivingRoom" on GW3000A) and no "CH{n}" is
                # present — the type enum encodes the channel for WH31/WH51/etc.
                channel = self._extract_channel_from_name(name)
                if not channel:
                    channel = self._extract_channel_from_type_num(
                        img.lower(), sensor.get("type", "")
                    )
                sensor_type = img.upper()

                if not hardware_id or hardware_id.upper() in ("FFFFFFFF", "FFFFFFFE"):
                    continue

                try:
                    signal_int = int(str(signal).strip())
                except (TypeError, ValueError):
                    signal_int = -1

                device_priority = _SENSOR_PRIORITY.get(img.lower(), 0)

                # When this hardware_id is shared across multiple channels, use a
                # composite unique_id so each channel gets its own _sensor_info
                # entry, device, and entity IDs (e.g. "B8_ch3" vs "B8_ch5").
                if hardware_id in _duplicate_hardware_ids and channel:
                    unique_id = f"{hardware_id}_ch{channel}"
                else:
                    unique_id = hardware_id

                # Store sensor information keyed by unique_id
                self._sensor_info[unique_id] = {
                    "hardware_id": hardware_id,
                    "sensor_type": sensor_type,
                    "channel": channel,
                    "device_model": device_model,
                    "battery": battery,
                    "signal": signal,
                    "rssi": rssi,
                    "raw_data": sensor,
                }
                if unique_id in self._live_titles:
                    self._sensor_info[unique_id]["live_title"] = self._live_titles[
                        unique_id
                    ]
                if unique_id in self._ec_devices:
                    self._set_wh52_model(self._sensor_info[unique_id])
                if self._is_temp_only_aisle(unique_id):
                    self._sensor_info[unique_id]["device_model"] = TEMP_ONLY_AISLE_MODEL
                    self._sensor_info[unique_id]["live_model"] = TEMP_ONLY_AISLE_MODEL

                # Map live data keys to unique_id
                live_keys = self._generate_live_data_keys(sensor_type, channel)
                _LOGGER.debug(
                    "Mapping for hardware_id %s (type=%s, channel=%s, signal=%s, priority=%d): keys=%s",
                    hardware_id,
                    sensor_type,
                    channel,
                    signal,
                    device_priority,
                    live_keys,
                )
                for key in live_keys:
                    existing_signal = key_signal.get(key)
                    existing_priority = key_priority.get(key, 0)
                    # Stable tie-break: previous owner keeps the key when
                    # signals and priorities are both equal (issue #197).
                    is_stable_tie = (
                        existing_signal is not None
                        and signal_int == existing_signal
                        and device_priority == existing_priority
                        and previous_mapping.get(key) == unique_id
                        and self._hardware_mapping.get(key) != unique_id
                    )
                    # When both sensors are active (signal > 0) and their
                    # priorities differ, the higher-priority sensor owns the
                    # key regardless of signal strength. A sensor with
                    # signal 0 is stale and never blocks an active one
                    # (issue #203).
                    priority_decides = (
                        existing_signal is not None
                        and existing_signal > 0
                        and signal_int > 0
                        and device_priority != existing_priority
                    )
                    is_priority_win = (
                        priority_decides and device_priority > existing_priority
                    )
                    if (
                        existing_signal is None
                        or is_priority_win
                        or (
                            not priority_decides
                            and (signal_int > existing_signal or is_stable_tie)
                        )
                    ):
                        if existing_signal is not None:
                            reason = (
                                "higher sensor priority"
                                if is_priority_win
                                else (
                                    "previous stable owner"
                                    if is_stable_tie
                                    else "stronger signal"
                                )
                            )
                            _LOGGER.info(
                                "Live-data key %s claimed by both %s (signal=%d, priority=%d) and %s (signal=%d, priority=%d); preferring %s",
                                key,
                                self._hardware_mapping[key],
                                existing_signal,
                                existing_priority,
                                unique_id,
                                signal_int,
                                device_priority,
                                reason,
                            )
                        self._hardware_mapping[key] = unique_id
                        key_signal[key] = signal_int
                        key_priority[key] = device_priority
                    else:
                        _LOGGER.info(
                            "Live-data key %s claimed by both %s (signal=%d, priority=%d) and %s (signal=%d, priority=%d); keeping current owner",
                            key,
                            self._hardware_mapping[key],
                            existing_signal,
                            existing_priority,
                            unique_id,
                            signal_int,
                            device_priority,
                        )

            except Exception as err:
                _LOGGER.warning("Error processing sensor mapping: %s", err)
                continue

        _LOGGER.debug(
            "Updated hardware mapping with %d sensors", len(self._sensor_info)
        )

    def _extract_channel_from_name(self, name: str) -> str:
        """Extract channel number from sensor name.

        Args:
            name: Sensor name like "Soil moisture CH2" or "Temp & Humidity CH3"

        Returns:
            Channel number as string (e.g., "2", "3") or empty string if not found
        """
        import re

        match = re.search(r"CH(\d+)", name)
        return match.group(1) if match else ""

    def _extract_channel_from_type_num(self, img: str, type_str: str) -> str:
        """Extract channel number from the sensor type enum value.

        Ecowitt's get_sensors_info ``type`` field encodes both the sensor model
        and its channel number.  This is the only reliable source when a user has
        renamed sensors with custom names that don't contain "CH{n}" (common on
        GW3000A and other gateways that expose the rename UI).

        Ranges per spec V1.0.5 §3 sensor enum:
          WH31_CH1-8  : 6–13   channel = type - 5
          WH51_CH1-8  : 14–21  channel = type - 13
          WH41_CH1-4  : 22–25  channel = type - 21
          WH55_CH1-4  : 27–30  channel = type - 26
          WH34_CH1-8  : 31–38  channel = type - 30
          WH35_CH1-8  : 40–47  channel = type - 39
          WH51_CH9-16 : 58–65  channel = type - 49
          WH54_CH1-4  : 66–69  channel = type - 65
        """
        try:
            type_num = int(str(type_str).strip())
        except (ValueError, TypeError):
            return ""

        if img in ("wh31", "temp_hum") and 6 <= type_num <= 13:
            return str(type_num - 5)
        if img in ("wh51", "soil") and 14 <= type_num <= 21:
            return str(type_num - 13)
        if img in ("wh51", "soil") and 58 <= type_num <= 65:
            return str(type_num - 49)
        if img in ("wh41", "pm25") and 22 <= type_num <= 25:
            return str(type_num - 21)
        if img in ("wh55", "leak") and 27 <= type_num <= 30:
            return str(type_num - 26)
        if img in ("wh34", "temp_only") and 31 <= type_num <= 38:
            return str(type_num - 30)
        if img in ("wh35", "leaf_wetness") and 40 <= type_num <= 47:
            return str(type_num - 39)
        if img in ("wh54", "lds") and 66 <= type_num <= 69:
            return str(type_num - 65)
        return ""

    def _generate_live_data_keys(self, sensor_type: str, channel: str) -> List[str]:
        """Generate possible live data keys for a sensor type and channel.

        Args:
            sensor_type: Type of sensor (e.g., "WH51", "WH31")
            channel: Channel number or identifier

        Returns:
            List of possible live data keys
        """
        keys: List[str] = []

        if not sensor_type:
            return keys

        # Normalize channel to integer if possible (some sensors don't have channels)
        ch_num = None
        if channel:
            try:
                ch_num = int(channel)
            except (ValueError, TypeError):
                ch_num = None

        # Map sensor types to live data keys
        if sensor_type.lower() in ("wh52", "soil_ec"):
            # WH52 soil sensors (moisture + temperature + electrical conductivity)
            if ch_num:
                keys.extend(
                    [
                        f"soilmoisture{ch_num}",
                        f"soilad{ch_num}",
                        f"soiltemp{ch_num}",
                        f"soilec{ch_num}",
                        f"soilbatt{ch_num}",
                    ]
                )
        elif sensor_type.lower() in ("wh51", "soil"):
            # Soil moisture sensors (WH51 and WH52 which reports as wh51 in sensors_info)
            if ch_num:
                keys.extend(
                    [
                        f"soilmoisture{ch_num}",
                        f"soilad{ch_num}",
                        f"soiltemp{ch_num}",
                        f"soilec{ch_num}",
                        f"soilbatt{ch_num}",
                        f"soilvolt{ch_num}",
                    ]
                )
        elif sensor_type.lower() in ("wh31", "temp_hum"):
            # Temperature/humidity sensors
            if ch_num:
                keys.extend(
                    [
                        f"temp{ch_num}f",
                        f"humidity{ch_num}",
                        f"batt{ch_num}",
                    ]
                )
        elif sensor_type.lower() in ("wh41", "pm25"):
            # PM2.5 sensors
            if ch_num:
                keys.extend(
                    [
                        f"pm25_ch{ch_num}",
                        f"pm25_avg_24h_ch{ch_num}",
                        f"pm25_aqi_realtime_ch{ch_num}",
                        f"pm25_aqi_24h_ch{ch_num}",
                        f"pm25batt{ch_num}",
                    ]
                )
        elif sensor_type.lower() in ("wh55", "leak"):
            # Leak sensors
            if ch_num:
                keys.extend(
                    [
                        f"leak_ch{ch_num}",
                        f"leakbatt{ch_num}",
                    ]
                )
        elif sensor_type.lower() in ("wh57", "lightning"):
            # Lightning sensor
            keys.extend(
                [
                    "lightning_num",
                    "lightning_time",
                    "lightning",
                    "lightning_mi",
                    "wh57batt",
                ]
            )
        elif sensor_type.lower() in ("wh40", "rain"):
            # Rain sensor — data arrives via the "rain" array using hex IDs
            keys.extend(
                [
                    "0x0D",  # Rain event total
                    "0x0E",  # Rain rate
                    "0x7C",  # 24-hour rain
                    "0x10",  # Daily rain
                    "0x11",  # Weekly rain
                    "0x12",  # Monthly rain
                    "0x13",  # Yearly rain
                    "wh40batt",
                    "wh40_voltage",  # Battery voltage (V)
                ]
            )
        elif sensor_type.lower() in ("wn20", "rain mini"):
            # WN20 tipping-bucket rain gauge — same "rain" array hex IDs as WH40
            keys.extend(
                [
                    "0x0D",  # Rain event total
                    "0x0E",  # Rain rate
                    "0x7C",  # 24-hour rain
                    "0x10",  # Daily rain
                    "0x11",  # Weekly rain
                    "0x12",  # Monthly rain
                    "0x13",  # Yearly rain
                    "wn20batt",
                ]
            )
        elif (
            sensor_type.lower() in ("wh68", "weather_station")
            or "solar & wind" in sensor_type.lower()
        ):
            # Main weather station. Older firmware reports these via the flat
            # WU-style keys below; newer gateways (e.g. GW1100A) instead emit
            # WH68 readings through common_list hex IDs, same as WH69/WS90 but
            # without rain (WH68 has no rain gauge) — issue #231.
            keys.extend(
                [
                    "tempf",
                    "humidity",
                    "windspeedmph",
                    "windspdmph_avg10m",
                    "windgustmph",
                    "maxdailygust",
                    "winddir",
                    "winddir_avg10m",
                    "baromrelin",
                    "baromabsin",
                    "solarradiation",
                    "uv",
                    "0x02",  # Temperature
                    "0x03",  # Dewpoint
                    "0x04",  # Wind Chill
                    "0x05",  # Heat Index
                    "0x07",  # Humidity
                    "0x0A",  # Wind direction
                    "0x6D",  # Wind direction avg
                    "0x0B",  # Wind speed
                    "0x0C",  # Wind gust
                    "0x19",  # Max daily gust
                    "0x15",  # Solar radiation
                    "0x16",  # UV irradiance
                    "0x17",  # UV index
                    "wh68batt",
                ]
            )
        elif sensor_type.lower() in ("wh69", "wh65", "weather_station_wh69"):
            # WH69 / WH65 7-in-1 outdoor sensor array (uses hex IDs in common_list)
            # WH65 shares img="wh69" on most firmware; "wh65" catches firmware variants
            keys.extend(
                [
                    "0x02",  # Temperature
                    "0x03",  # Dewpoint
                    "0x04",  # Wind Chill
                    "0x05",  # Heat Index
                    "0x07",  # Humidity
                    "0x0B",  # Wind speed
                    "0x0C",  # Wind gust
                    "0x19",  # Max daily gust
                    "0x0A",  # Wind direction
                    "0x6D",  # Wind direction avg
                    "0x15",  # Solar radiation
                    "0x16",  # UV irradiance
                    "0x17",  # UV index
                    "0x0D",  # Rain event
                    "0x0E",  # Rain rate
                    "0x7C",  # 24-hour rolling rain
                    "0x10",  # Rain daily
                    "0x11",  # Rain weekly
                    "0x12",  # Rain monthly
                    "0x13",  # Rain yearly
                    "0x14",  # Rain total
                    "3",  # Feels Like (decimal id, distinct from 0x03 dewpoint)
                    "5",  # VPD (decimal id, distinct from 0x05 heat index)
                    "wh69batt",  # Battery level
                ]
            )
        elif sensor_type.lower() in ("ws90", "weather_station_ws90"):
            # WS90 outdoor sensor array (similar to WH69, uses hex IDs in common_list)
            keys.extend(
                [
                    "0x02",  # Temperature
                    "0x03",  # Dewpoint
                    "0x04",  # Wind Chill
                    "0x05",  # Heat Index
                    "0x07",  # Humidity
                    "0x0B",  # Wind speed
                    "0x0C",  # Wind gust
                    "0x19",  # Max daily gust
                    "0x0A",  # Wind direction
                    "0x6D",  # Wind direction avg
                    "0x15",  # Solar radiation
                    "0x16",  # UV irradiance
                    "0x17",  # UV index
                    "0x0D",  # Rain event
                    "0x0E",  # Rain rate
                    "0x7D",  # Hourly rain (vendor, piezoRain)
                    "0x7C",  # 24-hour rolling rain
                    "0x10",  # Rain daily
                    "0x11",  # Rain weekly
                    "0x12",  # Rain monthly
                    "0x13",  # Rain yearly
                    "0x14",  # Rain total
                    "3",  # Feels Like (decimal id, distinct from 0x03 dewpoint)
                    "5",  # VPD (decimal id, distinct from 0x05 heat index)
                    "ws90batt",  # Battery level (%)
                    "ws90_voltage",  # Battery voltage (V)
                    "ws90cap_volt",  # Capacitor voltage (V)
                ]
            )
        elif (
            sensor_type.lower() in ("wh80", "ws80")
            or "temp & humidity & solar & wind" in sensor_type.lower()
            and "rain" not in sensor_type.lower()
        ):
            # WH80/WS80 outdoor sensor array — wind/solar station, no rain (uses hex IDs in common_list)
            keys.extend(
                [
                    "0x02",  # Temperature
                    "0x03",  # Dewpoint
                    "0x04",  # Wind Chill
                    "0x05",  # Heat Index
                    "0x07",  # Humidity
                    "0x0B",  # Wind Speed
                    "0x0C",  # Wind Gust
                    "0x19",  # Max Daily Gust
                    "0x0A",  # Wind Direction
                    "0x6D",  # Wind Direction Avg
                    "0x15",  # Solar Radiation
                    "0x16",  # UV irradiance
                    "0x17",  # UV Index
                    "3",  # Feels Like (decimal id, distinct from 0x03 dewpoint)
                    "5",  # VPD (decimal id, distinct from 0x05 heat index)
                    "wh80batt",  # Battery
                ]
            )
        elif (
            sensor_type.lower() in ("wh90", "weather_station_wh90")
            or "temp & humidity & solar & wind & rain" in sensor_type.lower()
        ):
            # WH90 outdoor sensor array (similar to WH69/WS90, uses hex IDs in common_list)
            keys.extend(
                [
                    "0x02",  # Temperature
                    "0x03",  # Dewpoint
                    "0x04",  # Wind Chill
                    "0x05",  # Heat Index
                    "0x07",  # Humidity
                    "0x0B",  # Wind speed
                    "0x0C",  # Wind gust
                    "0x19",  # Max daily gust
                    "0x0A",  # Wind direction
                    "0x6D",  # Wind direction avg
                    "0x15",  # Solar radiation
                    "0x16",  # UV irradiance
                    "0x17",  # UV index
                    "0x0D",  # Rain event
                    "0x0E",  # Rain rate
                    "0x7D",  # Hourly rain (vendor, piezoRain)
                    "0x7C",  # 24-hour rolling rain
                    "0x10",  # Rain daily
                    "0x11",  # Rain weekly
                    "0x12",  # Rain monthly
                    "0x13",  # Rain yearly
                    "0x14",  # Rain total
                    "3",  # Feels Like (decimal id, distinct from 0x03 dewpoint)
                    "5",  # VPD (decimal id, distinct from 0x05 heat index)
                    "wh90batt",  # Battery level (%)
                    "wh90_voltage",  # Battery voltage (V)
                    "wh90cap_volt",  # Capacitor voltage (V)
                ]
            )
        elif (
            sensor_type.lower() in ("wh77", "weather_station_wh77")
            or "multi-sensor station" in sensor_type.lower()
        ):
            # WH77 multi-sensor station (similar to WH69/WS90/WH90, uses hex IDs in common_list)
            keys.extend(
                [
                    "0x02",  # Temperature
                    "0x03",  # Temperature (alternate)
                    "0x07",  # Humidity
                    "0x0B",  # Wind speed
                    "0x0C",  # Wind speed (alternate)
                    "0x19",  # Wind gust
                    "0x0A",  # Wind direction
                    "0x6D",  # Wind direction (alternate)
                    "0x15",  # Solar radiation
                    "0x17",  # UV index
                    "0x0D",  # Rain event
                    "0x0E",  # Rain rate
                    "0x7C",  # 24-hour rolling rain
                    "0x10",  # Rain daily
                    "0x11",  # Rain weekly
                    "0x12",  # Rain monthly
                    "0x13",  # Rain yearly
                    "wh77batt",  # Battery level
                ]
            )
        elif sensor_type.lower() in ("wh25", "indoor_station"):
            # Indoor temperature/humidity/pressure station
            keys.extend(
                [
                    "tempinf",
                    "humidityin",
                    "baromrelin",
                    "baromabsin",
                    # Newer firmware may emit these via common_list hex IDs instead of wh25 block
                    "0x01",  # Indoor temperature
                    "0x06",  # Indoor humidity
                    "0x08",  # Absolute pressure
                    "0x09",  # Relative pressure
                    "wh25batt",
                ]
            )
        elif sensor_type.lower() in ("wh26", "wn32", "outdoor_temp_hum"):
            # Outdoor temperature/humidity sensor (single-channel, e.g. WH26/WN32)
            keys.extend(
                [
                    "0x02",
                    "0x07",
                    "0x03",  # Dewpoint (battery embedded in this item)
                    "wh26batt",
                ]
            )
        elif sensor_type.lower() in ("wh34", "temp_only"):
            # Temperature-only sensors
            if ch_num:
                keys.extend(
                    [
                        f"tf_ch{ch_num}",
                        f"tf_ch{ch_num}c",
                        f"tf_batt{ch_num}",
                    ]
                )
        elif sensor_type.lower() in ("wh35", "leaf_wetness"):
            # Leaf wetness sensors
            if ch_num:
                keys.extend(
                    [
                        f"leafwetness_ch{ch_num}",
                        f"leaf_batt{ch_num}",
                    ]
                )
        elif sensor_type.lower() in ("wh54", "lds"):
            # WH54 liquid depth sensor (channels 1-4 = types 66-69).
            # Data arrives via the ch_lds livedata block; level and total_heat
            # come from the /get_cli_lds configuration endpoint (spec V1.0.4+).
            if ch_num:
                keys.extend(
                    [
                        f"lds_air_ch{ch_num}",
                        f"lds_depth_ch{ch_num}",
                        f"lds_voltage_ch{ch_num}",
                        f"lds_batt{ch_num}",
                        f"lds_level_ch{ch_num}",
                        f"lds_total_heat_ch{ch_num}",
                    ]
                )
        elif sensor_type.lower() in ("wn38", "bgt"):
            # WN38 Black Globe Thermometer (BGT + WBGT)
            keys.extend(["0xA1", "0xA2", "wn38batt"])
        elif sensor_type.lower() in ("wh85", "wind & rain"):
            # WS85 wind & rain sensor — wind in common_list, rain + battery in piezoRain
            keys.extend(
                [
                    "0x0B",  # Wind speed
                    "0x0C",  # Wind gust
                    "0x19",  # Max daily gust
                    "0x0A",  # Wind direction
                    "0x6D",  # Wind direction avg 10min
                    "0x0D",  # Rain event
                    "0x0E",  # Rain rate
                    "0x7D",  # Hourly rain (vendor, piezoRain)
                    "0x7C",  # 24-hour rolling rain
                    "0x10",  # Rain daily
                    "0x11",  # Rain weekly
                    "0x12",  # Rain monthly
                    "0x13",  # Rain yearly
                    "0x14",  # Rain total
                    "ws85batt",  # Battery level (%)
                    "ws85_voltage",  # Battery voltage (V)
                    "ws85cap_volt",  # Capacitor voltage (V)
                ]
            )
        elif (
            sensor_type.lower() in ("wh45", "wh46", "combo", "co2_pm")
            or "pm25 & pm10 & co2" in sensor_type.lower()
        ):
            # WH45/WH46D combo sensor (CO2 + PM + temp/humidity)
            # WH46D adds PM1.0 and PM4.0 on top of WH45 sensors
            keys.extend(
                [
                    "tf_co2",  # Temperature (F)
                    "tf_co2c",  # Temperature (C)
                    "humi_co2",  # Humidity
                    "pm25_co2",  # PM2.5 current
                    "pm25_24h_co2",  # PM2.5 24h average
                    "pm25_realaqi_co2",  # PM2.5 real-time AQI
                    "pm25_24haqi_co2",  # PM2.5 24h AQI
                    "pm10_co2",  # PM10 current
                    "pm10_24h_co2",  # PM10 24h average
                    "pm10_realaqi_co2",  # PM10 real-time AQI
                    "pm10_24haqi_co2",  # PM10 24h AQI
                    "pm1_co2",  # PM1.0 current (WH46D)
                    "pm1_24h_co2",  # PM1.0 24h average (WH46D)
                    "pm1_realaqi_co2",  # PM1.0 real-time AQI (WH46D)
                    "pm1_24haqi_co2",  # PM1.0 24h AQI (WH46D)
                    "pm4_co2",  # PM4.0 current (WH46D)
                    "pm4_24h_co2",  # PM4.0 24h average (WH46D)
                    "pm4_realaqi_co2",  # PM4.0 real-time AQI (WH46D)
                    "pm4_24haqi_co2",  # PM4.0 24h AQI (WH46D)
                    "co2",  # CO2 current
                    "co2_24h",  # CO2 24h average
                    "co2_batt",  # Battery
                ]
            )

        return keys

    def get_hardware_id(self, live_data_key: str) -> Optional[str]:
        """Get hardware ID for a live data key.

        Args:
            live_data_key: Key from live data response

        Returns:
            Hardware ID if found, None otherwise
        """
        return self._hardware_mapping.get(live_data_key)

    def set_live_titles(self, titles: Dict[str, str]) -> None:
        """Set the gateway "Customize Title" names, keyed by unique_id.

        The titles come from the live data (e.g. ch_aisle[].name) and replace the
        previous set; a sensor without a title has no entry.
        """
        self._live_titles = dict(titles)
        for unique_id, info in self._sensor_info.items():
            if unique_id in self._live_titles:
                info["live_title"] = self._live_titles[unique_id]
            else:
                info.pop("live_title", None)

    def mark_ec_devices(self, unique_ids: Set[str]) -> Set[str]:
        """Mark sensors seen in the live data's ch_ec block as WH52.

        A sensor stays marked once seen, so a poll where it is missing from
        ch_ec does not switch its model back and forth. Returns the unique_ids
        that were not marked before.

        This relies on two observations from real gateways (issue #279): only
        WH52s are listed in ch_ec, and WH51 and WH52 share one channel space,
        so the soilec{ch} key of a ch_ec channel cannot belong to a WH51.
        """
        new_ids = set(unique_ids) - self._ec_devices
        self._ec_devices |= new_ids
        for unique_id in new_ids:
            info = self._sensor_info.get(unique_id)
            if info is not None:
                self._set_wh52_model(info)
        return new_ids

    def mark_aisle_humidity(self, without: Set[str], with_: Set[str]) -> None:
        """Record which ch_aisle sensors reported humidity in this poll.

        A sensor seen only without humidity gets the WN30/WN36 model. Once a
        sensor reports humidity it is a WH31 for the rest of the run, so a WN31
        with a missing humidity value in one poll is not switched to WN30/WN36.
        """
        self._aisle_without_humidity |= set(without)
        self._aisle_with_humidity |= set(with_)
        for unique_id in set(without) | set(with_):
            info = self._sensor_info.get(unique_id)
            if info is None:
                continue
            if self._is_temp_only_aisle(unique_id):
                info["device_model"] = TEMP_ONLY_AISLE_MODEL
                info["live_model"] = TEMP_ONLY_AISLE_MODEL
            elif info.get("live_model") == TEMP_ONLY_AISLE_MODEL:
                info["device_model"] = str(info["raw_data"].get("img", "")).strip()
                info.pop("live_model", None)

    def _is_temp_only_aisle(self, unique_id: str) -> bool:
        """Return True for a ch_aisle sensor never seen with humidity."""
        return (
            unique_id in self._aisle_without_humidity
            and unique_id not in self._aisle_with_humidity
        )

    @staticmethod
    def _set_wh52_model(info: Dict[str, Any]) -> None:
        """Use the WH52 model for a sensor that get_sensors_info calls a WH51."""
        info["device_model"] = "wh52"
        info["live_model"] = "wh52"

    def get_sensor_info(self, hardware_id: str) -> Optional[Dict[str, Any]]:
        """Get sensor information for a hardware ID.

        Args:
            hardware_id: Hardware ID of the sensor

        Returns:
            Sensor information dictionary if found, None otherwise
        """
        return self._sensor_info.get(hardware_id)

    def generate_entity_id(
        self,
        live_data_key: str,
        hardware_id: Optional[str] = None,
        fallback_suffix: Optional[str] = None,
    ) -> Tuple[str, str]:
        """Generate stable entity ID and friendly name.

        Args:
            live_data_key: Key from live data
            hardware_id: Hardware ID if known
            fallback_suffix: Fallback suffix if no hardware ID available

        Returns:
            Tuple of (entity_id, friendly_name)
        """
        # Get sensor type information
        sensor_info = SENSOR_TYPES.get(live_data_key, {})

        # Determine sensor type for entity ID
        if live_data_key in BATTERY_SENSORS:
            # Battery sensor
            base_name = BATTERY_SENSORS[live_data_key]["name"]
            sensor_type_name = self._extract_sensor_type_from_battery(live_data_key)
        else:
            # Regular sensor
            base_name = sensor_info.get("name", live_data_key.replace("_", " ").title())
            sensor_type_name = self._extract_sensor_type_from_key(live_data_key)

        # Generate identifier part
        if hardware_id:
            identifier = hardware_id.lower()
        elif fallback_suffix:
            identifier = fallback_suffix
        else:
            # Extract channel or use the key itself
            identifier = self._extract_identifier_from_key(live_data_key)

        # Generate entity ID
        entity_id = f"sensor.ecowitt_{sensor_type_name}_{identifier}"

        return entity_id, base_name

    def _extract_sensor_type_from_key(self, key: str) -> str:
        """Extract sensor type name from live data key."""
        # Handle decimal ID sensors used by some gateways (GW3000 etc.)
        decimal_id_names = {
            "3": "feels_like_temp",
            "5": "vpd",
        }
        if key in decimal_id_names:
            return decimal_id_names[key]

        # Handle hex ID sensors (0x02, 0x07, etc.) - map to human-readable names
        if key.startswith("0x"):
            # Map hex IDs to human-readable sensor type names
            hex_to_name = {
                "0x01": "indoor_temp",
                "0x02": "outdoor_temp",
                "0x03": "dewpoint",
                "0x04": "wind_chill",
                "0x05": "heat_index",
                "0x06": "indoor_humidity",
                "0x07": "outdoor_humidity",
                "0x08": "absolute_pressure",
                "0x09": "relative_pressure",
                "0x0A": "wind_direction",
                "0x0B": "wind_speed",
                "0x0C": "wind_gust",
                "0x0D": "rain_event",
                "0x0E": "rain_rate",
                "0x0F": "rain_gain",
                "0x10": "daily_rain",
                "0x11": "weekly_rain",
                "0x12": "monthly_rain",
                "0x13": "yearly_rain",
                "0x14": "total_rain",
                "0x15": "solar_radiation",
                "0x16": "uv_radiation",
                "0x17": "uv_index",
                "0x19": "max_daily_gust",
                "0x6D": "wind_direction_avg",
                "0x7C": "24h_rain",
                "0x7D": "hourly_rain",
                "0xA1": "bgt",
                "0xA2": "wbgt",
            }
            # Return mapped name or fallback to hex format if unknown
            return hex_to_name.get(key, key.lower().replace("0x", "hex"))

        # Remove channel numbers and common suffixes
        clean_key = re.sub(r"\d+$", "", key)
        clean_key = re.sub(r"(in|f|ch\d*)$", "", clean_key)

        # Map common patterns (more specific patterns must come before generic ones)
        type_mappings = {
            "temp": "temperature",
            "humid": "humidity",
            "barom": "pressure",
            "wind": "wind",
            "rain": "rain",
            "soiltemp": "soil_temperature",  # must precede generic "soil"
            "soilec": "soil_conductivity",  # must precede generic "soil"
            "soilad": "soil_moisture_ad",  # must precede generic "soil"
            "soilvolt": "soil_moisture_battery_voltage",  # must precede generic "soil"
            "soil": "soil_moisture",
            "pm25_24haqi": "pm25_24haqi_co2",  # WH45/WH46D co2 block 24h AQI (must precede "pm25_24h")
            "pm25_realaqi": "pm25_realaqi_co2",  # WH45/WH46D co2 block real-time AQI (must precede generic "pm25")
            "pm25_aqi_24h": "pm25_aqi_24h",  # ch_pm25 24h AQI (must precede generic "pm25")
            "pm25_aqi_realtime": "pm25_aqi_realtime",  # ch_pm25 real-time AQI (must precede generic "pm25")
            "pm25_avg_24h": "pm25_24h_avg",  # must precede "pm25_24h" and generic "pm25"
            "pm25_24h": "pm25_24h_co2",  # WH45 24h avg (must precede generic "pm25")
            "pm25": "pm25",
            "leak": "leak",
            "lightning_num": "lightning_strikes",  # must precede generic "lightning"
            "lightning_time": "last_lightning",  # must precede generic "lightning"
            "lightning_mi": "lightning_distance_mi",  # must precede generic "lightning"
            "lightning": "lightning",
            "batt": "battery",
            "cap_volt": "capacitor_voltage",  # must precede generic "volt"
            "lds_voltage": "lds_voltage",  # must precede generic "volt"
            "volt": "voltage",
            "solar_lux": "solar_lux",  # must precede generic "solar"
            "solar": "solar_radiation",
        }

        for pattern, sensor_type in type_mappings.items():
            if pattern in clean_key.lower():
                return sensor_type

        return clean_key.lower().strip("_") or "sensor"

    def _extract_sensor_type_from_battery(self, battery_key: str) -> str:
        """Extract sensor type name from battery key."""
        if "soil" in battery_key:
            return "soil_moisture_battery"
        elif "pm25" in battery_key:
            return "pm25_battery"
        elif "leak" in battery_key:
            return "leak_battery"
        elif "lds" in battery_key:
            return "lds_battery"
        elif "wh57" in battery_key:
            return "lightning_battery"
        elif "wh40" in battery_key:
            return "rain_battery"
        elif "wn20" in battery_key:
            return "rain_battery"
        elif "wh69" in battery_key:
            return "wh69_weather_station_battery"
        elif "wh68" in battery_key:
            return "weather_station_battery"
        elif "ws90" in battery_key:
            return "ws90_weather_station_battery"
        elif battery_key.startswith("batt"):
            return "temperature_humidity_battery"
        else:
            return "battery"

    def _extract_identifier_from_key(self, key: str) -> str:
        """Extract identifier from live data key."""
        # Extract channel number if present (at end or before suffix)
        channel_match = re.search(r"(\d+)(?:[a-z]*)$", key)
        if channel_match:
            return f"ch{channel_match.group(1)}"

        # Extract channel from middle (e.g., pm25_ch1)
        ch_match = re.search(r"ch(\d+)", key)
        if ch_match:
            return f"ch{ch_match.group(1)}"

        # Special cases - order matters, more specific first
        if "relative" in key or "relin" in key:
            return "relative"
        elif "absolute" in key or "absin" in key:
            return "absolute"
        elif "indoor" in key or key.endswith("inf"):
            return "indoor"
        elif "outdoor" in key or key in ("tempf", "humidity", "windspeedmph"):
            return "outdoor"

        return key.lower()

    def get_all_hardware_ids(self) -> List[str]:
        """Get all known hardware IDs."""
        return list(self._sensor_info.keys())

    def get_mapping_stats(self) -> Dict[str, int]:
        """Get statistics about the current mapping."""
        return {
            "total_sensors": len(self._sensor_info),
            "mapped_keys": len(self._hardware_mapping),
            "sensor_types": len(
                set(info.get("sensor_type", "") for info in self._sensor_info.values())
            ),
        }
