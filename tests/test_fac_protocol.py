"""Tests for the binary (fac) protocol used by older gateways such as the GW1000B."""

from __future__ import annotations

import pytest

from custom_components.ecowitt_local.fac_protocol import (
    _TLV,
    CMD_GW1000_LIVEDATA,
    CMD_READ_SENSOR_ID,
    CMD_READ_SENSOR_ID_NEW,
    CMD_READ_VERSION,
    FacProtocolError,
    build_frame,
    checksum,
    livedata_to_json,
    parse_frame,
    parse_livedata,
    parse_mac,
    parse_rain,
    parse_sensor_ids,
    parse_version,
    split_frames,
)

# Captured from a GW1000B running firmware GW1000B_V1.7.8.
VERSION_REPLY = bytes.fromhex(
    "ff ff 50 12 0e 47 57 31 30 30 30 42 5f 56 31 2e 37 2e 38 c2"
)
LIVEDATA_REPLY = bytes.fromhex(
    "ffff27007c0100de062808262709262702004407410a00240b00000c0000"
    "150000000016000017002c111a008a22351b00e323251d00e025271e00da"
    "262e1f00e8272a2000db282d21002a2963580059005b001900000e000010"
    "00001100e512000001441300001ab70d00007000e62c0019001600130010"
    "0254024906fe"
)
SENSOR_ID_REPLY = bytes.fromhex(
    "ffff3ad500ffffffffff0001ffffffffff000200a101019a030300a102021004"
    "05ffffffff000006000000100000070000001100040800000012000009000000"
    "1300040a0000001400040b0000001500040c0000001600040d0000001700040e"
    "00a103030f040fffffffff1f0010ffffffff1f0011ffffffff1f0012ffffffff"
    "1f0013ffffffff1f0014ffffffff1f0015ffffffff1f0016ffffffff0f0017ff"
    "ffffff0f0018ffffffff0f0019ffffffff0f001affffffff0f001b00a1040401"
    "041c00a1050500041dffffffff0f001e00a10606020444"
)


class TestFraming:
    """Frame construction and validation."""

    def test_request_frame_is_five_bytes(self):
        assert build_frame(CMD_READ_VERSION) == bytes.fromhex("ffff500353")

    def test_livedata_request_frame(self):
        assert build_frame(CMD_GW1000_LIVEDATA) == bytes.fromhex("ffff27032a")

    def test_checksum_is_low_byte_of_body_sum(self):
        body = bytes([0x50, 0x03])
        assert checksum(body) == 0x53

    def test_parse_frame_returns_command_and_payload(self):
        command, payload = parse_frame(VERSION_REPLY)
        assert command == CMD_READ_VERSION
        assert parse_version(payload) == "GW1000B_V1.7.8"

    def test_parse_frame_rejects_bad_checksum(self):
        broken = bytearray(VERSION_REPLY)
        broken[-1] ^= 0xFF
        with pytest.raises(FacProtocolError, match="checksum"):
            parse_frame(bytes(broken))

    def test_parse_frame_rejects_truncated_frame(self):
        with pytest.raises(FacProtocolError, match="truncated"):
            parse_frame(VERSION_REPLY[:-4])

    def test_two_byte_length_reply(self):
        command, payload = parse_frame(LIVEDATA_REPLY)
        assert command == CMD_GW1000_LIVEDATA
        # The declared length covers command, both length bytes, payload and
        # checksum: 124 + 2 header bytes == 126 bytes on the wire.
        assert (LIVEDATA_REPLY[3] << 8) | LIVEDATA_REPLY[4] == 124
        assert len(payload) == 126 - 5 - 1

    def test_split_frames_handles_back_to_back_frames(self):
        stream = VERSION_REPLY + build_frame(CMD_READ_SENSOR_ID)
        assert len(split_frames(stream)) == 2

    def test_split_frames_waits_for_more_data(self):
        assert split_frames(LIVEDATA_REPLY[:40]) == []

    def test_split_frames_resynchronises_on_garbage(self):
        stream = b"\x00\x11\x22" + VERSION_REPLY
        frames = split_frames(stream)
        assert len(frames) == 1
        assert parse_frame(frames[0])[0] == CMD_READ_VERSION


class TestLivedata:
    """Decoding the GW1000-style TLV livedata block."""

    def test_parse_livedata_reads_known_items(self):
        _, payload = parse_frame(LIVEDATA_REPLY)
        values = parse_livedata(payload)
        assert values["intemp"] == 222  # 22.2 C
        assert values["inhumi"] == 40
        assert values["abs"] == 9767  # 976.7 hPa
        assert values["rel"] == 9767
        assert values["outtemp"] == 68  # 6.8 C
        assert values["outhumi"] == 65
        assert values["wdir"] == 36
        assert values["ws"] == 0
        assert values["sr"] == 0
        assert values["uvi"] == 0

    def test_parse_livedata_reads_wh31_channels(self):
        _, payload = parse_frame(LIVEDATA_REPLY)
        values = parse_livedata(payload)
        assert values["temp1"] == 138  # 13.8 C
        assert values["humi1"] == 53
        assert values["temp2"] == 227
        # Channel 3 is absent from this sample: its sensor was not reporting.
        assert "temp3" not in values
        assert values["temp8"] == 42
        assert values["humi8"] == 99

    def test_parse_livedata_reads_soil_and_rain(self):
        _, payload = parse_frame(LIVEDATA_REPLY)
        values = parse_livedata(payload)
        assert values["soil1"] == 17
        assert values["ra_weekly"] == 229  # 22.9 mm
        assert values["ra_month"] == 324  # 32.4 mm
        assert values["ra_year"] == 6839  # 683.9 mm

    def test_parse_livedata_decodes_the_co2_block(self):
        _, payload = parse_frame(LIVEDATA_REPLY)
        values = parse_livedata(payload)
        # The gateway sends a WH45: temp, humidity, PM10/PM2.5 (+24h),
        # CO2 (+24h) and a battery level.
        assert values["co2_temp"] == 230  # 23.0 C
        assert values["co2_humi"] == 44
        assert values["co2_pm10"] == 25
        assert values["co2_pm10_24h"] == 22
        assert values["co2_pm25"] == 19
        assert values["co2_pm25_24h"] == 16
        assert values["co2"] == 596
        assert values["co2_24h"] == 585
        assert values["co2_batt"] == 6

    def test_parse_livedata_consumes_the_whole_payload(self):
        """Every byte before the checksum must be accounted for.

        If the item-width table is out of sync with the firmware, decoding
        stops early and silently drops everything after the bad item.
        """
        _, payload = parse_frame(LIVEDATA_REPLY)
        consumed = 0
        while consumed < len(payload):
            entry = _TLV.get(payload[consumed])
            assert entry is not None, f"unknown item 0x{payload[consumed]:02X}"
            consumed += 1 + entry[1]
        assert consumed == len(payload)

    def test_parse_livedata_decodes_a_wh46_block(self):
        # 24 byte block: WH45 fields plus PM1.0/PM4.0 and their averages.
        block = bytes.fromhex(
            "00e6"
            "2c"
            "0019"
            "0016"
            "0013"
            "0010"
            "0254"
            "0249"
            "0005"
            "0006"
            "0007"
            "0008"
            "05"
        )
        payload = bytes([0x71]) + block
        values = parse_livedata(payload)
        assert values["co2"] == 596
        assert values["co2_pm1"] == 5
        assert values["co2_pm1_24h"] == 6
        assert values["co2_pm4"] == 7
        assert values["co2_pm4_24h"] == 8
        assert values["co2_batt"] == 5

    def test_livedata_to_json_builds_the_co2_block(self):
        _, payload = parse_frame(LIVEDATA_REPLY)
        data = livedata_to_json(parse_livedata(payload))
        combo = data["co2"][0]
        assert combo["temp"] == "23"
        assert combo["unit"] == "C"
        assert combo["humidity"] == "44%"
        assert combo["PM25"] == "1.9"
        assert combo["PM25_24H"] == "1.6"
        assert combo["PM10"] == "2.5"
        assert combo["PM10_24H"] == "2.2"
        assert combo["CO2"] == "596"
        assert combo["CO2_24H"] == "585"
        assert combo["battery"] == "6"
        assert "PM1" not in combo

    def test_parse_livedata_stops_on_unknown_item(self):
        payload = bytes([0x01, 0x00, 0xDE, 0xEE, 0x01, 0x02])
        assert parse_livedata(payload) == {"intemp": 222}

    def test_parse_livedata_ignores_trailing_partial_item(self):
        payload = bytes([0x01, 0x00])  # intemp needs two value bytes
        assert parse_livedata(payload) == {}

    def test_livedata_to_json_matches_http_api_shape(self):
        _, payload = parse_frame(LIVEDATA_REPLY)
        data = livedata_to_json(parse_livedata(payload))

        assert "common_list" in data
        ids = {item["id"]: item for item in data["common_list"]}
        assert ids["0x02"]["val"] == "6.8"
        assert ids["0x02"]["unit"] == "C"
        assert ids["0x07"]["val"] == "65%"
        assert ids["0x0A"]["val"] == "36"
        assert ids["0x0B"]["val"] == "0"

        # Indoor sensor and barometer come back in the wh25 block.
        wh25 = data["wh25"][0]
        assert wh25["intemp"] == "22.2"
        assert wh25["unit"] == "C"
        assert wh25["inhumi"] == "40%"
        assert wh25["abs"] == "976.7 hPa"
        assert wh25["rel"] == "976.7 hPa"

    def test_livedata_to_json_builds_ch_aisle(self):
        _, payload = parse_frame(LIVEDATA_REPLY)
        data = livedata_to_json(parse_livedata(payload))
        aisle = {item["channel"]: item for item in data["ch_aisle"]}
        assert aisle["1"]["temp"] == "13.8"
        assert aisle["1"]["humidity"] == "53%"
        assert "3" not in aisle  # channel 3 missing in this sample

    def test_livedata_to_json_builds_soil_and_rain(self):
        _, payload = parse_frame(LIVEDATA_REPLY)
        data = livedata_to_json(parse_livedata(payload))
        assert data["ch_soil"][0]["humidity"] == "17%"
        rain = {item["id"]: item["val"] for item in data["rain"]}
        assert rain["0x11"] == "22.9"
        assert rain["0x12"] == "32.4"
        assert rain["0x13"] == "683.9"

    def test_livedata_to_json_builds_ch_leak(self):
        data = livedata_to_json({"leak1": 0, "leak2": 1, "leak3": 0xFF})
        assert data["ch_leak"] == [
            {"channel": "1", "status": "Normal"},
            {"channel": "2", "status": "Leak"},
        ]

    def test_livedata_to_json_builds_ch_pm25(self):
        """WH41 readings were decoded but never handed on (#311)."""
        payload = bytes.fromhex(
            "2a00554d0040"  # CH1: 8.5 now, 6.4 over 24 h
            "5100004effff"  # CH2: 0 now, no average yet
            "52ffff4f0007"  # CH3: average only
            "53ffff50ffff"  # CH4: no reading
        )
        data = livedata_to_json(parse_livedata(payload))
        assert data["ch_pm25"] == [
            {"channel": "1", "pm25": "8.5", "pm25_24h": "6.4"},
            {"channel": "2", "pm25": "0"},
            {"channel": "3", "pm25_24h": "0.7"},
        ]
        assert "ch_pm25" not in livedata_to_json({})

    def test_livedata_to_json_skips_invalid_sentinels(self):
        data = livedata_to_json(
            {
                "outtemp": 0x7FFF,
                "outhumi": 0xFF,
                "intemp": 0x7FFF,
                "inhumi": 0xFF,
                "abs": 0xFFFF,
                "rel": 0xFFFF,
            }
        )
        assert data["common_list"] == []
        assert "wh25" not in data


# 0x3C (extended) reply captured after a power cycle: 49 slots instead of the
# 0x3A command's 31, which is the only way the WH45 in slot 39 shows up.
SENSOR_ID_NEW_REPLY = bytes.fromhex(
    "ffff3c015400ffffffffff0001ffffffffff000200a101019a040300a102021f"
    "0005ffffffff0000060000001000010700000011000108000000120000090000"
    "001300010a0000001400010b0000001500000c0000001600010d000000170000"
    "0e00a103031f000fffffffff1f0010ffffffff1f0011ffffffff1f0012ffffff"
    "ff1f0013ffffffff1f0014ffffffff1f0015ffffffff1f0016ffffffff0f0017"
    "ffffffff0f0018ffffffff0f0019ffffffff0f001affffffff0f001b00a10404"
    "0f001c00a1050500011dffffffff0f001e00a106060f001fffffffff0f0020ff"
    "ffffffff0021ffffffffff0022ffffffffff0023ffffffffff0024ffffffffff"
    "0025ffffffffff0026ffffffffff002700a107070f0028ffffffffff0029ffff"
    "ffffff002affffffffff002bffffffffff002cffffffffff002dffffffffff00"
    "2effffffffff002fffffffffff0030ffffffffff001b"
)


class TestSensorIds:
    """Decoding the sensor hardware-ID list."""

    def test_parse_sensor_ids_reads_every_slot(self):
        _, payload = parse_frame(SENSOR_ID_REPLY)
        records = parse_sensor_ids(CMD_READ_SENSOR_ID, payload)
        by_type = {record["type"]: record for record in records}

        # Indoor sensor (WH25) sits in slot 2.
        assert by_type[2]["id"] == "00A10101"
        assert by_type[2]["img"] == "wh25"
        assert by_type[2]["signal"] == "3"
        # The byte before the signal is not a battery level on this firmware,
        # so it is not reported at all.
        assert "batt" not in by_type[2]

        # Slot 3 is the WH40 rain gauge; its id is reported by the gateway.
        assert by_type[3]["id"] == "00A10202"
        assert by_type[3]["img"] == "wh40"
        assert by_type[3]["name"] == "WH40"

        # WH31 channels 1-8 occupy slots 6-13.
        for slot, expected in (
            (6, "00000010"),
            (7, "00000011"),
            (8, "00000012"),
            (13, "00000017"),
        ):
            assert by_type[slot]["id"] == expected
            assert by_type[slot]["img"] == "wh31"

        assert by_type[6]["channel"] == "1"
        assert by_type[13]["channel"] == "8"

    def test_parse_sensor_ids_marks_soil_channel(self):
        _, payload = parse_frame(SENSOR_ID_REPLY)
        records = parse_sensor_ids(CMD_READ_SENSOR_ID, payload)
        by_type = {record["type"]: record for record in records}
        assert by_type[14]["id"] == "00A10303"
        assert by_type[14]["img"] == "wh51"
        assert by_type[14]["channel"] == "1"
        assert by_type[14]["signal"] == "4"
        assert "batt" not in by_type[14]

    def test_parse_sensor_ids_marks_leak_channel(self):
        _, payload = parse_frame(SENSOR_ID_REPLY)
        records = parse_sensor_ids(CMD_READ_SENSOR_ID, payload)
        by_type = {record["type"]: record for record in records}
        assert by_type[27]["img"] == "wh55"
        assert by_type[27]["channel"] == "1"

    def test_parse_sensor_ids_skips_unpaired_slots(self):
        _, payload = parse_frame(SENSOR_ID_REPLY)
        records = parse_sensor_ids(CMD_READ_SENSOR_ID, payload)
        assert 0 not in {record["type"] for record in records}
        assert 15 not in {record["type"] for record in records}

    def test_parse_sensor_ids_handles_short_payload(self):
        assert parse_sensor_ids(CMD_READ_SENSOR_ID, b"\x02\x00") == []

    def test_parse_sensor_ids_reads_the_extended_reply(self):
        command, payload = parse_frame(SENSOR_ID_NEW_REPLY)
        assert command == CMD_READ_SENSOR_ID_NEW
        records = parse_sensor_ids(CMD_READ_SENSOR_ID_NEW, payload)
        by_type = {record["type"]: record for record in records}

        # The extended reply reaches slot 39, where the WH45 sits.
        assert by_type[39]["id"] == "00A10707"
        assert by_type[39]["img"] == "wh45"
        assert by_type[39]["name"] == "WH45"
        assert by_type[39]["signal"] == "0"

        # ...and the WH40 in slot 3, which the old reply also carried.
        assert by_type[3]["id"] == "00A10202"
        assert by_type[3]["img"] == "wh40"
        assert by_type[3]["signal"] == "0"

        # Every slot from 0 to 48 is present in the payload; absent ones are
        # reported as FFFFFFFF and must be dropped.
        assert len(records) == 15
        assert 48 not in by_type


class TestFixedOffsetReplies:
    """Version, MAC and rain replies."""

    def test_parse_version(self):
        _, payload = parse_frame(VERSION_REPLY)
        assert parse_version(payload) == "GW1000B_V1.7.8"

    def test_parse_mac(self):
        reply = bytes.fromhex("ffff260900005e005301e1")
        _, payload = parse_frame(reply)
        assert parse_mac(payload) == "00:00:5E:00:53:01"

    def test_parse_rain(self):
        reply = bytes.fromhex("ffff34170000000000000000000000e50000014400001ab746")
        _, payload = parse_frame(reply)
        totals = parse_rain(payload)
        assert totals["ra_daily"] == 0
        assert totals["ra_weekly"] == 0xE5
        assert totals["ra_month"] == 0x144
        assert totals["ra_year"] == 0x1AB7


class _FakeGateway:
    """A tiny TCP server that replays captured replies for each command."""

    def __init__(self, replies):
        self._replies = replies
        self.requests = []

    async def handle(self, reader, writer):
        try:
            while True:
                data = await reader.read(64)
                if not data:
                    break
                while len(data) >= 5:
                    command = data[2]
                    self.requests.append(command)
                    reply = self._replies.get(command)
                    if reply:
                        writer.write(reply)
                        await writer.drain()
                    data = data[5:]
        except (ConnectionResetError, BrokenPipeError):
            pass
        finally:
            writer.close()


async def _serve(replies):
    import asyncio

    gateway = _FakeGateway(replies)
    server = await asyncio.start_server(gateway.handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return gateway, server, port


class TestFacClient:
    """The async client against a fake gateway."""

    async def test_client_reads_version_over_a_socket(self, socket_enabled):
        from custom_components.ecowitt_local.fac_protocol import FacClient

        _, server, port = await _serve({CMD_READ_VERSION: VERSION_REPLY})
        try:
            client = FacClient("127.0.0.1", port=port, timeout=5)
            info = await client.get_version()
            assert info["firmware"] == "GW1000B_V1.7.8"
            assert info["model"] == "GW1000B"
            # The coordinator derives the model from this field, so it keeps
            # the full "MODEL_VERSION" string like the HTTP API does.
            assert info["version"] == "GW1000B_V1.7.8"
            await client.close()
        finally:
            server.close()
            await server.wait_closed()

    async def test_client_reuses_one_connection(self, socket_enabled):
        from custom_components.ecowitt_local.fac_protocol import FacClient

        gateway, server, port = await _serve(
            {
                CMD_READ_VERSION: VERSION_REPLY,
                CMD_GW1000_LIVEDATA: LIVEDATA_REPLY,
            }
        )
        try:
            client = FacClient("127.0.0.1", port=port, timeout=5)
            await client.get_version()
            await client.get_livedata_info()
            await client.get_version()
            # Two sockets were never opened: the connection is kept open.
            assert gateway.requests == [
                CMD_READ_VERSION,
                CMD_GW1000_LIVEDATA,
                CMD_READ_VERSION,
            ]
            await client.close()
        finally:
            server.close()
            await server.wait_closed()

    async def test_client_returns_livedata_json(self, socket_enabled):
        from custom_components.ecowitt_local.fac_protocol import FacClient

        _, server, port = await _serve(
            {
                CMD_READ_VERSION: VERSION_REPLY,
                CMD_GW1000_LIVEDATA: LIVEDATA_REPLY,
            }
        )
        try:
            client = FacClient("127.0.0.1", port=port, timeout=5)
            data = await client.get_livedata_info()
            assert data["wh25"][0]["intemp"] == "22.2"
            assert any(item["id"] == "0x02" for item in data["common_list"])
            await client.close()
        finally:
            server.close()
            await server.wait_closed()

    async def test_probe_detects_a_fac_gateway(self, socket_enabled):
        from custom_components.ecowitt_local.fac_protocol import probe

        _, server, port = await _serve({CMD_READ_VERSION: VERSION_REPLY})
        try:
            info = await probe("127.0.0.1", port=port, timeout=5)
            assert info is not None
            assert info["firmware"] == "GW1000B_V1.7.8"
        finally:
            server.close()
            await server.wait_closed()

    async def test_probe_returns_none_for_a_silent_host(self, socket_enabled):
        import asyncio

        from custom_components.ecowitt_local.fac_protocol import probe

        # A listener that accepts and never answers.
        server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            assert await probe("127.0.0.1", port=port, timeout=0.5) is None
        finally:
            server.close()
            await server.wait_closed()


class TestApiFallback:
    """The public API falls back to the binary protocol when HTTP is dead."""

    async def test_api_uses_fac_when_http_fails(self, socket_enabled, monkeypatch):
        import custom_components.ecowitt_local.api as api_module
        from custom_components.ecowitt_local.api import (
            PROTOCOL_FAC,
            EcowittLocalAPI,
        )

        _, server, port = await _serve(
            {
                CMD_READ_VERSION: VERSION_REPLY,
                CMD_GW1000_LIVEDATA: LIVEDATA_REPLY,
                CMD_READ_SENSOR_ID: SENSOR_ID_REPLY,
                CMD_READ_SENSOR_ID_NEW: SENSOR_ID_REPLY,
            }
        )
        monkeypatch.setattr(api_module, "FAC_PORT", port)
        api = EcowittLocalAPI("127.0.0.1", "")
        try:
            # Nothing listens on port 80, so the HTTP attempt fails and the
            # binary protocol is used instead.
            data = await api.get_live_data()
            assert api.protocol == PROTOCOL_FAC
            assert data["wh25"][0]["intemp"] == "22.2"
            assert data["wh25"][0]["abs"] == "976.7 hPa"

            sensors = await api.get_sensor_mapping(1)
            assert any(s["id"] == "00000010" for s in sensors)
            assert await api.get_sensor_mapping(2) == []

            version = await api.get_version()
            assert version["firmware"] == "GW1000B_V1.7.8"
            # The coordinator derives the device model from this field.
            from custom_components.ecowitt_local.coordinator import (
                extract_model_from_firmware,
            )

            assert extract_model_from_firmware(version["version"]) == "GW1000B"
        finally:
            await api.close()
            server.close()
            await server.wait_closed()

    async def test_http_model_does_not_switch_to_fac(self, socket_enabled, monkeypatch):
        """A GW1100A answers fac too, but a failed HTTP request is temporary (#308)."""
        import custom_components.ecowitt_local.api as api_module
        from custom_components.ecowitt_local.api import (
            PROTOCOL_HTTP,
        )
        from custom_components.ecowitt_local.api import (
            ConnectionError as APIConnectionError,
        )
        from custom_components.ecowitt_local.api import EcowittLocalAPI

        text = b"GW1100A_V2.4.6"
        gateway, server, port = await _serve(
            {CMD_READ_VERSION: build_frame(CMD_READ_VERSION, bytes([len(text)]) + text)}
        )
        monkeypatch.setattr(api_module, "FAC_PORT", port)
        api = EcowittLocalAPI("127.0.0.1", "")
        try:
            with pytest.raises(APIConnectionError):
                await api.get_live_data()
            assert api.protocol == PROTOCOL_HTTP
            assert api._fac is None
        finally:
            await api.close()
            server.close()
            await server.wait_closed()

    async def test_http_only_never_probes_fac(self):
        """An entry that has spoken HTTP before stays on HTTP (#308)."""
        from unittest.mock import AsyncMock

        from custom_components.ecowitt_local.api import (
            ConnectionError as APIConnectionError,
        )
        from custom_components.ecowitt_local.api import EcowittLocalAPI

        api = EcowittLocalAPI("192.0.2.10", "", http_only=True)
        api._make_request = AsyncMock(side_effect=APIConnectionError("timeout"))
        api._probe_fac = AsyncMock()
        with pytest.raises(APIConnectionError):
            await api.get_live_data()
        api._probe_fac.assert_not_awaited()
        await api.close()

    async def test_api_reports_connection_error_when_both_fail(
        self, socket_enabled, monkeypatch
    ):
        import custom_components.ecowitt_local.api as api_module
        from custom_components.ecowitt_local.api import (
            ConnectionError as APIConnectionError,
        )
        from custom_components.ecowitt_local.api import EcowittLocalAPI

        monkeypatch.setattr(api_module, "FAC_PORT", 1)
        api = EcowittLocalAPI("127.0.0.1", "")
        try:
            with pytest.raises(APIConnectionError):
                await api.get_live_data()
        finally:
            await api.close()


class TestMalformedInput:
    """Short, corrupt and interleaved byte streams."""

    def test_build_frame_rejects_oversized_payload(self):
        with pytest.raises(FacProtocolError, match="too long"):
            build_frame(CMD_READ_VERSION, bytes(253))

    def test_parse_frame_rejects_bad_header(self):
        with pytest.raises(FacProtocolError, match="header"):
            parse_frame(b"\x00\x00\x50\x03\x53")

    def test_split_frames_drops_garbage_without_header(self):
        assert split_frames(b"\x01\x02\x03\x04\x05") == []

    def test_split_frames_waits_for_two_byte_length(self):
        assert split_frames(LIVEDATA_REPLY[:4]) == []

    def test_split_frames_resyncs_after_nonsense_length(self):
        assert split_frames(b"\xff\xff\x50\x01" + VERSION_REPLY) == [VERSION_REPLY]
        assert split_frames(b"\xff\xff\x50\x01\x00") == []

    def test_parse_mac_rejects_short_payload(self):
        assert parse_mac(b"\x00\x01") == ""

    def test_parse_sensor_ids_maps_every_multichannel_range(self):
        slots = (22, 31, 40, 58, 66, 70)
        payload = b"".join(
            bytes([slot]) + (0x100 + slot).to_bytes(4, "big") + b"\x00\x04"
            for slot in slots
        )
        by_type = {
            r["type"]: r for r in parse_sensor_ids(CMD_READ_SENSOR_ID_NEW, payload)
        }
        assert (by_type[22]["img"], by_type[22]["channel"]) == ("wh41", "1")
        assert (by_type[31]["img"], by_type[31]["channel"]) == ("wh34", "1")
        assert (by_type[40]["img"], by_type[40]["channel"]) == ("wh35", "1")
        assert (by_type[58]["img"], by_type[58]["channel"]) == ("wh51", "9")
        assert (by_type[66]["img"], by_type[66]["channel"]) == ("wh54", "1")
        assert "channel" not in by_type[70]

    def test_parse_sensor_ids_names_unknown_slot(self):
        payload = bytes([99]) + (0x1234).to_bytes(4, "big") + b"\x00\x01"
        (record,) = parse_sensor_ids(CMD_READ_SENSOR_ID_NEW, payload)
        assert (record["img"], record["name"]) == ("", "slot99")


class TestFacClientFailures:
    """The client gives up cleanly and never leaves a socket open."""

    async def test_client_skips_garbage_and_stale_frames(self, socket_enabled):
        import asyncio

        from custom_components.ecowitt_local.fac_protocol import FacClient

        async def handle(reader, writer):
            await reader.read(64)
            # Garbage, then a stale livedata frame, then the real answer.
            writer.write(b"\x00\x01" + LIVEDATA_REPLY + VERSION_REPLY)
            await writer.drain()
            await reader.read(64)
            writer.close()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            client = FacClient("127.0.0.1", port=port, timeout=5)
            info = await client.get_version()
            assert info["firmware"] == "GW1000B_V1.7.8"
            assert client._buffer == b""
            await client.close()
        finally:
            server.close()
            await server.wait_closed()

    async def test_client_retries_once_then_raises_when_closed(self, socket_enabled):
        import asyncio

        from custom_components.ecowitt_local.fac_protocol import FacClient

        connections = []

        async def handle(reader, writer):
            connections.append(writer)
            await reader.read(64)
            writer.close()  # hang up without answering

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            client = FacClient("127.0.0.1", port=port, timeout=5)
            with pytest.raises(FacProtocolError, match="closed the connection"):
                await client.get_version()
            assert len(connections) == 2  # one retry, no loop
            assert client._writer is None  # the socket was closed
        finally:
            server.close()
            await server.wait_closed()

    async def test_close_swallows_a_socket_error(self):
        from unittest.mock import AsyncMock, MagicMock

        from custom_components.ecowitt_local.fac_protocol import FacClient

        writer = MagicMock()
        writer.wait_closed = AsyncMock(side_effect=OSError("reset"))
        client = FacClient("192.0.2.1")
        client._writer = writer
        await client.close()  # a failing teardown must not raise
        writer.close.assert_called_once()
        assert client._writer is None

    async def test_client_times_out_on_a_trickling_gateway(self, socket_enabled):
        import asyncio

        from custom_components.ecowitt_local.fac_protocol import FacClient

        async def handle(reader, writer):
            await reader.read(64)
            try:
                while True:  # never a whole frame, but never silent
                    writer.write(b"\x00")
                    await writer.drain()
                    await asyncio.sleep(0.05)
            except ConnectionError:
                writer.close()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            client = FacClient("127.0.0.1", port=port, timeout=0.3)
            # A timeout has no message of its own, so its type is reported.
            with pytest.raises(FacProtocolError, match="failed: TimeoutError"):
                await client.get_version()
            assert client._writer is None
        finally:
            server.close()
            await server.wait_closed()

    async def test_client_reads_mac_and_falls_back_to_short_sensor_reply(
        self, socket_enabled
    ):
        from custom_components.ecowitt_local.fac_protocol import (
            CMD_READ_MAC,
            FacClient,
        )

        _, server, port = await _serve(
            {
                CMD_READ_MAC: bytes.fromhex("ffff2609" + "00005e005301" + "e1"),
                CMD_READ_SENSOR_ID_NEW: VERSION_REPLY,  # wrong reply: rejected
                CMD_READ_SENSOR_ID: SENSOR_ID_REPLY,
            }
        )
        try:
            client = FacClient("127.0.0.1", port=port, timeout=0.5)
            assert await client.get_mac() == "00:00:5E:00:53:01"
            sensors = await client.get_sensors_info()
            assert any(s["img"] == "wh25" for s in sensors)
            await client.close()
        finally:
            server.close()
            await server.wait_closed()


class TestApiFacMode:
    """EcowittLocalAPI once the binary protocol has been detected."""

    @staticmethod
    async def _fac_api(client):
        from unittest.mock import AsyncMock, patch

        from custom_components.ecowitt_local.api import (
            PROTOCOL_FAC,
        )
        from custom_components.ecowitt_local.api import (
            ConnectionError as APIConnectionError,
        )
        from custom_components.ecowitt_local.api import EcowittLocalAPI

        api = EcowittLocalAPI("192.0.2.10", "")
        client.get_version = AsyncMock(return_value={"firmware": "GW1000B_V1.7.8"})

        async def probe():
            api._fac, api._protocol = client, PROTOCOL_FAC
            api._fac_info = await client.get_version()
            return client

        # HTTP is down; the binary probe succeeds.
        with (
            patch.object(
                api, "_make_request", AsyncMock(side_effect=APIConnectionError("down"))
            ),
            patch.object(api, "_probe_fac", side_effect=probe),
        ):
            assert (await api.get_version())["firmware"] == "GW1000B_V1.7.8"
        return api

    async def test_fac_mode_skips_http_for_every_read(self):
        from unittest.mock import AsyncMock, MagicMock

        client = MagicMock()
        client.get_livedata_info = AsyncMock(return_value={"common_list": []})
        client.get_sensors_info = AsyncMock(return_value=[{"id": "1"}])
        client.get_mac = AsyncMock(return_value="00:00:5E:00:53:01")
        client.close = AsyncMock()
        api = await self._fac_api(client)
        api._make_request = AsyncMock(side_effect=AssertionError("no HTTP"))

        assert await api.get_live_data() == {"common_list": []}
        assert await api.get_sensor_mapping(1) == [{"id": "1"}]
        assert await api.get_sensor_mapping(2) == []
        assert (await api.get_version())["firmware"] == "GW1000B_V1.7.8"
        assert await api.get_network_info() == {"mac": "00:00:5E:00:53:01"}
        assert await api.get_soil_calibration() == []
        assert await api.get_lds_config() == []
        assert await api.get_units() == {"temperature": "0"}

        await api.close()
        client.close.assert_awaited_once()
        assert api.protocol is None  # re-detected if used again

    async def test_fac_gateway_entities_through_the_coordinator(
        self, hass, mock_config_entry
    ):
        """Binary-protocol data must give the same entities as the HTTP API."""
        from unittest.mock import AsyncMock, MagicMock, patch

        from custom_components.ecowitt_local.coordinator import (
            EcowittLocalDataUpdateCoordinator,
        )

        raw = parse_livedata(parse_frame(LIVEDATA_REPLY)[1])
        raw["leak1"] = 1  # WH55 channel 1 reports water
        raw["sr"] = 100000  # 0.1 lux steps
        raw.update({"pm25_ch2": 123, "pm25_24avg2": 98})  # WH41 on channel 2
        client = MagicMock()
        client.get_livedata_info = AsyncMock(return_value=livedata_to_json(raw))
        client.get_sensors_info = AsyncMock(
            return_value=parse_sensor_ids(
                CMD_READ_SENSOR_ID_NEW, parse_frame(SENSOR_ID_NEW_REPLY)[1]
            )
            + parse_sensor_ids(CMD_READ_SENSOR_ID_NEW, bytes.fromhex("1700a108080004"))
        )
        client.close = AsyncMock()
        api = await self._fac_api(client)
        mock_config_entry.add_to_hass(hass)
        with patch(
            "custom_components.ecowitt_local.coordinator.EcowittLocalAPI",
            return_value=api,
        ):
            coordinator = EcowittLocalDataUpdateCoordinator(hass, mock_config_entry)
        coordinator._process_gateway_info = AsyncMock(return_value={})

        await coordinator._update_sensor_mapping()
        data = await coordinator._process_live_data(await api.get_live_data())
        await api.close()
        sensors = data["sensors"].values()

        def entity(key, hardware_id):
            return next(
                s
                for s in sensors
                if s["sensor_key"] == key and s["hardware_id"] == hardware_id
            )

        # The gateway reports Celsius; it must not be converted again as if it
        # were Fahrenheit (13.8 would become -10.1).
        wh31 = entity("temp1f", "00000010")
        assert wh31["state"] == 13.8
        assert wh31["unit_of_measurement"] == "°C"
        assert entity("humidity1", "00000010")["state"] == 53
        # The WH55 leak sensor reads the live leak state.
        assert entity("leak_ch1", "00A10404")["state"] == 1
        # Light is in lux, with the W/m² value derived from it (#308).
        solar = {
            s["sensor_key"]: (float(s["state"]), s["unit_of_measurement"])
            for s in sensors
            if s["sensor_key"] in ("0x15", "0x15_wm2")
        }
        assert solar == {"0x15": (10000.0, "lx"), "0x15_wm2": (78.9, "W/m²")}
        # Particulates arrive in 0.1 ug/m3 steps.
        assert entity("pm10_co2", "00A10707")["state"] == 2.5
        assert entity("pm25_co2", "00A10707")["state"] == 1.9
        # WH41 PM2.5 channels get their readings on their own device (#311).
        assert entity("pm25_ch2", "00A10808")["state"] == 12.3
        assert entity("pm25_avg_24h_ch2", "00A10808")["state"] == 9.8
        # The signal level (0-4) becomes a percentage.
        assert entity("signal_00000010", "00000010")["state"] == "25"

    async def test_fac_read_errors_become_connection_errors(self):
        from unittest.mock import AsyncMock, MagicMock

        from custom_components.ecowitt_local.api import (
            ConnectionError as APIConnectionError,
        )

        err = FacProtocolError("boom")
        client = MagicMock()
        client.get_livedata_info = AsyncMock(side_effect=err)
        client.get_sensors_info = AsyncMock(side_effect=err)
        client.get_mac = AsyncMock(side_effect=err)
        client.close = AsyncMock()
        api = await self._fac_api(client)
        for call in (api.get_live_data, api.get_network_info):
            with pytest.raises(APIConnectionError):
                await call()
        with pytest.raises(APIConnectionError):
            await api.get_sensor_mapping(1)
        await api.close()

    async def test_fallback_on_first_failed_http_read(self):
        from unittest.mock import AsyncMock, MagicMock, patch

        from custom_components.ecowitt_local.api import (
            PROTOCOL_FAC,
        )
        from custom_components.ecowitt_local.api import (
            ConnectionError as APIConnectionError,
        )
        from custom_components.ecowitt_local.api import EcowittLocalAPI

        client = MagicMock()
        client.get_sensors_info = AsyncMock(return_value=[{"id": "1"}])
        client.get_mac = AsyncMock(return_value="")
        client.close = AsyncMock()
        for call, expected in (
            (lambda api: api.get_sensor_mapping(1), [{"id": "1"}]),
            (lambda api: api.get_sensor_mapping(2), []),
            (lambda api: api.get_network_info(), {}),
        ):
            api = EcowittLocalAPI("192.0.2.10", "")

            async def probe(api=api):
                api._fac, api._protocol = client, PROTOCOL_FAC
                return client

            with (
                patch.object(
                    api, "_make_request", AsyncMock(side_effect=APIConnectionError("x"))
                ),
                patch.object(api, "_probe_fac", side_effect=probe),
            ):
                assert await call(api) == expected
            await api.close()

    async def test_failed_probe_is_cached(self, monkeypatch):
        from unittest.mock import AsyncMock

        import custom_components.ecowitt_local.api as api_module
        from custom_components.ecowitt_local.api import (
            ConnectionError as APIConnectionError,
        )
        from custom_components.ecowitt_local.api import EcowittLocalAPI

        attempts = []

        class DeadClient:
            def __init__(self, *args, **kwargs):
                attempts.append(1)

            async def get_version(self):
                raise OSError("unreachable")

            async def close(self):
                pass

        monkeypatch.setattr(api_module, "FacClient", DeadClient)
        api = EcowittLocalAPI("192.0.2.10", "")
        api._make_request = AsyncMock(side_effect=APIConnectionError("down"))
        for _ in range(3):
            with pytest.raises(APIConnectionError):
                await api.get_network_info()
            with pytest.raises(APIConnectionError):
                await api.get_sensor_mapping(1)
        assert len(attempts) == 1  # not re-probed on every poll
        await api.close()

    async def test_http_gateway_is_never_probed(self):
        from unittest.mock import AsyncMock

        from custom_components.ecowitt_local.api import (
            PROTOCOL_HTTP,
        )
        from custom_components.ecowitt_local.api import (
            ConnectionError as APIConnectionError,
        )
        from custom_components.ecowitt_local.api import EcowittLocalAPI

        api = EcowittLocalAPI("192.0.2.10", "")
        api._protocol = PROTOCOL_HTTP
        api._make_request = AsyncMock(side_effect=APIConnectionError("HTTP 500"))
        api._probe_fac = AsyncMock()
        with pytest.raises(APIConnectionError):
            await api.get_live_data()
        api._probe_fac.assert_not_awaited()
        await api.close()


class TestOptionalFields:
    """Fields only some sensors or firmwares send."""

    def test_rain_sentinel_is_dropped(self):
        data = livedata_to_json({"ra_rate": 0xFFFF, "ra_daily": 12})
        assert [item["id"] for item in data["rain"]] == ["0x10"]

    def test_wh46_particulates_are_reported(self):
        raw = {
            "co2": 600,
            "co2_24h": 610,
            "co2_temp": 215,
            "co2_humi": 40,
            "co2_pm25": 11,
            "co2_pm25_24h": 12,
            "co2_pm10": 13,
            "co2_pm10_24h": 14,
            "co2_pm1": 5,
            "co2_pm4": 9,
        }
        combo = livedata_to_json(raw)["co2"][0]
        assert (combo["PM1"], combo["PM4"]) == ("0.5", "0.9")
        assert "PM1_24H" not in combo

    async def test_client_prefers_the_extended_sensor_reply(self, socket_enabled):
        from custom_components.ecowitt_local.fac_protocol import FacClient

        gateway, server, port = await _serve(
            {CMD_READ_SENSOR_ID_NEW: SENSOR_ID_NEW_REPLY}
        )
        try:
            client = FacClient("127.0.0.1", port=port, timeout=5)
            sensors = await client.get_sensors_info()
            assert any(s["img"] == "wh45" for s in sensors)
            assert gateway.requests == [CMD_READ_SENSOR_ID_NEW]
            await client.close()
        finally:
            server.close()
            await server.wait_closed()


def _co2_block(temp: bytes) -> bytes:
    """A 0x70 WH45 item: temp, humidity, PM10/PM2.5 (+24h), CO2 (+24h), battery."""
    return bytes([0x70]) + temp + bytes.fromhex("2c00190016001300100254024906")


class TestNegativeTemperatures:
    """Temperatures are signed 16-bit; 0x7FFF means "no reading"."""

    def test_reviewer_reproducer(self):
        raw = parse_livedata(bytes([0x02, 0xFF, 0xF6, 0x1A, 0xFF, 0xCB]))
        data = livedata_to_json(raw)
        assert data["common_list"] == [{"id": "0x02", "val": "-1", "unit": "C"}]
        assert data["ch_aisle"][0]["temp"] == "-5.3"

    @pytest.mark.parametrize("item_id", [0x02, 0x03, 0x04, 0x05])
    def test_common_list_temperature_is_signed(self, item_id):
        data = livedata_to_json(parse_livedata(bytes([item_id, 0xFF, 0xF6])))
        assert data["common_list"] == [
            {"id": f"0x{item_id:02X}", "val": "-1", "unit": "C"}
        ]

    def test_indoor_temperature_is_signed(self):
        data = livedata_to_json(parse_livedata(bytes([0x01, 0xFF, 0xF6])))
        assert data["wh25"][0]["intemp"] == "-1"

    @pytest.mark.parametrize("ch", range(1, 9))
    def test_wh31_temperature_is_signed(self, ch):
        data = livedata_to_json(parse_livedata(bytes([0x19 + ch, 0xFF, 0xCB])))
        assert data["ch_aisle"] == [{"channel": str(ch), "unit": "C", "temp": "-5.3"}]

    def test_co2_temperature_is_signed(self):
        raw = parse_livedata(_co2_block(b"\xff\xe2"))
        assert raw["co2_temp"] == -30
        assert raw["co2"] == 596  # rest of the block still lines up
        assert livedata_to_json(raw)["co2"][0]["temp"] == "-3"

    def test_0x7fff_stays_no_reading(self):
        payload = bytes(
            [0x01, 0x7F, 0xFF, 0x02, 0x7F, 0xFF, 0x1A, 0x7F, 0xFF, 0x22, 40]
        ) + _co2_block(b"\x7f\xff")
        data = livedata_to_json(parse_livedata(payload))
        assert data["common_list"] == []
        assert "wh25" not in data
        assert data["ch_aisle"] == [{"channel": "1", "unit": "C", "humidity": "40%"}]
        assert "temp" not in data["co2"][0]
        assert data["co2"][0]["CO2"] == "596"
