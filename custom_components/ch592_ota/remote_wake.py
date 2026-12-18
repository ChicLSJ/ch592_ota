"""Request a device connection only for an explicit update or config write."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection
from homeassistant.components.bluetooth import async_ble_device_from_address

from .ble_ota import OtaError
from .const import REMOTE_WAKE_CHAR_UUID, REMOTE_WAKE_REQUEST
from .service_cache import discard_mode_services

_LOGGER = logging.getLogger(__name__)


@asynccontextmanager
async def normal_connection(hass, address: str):
    """Catch a normal wake window without switching GATT modes."""
    discard_mode_services(hass, address)
    device = async_ble_device_from_address(hass, address, connectable=True)
    if device is None:
        raise OtaError("尚未发现可连接的普通蓝牙广播")
    client = None
    try:
        # Retry transient GATT connection errors. Four bounded attempts span
        # the device's minute-spaced normal advertisement window.
        async with asyncio.timeout(95.0):
            client = await establish_connection(
                BleakClientWithServiceCache,
                device,
                address,
                max_attempts=4,
                use_services_cache=False,
                ble_device_callback=lambda: async_ble_device_from_address(
                    hass, address, connectable=True
                ),
                timeout=75.0,
            )
        yield client
    except BleakError:
        if client is not None and client.is_connected:
            await client.clear_cache()
        raise
    finally:
        if client is not None and client.is_connected:
            try:
                await asyncio.wait_for(client.disconnect(), timeout=2)
            except (TimeoutError, BleakError, EOFError, OSError):
                _LOGGER.debug("唤醒连接已关闭或设备正在重启", exc_info=True)


async def async_clear_gatt_services(hass, address: str, client) -> None:
    """Clear this connection's and ESPHome's GATT tables before reconnecting."""
    client_cleared = False
    clear_client_cache = getattr(client, "clear_cache", None)
    if callable(clear_client_cache):
        try:
            await clear_client_cache()
            client_cleared = True
        except Exception:  # noqa: BLE001 - reconnect with the host-cache fallback
            _LOGGER.warning("清除当前蓝牙客户端服务缓存失败", exc_info=True)

    try:
        host_caches_cleared = discard_mode_services(hass, address)
    except Exception:  # noqa: BLE001 - a fresh connection still gets attempted
        host_caches_cleared = 0
        _LOGGER.warning("清除蓝牙代理服务缓存失败", exc_info=True)

    _LOGGER.info(
        "校准服务缓存已刷新：client_cache=%s，代理缓存数=%s，设备=%s",
        client_cleared,
        host_caches_cleared,
        address,
    )


async def async_request_remote_ota(hass, address: str) -> None:
    """Arm a central connection to catch the device's next 300 ms window.

    No scan or connection is started by manifest polling or advertisements.
    Called after an update image is verified, or after an explicit config write.
    """
    async with normal_connection(hass, address) as client:
        characteristic = None
        for service in client.services or ():
            for candidate in service.characteristics:
                if candidate.uuid.lower() == REMOTE_WAKE_CHAR_UUID:
                    characteristic = candidate
                    break
        if characteristic is None:
            # An ESPHome proxy can retain the previous OTA/phone GATT table.
            await client.clear_cache()
            raise OtaError("已清理旧蓝牙服务缓存，等待下一个唤醒窗口")
        # The same address exposes different GATT tables in normal and OTA
        # mode. A proxy may return the right UUID with an obsolete handle.
        capabilities = bytes(await asyncio.wait_for(
            client.read_gatt_char(characteristic), timeout=3
        ))
        if capabilities != bytes((2, 60, 3, 5)):
            await client.clear_cache()
            raise OtaError("已清理不匹配的唤醒通道缓存，等待重新发现")
        _LOGGER.debug("已确认普通模式唤醒通道，handle=%s", characteristic.handle)
        await asyncio.wait_for(
            client.write_gatt_char(
                characteristic, REMOTE_WAKE_REQUEST, response=True
            ),
            timeout=3,
        )
        # The acknowledged request changes the GATT table after reset. Drop the
        # normal-mode table now so the next connection discovers OTA directly.
        await client.clear_cache()
