"""Connection setup uses the connector's bounded BLE retry path."""

import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch


REMOTE_WAKE_PATH = (
    Path(__file__).resolve().parents[1]
    / "custom_components/ch592_ota/remote_wake.py"
)


class NormalConnectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_uses_retry_connector_for_minute_spaced_broadcast(self):
        calls = []
        cache_discards = []
        device = object()

        class Client:
            is_connected = True

            async def disconnect(self):
                self.is_connected = False

        client = Client()

        async def establish_connection(*args, **kwargs):
            calls.append((args, kwargs))
            return client

        def module(name, **attributes):
            result = ModuleType(name)
            for key, value in attributes.items():
                setattr(result, key, value)
            return result

        class BleakError(Exception):
            pass

        fake_modules = {
            "ch592_ota": module("ch592_ota"),
            "ch592_ota.ble_ota": module(
                "ch592_ota.ble_ota", OtaError=type("OtaError", (Exception,), {})
            ),
            "ch592_ota.const": module(
                "ch592_ota.const",
                REMOTE_WAKE_CHAR_UUID="remote-char",
                REMOTE_WAKE_REQUEST=b"wake",
            ),
            "ch592_ota.service_cache": module(
                "ch592_ota.service_cache",
                discard_mode_services=lambda hass, address: cache_discards.append(
                    (hass, address)
                ),
            ),
            "bleak": module("bleak", __path__=[]),
            "bleak.exc": module("bleak.exc", BleakError=BleakError),
            "bleak_retry_connector": module(
                "bleak_retry_connector",
                BleakClientWithServiceCache=type("ClientWithCache", (), {}),
                establish_connection=establish_connection,
            ),
            "homeassistant": module("homeassistant", __path__=[]),
            "homeassistant.components": module(
                "homeassistant.components", __path__=[]
            ),
            "homeassistant.components.bluetooth": module(
                "homeassistant.components.bluetooth",
                async_ble_device_from_address=lambda hass, address, connectable: device,
            ),
        }

        with patch.dict(sys.modules, fake_modules):
            spec = importlib.util.spec_from_file_location(
                "ch592_ota.remote_wake", REMOTE_WAKE_PATH
            )
            remote_wake = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(remote_wake)

            hass = object()
            async with remote_wake.normal_connection(
                hass, "50:F8:AD:86:4A:A2"
            ) as connected_client:
                self.assertIs(connected_client, client)

        self.assertEqual(cache_discards, [(hass, "50:F8:AD:86:4A:A2")])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0][1], device)
        self.assertEqual(calls[0][0][2], "50:F8:AD:86:4A:A2")
        self.assertEqual(calls[0][1]["max_attempts"], 4)
        self.assertFalse(calls[0][1]["use_services_cache"])
        self.assertEqual(calls[0][1]["timeout"], 75.0)
        self.assertTrue(callable(calls[0][1]["ble_device_callback"]))
        self.assertFalse(client.is_connected)


if __name__ == "__main__":
    unittest.main()
