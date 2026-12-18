"""User-driven FEE5 calibration and read-only FEE4 diagnostics."""

import asyncio
import logging
import re
import struct
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

_LOGGER = logging.getLogger(__name__)
BASE = "-0000-1000-8000-00805f9b34fb"
SERVICE_UUID = "0000fee2" + BASE
MINIMUM_FIRMWARE = (1, 6, 3)
DIAGNOSTICS = struct.Struct("<4B5I6HI")
FIELDS = ("version reset flags battery uptime_seconds pulses guards saves failures "
          "low high current_adc min_mv current_mv threshold gas_milli").split()


class Reading(NamedTuple):
    stage: int
    samples: int
    gap: int
    noise: int
    proposal: int
    threshold: int
    minimum: int
    maximum: int


class MissingCharacteristicError(ValueError):
    """A required calibration characteristic was absent from the GATT table."""

    def __init__(self, short_uuid, service_present):
        self.short_uuid = short_uuid[-4:].upper()
        self.service_present = service_present
        super().__init__(f"FEE2/{self.short_uuid}")


class OldFirmwareError(ValueError):
    """The advertised firmware predates the calibration GATT protocol."""


class BluetoothServiceMissingError(ValueError):
    """The required FEE2 service or characteristic remained absent after retry."""


class ProtocolIncompatibleError(ValueError):
    """A known characteristic returned data from an unsupported protocol."""


def log_discovered_services(client, attempt):
    """Log every service and characteristic seen on an explicit connection."""
    services = []
    for service in client.services or ():
        characteristics = []
        for char in service.characteristics or ():
            properties = ",".join(getattr(char, "properties", ()) or ())
            characteristic_info = (
                f"{char.uuid}[handle={getattr(char, 'handle', '?')},"
                f"properties={properties}]"
            )
            characteristics.append(characteristic_info)
        services.append(f"{service.uuid}: {', '.join(characteristics)}")
    _LOGGER.info(
        "校准 GATT 服务发现（连接尝试 %s）：%s",
        attempt,
        " | ".join(services) if services else "未发现服务",
    )


def characteristic(client, short):
    service_present = False
    for service in client.services or ():
        if service.uuid.lower() == SERVICE_UUID:
            service_present = True
            for char in service.characteristics or ():
                if char.uuid.lower() == short + BASE:
                    return char
    raise MissingCharacteristicError(short[4:], service_present)


def _firmware_is_older(version):
    if not version:
        return False
    match = re.search(r"(?<!\d)(\d+)\.(\d+)\.(\d+)", str(version))
    if match is None:
        return False
    parsed = tuple(int(part) for part in match.groups())
    return parsed < MINIMUM_FIRMWARE


def _recent_firmware_version(data):
    version = data.get("firmware_version")
    observed_at = data.get("last_seen")
    if not version or not isinstance(observed_at, datetime):
        return None
    if datetime.now(timezone.utc) - observed_at > timedelta(minutes=3):
        return None
    return version


def _missing_characteristic_message(error, version):
    characteristic_uuid = error.short_uuid
    if _firmware_is_older(version):
        return OldFirmwareError(
            f"旧固件 {version} 不支持 FEE2/{characteristic_uuid}，"
            "请升级到 1.6.3 或更新版本"
        )
    if error.service_present:
        return BluetoothServiceMissingError(
            f"蓝牙特征缺失：已尝试清缓存、断开重连并重新发现，"
            f"但 FEE2 下没有 {characteristic_uuid}。"
            f"当前广播版本 {version or '未知'}，请确认设备处于普通模式；"
            "日志中已记录实际发现的特征"
        )
    return BluetoothServiceMissingError(
        "蓝牙服务缺失：已尝试清缓存、断开重连并重新发现，仍未发现 FEE2。"
        f"当前广播版本 {version or '未知'}，请确认设备处于普通模式；"
        "日志中已记录实际发现的服务和特征"
    )


async def read(client, char):
    raw = await client.read_gatt_char(char)
    if len(raw) != 14:
        raise ProtocolIncompatibleError(
            f"FEE5 校准协议长度不兼容：应为 14 字节，实际为 {len(raw)} 字节"
        )
    result = Reading(*struct.unpack("<BB6H", raw))
    if result.stage not in range(9) or result.samples > 10:
        raise ProtocolIncompatibleError(
            f"FEE5 校准协议字段不兼容：阶段 {result.stage}，样本数 {result.samples}"
        )
    return result


async def write(client, char, command):
    await client.write_gatt_char(char, bytes([command]), response=True)


class Calibration:
    """One task owns the connection across all four user prompts."""

    def __init__(
        self,
        data,
        notify,
        connect,
        create_task,
        *,
        clear_cache=None,
        connection_error_types=(),
    ):
        self.data = data
        self.notify = notify
        self.connect = connect
        self.create_task = create_task
        self.clear_cache = clear_cache
        self.connection_error_types = connection_error_types
        self.task = None
        self.waiting = False
        self.advance = asyncio.Event()
        self.data.update(cal_status="空闲", cal_progress=0)

    @property
    def busy(self):
        return self.task is not None and not self.task.done()

    def status(self, text, **updates):
        self.data.update(cal_status=text, **updates)
        self.notify()

    async def press(self, action):
        if action == "cancel":
            if self.busy:
                task = self.task
                if not task.cancelling():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                if self.task is task:
                    self.status("已取消")
            return
        if action == "next":
            if not self.waiting:
                raise ValueError("请等待下一步提示")
            self.waiting = False
            self.advance.set()
            self.notify()
            return
        if self.busy or action not in ("start", "reset", "diagnostics"):
            raise ValueError("操作进行中，请先取消或等待完成")
        self.data["cal_error"] = None
        self.task = self.create_task(self.run(action))
        self.task.add_done_callback(lambda _: self.notify())
        self.notify()

    async def prompt(self, message, deadline):
        self.advance.clear()
        self.waiting = True
        self.status(message)
        try:
            async with asyncio.timeout_at(deadline):
                await self.advance.wait()
        finally:
            self.waiting = False

    async def run(self, action):
        try:
            if action == "start":
                self.data.update(cal_progress=0)
                await self.prompt("校准会暂停计量，请停止用气。30秒内按下一步确认开始",
                                  asyncio.get_running_loop().time() + 30)
            self.status("等待普通广播窗口，请勿进入 OTA 模式")
            # A stale table can require a second wait for the minute-spaced
            # normal advertisement before the user-driven four-step sequence.
            async with asyncio.timeout(330):
                await self._run_connected(action)
        except self.connection_error_types as err:
            self.status("蓝牙连接失败", cal_error=str(err)[:250])
        except OldFirmwareError as err:
            self.status("旧固件不支持校准诊断", cal_error=str(err)[:250])
        except BluetoothServiceMissingError as err:
            self.status("蓝牙服务或特征缺失", cal_error=str(err)[:250])
        except ProtocolIncompatibleError as err:
            self.status("协议不兼容", cal_error=str(err)[:250])
        except TimeoutError:
            self.status("操作超时，请重新开始")
        except Exception as err:
            _LOGGER.debug("普通模式操作失败", exc_info=True)
            self.status(f"操作失败：{err}"[:250])

    async def _run_connected(self, action):
        required_uuid = "0000fee4" if action == "diagnostics" else "0000fee5"
        for attempt in (1, 2):
            async with self.connect() as client:
                log_discovered_services(client, attempt)
                try:
                    char = characteristic(client, required_uuid)
                except MissingCharacteristicError as err:
                    if attempt == 1:
                        self.status("未发现校准特征，正在清理蓝牙服务缓存并重新连接")
                        if self.clear_cache is not None:
                            await self.clear_cache(client)
                        continue
                    raise _missing_characteristic_message(
                        err, _recent_firmware_version(self.data)
                    ) from err

                if action == "diagnostics":
                    await self.diagnose(client, char)
                else:
                    await self.configure(client, action, char)
                return

    async def diagnose(self, client, char=None):
        char = char or characteristic(client, "0000fee4")
        async with asyncio.timeout(4):
            raw = await client.read_gatt_char(char)
        if len(raw) != DIAGNOSTICS.size or raw[0] != 1:
            raise ProtocolIncompatibleError(
                f"FEE4 诊断协议不兼容：应为格式 1、{DIAGNOSTICS.size} 字节，"
                f"实际格式 {raw[0] if raw else '空'}、{len(raw)} 字节"
            )
        snapshot = dict(zip(FIELDS, DIAGNOSTICS.unpack(raw), strict=True))
        snapshot.update(pending=bool(snapshot["flags"] & 1), valid=bool(snapshot["flags"] & 2))
        self.status("诊断读取完成", snapshot=snapshot, threshold=snapshot["threshold"],
                    diagnostic_time=datetime.now(timezone.utc).isoformat(), cal_error=None)

    async def configure(self, client, action, char=None):
        char = char or characteristic(client, "0000fee5")
        clock = asyncio.get_running_loop().time
        prepared = False
        try:
            async with asyncio.timeout(4.5):
                initial = await read(client, char)
                self.data["threshold"] = initial.threshold
                if initial.stage != 0:
                    raise ValueError("设备正在校准，请等待退出")
                if action == "reset":
                    await write(client, char, 0x50)
                    await self.verify(client, char, 500)
                    self.status("已恢复默认阈值 500", cal_progress=0)
                    return
                prepared = True
                deadline = clock() + 28
                await write(client, char, 0x10)
            async with asyncio.timeout(3):
                if (await read(client, char)).stage != 8:
                    raise ValueError("设备未进入校准准备状态")
            self.data.update(quality=None, gap=None, noise=None, adc_min=None, adc_max=None)
            for step, color in enumerate("黑白黑白", 1):
                await self.prompt(f"计量已暂停：{step}/4 对准{color}色，立即按下一步", deadline)
                deadline = clock() + 28
                async with asyncio.timeout(9):
                    await write(client, char, step)
                    result = await self.collect(client, char, step, color)
            self.data.update(gap=result.gap, noise=result.noise, adc_min=result.minimum,
                             adc_max=result.maximum, quality={5: "合格", 6: "不稳定", 7: "环境光干扰"}[result.stage])
            if result.stage != 5:
                raise ValueError(f"信号{self.data['quality']}，未写入阈值")
            async with asyncio.timeout(4):
                await write(client, char, 0xA5)
                await self.verify(client, char, result.proposal)
            prepared = False
            self.status(f"校准完成，阈值 {result.proposal}", cal_progress=100)
        finally:
            if prepared and client.is_connected:
                try:
                    async with asyncio.timeout(2):
                        await write(client, char, 0)
                except Exception:
                    _LOGGER.warning("取消校准失败，等待设备自动退出", exc_info=True)

    async def collect(self, client, char, step, color):
        while True:
            result = await read(client, char)
            if result.stage == 7:
                self.data["quality"] = "环境光干扰"
                raise ValueError("环境光突变，未写入阈值，请稳定光照后重试")
            final = step == 4 and result.stage in (5, 6)
            if (result.stage != step and not final) or result.samples > 10:
                raise ValueError("设备校准阶段异常")
            progress = ((step - 1) * 10 + result.samples) * 100 // 40
            self.status(f"{step}/4 {color}色采样 {result.samples}/10，请保持不动",
                        cal_progress=min(progress, 99))
            if result.samples == 10 and (step < 4 or final):
                return result
            await asyncio.sleep(0.35)

    async def verify(self, client, char, expected):
        actual = await read(client, char)
        self.data["threshold"] = actual.threshold
        if actual.stage != 0 or actual.threshold != expected:
            raise ValueError("阈值回读验证失败")
