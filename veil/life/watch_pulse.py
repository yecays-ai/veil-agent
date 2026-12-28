"""One-shot readings from a selected Huawei band's standard Bluetooth Heart Rate Service."""

import asyncio
import threading
from datetime import datetime

from veil.core.facts import stable_hash

SERVICE = '0000180d-0000-1000-8000-00805f9b34fb'
MEASUREMENT = '00002a37-0000-1000-8000-00805f9b34fb'
_radio = threading.Lock()


def _bpm(packet):
    if not packet:
        return None
    flags = packet[0]
    if flags & 4 and not flags & 2:  # Contact detection supported, but not on skin.
        return None
    size = 2 if flags & 1 else 1
    if len(packet) > size:
        bpm = int.from_bytes(packet[1 : 1 + size], 'little')
        return bpm if 0 < bpm <= 1000 else None


async def _read(target, check):
    from bleak import BleakClient, BleakScanner

    async with asyncio.timeout(15):
        found = await BleakScanner.discover(timeout=5, return_adv=True, service_uuids=[SERVICE])
        bands = {}
        for device, ad in found.values():
            name = ad.local_name or device.name or ''
            if 'HUAWEI' in name.upper() and 'BAND' in name.upper():
                bands[stable_hash(device.address)] = (device, name)
        if not target:
            if len(bands) > 1:
                raise ValueError('发现多个手环，请只开启要绑定的那一个心率广播。')
            if bands:
                key, (_, name) = next(iter(bands.items()))
                return dict(target=key, name=name)
        if target not in bands:
            raise ValueError('未收到手环的心率广播。手环可能没开广播或离电脑太远，本次没有实时读数。')

        device, _ = bands[target]
        reading = asyncio.get_running_loop().create_future()

        def received(_, packet):
            if not reading.done() and (bpm := _bpm(packet)):
                reading.set_result(dict(bpm=bpm, received_at=datetime.now().astimezone().isoformat(timespec='seconds')))

        def disconnected(_):
            if not reading.done():
                reading.set_result(None)

        check()
        async with BleakClient(device, pair=False, services=[SERVICE], disconnected_callback=disconnected) as client:
            check()
            await client.start_notify(MEASUREMENT, received)
            sample = await reading
            if sample is None:
                raise ValueError('手环已断开，未收到本次实时心率。')
            return sample


def read(target=None, check=None):
    try:
        from bleak.exc import BleakError
    except ImportError as exc:
        raise ValueError('电脑未安装蓝牙心率组件，无法读取实时心率。') from exc
    if not _radio.acquire(blocking=False):
        raise ValueError('电脑正在读取手环，本次没有新读数。')
    try:
        return asyncio.run(_read(target, check))
    except (BleakError, OSError, ImportError) as exc:
        raise ValueError('本次没有收到实时心率。可能是蓝牙连接中断、广播关闭或手环没有贴合。') from exc
    finally:
        _radio.release()
