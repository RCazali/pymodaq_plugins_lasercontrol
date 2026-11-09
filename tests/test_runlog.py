"""Run Logger station of computer A (protocol 1): feed from the core snapshot, robustness, LECO round trip."""
import logging
import math
import os
import socket
import threading
import time

import pytest

from pymodaq_plugins_lasercontrol.recording.runlog import RunLogFeed
from pymodaq_plugins_lasercontrol.runlog_station import PROTOCOL, RunLogStation

from conftest import Rig


def _feed(rig, **kw):
    st = RunLogStation('T', host='localhost', port=1)
    return st, RunLogFeed(rig.core, st, **kw)


def test_feed_copies_the_snapshot_with_units():
    rig = Rig()
    rig.acts['mod1'].external_move(2.5)
    rig.frame(s=1.5, i=1.0)
    st, feed = _feed(rig)
    feed.tick()
    vals = st.runlog_scalars()['values']
    assert vals['act/M1/pos'][0] == 2.5
    assert vals['act/M1/busy'][0] == 0.0
    assert vals['sig/S'][0] == 1.5
    assert vals['raw/det/stats/hb'][0] == 1.0
    assert 'mod/unmapped/pos' in vals and 'safety/estop' in vals
    info = st.runlog_info()
    assert info['protocol'] == PROTOCOL and info['station'] == 'T'
    assert info['scalars']['act/M1/pos'] == 'um'
    assert info['scalars']['sig/S/age'] == 's'


def test_missing_values_are_none_never_zero():
    rig = Rig()                                  # no frame received yet: signals are NaN in the snapshot
    st, feed = _feed(rig)
    feed.tick()
    vals = st.runlog_scalars()['values']
    assert vals['sig/S'][0] is None
    assert all(v[0] is None or math.isfinite(v[0]) for v in vals.values())


def test_rate_limited_and_raw_options():
    rig = Rig()
    st, feed = _feed(rig, period_s=1.0, record_raw=False, drop_prefixes=('det/',))
    rig.frame(s=1.0)
    feed.tick()
    feed.tick()
    assert feed.feeds == 1
    rig.clock.advance(1.01)
    feed.tick()
    assert feed.feeds == 2
    keys = st.runlog_scalars()['values']
    assert not any(k.startswith(('raw/', 'det/')) for k in keys)


def test_feed_failure_never_raises_and_logs_once(caplog, monkeypatch):
    rig = Rig()
    st, feed = _feed(rig, period_s=0.1)

    def boom(*a, **k):
        raise RuntimeError('broken snapshot')
    monkeypatch.setattr('pymodaq_plugins_lasercontrol.recording.runlog.build_snapshot', boom)
    with caplog.at_level(logging.INFO, logger='pymodaq.lasercontrol.runlog'):
        for _ in range(5):
            feed.tick()
            rig.clock.advance(0.2)
    assert feed.errors == 5
    assert sum('feed failed' in r.getMessage() for r in caplog.records) == 1
    monkeypatch.undo()
    feed.tick()
    assert feed.feeds == 1 and not feed._failing


def test_start_failure_is_contained():
    rig = Rig()
    st, feed = _feed(rig)
    st.start = lambda: (_ for _ in ()).throw(OSError('no coordinator'))
    feed.start(background=False)
    assert not feed.started
    feed.stop()


def _free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


@pytest.mark.skipif(os.environ.get('LC_LECO_NETWORK_TESTS') != '1',
                    reason='starts a coordinator listening on all interfaces (firewall popup): '
                           'set LC_LECO_NETWORK_TESTS=1 to run it')
def test_leco_round_trip():
    pytest.importorskip('pyleco')
    from pyleco.coordinators.coordinator import Coordinator
    from pyleco.utils.communicator import Communicator

    port = _free_port()
    stop = threading.Event()
    coord = Coordinator(namespace='TESTNODE', host='localhost', port=port, cleaning_interval=1)
    th = threading.Thread(target=coord.routing, kwargs={'stop_event': stop}, daemon=True)
    th.start()
    rig = Rig()
    rig.frame(s=3.0)
    st = RunLogStation('T', host='localhost', port=port)
    feed = RunLogFeed(rig.core, st)
    feed.start(background=False)
    try:
        assert feed.started
        feed.tick()
        with Communicator(name='runlog_test_client', host='localhost', port=port) as com:
            deadline = time.time() + 5
            while True:
                try:
                    info = com.ask_rpc('RunLog_T', 'runlog_info')
                    break
                except Exception:
                    if time.time() > deadline:
                        raise
                    time.sleep(0.2)
            assert info['protocol'] == PROTOCOL
            vals = com.ask_rpc('RunLog_T', 'runlog_scalars')['values']
            assert vals['sig/S'][0] == 3.0
            assert com.ask_rpc('RunLog_T', 'runlog_trace', name='nope') is None
            assert com.ask_rpc('RunLog_T', 'runlog_request_trace', name='nope') is False
            assert com.ask_rpc('RunLog_T', 'runlog_ping') > 0
    finally:
        feed.stop()
        stop.set()
        th.join(2)
        coord.close()
