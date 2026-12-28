"""Optional Wi-Fi lock sampling for the paired iPhone, owned by the mobile gateway."""
import asyncio
from contextlib import asynccontextmanager, suppress
from datetime import date

from veil.life.life_metrics import paused
from veil.phone_activity import (
    PairingError,
    activity,
    maintain,
    record_wifi_lock,
    wifi_target,
)

POLL_SECONDS = 2
RETRY_SECONDS = 15


async def connect(*, host=None, target=None):
    from pymobiledevice3.lockdown import create_using_mobdev2

    async with asyncio.timeout(15):
        return await create_using_mobdev2(hostname=host, udid=target, timeout=5)


async def read_lock(phone):
    async with asyncio.timeout(6):
        locked = await phone.get_value(key='PasswordProtected')
    if type(locked) is not bool:
        raise ValueError('No lock state')
    return locked


class IPhoneLock:
    def __init__(self, directory, device):
        self.directory, self.device = directory, device
        self.task = None
        self.status = '已关闭'
        self.control = asyncio.Lock()

    async def _expire(self):
        checked = None
        while True:
            if checked != date.today():
                try:
                    await asyncio.to_thread(maintain, self.directory)
                    checked = date.today()
                except (ValueError, OSError):
                    self.status = '足迹日结失败，已保留原记录'
            await asyncio.sleep(60)

    @asynccontextmanager
    async def lifespan(self, _app):
        if target := await asyncio.to_thread(wifi_target, self.directory):
            self.start(target)
        expiry = asyncio.create_task(self._expire())
        try:
            yield
        finally:
            expiry.cancel()
            with suppress(asyncio.CancelledError):
                await expiry
            await self.stop()

    async def stop(self):
        if self.task:
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task
            self.task = None
        self.status = '已关闭'

    def start(self, target):
        self.status = '正在连接'
        self.task = asyncio.create_task(self.watch(target))

    async def configure(self, action, host, body):
        async with self.control:
            target = None
            if action == 'wifi_on':
                if await asyncio.to_thread(paused, self.directory):
                    raise PairingError('手机采集已暂停')
                # Bind only the iPhone making this authenticated settings request.
                try:
                    async with await connect(host=host) as phone:
                        if not phone.paired or not phone.udid:
                            raise PairingError('这部 iPhone 尚未信任电脑。')
                        await read_lock(phone)
                        target = phone.udid
                except ImportError as exc:
                    raise PairingError('电脑未安装无线连接组件。') from exc
                except PairingError:
                    raise
                except Exception as exc:
                    raise PairingError('请确认这部 iPhone 已信任电脑并连接同一 Wi-Fi。') from exc
            result = await asyncio.to_thread(activity, self.directory, action, device=self.device, target=target, body=body)
            await self.stop()
            if target := await asyncio.to_thread(wifi_target, self.directory):
                self.start(target)
            return result

    async def watch(self, target):
        while True:
            try:
                async with await connect(target=target) as phone:
                    if not phone.paired or phone.udid != target:
                        raise ValueError('Different phone')
                    previous = None
                    while True:
                        locked = await read_lock(phone)
                        if locked is not previous:
                            await asyncio.to_thread(record_wifi_lock, self.directory, target, locked,
                                                    baseline=previous is None)
                            previous = locked
                        self.status = '已连接 · 已锁定' if locked else '已连接 · 未锁定'
                        await asyncio.sleep(POLL_SECONDS)
            except PairingError:
                self.status = '已关闭'
                return
            except ImportError:
                self.status = '电脑未安装无线连接组件'
                return
            except Exception:
                # A network loss is not a lock event. Start a fresh baseline on reconnect.
                self.status = '连接中断，正在重试'
            await asyncio.sleep(RETRY_SECONDS)
