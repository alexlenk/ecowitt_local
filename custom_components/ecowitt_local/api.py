"""Ecowitt Local API client for gateway communication."""

from __future__ import annotations

import asyncio
import base64
import logging
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin

import aiohttp
from aiohttp import ClientError, ClientSession, ClientTimeout

from .fac_protocol import DEFAULT_PORT as FAC_PORT
from .fac_protocol import FacClient, FacProtocolError

_LOGGER = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 30
# Older gateways accept the TCP connection but never answer an HTTP request,
# so the initial HTTP probe is kept short before falling back to the binary
# protocol.
FAC_PROBE_TIMEOUT = 5
PROTOCOL_HTTP = "http"
PROTOCOL_FAC = "fac"
# These models answer the binary protocol too, but always have the HTTP API,
# so a failed HTTP request on them is only a temporary problem (issue #308).
HTTP_MODELS = ("GW1100", "GW1200", "GW2000", "GW3000")
# How long to wait before probing an unreachable gateway again.
FAC_PROBE_RETRY_SECONDS = 300


class EcowittLocalAPIError(Exception):
    """Base exception for Ecowitt Local API errors."""


class AuthenticationError(EcowittLocalAPIError):
    """Authentication failed error."""


class ConnectionError(EcowittLocalAPIError):
    """Connection error."""


class DataError(EcowittLocalAPIError):
    """Data validation error."""


class EcowittLocalAPI:
    """Client for Ecowitt local web interface.

    This class handles authentication and data retrieval from
    Ecowitt weather station local web interface.

    Args:
        host: IP address or hostname of Ecowitt device
        password: Optional password for authentication
        session: Optional aiohttp session
        http_only: The gateway is known to speak HTTP, so never fall back to
            the binary protocol

    Raises:
        AuthenticationError: Invalid credentials
        ConnectionError: Cannot reach device
        DataError: Invalid response data
    """

    def __init__(
        self,
        host: str,
        password: str = "",
        session: Optional[ClientSession] = None,
        http_only: bool = False,
    ) -> None:
        """Initialize the API client."""
        self._host = host.strip()
        self._password = password
        self._session = session
        self._close_session = False
        self._authenticated = False
        self._base_url = f"http://{self._host}"
        self._sensor_pages: Optional[int] = None
        # Protocol is detected lazily on first use; None means "not yet known".
        self._protocol: Optional[str] = PROTOCOL_HTTP if http_only else None
        self._fac: Optional[FacClient] = None
        self._fac_info: Dict[str, Any] = {}
        # Monotonic time of the last failed binary probe, so an unreachable
        # gateway is not probed twice on every poll.
        self._fac_probe_failed_at: Optional[float] = None

        if self._session is None:
            self._session = ClientSession(
                timeout=ClientTimeout(total=DEFAULT_TIMEOUT),
                connector=aiohttp.TCPConnector(limit=10),
            )
            self._close_session = True

    async def close(self) -> None:
        """Close the session and any binary-protocol connection."""
        if self._fac is not None:
            await self._fac.close()
            self._fac = None
            self._protocol = None  # re-detect if the API is used again
        if self._close_session and self._session:
            await self._session.close()

    async def __aenter__(self) -> EcowittLocalAPI:
        """Async context manager entry."""
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        """Async context manager exit."""
        await self.close()

    # -- protocol detection ---------------------------------------------------

    @property
    def protocol(self) -> Optional[str]:
        """Return the detected protocol ("http" or "fac"), or None."""
        return self._protocol

    async def _probe_fac(self) -> Optional[FacClient]:
        """Try the binary protocol once and cache the outcome."""
        now = asyncio.get_running_loop().time()
        if (
            self._fac_probe_failed_at is not None
            and now - self._fac_probe_failed_at < FAC_PROBE_RETRY_SECONDS
        ):
            return None

        client = FacClient(self._host, port=FAC_PORT, timeout=FAC_PROBE_TIMEOUT)
        try:
            info = await client.get_version()
        except (OSError, asyncio.TimeoutError, FacProtocolError) as err:
            _LOGGER.debug(
                "%s did not answer the binary protocol either: %s", self._host, err
            )
            await client.close()
            self._fac_probe_failed_at = now
            return None

        if str(info.get("firmware") or "").upper().startswith(HTTP_MODELS):
            _LOGGER.debug("%s is an HTTP gateway, not using fac", self._host)
            await client.close()
            self._protocol = PROTOCOL_HTTP
            return None

        self._fac = client
        self._fac_info = info
        self._protocol = PROTOCOL_FAC
        self._fac_probe_failed_at = None
        _LOGGER.info(
            "%s speaks the binary (fac) protocol: %s",
            self._host,
            info.get("firmware") or "unknown firmware",
        )
        return client

    async def _fac_client_or_none(self) -> Optional[FacClient]:
        """Return a binary-protocol client when the gateway speaks it.

        The HTTP API is tried first by every caller; this is only reached
        after that request failed. Detection is cached, and a gateway that
        once answered HTTP is never probed again.
        """
        if self._protocol == PROTOCOL_HTTP:
            return None
        return await self._probe_fac()

    # -- binary protocol reads ------------------------------------------------

    async def _fac_livedata(self) -> Dict[str, Any]:
        """Read live data over the binary protocol."""
        client = self._fac
        assert client is not None  # set by _probe_fac before any binary read
        try:
            return await client.get_livedata_info()
        except (OSError, asyncio.TimeoutError, FacProtocolError) as err:
            raise ConnectionError(f"Binary protocol read failed: {err}") from err

    async def _fac_sensors(self) -> List[Dict[str, Any]]:
        """Read the sensor hardware IDs over the binary protocol."""
        client = self._fac
        assert client is not None  # set by _probe_fac before any binary read
        try:
            return await client.get_sensors_info()
        except (OSError, asyncio.TimeoutError, FacProtocolError) as err:
            raise ConnectionError(f"Binary protocol sensor read failed: {err}") from err

    async def _fac_network_info(self) -> Dict[str, Any]:
        """Read the gateway MAC address over the binary protocol."""
        client = self._fac
        assert client is not None  # set by _probe_fac before any binary read
        try:
            mac = await client.get_mac()
        except (OSError, asyncio.TimeoutError, FacProtocolError) as err:
            raise ConnectionError(f"Binary protocol MAC read failed: {err}") from err
        return {"mac": mac} if mac else {}

    async def authenticate(self) -> bool:
        """Authenticate with the Ecowitt gateway.

        Returns:
            True if authentication successful

        Raises:
            AuthenticationError: Invalid credentials
            ConnectionError: Cannot reach device
        """
        if not self._password:
            # No password required
            self._authenticated = True
            return True

        try:
            # Encode password in base64 as required by Ecowitt API
            encoded_password = base64.b64encode(self._password.encode()).decode()

            data = {"pwd": encoded_password}

            if not self._session:
                raise ConnectionError("Session not initialized")

            async with self._session.post(
                urljoin(self._base_url, "/set_login_info"),
                data=data,
            ) as response:
                if response.status == 200:
                    self._authenticated = True
                    _LOGGER.debug("Authentication successful")
                    return True
                elif response.status in (401, 403):
                    raise AuthenticationError("Invalid password")
                else:
                    raise ConnectionError(
                        f"Authentication failed: HTTP {response.status}"
                    )

        except asyncio.TimeoutError as err:
            raise ConnectionError("Timeout during authentication") from err
        except ClientError as err:
            raise ConnectionError(
                f"Network error during authentication: {err}"
            ) from err

    async def _make_request(
        self, endpoint: str, params: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Make authenticated request to API endpoint.

        Args:
            endpoint: API endpoint path
            params: Optional query parameters

        Returns:
            JSON response data

        Raises:
            AuthenticationError: Not authenticated or auth expired
            ConnectionError: Network error
            DataError: Invalid response data
        """
        url = urljoin(self._base_url, endpoint)

        if not self._session:
            raise ConnectionError("Session not initialized")

        try:
            async with self._session.get(url, params=params) as response:
                # Any HTTP reply, even an error, proves the gateway speaks the
                # HTTP API (binary-only gateways never answer HTTP at all), so
                # never probe it for the binary protocol.
                self._protocol = PROTOCOL_HTTP

                if response.status in (401, 403):
                    # Try to re-authenticate once
                    if not await self.authenticate():
                        raise AuthenticationError("Re-authentication failed")

                    # Retry the request
                    if not self._session:
                        raise ConnectionError("Session not initialized")
                    async with self._session.get(url, params=params) as retry_response:
                        if retry_response.status in (401, 403):
                            raise AuthenticationError("Authentication expired")
                        response = retry_response

                if response.status != 200:
                    raise ConnectionError(
                        f"HTTP {response.status}: {await response.text()}"
                    )

                try:
                    # Check content type first
                    content_type = response.headers.get("content-type", "").lower()

                    if "application/json" in content_type:
                        # Standard JSON response
                        response_data: Dict[str, Any] = await response.json()
                        return response_data
                    elif "text/html" in content_type or "text/plain" in content_type:
                        # Gateway returned HTML/text instead of JSON, try to parse as JSON anyway
                        text_content = await response.text()
                        try:
                            import json

                            text_data: Dict[str, Any] = json.loads(text_content)
                            return text_data
                        except json.JSONDecodeError:
                            # If it's not valid JSON, check if it looks like JSON-ish content
                            if text_content.strip().startswith(
                                "{"
                            ) and text_content.strip().endswith("}"):
                                raise DataError(
                                    f"Gateway returned malformed JSON with content-type '{content_type}': {text_content[:200]}..."
                                )
                            else:
                                raise DataError(
                                    f"Gateway returned non-JSON content with content-type '{content_type}': {text_content[:200]}..."
                                )
                    else:
                        # Unknown content type, try JSON parsing anyway (skip content-type check)
                        other_data: Dict[str, Any] = await response.json(
                            content_type=None
                        )
                        return other_data

                except DataError:
                    # Re-raise DataError as-is
                    raise
                except Exception as err:
                    raise DataError(
                        f"Invalid JSON response: {response.status}, message='{err}'"
                    ) from err

        except asyncio.TimeoutError as err:
            raise ConnectionError("Request timeout") from err
        except ClientError as err:
            raise ConnectionError(f"Network error: {err}") from err

    async def get_live_data(self) -> Dict[str, Any]:
        """Get live sensor data from the gateway.

        Returns:
            Live sensor data including all current readings

        Raises:
            ConnectionError: Network error
            DataError: Invalid response data
        """
        if self._protocol == PROTOCOL_FAC:
            return await self._fac_livedata()

        try:
            data = await self._make_request("/get_livedata_info")
        except ConnectionError:
            if await self._fac_client_or_none() is None:
                raise
            return await self._fac_livedata()

        if "common_list" not in data:
            raise DataError("Invalid live data response: missing common_list")

        return data

    async def get_sensor_mapping(self, page: int = 1) -> List[Dict[str, Any]]:
        """Get sensor hardware ID mapping from the gateway.

        Args:
            page: Page number (1 or 2) for sensor mapping

        Returns:
            List of sensor mapping information with hardware IDs

        Raises:
            ConnectionError: Network error
            DataError: Invalid response data
        """
        if self._protocol == PROTOCOL_FAC:
            # The binary protocol has no paging: every sensor comes back at once.
            return await self._fac_sensors() if page == 1 else []

        try:
            data = await self._make_request("/get_sensors_info", {"page": page})
        except ConnectionError:
            if await self._fac_client_or_none() is None:
                raise
            return await self._fac_sensors() if page == 1 else []

        # Handle different response formats
        if isinstance(data, list):
            # Direct array response
            sensor_list = data
        elif isinstance(data, dict) and "sensor" in data:
            # Wrapped in sensor object
            sensor_list = data["sensor"]
        else:
            raise DataError(
                "Invalid sensor mapping response: expected array or sensor object"
            )

        # Filter out sensors with FFFFFFFF IDs (not connected)
        active_sensors = [
            sensor
            for sensor in sensor_list
            if sensor.get("id").upper() not in ("FFFFFFFE", "FFFFFFFF", "00000000")
        ]

        return active_sensors

    async def _get_sensor_pages_count(self) -> int:
        """Determine how many sensor-info pages the gateway exposes.

        Newer firmware (e.g. GW1100B v2.4.5, GW2000A v3.3.1) moved paired
        sensors to higher pages and advertises the page count via the
        ``sensorid_page`` field in ``/get_version``. Older firmware omits the
        field, in which case we fall back to the historical behaviour of two
        pages. The result is cached for the lifetime of the client to avoid
        an extra request per mapping refresh.
        """
        if self._sensor_pages is not None:
            return self._sensor_pages

        try:
            version = await self.get_version()
        except EcowittLocalAPIError as err:
            _LOGGER.debug("Could not fetch /get_version for page count: %s", err)
            return 2

        raw = version.get("sensorid_page")
        if raw is None:
            return 2

        try:
            count = int(str(raw).strip())
        except (TypeError, ValueError):
            _LOGGER.debug("Unparseable sensorid_page value: %r", raw)
            return 2

        # Sanity-bound: refuse pathological counts so a corrupt response can't
        # spam the gateway with hundreds of requests.
        if count < 1 or count > 16:
            _LOGGER.debug("sensorid_page out of expected range: %d", count)
            return 2

        self._sensor_pages = count
        return count

    async def get_all_sensor_mappings(self) -> List[Dict[str, Any]]:
        """Get all sensor mappings from every page the gateway exposes.

        The page count is read from ``/get_version`` (``sensorid_page``); older
        firmware that doesn't advertise it falls back to pages 1–2.

        Returns:
            Complete list of sensor mappings across all pages
        """
        mappings = []

        page_count = await self._get_sensor_pages_count()
        for page in range(1, page_count + 1):
            try:
                page_mappings = await self.get_sensor_mapping(page)
                mappings.extend(page_mappings)
            except DataError:
                # Page might not exist or be empty
                _LOGGER.debug("No sensor mappings found on page %d", page)
                continue

        return mappings

    async def get_version(self) -> Dict[str, Any]:
        """Get gateway version information.

        Returns:
            Version information including firmware version

        Raises:
            ConnectionError: Network error
            DataError: Invalid response data
        """
        if self._protocol == PROTOCOL_FAC:
            return dict(self._fac_info)

        try:
            return await self._make_request("/get_version")
        except ConnectionError:
            if await self._fac_client_or_none() is None:
                raise
            return dict(self._fac_info)

    async def get_network_info(self) -> Dict[str, Any]:
        """Get gateway network information.

        Includes the gateway's MAC address, which — unlike the IP address —
        does not change when the gateway gets a new DHCP lease, making it a
        good basis for a stable identifier. Not all gateway models are
        confirmed to expose this endpoint.

        The response also includes the configured Wi-Fi password (base64
        encoded). Callers must only read the fields they need (e.g. `mac`)
        and must never log or persist the full response.

        Returns:
            Network info dict; notably the `mac` field.

        Raises:
            ConnectionError: Network error
            DataError: Invalid response data
        """
        if self._protocol == PROTOCOL_FAC:
            return await self._fac_network_info()

        try:
            return await self._make_request("/get_network_info")
        except ConnectionError:
            if await self._fac_client_or_none() is None:
                raise
            return await self._fac_network_info()

    async def get_soil_calibration(self) -> List[Dict[str, Any]]:
        """Get soil moisture sensor calibration data including AD values.

        Returns:
            List of soil sensor calibration data with AD values

        Raises:
            ConnectionError: Network error
            DataError: Invalid response data
        """
        if self._protocol == PROTOCOL_FAC:
            return []

        data = await self._make_request("/get_cli_soilad")
        if isinstance(data, list):
            return data
        return []

    async def get_lds_config(self) -> List[Dict[str, Any]]:
        """Get LDS sensor configuration data including level and total_heat fields.

        Returns:
            List of LDS sensor configuration data per channel

        Raises:
            ConnectionError: Network error
            DataError: Invalid response data
        """
        if self._protocol == PROTOCOL_FAC:
            return []

        data = await self._make_request("/get_cli_lds")
        if isinstance(data, list):
            return data
        return []

    async def get_units(self) -> Dict[str, Any]:
        """Get unit settings from the gateway.

        Returns:
            Unit configuration settings

        Raises:
            ConnectionError: Network error
            DataError: Invalid response data
        """
        if self._protocol == PROTOCOL_FAC:
            # Binary gateways have no unit settings endpoint; values are
            # always reported in metric units ("0" = Celsius).
            return {"temperature": "0"}

        return await self._make_request("/get_units_info")

    async def test_connection(self) -> bool:
        """Test connection to the gateway.

        Returns:
            True if connection successful

        Raises:
            ConnectionError: Cannot reach device
        """
        try:
            await self.get_version()
            return True
        except AuthenticationError:
            # Authentication error means we can connect but credentials are wrong
            return True
        except ConnectionError:
            return False
