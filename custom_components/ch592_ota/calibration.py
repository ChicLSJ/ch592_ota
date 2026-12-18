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
# The idle FEE5 reply uses the otherwise empty proposal field for capabilities.
ADAPTIVE_CAPABILITIES = 0xCA03
ADAPTIVE_SAMPLES = 20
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


async def read(client, char, *, sample_limit=20):
    raw = await client.read_gatt_char(char)
    if len(raw) != 14:
        raise ProtocolIncompatibleError(
            f"FEE5 校准协议长度不兼容：应为 14 字节，实际为 {len(raw)} 字节"
        )
    result = Reading(*struct.unpack("<BB6H", raw))
    if result.stage not in range(9) or result.samples > sample_limit:
        raise ProtocolIncompatibleError(
            f"FEE5 校准协议字段不兼容：阶段 {result.stage}，样本数 {result.samples}"
        )
    return result


async def write(client, char, command):
    await client.write_gatt_char(char, bytes([command]), response=True)


class Calibration:
    """One task owns the connection until the result is verified or cancelled."""

    def __init__(
        self,
        data,
        notify,
        connect,
        create_task,
        *,
        clear_cache=None,
        connection_error_types=(),
        write_finished=None,
    ):
        self.data = data
        self.notify = notify
        self.connect = connect
        self.create_task = create_task
        self.clear_cache = clear_cache
        self.connection_error_types = connection_error_types
        self.write_finished = write_finished
        self.task = None
        self.saving = False
        self.manual_threshold_write = False
        self.sleep = asyncio.sleep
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
                if self.task is task and task.cancelled():
                    if self.saving:
                        self.status("保存结果待核实，请读取诊断", threshold=None, cal_progress=0)
                        self.finish_manual_threshold(
                            "保存结果待核实，请读取诊断", False
                        )
                    else:
                        self.status("已取消", cal_progress=0)
                        self.finish_manual_threshold("已取消手动阈值写入", False)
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
        self.saving = False
        self.manual_threshold_write = False
        self.data["cal_error"] = None
        self.task = self.create_task(self.run(action))
        self.task.add_done_callback(self._finished)
        self.notify()

    def start_threshold_write(self, value):
        if self.busy:
            raise ValueError("操作进行中，请先取消或等待完成")
        self.saving = False
        self.manual_threshold_write = True
        self.data["cal_error"] = None
        self.data["threshold_result"] = f"等待普通蓝牙窗口写入阈值 {value}"
        self.data.update(
            write_phase="writing",
            write_message=f"等待普通蓝牙窗口写入阈值 {value}",
            write_progress=0,
        )
        self.task = self.create_task(self.run("manual_threshold", value))
        self.task.add_done_callback(self._finished)
        self.notify()

    def _finished(self, task):
        if self.task is task:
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

    async def run(self, action, threshold_value=None):
        try:
            self.data.update(cal_progress=0)
            if action == "start":
                await self.prompt("校准会暂停计量。仅限无用气独立台架，30 秒内点下一步确认，等待暂停后再放卡",
                                  asyncio.get_running_loop().time() + 30)
            if action == "start":
                self.status("等待普通广播窗口，请勿进入 OTA 模式")
            elif action == "manual_threshold":
                self.status(f"等待普通蓝牙窗口写入阈值 {threshold_value}")
            else:
                self.status("等待普通广播窗口读取设备")
            # A stale table can require a second wait for the minute-spaced
            # normal advertisement before the user-driven four-step sequence.
            async with asyncio.timeout(330):
                await self._run_connected(action, threshold_value)
        except TimeoutError:
            self.fail(action, "操作超时，请重新开始", "操作超时")
        except self.connection_error_types as err:
            self.fail(action, "蓝牙连接失败", str(err), cal_error=str(err)[:250])
        except OldFirmwareError as err:
            self.fail(action, "旧固件不支持校准诊断", str(err), cal_error=str(err)[:250])
        except BluetoothServiceMissingError as err:
            self.fail(action, "蓝牙服务或特征缺失", str(err), cal_error=str(err)[:250])
        except ProtocolIncompatibleError as err:
            self.fail(action, "协议不兼容", str(err), cal_error=str(err)[:250])
        except Exception as err:
            _LOGGER.debug("普通模式操作失败", exc_info=True)
            self.fail(action, f"操作失败：{err}"[:250], str(err))

        finally:
            if self.saving and not asyncio.current_task().cancelling():
                pending = "保存结果待核实，请读取诊断"
                self.status(pending, threshold=None, threshold_result=pending,
                            cal_progress=0,
                            cal_error=self.data.get("cal_error") or self.data["cal_status"])
                self.finish_manual_threshold(pending, False)

    def fail(self, action, status, detail, **updates):
        if action == "manual_threshold":
            updates.update(
                threshold_result=f"写入失败：{detail}"[:250],
            )
        self.status(status, **updates)
        if action == "manual_threshold":
            self.finish_manual_threshold(f"写入失败：{detail}"[:250], False)

    def finish_manual_threshold(self, message, success):
        if not self.manual_threshold_write:
            return
        self.manual_threshold_write = False
        self.data.update(
            write_phase="done" if success else "failed",
            write_message=message,
            write_progress=100 if success else 0,
        )
        if self.write_finished is not None:
            self.write_finished(message, success)

    async def _run_connected(self, action, threshold_value=None):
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
                    await self.configure(client, action, char, threshold_value)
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

    async def configure(self, client, action, char=None, threshold_value=None):
        char = char or characteristic(client, "0000fee5")
        clock = asyncio.get_running_loop().time
        prepared = False
        try:
            async with asyncio.timeout(4.5):
                initial = await read(client, char)
                if initial.stage != 0 or initial.samples:
                    raise ValueError("设备正在校准，请等待退出")
                self.data["threshold"] = initial.threshold
                adaptive = initial.proposal == ADAPTIVE_CAPABILITIES
                if action == "reset":
                    await self.save(client, char, bytes([0x50]), 500, "恢复默认",
                                    progress=0, update_target=True)
                    return
                if action == "manual_threshold":
                    if not adaptive:
                        raise ProtocolIncompatibleError(
                            "设备不支持普通模式手动写阈值，请使用原阈值写入通道"
                        )
                    frame = struct.pack("<BHBB", 0x51, threshold_value, 0xA5, 0x5A)
                    await self.save(client, char, frame, threshold_value, "手动阈值")
                    return
                prepared = True
                deadline = clock() + 28
                await write(client, char, 0x10)
            async with asyncio.timeout(3):
                if (await read(client, char)).stage != 8:
                    raise ValueError("设备未进入校准准备状态")
            self.data.update(quality=None, gap=None, noise=None, adc_min=None, adc_max=None)
            if adaptive:
                result = await self.adaptive_samples(client, char)
            else:
                result = await self.legacy_samples(client, char, deadline)
            self.record_samples(result)
            if result.stage != 5:
                reason = (
                    "环境光干扰" if result.stage == 7 and not adaptive
                    else "环境光持续变化" if result.stage == 7
                    else "黑白信号难以区分"
                )
                self.status(f"{reason}，请固定距离和光照后重试", cal_progress=0)
                return
            if not 20 <= result.proposal <= 500:
                raise ProtocolIncompatibleError("设备建议阈值超出自动校准范围")
            async with asyncio.timeout(4):
                await self.save(client, char, bytes([0xA5]), result.proposal, "自动校准")
            prepared = False
        finally:
            if prepared and client.is_connected:
                try:
                    async with asyncio.timeout(2):
                        await write(client, char, 0)
                except Exception:
                    _LOGGER.warning("取消校准失败，等待设备自动退出", exc_info=True)

    async def save(self, client, char, frame, expected, label, *, progress=100,
                   update_target=False):
        self.status(f"{label}，正在保存并回读阈值 {expected}", cal_progress=95)
        self.saving = True
        await client.write_gatt_char(char, frame, response=True)
        await self.verify(client, char, expected)
        self.saving = False
        result = f"{label}完成，阈值 {expected} 已保存并回读确认"
        self.data.update(
            threshold_pending=None,
            threshold_result=result,
        )
        if update_target:
            self.data["threshold_target"] = expected
        if label == "手动阈值":
            self.finish_manual_threshold(result, True)
        self.status(result, cal_progress=progress)

    def record_samples(self, result):
        quality = {
            5: "合格",
            6: "信号仍重叠" if result.samples > 10 else "不稳定",
            7: "环境光持续变化" if result.samples > 10 else "环境光干扰",
        }[result.stage]
        self.data.update(gap=result.gap, noise=result.noise, adc_min=result.minimum,
                         adc_max=result.maximum, quality=quality,
                         cal_proposal=result.proposal)
        _LOGGER.info("校准阶段 %s，差值 %s，噪声 %s，ADC %s 至 %s，建议阈值 %s",
                     result.stage, result.gap, result.noise, result.minimum,
                     result.maximum, result.proposal)

    async def adaptive_samples(self, client, char):
        # Give the operator time to place the first card after counting stops.
        self.status("计量已暂停，请在 5 秒内对准黑色并保持，等提示再换白色")
        await self.sleep(5)
        for step, command, instruction in (
            (1, 0x11, "请保持黑色卡面，正在自动采样"),
            (2, 0x02, "黑色采样完成，请换成白色卡面并保持，再点下一步"),
        ):
            if step == 2:
                await self.prompt(instruction, asyncio.get_running_loop().time() + 60)
            self.status(instruction, cal_progress=(step - 1) * 45)
            async with asyncio.timeout(27):
                await write(client, char, command)
                while True:
                    sample = await read(client, char, sample_limit=ADAPTIVE_SAMPLES)
                    if sample.stage in (6, 7):
                        return sample
                    if step == 2 and sample.stage == 5 and sample.samples == ADAPTIVE_SAMPLES:
                        return sample
                    if sample.stage != step:
                        raise ProtocolIncompatibleError("自适应校准阶段异常")
                    if step == 1 and sample.samples == ADAPTIVE_SAMPLES:
                        break
                    progress = (step - 1) * 45 + sample.samples * 45 // ADAPTIVE_SAMPLES
                    self.status(instruction, cal_progress=progress)
                    await self.sleep(0.35)

    async def legacy_samples(self, client, char, deadline):
        result = None
        for step, color in enumerate("黑白黑白", 1):
            await self.prompt(
                f"计量已暂停：{step}/4 对准{color}色，固定后点下一步",
                deadline,
            )
            deadline = asyncio.get_running_loop().time() + 28
            async with asyncio.timeout(9):
                await write(client, char, step)
                result = await self.collect(client, char, step, color)
        return result

    async def collect(self, client, char, step, color):
        while True:
            result = await read(client, char, sample_limit=10)
            if result.stage == 7:
                self.record_samples(result)
                raise ValueError("环境光突变，未写入阈值，请稳定光照后重试")
            final = step == 4 and result.stage in (5, 6)
            if (result.stage != step and not final) or result.samples > 10:
                raise ValueError("设备校准阶段异常")
            progress = ((step - 1) * 10 + result.samples) * 100 // 40
            self.status(f"{step}/4 {color}色采样 {result.samples}/10，请保持不动",
                        cal_progress=min(progress, 99))
            if result.samples == 10 and (step < 4 or final):
                return result
            await self.sleep(0.35)

    async def verify(self, client, char, expected):
        actual = await read(client, char)
        if actual.stage != 0 or actual.samples:
            raise ProtocolIncompatibleError("设备未退出校准，无法确认保存结果")
        self.data["threshold"] = actual.threshold
        if actual.threshold != expected:
            self.saving = False
            raise ValueError(f"阈值回读验证失败，预期 {expected}，实际 {actual.threshold}")
