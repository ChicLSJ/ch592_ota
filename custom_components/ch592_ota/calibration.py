"""User-driven FEE5 calibration and read-only FEE4 diagnostics."""

import asyncio
import logging
import struct
from datetime import datetime, timezone
from typing import NamedTuple

_LOGGER = logging.getLogger(__name__)
BASE = "-0000-1000-8000-00805f9b34fb"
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


def characteristic(client, short):
    for service in client.services:
        if service.uuid.lower() == "0000fee2" + BASE:
            for char in service.characteristics:
                if char.uuid.lower() == short + BASE:
                    return char
    raise ValueError("固件不支持此功能，请升级并确认设备处于普通模式")


async def read(client, char):
    raw = await client.read_gatt_char(char)
    if len(raw) != 14:
        raise ValueError("固件不支持新版校准，请升级固件")
    return Reading(*struct.unpack("<BB6H", raw))


async def write(client, char, command):
    await client.write_gatt_char(char, bytes([command]), response=True)


class Calibration:
    """One task owns the connection across all four user prompts."""

    def __init__(self, data, notify, connect, create_task):
        self.data = data
        self.notify = notify
        self.connect = connect
        self.create_task = create_task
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
            async with asyncio.timeout(220):
                async with self.connect() as client:
                    if action == "diagnostics":
                        await self.diagnose(client)
                    else:
                        await self.configure(client, action)
        except TimeoutError:
            self.status("操作超时，请重新开始")
        except Exception as err:
            _LOGGER.debug("普通模式操作失败", exc_info=True)
            self.status(f"操作失败：{err}"[:250])

    async def diagnose(self, client):
        async with asyncio.timeout(4):
            raw = await client.read_gatt_char(characteristic(client, "0000fee4"))
        if len(raw) != DIAGNOSTICS.size or raw[0] != 1:
            raise ValueError("不支持的诊断数据格式")
        snapshot = dict(zip(FIELDS, DIAGNOSTICS.unpack(raw), strict=True))
        snapshot.update(pending=bool(snapshot["flags"] & 1), valid=bool(snapshot["flags"] & 2))
        self.status("诊断读取完成", snapshot=snapshot, threshold=snapshot["threshold"],
                    diagnostic_time=datetime.now(timezone.utc).isoformat())

    async def configure(self, client, action):
        char = characteristic(client, "0000fee5")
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
