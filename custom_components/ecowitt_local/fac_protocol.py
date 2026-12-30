"""Binary "fac" protocol client for older Fine Offset / Ecowitt gateways.

Some gateway models never got the HTTP web UI that :mod:`ecowitt_local.api`
targets. The GW1000B (firmware ``GW1000B_V1.7.8``) is one of them: TCP port
45000 accepts connections but never answers a ``GET``, so the integration's
``/get_livedata_info`` call just times out. Such gateways only speak the
older binary protocol that the vendor's *WS Tool* (``com.dtston.wstool``) and
*WSView Plus* (``com.ost.wsautool``) Android apps use.

This module speaks that protocol and converts its replies into the exact JSON
shapes the HTTP API returns, so ``coordinator.py`` and ``sensor_mapper.py``
work unchanged.

Protocol
--------
Every message is a frame::

    FF FF | command | length | payload ... | checksum

``length`` counts ``command``, ``length`` and ``checksum`` themselves, so a
header-only request has ``length == 3``. ``checksum`` is the low byte of the
sum of every byte from ``command`` up to (not including) the checksum.

Requests are always 5 bytes (``FF FF <cmd> 03 <sum>``). Replies use the same
framing, except that the two large listing replies (``0x27`` livedata and
``0x3C`` sensor IDs) carry a **two byte** length field. ``0x27`` replies are
additionally laid out as ``id, value`` TLV records rather than fixed offsets.

Command set used here
---------------------
=======  ======================================
0x26     read MAC address
0x27     GW1000-style livedata (TLV, hex IDs)
0x32     legacy livedata (fixed offsets)
0x34     rain totals (fixed offsets)
0x3A     sensor hardware IDs (index + 4-byte ID)
0x3C     sensor hardware IDs, extended (49 slots)
0x50     firmware version string
=======  ======================================

Values are big-endian. Temperatures, pressure, wind speed, rain and solar
radiation are integers scaled by ten, matching the HTTP API's decimal output.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Optional, Tuple

_LOGGER = logging.getLogger(__name__)

DEFAULT_PORT = 45000
FRAME_HEADER = b"\xff\xff"

CMD_READ_MAC = 0x26
CMD_GW1000_LIVEDATA = 0x27
CMD_READ_LIVEDATA = 0x32
CMD_READ_RAINDATA = 0x34
CMD_READ_SENSOR_ID = 0x3A
CMD_READ_SENSOR_ID_NEW = 0x3C
CMD_READ_VERSION = 0x50

# Sentinels used by the gateway for "no value".
INVALID_U8 = 0xFF
INVALID_U16 = 0xFFFF
INVALID_TEMP = 0x7FFF
INVALID_ID = 0xFFFFFFFF
DISABLED_ID = 0xFFFFFFFE


class FacProtocolError(Exception):
    """Raised when a gateway reply is malformed or unexpected."""


# ---------------------------------------------------------------------------
# Framing
# ---------------------------------------------------------------------------


def checksum(body: bytes) -> int:
    """Return the protocol checksum for a frame body.

    ``body`` starts at the command byte and ends before the checksum byte.
    """
    return sum(body) & 0xFF


def build_frame(command: int, payload: bytes = b"") -> bytes:
    """Build a request frame (single-byte length)."""
    length = 3 + len(payload)
    if length > 0xFF:
        raise FacProtocolError(f"payload too long for command 0x{command:02X}")
    body = bytes([command, length]) + payload
    return FRAME_HEADER + body + bytes([checksum(body)])


def split_frames(data: bytes) -> List[bytes]:
    """Split a byte stream into complete frames.

    The two-byte-length replies are handled by inspecting the command byte
    once enough data has arrived.
    """
    frames: List[bytes] = []
    i = 0
    while i + 4 <= len(data):
        if data[i : i + 2] != FRAME_HEADER:
            # Resynchronise on the next header.
            nxt = data.find(FRAME_HEADER, i + 1)
            if nxt < 0:
                break
            i = nxt
            continue
        command = data[i + 2]
        if command in (CMD_GW1000_LIVEDATA, CMD_READ_SENSOR_ID_NEW):
            if i + 5 > len(data):
                break
            length = (data[i + 3] << 8) | data[i + 4]
        else:
            length = data[i + 3]
        total = length + 2
        if total < 5:
            # Nonsense length: resynchronise.
            nxt = data.find(FRAME_HEADER, i + 1)
            if nxt < 0:
                break
            i = nxt
            continue
        if i + total > len(data):
            break
        frames.append(data[i : i + total])
        i += total
    return frames


def parse_frame(frame: bytes) -> Tuple[int, bytes]:
    """Validate a frame and return ``(command, payload)``."""
    if len(frame) < 5 or frame[:2] != FRAME_HEADER:
        raise FacProtocolError(f"bad frame header: {frame[:4].hex()}")
    command = frame[2]
    if command in (CMD_GW1000_LIVEDATA, CMD_READ_SENSOR_ID_NEW):
        length = (frame[3] << 8) | frame[4]
        offset = 5
    else:
        length = frame[3]
        offset = 4
    expected = length + 2
    if len(frame) < expected:
        raise FacProtocolError(f"truncated frame: got {len(frame)}, want {expected}")
    frame = frame[:expected]
    if checksum(frame[2:-1]) != frame[-1]:
        raise FacProtocolError(
            f"bad checksum: got 0x{frame[-1]:02X}, "
            f"want 0x{checksum(frame[2:-1]):02X}"
        )
    return command, frame[offset:-1]


# ---------------------------------------------------------------------------
# Livedata TLV (command 0x27)
# ---------------------------------------------------------------------------

# Item id -> (field name, number of value bytes). Mirrors the WSView Plus
# client's parser; ids and widths are fixed by the gateway firmware.
_TLV: Dict[int, Tuple[str, int]] = {
    0x01: ("intemp", 2),
    0x02: ("outtemp", 2),
    0x03: ("dewpoint", 2),
    0x04: ("windchill", 2),
    0x05: ("heatindex", 2),
    0x06: ("inhumi", 1),
    0x07: ("outhumi", 1),
    0x08: ("abs", 2),
    0x09: ("rel", 2),
    0x0A: ("wdir", 2),
    0x0B: ("ws", 2),
    0x0C: ("wg", 2),
    0x0D: ("ra_event", 2),
    0x0E: ("ra_rate", 2),
    0x0F: ("ra_gain", 2),
    0x10: ("ra_daily", 2),
    0x11: ("ra_weekly", 2),
    0x12: ("ra_month", 4),
    0x13: ("ra_year", 4),
    0x14: ("ra_total", 4),
    0x15: ("sr", 4),
    0x16: ("uv", 2),
    0x17: ("uvi", 1),
    0x19: ("daywindmax", 2),
    0x2A: ("pm25", 2),
    0x4B: ("aqi", 2),
    0x4C: ("lowbatt", 16),
    0x4D: ("pm25_24avg", 2),
    0x4E: ("pm25_24avg2", 2),
    0x4F: ("pm25_24avg3", 2),
    0x50: ("pm25_24avg4", 2),
    0x51: ("pm25_ch2", 2),
    0x52: ("pm25_ch3", 2),
    0x53: ("pm25_ch4", 2),
    0x58: ("leak1", 1),
    0x59: ("leak2", 1),
    0x5A: ("leak3", 1),
    0x5B: ("leak4", 1),
    0x60: ("lightning", 1),
    0x61: ("lightning_time", 4),
    0x62: ("lightning_power", 4),
    0x63: ("tf_usr1", 3),
    0x64: ("tf_usr2", 3),
    0x65: ("tf_usr3", 3),
    0x66: ("tf_usr4", 3),
    0x67: ("tf_usr5", 3),
    0x68: ("tf_usr6", 3),
    0x69: ("tf_usr7", 3),
    0x6A: ("tf_usr8", 3),
    # 0x6B is both the WH34 battery block and the WH46 CO2 block; both are
    # 24 bytes wide, so skipping either way stays in sync.
    0x6B: ("co2_wh46_raw", 24),
    0x70: ("co2_raw", 16),
    0x71: ("co2_wh46_raw", 24),
    0x7A: ("rain_prio", 1),
    0x7B: ("rcsation", 1),
    0x88: ("raintime", 4),
    0xA0: ("hp10_batt", 1),
}
for _ch in range(8):
    _TLV[0x1A + _ch] = (f"temp{_ch + 1}", 2)
    _TLV[0x22 + _ch] = (f"humi{_ch + 1}", 1)
    _TLV[0x72 + _ch] = (f"leaf{_ch + 1}", 1)

# Temperatures are signed 16-bit (spec types them ``short``); 0x7FFF is "no reading".
_SIGNED = {"intemp", "outtemp", "dewpoint", "windchill", "heatindex"} | {
    f"temp{ch}" for ch in range(1, 9)
}
for _ch, _sid in enumerate(
    [
        0x2C,
        0x2E,
        0x30,
        0x32,
        0x34,
        0x36,
        0x38,
        0x3A,
        0x3C,
        0x3E,
        0x41,
        0x43,
        0x45,
        0x47,
        0x49,
        0x4A,
    ]
):
    _TLV[_sid] = (f"soil{_ch + 1}", 1)
for _sid, _name, _width in (
    (0x80, "piezo_rate", 2),
    (0x81, "piezo_event", 2),
    (0x82, "piezo_hour", 2),
    (0x83, "piezo_day", 2),
    (0x84, "piezo_week", 2),
    (0x85, "piezo_month", 4),
    (0x86, "piezo_year", 4),
    (0x87, "piezo_gain", 2),
):
    _TLV[_sid] = (_name, _width)

# Channel -> hex id of the corresponding common_list entry.
_LEAF_CH_IDS = {ch: 0x72 + (ch - 1) for ch in range(1, 9)}
_SOIL_CH_IDS = {
    ch: sid
    for ch, sid in enumerate(
        [
            0x2C,
            0x2E,
            0x30,
            0x32,
            0x34,
            0x36,
            0x38,
            0x3A,
            0x3C,
            0x3E,
            0x41,
            0x43,
            0x45,
            0x47,
            0x49,
            0x4A,
        ],
        start=1,
    )
}


def _decode_co2(block: bytes) -> Dict[str, int]:
    """Decode a WH45 (16 byte) or WH46 (24 byte) CO2 block.

    Layout from the vendor client's parser: temperature, humidity, PM10 and
    its 24 h average, PM2.5 and its 24 h average, CO2 and its 24 h average,
    then (WH46 only) PM1.0/PM4.0 with their averages, then battery.
    """
    values = {
        "co2_temp": int.from_bytes(block[0:2], "big", signed=True),
        "co2_humi": block[2],
        "co2_pm10": int.from_bytes(block[3:5], "big"),
        "co2_pm10_24h": int.from_bytes(block[5:7], "big"),
        "co2_pm25": int.from_bytes(block[7:9], "big"),
        "co2_pm25_24h": int.from_bytes(block[9:11], "big"),
        "co2": int.from_bytes(block[11:13], "big"),
        "co2_24h": int.from_bytes(block[13:15], "big"),
    }
    if len(block) >= 24:
        values.update(
            {
                "co2_pm1": int.from_bytes(block[15:17], "big"),
                "co2_pm1_24h": int.from_bytes(block[17:19], "big"),
                "co2_pm4": int.from_bytes(block[19:21], "big"),
                "co2_pm4_24h": int.from_bytes(block[21:23], "big"),
                "co2_batt": block[23],
            }
        )
    else:
        values["co2_batt"] = block[15]
    return values


def parse_livedata(payload: bytes) -> Dict[str, int]:
    """Decode a ``0x27`` payload into ``{field: raw integer}``.

    Unknown ids stop parsing: without a width there is no way to skip them
    reliably, and the gateway appends optional trailing blocks whose width
    depends on firmware. Everything decoded up to that point is still valid.
    """
    values: Dict[str, int] = {}
    i = 0
    while i < len(payload):
        item = payload[i]
        entry = _TLV.get(item)
        if entry is None:
            _LOGGER.debug(
                "GW1000B livedata: unknown item 0x%02X at offset %d, "
                "stopping (%d bytes left)",
                item,
                i,
                len(payload) - i,
            )
            break
        name, width = entry
        if i + 1 + width > len(payload):
            break
        if name in ("co2_raw", "co2_wh46_raw"):
            values.update(_decode_co2(payload[i + 1 : i + 1 + width]))
        else:
            values[name] = int.from_bytes(
                payload[i + 1 : i + 1 + width], "big", signed=name in _SIGNED
            )
        i += 1 + width
    return values


# ---------------------------------------------------------------------------
# Sensor IDs (commands 0x3A / 0x3C)
# ---------------------------------------------------------------------------

# Sensor slot -> (img, model). The slot numbers are the same enum the HTTP
# API's get_sensors_info uses as its "type" field, so the ranges below match
# SensorMapper._extract_channel_from_type_num.
_SENSOR_SLOTS: Dict[int, Tuple[str, str]] = {
    0: ("wh65", "WH65"),
    1: ("wh68", "WH68"),
    2: ("wh25", "WH25"),
    3: ("wh40", "WH40"),
    5: ("wh26", "WH26"),
    26: ("wh57", "WH57"),
    39: ("wh45", "WH45"),
    48: ("wh90", "WS90"),
    49: ("wh85", "WH85"),
    70: ("wn20", "WN20"),
    73: ("wh90", "WS90"),
}


def _slot_meta(slot: int) -> Tuple[str, str]:
    """Return ``(img, model)`` for a sensor slot."""
    if slot in _SENSOR_SLOTS:
        return _SENSOR_SLOTS[slot]
    if 6 <= slot <= 13:
        return "wh31", "WH31"
    if 14 <= slot <= 21:
        return "wh51", "WH51"
    if 22 <= slot <= 25:
        return "wh41", "WH41"
    if 27 <= slot <= 30:
        return "wh55", "WH55"
    if 31 <= slot <= 38:
        return "wh34", "WH34"
    if 40 <= slot <= 47:
        return "wh35", "WH35"
    if 58 <= slot <= 65:
        return "wh51", "WH51"
    if 66 <= slot <= 69:
        return "wh54", "WH54"
    return "", ""


def _slot_channel(slot: int) -> Optional[int]:
    """Return the 1-based channel number for multi-channel sensor slots."""
    if 6 <= slot <= 13:
        return slot - 5
    if 14 <= slot <= 21:
        return slot - 13
    if 22 <= slot <= 25:
        return slot - 21
    if 27 <= slot <= 30:
        return slot - 26
    if 31 <= slot <= 38:
        return slot - 30
    if 40 <= slot <= 47:
        return slot - 39
    if 58 <= slot <= 65:
        return slot - 49
    if 66 <= slot <= 69:
        return slot - 65
    return None


def parse_sensor_ids(command: int, payload: bytes) -> List[Dict[str, Any]]:
    """Decode a ``0x3A``/``0x3C`` payload into ``get_sensors_info`` records.

    Each record is seven bytes: slot, four ID bytes, a value, and a signal
    level. The vendor client reads the last byte as the signal (0-4 bars).
    The byte before it is not a battery level on this firmware: it changes
    between consecutive reads and regularly exceeds any 0-5 scale (154 for
    the gateway's own indoor sensor, 31 for the WH40), so it is not reported
    rather than published as a wrong percentage.
    """
    records: List[Dict[str, Any]] = []
    i = 0
    while i + 7 <= len(payload):
        slot = payload[i]
        sensor_id = int.from_bytes(payload[i + 1 : i + 5], "big")
        signal = payload[i + 6]
        i += 7

        if sensor_id in (INVALID_ID, DISABLED_ID):
            continue

        img, model = _slot_meta(slot)
        channel = _slot_channel(slot)
        record: Dict[str, Any] = {
            "id": f"{sensor_id:08X}",
            "type": slot,
            "signal": str(signal),  # HTTP get_sensors_info reports strings
            "img": img,
        }
        if channel is not None:
            record["channel"] = str(channel)
            record["name"] = f"CH{channel}"
        else:
            record["name"] = model or f"slot{slot}"
        records.append(record)
    return records


# ---------------------------------------------------------------------------
# Legacy fixed-offset replies
# ---------------------------------------------------------------------------


def parse_version(payload: bytes) -> str:
    """Decode a ``0x50`` payload (a model/firmware string)."""
    # First byte is a length/flag; the string follows.
    text = payload[1:].split(b"\x00")[0]
    return text.decode("ascii", errors="replace").strip()


def parse_mac(payload: bytes) -> str:
    """Decode a ``0x26`` payload into a MAC address string."""
    if len(payload) < 6:
        return ""
    return ":".join(f"{b:02X}" for b in payload[:6])


def parse_rain(payload: bytes) -> Dict[str, int]:
    """Decode a ``0x34`` payload (rain totals, four bytes each)."""
    fields = ("ra_rate", "ra_daily", "ra_weekly", "ra_month", "ra_year")
    values: Dict[str, int] = {}
    for index, name in enumerate(fields):
        start = index * 4
        if start + 4 <= len(payload):
            values[name] = int.from_bytes(payload[start : start + 4], "big")
    return values


def _scaled(value: int, invalid: int, divisor: float = 10.0) -> Optional[str]:
    """Format a raw integer as the decimal string the HTTP API returns."""
    if value == invalid:
        return None
    return f"{value / divisor:g}"


# ---------------------------------------------------------------------------
# Conversion to the HTTP API's JSON shapes
# ---------------------------------------------------------------------------

_HEX_UNITS: Dict[int, str] = {
    0x02: "C",
    0x03: "C",
    0x04: "C",
    0x05: "C",
    0x07: "%",
    0x0A: "°",
    0x0B: "m/s",
    0x0C: "m/s",
    0x19: "m/s",
    0x15: "Lux",
    0x16: "µW/m²",
}


def livedata_to_json(raw: Dict[str, int]) -> Dict[str, Any]:
    """Convert parsed TLV values into a ``/get_livedata_info`` response.

    The output mirrors the gateway HTTP API: ``wh25`` carries the indoor
    sensor plus the barometer, ``common_list`` the outdoor and wind sensors,
    ``rain`` the tipping-bucket totals, ``ch_aisle`` the WH31 channels,
    ``ch_soil`` the WH51 channels and ``ch_pm25`` the WH41 channels.
    """
    common: List[Dict[str, Any]] = []

    def add(item_id: int, value: Optional[str], unit: Optional[str] = None) -> None:
        if value is None:
            return
        entry: Dict[str, Any] = {"id": f"0x{item_id:02X}", "val": value}
        if unit is not None:
            entry["unit"] = unit
        common.append(entry)

    # Indoor sensor + barometer (the HTTP API puts these in wh25).
    wh25: List[Dict[str, Any]] = []
    indoor: Dict[str, Any] = {}
    intemp = _scaled(raw.get("intemp", INVALID_TEMP), INVALID_TEMP)
    if intemp is not None:
        indoor["intemp"] = intemp
        indoor["unit"] = "C"
    inhumi = raw.get("inhumi", INVALID_U8)
    if inhumi != INVALID_U8:
        indoor["inhumi"] = f"{inhumi}%"
    abs_p = _scaled(raw.get("abs", INVALID_U16), INVALID_U16)
    if abs_p is not None:
        indoor["abs"] = f"{abs_p} hPa"
    rel_p = _scaled(raw.get("rel", INVALID_U16), INVALID_U16)
    if rel_p is not None:
        indoor["rel"] = f"{rel_p} hPa"
    if indoor:
        wh25.append(indoor)

    # Outdoor temperature / humidity / wind / light.
    add(0x02, _scaled(raw.get("outtemp", INVALID_TEMP), INVALID_TEMP), "C")
    outhumi = raw.get("outhumi", INVALID_U8)
    if outhumi != INVALID_U8:
        add(0x07, f"{outhumi}%")
    add(0x03, _scaled(raw.get("dewpoint", INVALID_TEMP), INVALID_TEMP), "C")
    add(0x04, _scaled(raw.get("windchill", INVALID_TEMP), INVALID_TEMP), "C")
    add(0x05, _scaled(raw.get("heatindex", INVALID_TEMP), INVALID_TEMP), "C")
    add(0x0A, _scaled(raw.get("wdir", INVALID_U16), INVALID_U16, divisor=1.0), "°")
    add(0x0B, _scaled(raw.get("ws", INVALID_U16), INVALID_U16), "m/s")
    add(0x0C, _scaled(raw.get("wg", INVALID_U16), INVALID_U16), "m/s")
    add(0x19, _scaled(raw.get("daywindmax", INVALID_U16), INVALID_U16), "m/s")
    # The binary protocol always reports light in 0.1 lux, whatever solar unit
    # is set on the gateway.
    add(0x15, _scaled(raw.get("sr", INVALID_U16), INVALID_U16), "Lux")
    add(0x16, _scaled(raw.get("uv", INVALID_U16), INVALID_U16), "µW/m²")
    uvi = raw.get("uvi", INVALID_U8)
    if uvi != INVALID_U8:
        add(0x17, str(uvi))

    # Tipping-bucket rain totals live in their own block.
    rain: List[Dict[str, Any]] = []
    for item_id, field in (
        (0x0D, "ra_event"),
        (0x0E, "ra_rate"),
        (0x10, "ra_daily"),
        (0x11, "ra_weekly"),
        (0x12, "ra_month"),
        (0x13, "ra_year"),
        (0x14, "ra_total"),
    ):
        if field not in raw:
            continue
        invalid = (
            INVALID_U16
            if field not in ("ra_month", "ra_year", "ra_total")
            else 0xFFFFFFFF
        )
        value = _scaled(raw[field], invalid)
        if value is None:
            continue
        rain.append({"id": f"0x{item_id:02X}", "val": value})

    # WH31 channels.
    ch_aisle: List[Dict[str, Any]] = []
    for ch in range(1, 9):
        temp = raw.get(f"temp{ch}")
        humi = raw.get(f"humi{ch}")
        if temp is None and humi is None:
            continue
        # One dict per channel, the shape the HTTP get_livedata_info uses.
        item: Dict[str, Any] = {"channel": str(ch), "unit": "C"}
        if temp is not None and temp != INVALID_TEMP:
            item["temp"] = f"{temp / 10:g}"
        if humi is not None and humi != INVALID_U8:
            item["humidity"] = f"{humi}%"
        ch_aisle.append(item)

    # WH51 soil channels.
    ch_soil: List[Dict[str, Any]] = []
    for ch in range(1, 17):
        humi = raw.get(f"soil{ch}")
        if humi is None or humi == INVALID_U8:
            continue
        ch_soil.append(
            {
                "channel": str(ch),
                "humidity": f"{humi}%",
            }
        )

    # WH55 leak sensors.
    leaks: List[Dict[str, Any]] = []
    for ch in range(1, 5):
        state = raw.get(f"leak{ch}")
        if state is None or state == INVALID_U8:
            continue
        # The coordinator reads "Normal" as dry and anything else as a leak.
        leaks.append({"channel": str(ch), "status": "Normal" if state == 0 else "Leak"})

    # WH41 PM2.5 channels. Channel 1 has unnumbered field names.
    ch_pm25: List[Dict[str, Any]] = []
    for ch, now_field, avg_field in (
        (1, "pm25", "pm25_24avg"),
        (2, "pm25_ch2", "pm25_24avg2"),
        (3, "pm25_ch3", "pm25_24avg3"),
        (4, "pm25_ch4", "pm25_24avg4"),
    ):
        pm25 = _scaled(raw.get(now_field, INVALID_U16), INVALID_U16)
        pm25_24h = _scaled(raw.get(avg_field, INVALID_U16), INVALID_U16)
        if pm25 is None and pm25_24h is None:
            continue
        pm_item: Dict[str, Any] = {"channel": str(ch)}
        if pm25 is not None:
            pm_item["pm25"] = pm25
        if pm25_24h is not None:
            pm_item["pm25_24h"] = pm25_24h
        ch_pm25.append(pm_item)

    # WH45 / WH46 combo sensor: CO2, particulates, temperature and humidity.
    co2: List[Dict[str, Any]] = []
    if "co2" in raw:
        combo: Dict[str, Any] = {
            "unit": "C",
            "humidity": f"{raw['co2_humi']}%",
            "PM25": f"{raw['co2_pm25'] / 10:g}",
            "PM25_24H": f"{raw['co2_pm25_24h'] / 10:g}",
            "PM10": f"{raw['co2_pm10'] / 10:g}",
            "PM10_24H": f"{raw['co2_pm10_24h'] / 10:g}",
            "CO2": str(raw["co2"]),
            "CO2_24H": str(raw["co2_24h"]),
            "battery": str(raw.get("co2_batt", "")),
        }
        if raw["co2_temp"] != INVALID_TEMP:
            combo["temp"] = f"{raw['co2_temp'] / 10:g}"
        for field, key in (
            ("co2_pm1", "PM1"),
            ("co2_pm1_24h", "PM1_24H"),
            ("co2_pm4", "PM4"),
            ("co2_pm4_24h", "PM4_24H"),
        ):
            if field in raw:
                combo[key] = f"{raw[field] / 10:g}"  # 0.1 ug/m3 units
        co2.append(combo)

    result: Dict[str, Any] = {"common_list": common}
    if wh25:
        result["wh25"] = wh25
    if rain:
        result["rain"] = rain
    if ch_aisle:
        result["ch_aisle"] = ch_aisle
    if ch_soil:
        result["ch_soil"] = ch_soil
    if leaks:
        result["ch_leak"] = leaks
    if ch_pm25:
        result["ch_pm25"] = ch_pm25
    if co2:
        result["co2"] = co2
    return result


# ---------------------------------------------------------------------------
# Async client
# ---------------------------------------------------------------------------


class FacClient:
    """A single, reused TCP connection to a fac-protocol gateway.

    These gateways run a small lwIP stack with only a handful of TCP control
    blocks, so opening one connection per poll wedges the device after a
    minute or so. The connection is therefore kept open and reused.
    """

    def __init__(
        self,
        host: str,
        port: int = DEFAULT_PORT,
        timeout: float = 10.0,
    ) -> None:
        self._host = host.strip()
        self._port = port
        self._timeout = timeout
        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._lock = asyncio.Lock()
        self._buffer = b""
        self.firmware: str = ""

    # -- connection management ------------------------------------------------

    async def connect(self) -> None:
        """Open the TCP connection if it is not already open."""
        if self._writer is not None and not self._writer.is_closing():
            return
        self._reader, self._writer = await asyncio.wait_for(
            asyncio.open_connection(self._host, self._port), timeout=self._timeout
        )
        self._buffer = b""
        _LOGGER.debug("Connected to %s:%d (fac protocol)", self._host, self._port)

    async def close(self) -> None:
        """Close the TCP connection."""
        writer, self._writer = self._writer, None
        self._reader = None
        self._buffer = b""
        if writer is not None:
            try:
                writer.close()
                await writer.wait_closed()
            except (OSError, RuntimeError):
                pass

    # -- request/response -----------------------------------------------------

    async def request(self, command: int) -> bytes:
        """Send a command and return the reply payload."""
        async with self._lock:
            last_error: Optional[Exception] = None
            for attempt in range(2):
                try:
                    await self.connect()
                    assert self._reader is not None and self._writer is not None
                    self._writer.write(build_frame(command))
                    await self._writer.drain()
                    # One deadline for the whole reply, however it is chunked.
                    return await asyncio.wait_for(
                        self._read_frame(command), timeout=self._timeout
                    )
                except (OSError, asyncio.TimeoutError, FacProtocolError) as err:
                    last_error = err
                    _LOGGER.debug(
                        "fac command 0x%02X failed (attempt %d): %s",
                        command,
                        attempt + 1,
                        err,
                    )
                    await self.close()
            raise FacProtocolError(
                # str() of a timeout is empty, so name the error type too.
                f"command 0x{command:02X} failed: "
                f"{type(last_error).__name__}: {last_error}"
            ) from last_error

    async def _read_frame(self, command: int) -> bytes:
        """Read frames until one for ``command`` arrives."""
        assert self._reader is not None
        while True:
            for frame in split_frames(self._buffer):
                # Drop the frame and any garbage before it (split_frames may
                # have skipped some while resynchronising).
                end = self._buffer.index(frame) + len(frame)
                self._buffer = self._buffer[end:]
                got, payload = parse_frame(frame)
                if got == command:
                    return payload
                _LOGGER.debug(
                    "Ignoring stale fac frame 0x%02X while waiting for 0x%02X",
                    got,
                    command,
                )
            chunk = await self._reader.read(4096)
            if not chunk:
                raise FacProtocolError("gateway closed the connection")
            self._buffer += chunk

    # -- high level helpers ---------------------------------------------------

    async def get_version(self) -> Dict[str, Any]:
        """Return a ``/get_version``-style dict."""
        payload = await self.request(CMD_READ_VERSION)
        self.firmware = parse_version(payload)
        model = self.firmware.partition("_V")[0] or self.firmware
        # ``version`` keeps the full "MODEL_VERSION" string: the HTTP API
        # reports it that way too (``"Version: GW1100A_V2.4.5"``) and the
        # coordinator derives the model from it.
        return {
            "model": model,
            "version": self.firmware,
            "firmware": self.firmware,
        }

    async def get_mac(self) -> str:
        """Return the gateway MAC address."""
        return parse_mac(await self.request(CMD_READ_MAC))

    async def get_livedata_info(self) -> Dict[str, Any]:
        """Return a ``/get_livedata_info``-style dict."""
        raw = parse_livedata(await self.request(CMD_GW1000_LIVEDATA))
        return livedata_to_json(raw)

    async def get_sensors_info(self) -> List[Dict[str, Any]]:
        """Return a ``/get_sensors_info``-style list."""
        try:
            payload = await self.request(CMD_READ_SENSOR_ID_NEW)
            return parse_sensor_ids(CMD_READ_SENSOR_ID_NEW, payload)
        except FacProtocolError:
            payload = await self.request(CMD_READ_SENSOR_ID)
            return parse_sensor_ids(CMD_READ_SENSOR_ID, payload)


async def probe(
    host: str, port: int = DEFAULT_PORT, timeout: float = 5.0
) -> Optional[Dict[str, Any]]:
    """Return version info if ``host`` speaks the fac protocol, else None."""
    client = FacClient(host, port=port, timeout=timeout)
    try:
        info = await client.get_version()
        return info if info.get("firmware") else None
    except (OSError, asyncio.TimeoutError, FacProtocolError):
        return None
    finally:
        await client.close()
