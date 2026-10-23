"""Native jog through the broker: keep-alive messages for the plugin's dead man timer, abs limits of the role."""
from pymodaq_plugins_lasercontrol.core.events import EventKind


def _native(rig, abs_min=None, abs_max=None):
    act = rig.acts['mod1']
    act.native_jog = True
    lim = rig.core.safety.config.limits('M1')
    lim.abs_min, lim.abs_max = abs_min, abs_max
    rig.core.safety.config.manual_abs_limits = True
    return act


def _alive(rig):
    return [e for e in rig.log if e[0] == 'jog_alive']


def test_keep_alive_while_jogging_only(rig):
    _native(rig)
    ok, msg = rig.core.broker.manual_jog_native('M1', +1, 2.0, 'jog')
    assert ok, msg
    assert ('jog', 'mod1', 1, 2.0) in rig.log
    rig.run(1.2, finish=False)
    assert len(_alive(rig)) == 2                       # every 0.5 s
    rig.core.broker.manual_stop('M1', 'jog')
    n = len(_alive(rig))
    rig.run(1.2, finish=False)
    assert len(_alive(rig)) == n                       # stopped: no keep-alive, the plugin's timer runs out


def test_no_keep_alive_for_a_limit_jog(rig):
    rig.core.broker.manual_jog_limit('M1', 5.0, [], 1.0, 'jog')
    rig.run(1.2, finish=False)
    assert _alive(rig) == []


def test_jog_refused_at_the_limit_it_heads_to(rig):
    act = _native(rig, abs_min=-1.0, abs_max=1.0)
    act.on_value(1.0)
    ok, msg = rig.core.broker.manual_jog_native('M1', +1, 1.0, 'jog')
    assert not ok and 'abs_max' in msg
    ok, msg = rig.core.broker.manual_jog_native('M1', -1, 1.0, 'jog')   # going back inside is allowed
    assert ok, msg


def test_jog_stopped_on_reaching_the_limit(rig):
    act = _native(rig, abs_max=1.0)
    events = []
    rig.core.events.subscribe(events.append, kinds=(EventKind.SAFETY_INFO,))
    ok, msg = rig.core.broker.manual_jog_native('M1', +1, 1.0, 'jog')
    assert ok, msg
    act.on_value(0.5)
    assert act.stopped == 0 and rig.core.broker.state('mod1').jogging
    act.on_value(1.02)                                 # position reported by the plugin while jogging
    assert act.stopped == 1 and not rig.core.broker.state('mod1').jogging
    assert events and 'abs_max' in events[-1].message


def test_no_limit_check_without_abs_limits(rig):
    act = _native(rig)
    rig.core.broker.manual_jog_native('M1', +1, 1.0, 'jog')
    act.on_value(1e6)
    assert act.stopped == 0
