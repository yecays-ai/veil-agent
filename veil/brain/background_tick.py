"""Shared stop-aware scheduler for optional memory maintenance."""
import logging
import threading

logger = logging.getLogger(__name__)


class PeriodicBackgroundTick:
    def __init__(self, name, interval_seconds, callback):
        self.name = name
        self.interval_seconds = interval_seconds
        self.callback = callback
        self._stop = threading.Event()
        self._thread = None

    def exited(self):
        return self._thread is not None and not self._thread.is_alive()

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name=self.name, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1)

    def _run(self):
        while not self._stop.wait(self.interval_seconds):
            try:
                self.callback(self._stop.is_set)
            except Exception:
                logger.exception('%s background tick failed', self.name)
