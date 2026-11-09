"""Feed of the Run Logger station of this computer (protocol 1, see ``runlog_station.py``).

At ``period_s`` the state snapshot of the core (the same as the recorder, ``build_snapshot``) is copied into the
cache of a :class:`RunLogStation`; the Run Logger of computer B reads that cache over LECO. Only cached values are
used: no hardware I/O, no ``get_actuator_value``, nothing is moved. A failure of the feed or of LECO never reaches
Laser Control: it is logged once and the feed keeps trying.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import TYPE_CHECKING, Dict, Iterable, Optional

from .snapshot import build_snapshot

if TYPE_CHECKING:  # pragma: no cover
    from ..core.coordinator import LaserCore
    from ..runlog_station import RunLogStation

logger = logging.getLogger('pymodaq.lasercontrol.runlog')


class RunLogFeed:
    def __init__(self, core: 'LaserCore', station: 'RunLogStation', period_s: float = 1.0,
                 record_raw: bool = True, drop_prefixes: Iterable[str] = ()):
        self.core = core
        self.station = station
        self.period_s = max(float(period_s), 0.1)
        self.record_raw = bool(record_raw)
        self.drop_prefixes = tuple(drop_prefixes)
        self._next = 0.0
        self._failing = False
        self.errors = 0
        self.feeds = 0
        self.started = False

    # ------------------------------------------------------------------ LECO
    def start(self, background: bool = True):
        """Signs the station in to the coordinator (in a thread: the GUI never waits for LECO)."""
        def run():
            try:
                self.station.start()
                self.started = True
            except Exception as e:
                logger.warning(f'Run Logger station {self.station.name} not started: {e}')
        if background:
            threading.Thread(target=run, name='runlog-start', daemon=True).start()
        else:
            run()

    def stop(self):
        try:
            self.station.stop()
        except Exception as e:  # pragma: no cover
            logger.warning(f'Run Logger station stop: {e}')
        self.started = False

    # ------------------------------------------------------------------ feed
    def units(self) -> Dict[str, str]:
        broker, roles = self.core.broker, self.core.roles
        out = {}
        for role, ar in roles.actuators.items():
            u = ar.units or broker.units(ar.module) or ''
            out[f'act/{role}/pos'] = out[f'act/{role}/cmd'] = u
        for role, sr in roles.signals.items():
            out[f'sig/{role}'] = sr.units or ''
            out[f'sig/{role}/age'] = 's'
        return out

    def feed(self):
        values, _meta = build_snapshot(self.core, self.record_raw)
        units = self.units()
        t = time.time()
        for k, v in values.items():
            if self.drop_prefixes and k.startswith(self.drop_prefixes):
                continue
            self.station.set_scalar(k, v, unit=units.get(k, ''), t=t)
        self.feeds += 1

    def tick(self, now: Optional[float] = None):
        """Called by the scheduler timer of Laser Control; feeds at most once per ``period_s``."""
        try:
            now = self.core.clock.now() if now is None else now
            if now < self._next:
                return
            self._next = now + self.period_s
            self.feed()
            if self._failing:
                logger.info('Run Logger feed working again')
            self._failing = False
        except Exception as e:
            self.errors += 1
            if not self._failing:
                logger.exception(f'Run Logger feed failed (logged once until it works again): {e}')
            self._failing = True
