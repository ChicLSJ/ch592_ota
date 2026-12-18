"""Normal-mode protocol tests without Home Assistant or a radio."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
import struct
from types import SimpleNamespace
import unittest

path = Path(__file__).resolve().parents[1] / 'custom_components/ch592_ota/calibration.py'
spec = importlib.util.spec_from_file_location('calibration', path)
cal = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cal)


class ConnectionFailure(Exception):
    pass


def packet(stage=0, samples=0, threshold=300, *, gap=800, noise=25,
           proposal=420, minimum=120, maximum=920):
    return struct.pack('<BB6H', stage, samples, gap, noise, proposal,
                       threshold, minimum, maximum)


class SessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.services = [SimpleNamespace(uuid='0000fee2' + cal.BASE, characteristics=[
            SimpleNamespace(uuid=prefix + cal.BASE) for prefix in ('0000fee4', '0000fee5')])]
        self.writes = []
        self.frames = []
        self.reads = [packet(), packet(8)]
        self.is_connected = False
        self.data = {}
        self.cache_clears = []
        self.session = cal.Calibration(
            self.data,
            lambda: None,
            self.connect,
            asyncio.create_task,
            clear_cache=self.clear_cache,
            connection_error_types=(ConnectionFailure,),
        )
        async def no_wait(_duration):
            return None

        self.session.sleep = no_wait

    @asynccontextmanager
    async def connect(self):
        self.is_connected = True
        try:
            yield self
        finally:
            self.is_connected = False

    async def clear_cache(self, client):
        self.assertTrue(self.is_connected)
        self.cache_clears.append(client)

    async def read_gatt_char(self, char):
        result = self.reads.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    async def write_gatt_char(self, char, value, response):
        self.assertTrue(response)
        self.assertEqual(char.uuid, '0000fee5' + cal.BASE)
        self.frames.append(bytes(value))
        command = value[0]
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

    async def complete_adaptive(self, stage=5, actual=500):
        self.reads = [
            packet(proposal=cal.ADAPTIVE_CAPABILITIES),
            packet(stage=8),
            *(packet(stage=1, samples=samples) for samples in range(21)),
            *(packet(stage=2, samples=samples) for samples in range(20)),
            packet(stage=stage, samples=20, gap=1286, noise=357,
                   proposal=500, minimum=8, maximum=1655),
            packet(threshold=actual),
        ]
        await self.session.press('start')
        await asyncio.sleep(0)
        await self.session.press('next')
        for _ in range(20):
            if self.session.waiting:
                break
            await asyncio.sleep(0)
        self.assertTrue(self.session.waiting)
        await self.session.press('next')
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

    async def test_adaptive_sample_saves_with_large_noise(self):
        self.data['threshold_target'] = 357
        await self.complete_adaptive()
        self.assertEqual(self.writes, [16, 17, 2, 165])
        self.assertEqual(self.data['threshold'], 500)
        self.assertEqual(self.data['threshold_target'], 357)
        self.assertEqual(self.data['threshold_result'],
                         '自动校准完成，阈值 500 已保存并回读确认')
        self.assertEqual(self.data['cal_progress'], 100)
        self.assertEqual(self.data['noise'], 357)

    async def test_manual_threshold_uses_ordinary_mode_and_verifies(self):
        self.reads = [
            packet(proposal=cal.ADAPTIVE_CAPABILITIES),
            packet(threshold=357),
        ]
        self.data['threshold_target'] = 357
        self.session.start_threshold_write(357)
        await self.session.task

        self.assertEqual(self.frames, [struct.pack('<BHBB', 0x51, 357, 0xA5, 0x5A)])
        self.assertEqual(self.data['threshold'], 357)
        self.assertEqual(self.data['threshold_target'], 357)
        self.assertEqual(self.data['write_phase'], 'done')
        self.assertIn('已保存并回读确认', self.data['threshold_result'])

    async def test_manual_threshold_readback_mismatch_fails(self):
        self.reads = [
            packet(proposal=cal.ADAPTIVE_CAPABILITIES),
            packet(threshold=500),
        ]
        self.session.start_threshold_write(357)
        await self.session.task

        self.assertEqual(self.data['threshold'], 500)
        self.assertEqual(self.data['write_phase'], 'failed')
        self.assertIn('回读验证失败', self.data['threshold_result'])

    async def test_manual_threshold_rejects_legacy_protocol(self):
        self.reads = [packet()]
        self.session.start_threshold_write(357)
        await self.session.task

        self.assertFalse(self.writes)
        self.assertEqual(self.data['write_phase'], 'failed')
        self.assertIn('不支持普通模式手动写阈值', self.data['threshold_result'])

    async def test_adaptive_overlap_keeps_device_threshold(self):
        await self.complete_adaptive(stage=6)
        self.assertEqual(self.writes, [16, 17, 2, 0])
        self.assertEqual(self.data['threshold'], 300)
        self.assertEqual(self.data['quality'], '信号仍重叠')
        self.assertLess(self.data['cal_progress'], 100)

    async def test_adaptive_readback_mismatch_is_not_success(self):
        await self.complete_adaptive(actual=300)
        self.assertIn('回读验证失败', self.data['cal_status'])
        self.assertEqual(self.data['threshold'], 300)
        self.assertNotEqual(self.data['cal_progress'], 100)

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
        self.assertIn('协议不兼容', self.data['cal_status'])

    async def test_missing_feature_clears_cache_disconnects_and_rediscovers(self):
        attempts = 0

        @asynccontextmanager
        async def reconnecting():
            nonlocal attempts
            self.assertFalse(self.is_connected)
            attempts += 1
            self.is_connected = True
            client = SimpleNamespace(services=[] if attempts == 1 else self.services)
            client.read_gatt_char = self.read_gatt_char
            try:
                yield client
            finally:
                self.is_connected = False

        self.session.connect = reconnecting
        self.reads = [struct.pack('<4B5I6HI', *range(1, 17))]
        with self.assertLogs(cal._LOGGER, level='INFO') as captured:
            await self.session.press('diagnostics')
            await self.session.task

        self.assertEqual(attempts, 2)
        self.assertEqual(len(self.cache_clears), 1)
        self.assertFalse(self.is_connected)
        self.assertEqual(self.data['cal_status'], '诊断读取完成')
        self.assertIn('0000fee4' + cal.BASE, '\n'.join(captured.output))
        self.assertIn('0000fee5' + cal.BASE, '\n'.join(captured.output))

    async def test_old_firmware_is_distinguished_after_cache_retry(self):
        attempts = 0

        @asynccontextmanager
        async def missing_services():
            nonlocal attempts
            attempts += 1
            self.is_connected = True
            try:
                yield SimpleNamespace(services=[])
            finally:
                self.is_connected = False

        self.session.connect = missing_services
        self.data['firmware_version'] = '1.6.2'
        self.data['last_seen'] = datetime.now(timezone.utc)
        await self.session.press('diagnostics')
        await self.session.task

        self.assertEqual(attempts, 2)
        self.assertEqual(len(self.cache_clears), 1)
        self.assertEqual(self.data['cal_status'], '旧固件不支持校准诊断')
        self.assertIn('旧固件 1.6.2', self.data['cal_error'])

    async def test_missing_service_is_distinguished_from_old_firmware(self):
        self.services = [SimpleNamespace(uuid='0000fee2' + cal.BASE, characteristics=[])]
        self.session.connect = self.connect
        self.reads = []
        await self.session.press('diagnostics')
        await self.session.task

        self.assertEqual(self.data['cal_status'], '蓝牙服务或特征缺失')
        self.assertIn('蓝牙特征缺失', self.data['cal_error'])
        self.assertIn('没有 FEE4', self.data['cal_error'])
        self.assertEqual(len(self.cache_clears), 1)

    async def test_stale_firmware_version_is_not_used_for_classification(self):
        self.services = []
        self.data['firmware_version'] = '1.6.2'
        self.data['last_seen'] = datetime.now(timezone.utc) - timedelta(minutes=4)
        self.session.connect = self.connect
        await self.session.press('diagnostics')
        await self.session.task

        self.assertEqual(self.data['cal_status'], '蓝牙服务或特征缺失')
        self.assertIn('蓝牙服务缺失', self.data['cal_error'])
        self.assertIn('当前广播版本 未知', self.data['cal_error'])

    async def test_bluetooth_connection_failure_has_own_status(self):
        @asynccontextmanager
        async def failed_connection():
            raise ConnectionFailure('代理未连接')
            yield self

        self.session.connect = failed_connection
        await self.session.press('diagnostics')
        await self.session.task
        self.assertIn('蓝牙连接失败', self.data['cal_status'])
        self.assertIn('代理未连接', self.data['cal_error'])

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

    async def test_diagnostics_protocol_incompatibility(self):
        self.reads = [bytes(39)]
        await self.session.press('diagnostics')
        await self.session.task
        self.assertIn('协议不兼容', self.data['cal_status'])
