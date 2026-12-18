"""Normal-mode protocol tests without Home Assistant or a radio."""
import asyncio
from contextlib import asynccontextmanager
import importlib.util
from pathlib import Path
import struct
from types import SimpleNamespace
import unittest

path = Path(__file__).resolve().parents[1] / 'custom_components/ch592_ota/calibration.py'
spec = importlib.util.spec_from_file_location('calibration', path)
cal = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cal)


def packet(stage=0, samples=0, threshold=300):
    return struct.pack('<BB6H', stage, samples, 800, 25, 420, threshold, 120, 920)


class SessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.services = [SimpleNamespace(uuid='0000fee2' + cal.BASE, characteristics=[
            SimpleNamespace(uuid=prefix + cal.BASE) for prefix in ('0000fee4', '0000fee5')])]
        self.writes = []
        self.reads = [packet(), packet(8)]
        self.is_connected = False
        self.data = {}
        self.session = cal.Calibration(self.data, lambda: None, self.connect, asyncio.create_task)

    @asynccontextmanager
    async def connect(self):
        self.is_connected = True
        try:
            yield self
        finally:
            self.is_connected = False

    async def read_gatt_char(self, char):
        result = self.reads.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    async def write_gatt_char(self, char, value, response):
        self.assertTrue(response)
        self.assertEqual(char.uuid, '0000fee5' + cal.BASE)
        command, = value
        self.writes.append(command)

    async def start(self):
        await self.session.press('start')
        await asyncio.sleep(0)
        self.assertFalse(self.is_connected)
        await self.session.press('next')
        await asyncio.sleep(0)

    async def complete(self, stage, actual=420):
        self.reads.extend([packet(i, 10) for i in (1, 2, 3, stage)])
        self.reads.append(packet(threshold=actual))
        await self.start()
        for _ in range(4):
            await self.session.press('next')
            await asyncio.sleep(0)
        await self.session.task
        self.assertFalse(self.is_connected)

    async def test_valid(self):
        await self.complete(5)
        self.assertEqual(self.writes, [16, 1, 2, 3, 4, 165])
        self.assertEqual(self.data['cal_progress'], 100)
        self.assertEqual(self.data['threshold'], 420)
        self.assertEqual(self.data['adc_max'], 920)

    async def test_unstable(self):
        await self.complete(6)
        self.assertEqual(self.writes, [16, 1, 2, 3, 4, 0])

    async def test_early_ambient(self):
        self.reads.append(packet(7, 2))
        await self.start()
        await self.session.press('next')
        await self.session.task
        self.assertEqual(self.writes, [16, 1, 0])
        self.assertEqual(self.data['quality'], '环境光干扰')

    async def test_ambient(self):
        await self.complete(7)
        self.assertEqual(self.writes, [16, 1, 2, 3, 4, 0])

    async def test_failed_verification(self):
        await self.complete(5, 300)
        self.assertIn('验证失败', self.data['cal_status'])
        self.assertLess(self.data['cal_progress'], 100)

    async def test_old_firmware(self):
        self.reads = [bytes(12)]
        await self.start()
        self.assertFalse(self.writes)
        self.assertIn('不支持', self.data['cal_status'])

    async def test_cancel_and_exclusion(self):
        await self.start()
        with self.assertRaises(ValueError):
            await self.session.press('diagnostics')
        await self.session.press('cancel')
        self.assertFalse(self.is_connected)
        self.assertEqual(self.writes, [16, 0])

    async def test_timeout(self):
        self.reads[1] = TimeoutError()
        await self.start()
        self.assertEqual(self.writes, [16, 0])
        self.assertIn('超时', self.data['cal_status'])

    async def test_reset(self):
        self.reads[1] = packet(threshold=500)
        await self.session.press('reset')
        await self.session.task
        self.assertEqual(self.writes, [80])
        self.assertEqual(self.data['threshold'], 500)

    async def test_busy_reset(self):
        self.reads = [packet(8)]
        await self.session.press('reset')
        await self.session.task
        self.assertFalse(self.writes)

    async def test_diagnostics(self):
        self.reads = [struct.pack('<4B5I6HI', *range(1, 17))]
        await self.session.press('diagnostics')
        await self.session.task
        self.assertTrue(self.data['snapshot']['valid'])
        self.assertEqual(self.data['threshold'], 15)
        self.assertFalse(self.writes)
