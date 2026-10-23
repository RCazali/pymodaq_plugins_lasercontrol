"""Piezo shaker: connection opened in the background at start, reused by the first shake; failures reported."""
import sys
import threading
import time
import types

from pymodaq_plugins_lasercontrol.hardware.shaker import PiezoShaker


def _fake_scpi(monkeypatch, fail=False):
    sent, opened = [], []

    class scpi:
        def __init__(self, host):
            if fail:
                raise OSError('no route to host')
            opened.append(host)

        def tx_txt(self, msg):
            sent.append(msg)

    monkeypatch.setitem(sys.modules, 'redpitaya_scpi', types.SimpleNamespace(scpi=scpi))
    return sent, opened


def _wait(cond, timeout=2.0):
    t0 = time.time()
    while not cond() and time.time() - t0 < timeout:
        time.sleep(0.01)
    return cond()


def test_connect_at_start_then_the_shake_reuses_it(monkeypatch):
    sent, opened = _fake_scpi(monkeypatch)
    shaker = PiezoShaker('rp-test.local')
    shaker.connect_async()
    assert _wait(lambda: shaker._rp is not None)
    done = []
    shaker.shake_async(lambda ok, msg: done.append((ok, msg)))
    assert _wait(lambda: done)
    assert done == [(True, '')] and opened == ['rp-test.local']          # one connection only
    assert sent[0] == 'GEN:RST' and sent[-1] == 'SOUR1:TRIG:IMM'


def test_a_failed_connection_at_start_is_silent_and_the_shake_reports_it(monkeypatch):
    _fake_scpi(monkeypatch, fail=True)
    shaker = PiezoShaker('rp-test.local')
    shaker.connect_async()
    assert _wait(lambda: not any(t.name == 'PiezoShakerConnect' for t in threading.enumerate()))
    assert shaker._rp is None
    done = []
    shaker.shake_async(lambda ok, msg: done.append((ok, msg)))
    assert _wait(lambda: done)
    assert done[0][0] is False and 'no route' in done[0][1]
