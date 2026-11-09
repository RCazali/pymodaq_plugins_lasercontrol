"""Station side of the Run Logger (protocol 1): one copy of this file on each computer (A, B, C, D).

The station keeps a thread-safe cache of its latest values and answers the Run Logger of computer B over LECO
(coordinator of A, 192.168.0.100:12300). It only *reads* the cache: nothing here moves a motor or touches an
instrument.

RPC methods (all return JSON; missing values are None, never 0):
    runlog_info()            {'station', 'protocol', 't_wall', 'scalars': {name: unit}, 'traces': {name: {...}}}
    runlog_scalars()         {'t_wall', 'values': {name: [value, t_measured]}}
    runlog_trace(name)       {'name', 'seq', 't', 'x', 'y', 'x_unit', 'y_unit', 'meta'} or None (latest trace)
    runlog_request_trace(name) -> bool (True if the station can acquire on demand)
    runlog_ping()            t_wall
"""
from __future__ import annotations

import logging
import math
import threading
import time
from typing import Any, Callable, Dict, Optional

PROTOCOL = 1
HOST, PORT = '192.168.0.100', 12300
log = logging.getLogger('runlog_station')


def _num(v) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


class RunLogStation:
    def __init__(self, station: str, host: str = HOST, port: int = PORT, name: Optional[str] = None):
        self.station = station
        self.name = name or f'RunLog_{station}'
        self.host, self.port = host, port
        self._lock = threading.Lock()
        self._scalars: Dict[str, list] = {}          # name -> [value, t_measured]
        self._units: Dict[str, str] = {}
        self._traces: Dict[str, dict] = {}
        self._seq: Dict[str, int] = {}
        self.on_trace_request: Optional[Callable[[str], Any]] = None
        self.listener = None
        self._keep = []                              # Qt connections (helpers)

    def set_scalar(self, name: str, value, unit: str = '', t: Optional[float] = None):
        with self._lock:
            self._scalars[name] = [_num(value), time.time() if t is None else float(t)]
            if unit or name not in self._units:
                self._units[name] = unit

    def set_scalars(self, values: Dict[str, Any], t: Optional[float] = None):
        t = time.time() if t is None else float(t)
        for k, v in values.items():
            self.set_scalar(k, v, t=t)

    def set_trace(self, name: str, x, y, x_unit: str = '', y_unit: str = '', meta: Optional[dict] = None,
                  t: Optional[float] = None):
        xs = [_num(v) for v in x] if x is not None else None
        ys = [_num(v) for v in y]
        with self._lock:
            self._seq[name] = self._seq.get(name, 0) + 1
            self._traces[name] = dict(name=name, seq=self._seq[name], t=time.time() if t is None else float(t),
                                      x=xs, y=ys, x_unit=x_unit, y_unit=y_unit, meta=dict(meta or {}))

    def runlog_ping(self) -> float:
        return time.time()

    def runlog_info(self) -> dict:
        with self._lock:
            traces = {k: dict(x_unit=v['x_unit'], y_unit=v['y_unit'], n=len(v['y']), seq=v['seq'])
                      for k, v in self._traces.items()}
            return dict(station=self.station, protocol=PROTOCOL, t_wall=time.time(), scalars=dict(self._units),
                        traces=traces, on_demand=self.on_trace_request is not None)

    def runlog_scalars(self) -> dict:
        with self._lock:
            return dict(t_wall=time.time(), values={k: list(v) for k, v in self._scalars.items()})

    def runlog_trace(self, name: str) -> Optional[dict]:
        with self._lock:
            tr = self._traces.get(name)
            return dict(tr) if tr else None

    def runlog_request_trace(self, name: str) -> bool:
        cb = self.on_trace_request
        if cb is None:
            return False
        try:
            cb(name)
        except Exception:  # noqa: BLE001
            log.exception('trace request %s', name)
            return False
        return True

    def start(self):
        from pyleco.utils.listener import Listener
        self.listener = Listener(self.name, host=self.host, port=self.port)
        self.listener.start_listen()
        for m in (self.runlog_ping, self.runlog_info, self.runlog_scalars, self.runlog_trace,
                  self.runlog_request_trace):
            self.listener.register_rpc_method(m)
        log.info('%s signed in to %s:%s', self.name, self.host, self.port)
        return self

    def stop(self):
        if self.listener is not None:
            self.listener.close()
            self.listener = None
