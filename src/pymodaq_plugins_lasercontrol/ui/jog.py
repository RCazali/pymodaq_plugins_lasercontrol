"""Jog window of Laser Control: the Keyboard Jog interface (``pymodaq_plugins_keyboardjog``) on the broker.

Keyboard Jog brings the window (green / red border, numbered groups and pairs, W A S D, + / -, step or
continuous mode, history, saved positions); Laser Control brings everything that protects the laser:

* every move goes through :class:`ManualControl`, so through the broker: a key moving a motor of an engaged
  automation **stops that automation first** (D5/S7), the abs limits of the roles apply, nothing moves while the
  EMERGENCY STOP is latched;
* the actuators are the **roles** (machine independent, like the rest of the preset) and the PID setpoints
  ``SP:<pid>`` (hidden until shown from the settings: moving a setpoint steers the beam with the PID running, and only
  changes the setpoint while it is stopped). A PID line is green while its PID runs; its detail line shows the
  measured value and the error. Its group key pressed twice starts / stops the PID (as a click on its card), Enter
  "stabilizes here" (setpoints = the current values, then start; also in the right-click menus);
* the configuration is saved in the Laser Control preset (``preset['jog']``); a setup made in the Keyboard Jog of
  the Dashboard can be imported (its modules matched to the roles), and this configuration exported as one;
* the automation buttons ("Button in Alignment") and E-STOP / Re-arm are on top of the window;
* continuous mode: native jog (constant speed while the key is held) when the plugin implements ``jog``
  (``pymodaq_plugins_hhglab``), through the broker, which keeps it alive and stops it at the abs limits; step
  repetition otherwise;
* **Invert keys** is the one of Keyboard Jog (saved in the setup); the ``invert`` list of older presets is read into it;
* Space fires the piezo shaker (Laser Control only, not part of Keyboard Jog).

A key pressed while an automation is moving the motor (a PID step in progress) stops the automation but sends
nothing: the step in progress finishes, the next key press moves the motor (never two orders stacked on a motor).
"""
from __future__ import annotations

import math
from typing import TYPE_CHECKING, Dict, List, Optional

from qtpy import QtCore, QtGui, QtWidgets

from pymodaq_gui.utils.dock import DockArea

from pymodaq_plugins_keyboardjog.core.model import HIDDEN, HORIZONTAL, VERTICAL, ExtraKeys, JogSetup
from pymodaq_plugins_keyboardjog.core.ports import ActuatorPort
from pymodaq_plugins_keyboardjog.core.setups import (SetupStore, clean_name, default_folder, setup_from_dict,
                                                     setup_to_dict)
from pymodaq_plugins_keyboardjog.extensions.keyboard_jog import KeyboardJog, plugin_config as jog_plugin_config
from pymodaq_plugins_keyboardjog.ui import settings as jog_settings

from ..core.events import EventKind, Level
from ..core.log import DedupLogger, module_logger
from ..core.ownership import HUMAN
from .manual import is_virtual

if TYPE_CHECKING:  # pragma: no cover
    from .app import LaserControlApp
    from .manual import ManualControl

logger = DedupLogger(module_logger(__file__))

SOURCE = 'jog'
WINDOW_TITLE = 'Laser Control - Jog'
MESSAGE_KINDS = (EventKind.PREEMPTION, EventKind.MOVE_MANUAL, EventKind.ESTOP, EventKind.ESTOP_RESET, EventKind.SHAKE,
                 EventKind.SAFETY_INFO, EventKind.ERROR)


class LaserJogPort(ActuatorPort):
    """A role (or a PID setpoint) of Laser Control, moved through ManualControl (the broker)"""

    def __init__(self, manual: 'ManualControl', role: str):
        self.manual = manual
        self.name = role
        self.on_value = None
        self.on_done = None

    @property
    def broker(self):
        return self.manual.core.broker

    def _module(self) -> Optional[str]:
        return self.manual.module(self.name)

    def units(self) -> str:
        return self.manual.units(self.name) or ''

    def is_initialized(self) -> bool:
        if is_virtual(self.name):
            return self.manual.exists(self.name)
        return self.broker.is_initialized(self._module())

    def _automation_move(self) -> bool:
        """A move ordered by an automation is running on the motor"""
        st = self.broker.state(self._module()) if not is_virtual(self.name) else None
        return bool(st is not None and st.busy and not str(st.mover or '').startswith(HUMAN))

    def is_moving(self) -> bool:
        """Moved by something else than this window: a human source (another widget) or an automation. The
        automation case is not 'moving' here: move_rel stops the automation (D5/S7)"""
        if is_virtual(self.name):
            return self.manual.is_busy(self.name)
        return self.manual.is_busy(self.name) and not self._automation_move()

    def move_rel(self, delta: float) -> bool:
        if self._automation_move():
            # D5/S7: the key stops the automation; its step in progress finishes, nothing is stacked on it
            self.manual.core.human_preempt(self._module(), SOURCE)
            return False
        return bool(self.manual.move_rel(self.name, float(delta), SOURCE))

    def move_abs(self, value: float) -> Optional[bool]:
        position = self.manual.position(self.name)
        if position is not None and abs(float(value) - position) <= 1e-12 * max(1.0, abs(position)):
            return False                       # already there: no move, no move-done to wait for
        if self._automation_move():
            self.manual.core.human_preempt(self._module(), SOURCE)
            return False
        return bool(self.manual.move_abs(self.name, float(value), SOURCE))

    def stop(self):
        self.manual.stop(self.name, SOURCE)

    def supports_jog(self) -> bool:
        return not is_virtual(self.name) and self.is_initialized() and             self.broker.supports_native_jog(self._module())

    def jog(self, direction: int, speed: float):
        """Native jog through the broker (it sends the keep-alive messages); raises when nothing was started"""
        if self._automation_move():
            self.manual.core.human_preempt(self._module(), SOURCE)
            raise RuntimeError('the automation moving it is stopped: press the key again')
        if not self.manual.jog_native(self.name, int(direction), float(speed), SOURCE):
            raise RuntimeError('refused, see the Laser Control messages')

    def request_value(self):
        self.manual.read_positions([self.name])


def setup_from_alignment(alignment: Optional[dict]) -> (JogSetup, List[str]):
    """Starting point from the axes of the old Alignment tab: one numbered group per axis (its number = its old
    key), horizontal / vertical channels, step = the 'slow' step. Returns the setup and the inverted roles."""
    setup = JogSetup()
    inverted = []
    used = set()
    for i, ax in enumerate((alignment or {}).get('axes') or []):
        if i >= 10 or not isinstance(ax, dict):
            break
        number = i + 1
        roles = []
        for key, axis in (('h', HORIZONTAL), ('v', VERTICAL)):
            ch = ax.get(key)
            role = ch.get('actuator') if isinstance(ch, dict) else None
            if not role or role == 'None' or role in used:
                continue
            used.add(role)
            roles.append(role)
            setup.pair_numbers[role] = number
            setup.axes[role] = axis
            try:
                step = abs(float(ch.get('slow', 0) or 0))
            except (TypeError, ValueError):
                step = 0
            if step > 0:
                setup.steps[role] = step
            if ch.get('invert'):
                inverted.append(role)
        if len(roles) == 2 and str(ax.get('name', '')).strip():
            setup.pair_names[number] = str(ax['name']).strip()
    return setup, inverted


def rename_actuators(setup: JogSetup, mapping: Dict[str, str]) -> JogSetup:
    """Copy of a setup with its actuators renamed (Dashboard module <-> role); names absent from the mapping are
    kept (they are skipped with a warning when the setup is loaded)"""
    m = lambda name: mapping.get(name, name)  # noqa: E731
    changes = {'hidden': [m(a) for a in setup.hidden], 'headless': [m(a) for a in setup.headless],
               'continuous': [m(a) for a in setup.continuous],
               'steps': {m(k): v for k, v in setup.steps.items()},
               'pair_numbers': {m(k): v for k, v in setup.pair_numbers.items()},
               'axes': {m(k): v for k, v in setup.axes.items()},
               'pair_names': dict(setup.pair_names),
               'extra_keys': [ExtraKeys(m(e.actuator) if e.actuator else '', e.key_minus, e.key_plus)
                              for e in setup.extra_keys]}
    if hasattr(setup, 'actuator_names'):      # Keyboard Jog >= 0.3
        changes['actuator_names'] = {m(k): v for k, v in setup.actuator_names.items()}
    if hasattr(setup, 'slow_speeds'):         # Keyboard Jog >= 0.3.3 (native jog, invert keys)
        changes.update(inverted=[m(a) for a in setup.inverted],
                       slow_speeds={m(k): v for k, v in setup.slow_speeds.items()},
                       fast_speeds={m(k): v for k, v in setup.fast_speeds.items()})
    if hasattr(setup, 'decimals'):            # Keyboard Jog setups version 5 (digits per actuator)
        changes['decimals'] = {m(k): v for k, v in setup.decimals.items()}
    return JogSetup(**{**setup.__dict__, **changes})


def setup_params() -> dict:
    """Setup group of the jog settings (the one of Keyboard Jog is hidden: the configuration is in the preset)"""
    return {'title': 'Setup', 'name': 'lc_setup', 'type': 'group', 'children': [
        {'title': 'Preset:', 'name': 'preset', 'type': 'str', 'value': '', 'readonly': True,
         'tip': 'The jog configuration is saved with the Laser Control preset (* = changes not saved)'},
        {'title': 'Save preset', 'name': 'save_preset', 'type': 'action',
         'tip': 'Save the Laser Control preset, with this jog configuration (the Save button of the Presets tab)'},
        {'title': 'Keyboard Jog setups:', 'name': 'jog_setups', 'type': 'list', 'limits': [''], 'value': '',
         'tip': 'Setups saved by the Keyboard Jog extension of the Dashboard'},
        {'title': 'Import', 'name': 'import', 'type': 'action',
         'tip': 'Use the Keyboard Jog setup selected above (its Dashboard modules are matched to the roles), then '
                'save the preset to keep it'},
        {'title': 'Export as:', 'name': 'export_name', 'type': 'str', 'value': ''},
        {'title': 'Export', 'name': 'export', 'type': 'action',
         'tip': 'Save this configuration as a Keyboard Jog setup, usable by the Keyboard Jog of the Dashboard'},
    ]}


class LaserJog(KeyboardJog):
    """Keyboard Jog in its own window, driven by Laser Control (see the module docstring)"""

    def __init__(self, app: 'LaserControlApp'):
        self.app = app
        self.manual = app.manual
        self._configured: set = set()       # actuators the loaded configuration talks about
        self._applying = False
        self._disposed = False
        window = QtWidgets.QMainWindow()
        window.setWindowTitle(WINDOW_TITLE)
        dockarea = DockArea()
        window.setCentralWidget(dockarea)
        super().__init__(dockarea, None)
        self.window = window
        self.settings.child('setup').setOpts(visible=False)      # saved with the Laser Control preset
        self.jog_store = SetupStore(default_folder(jog_plugin_config))   # setups of the Dashboard's Keyboard Jog
        self.settings.insertChild(0, setup_params())
        for name, slot in (('save_preset', self.save_preset), ('import', self._import_selected),
                           ('export', self._export)):
            self.settings.child('lc_setup', name).sigActivated.connect(lambda *_, s=slot: s())
        self.panel.settings_toggled.connect(lambda shown: shown and self._refresh_setup_group())
        self._refresh_setup_group()
        self.panel.set_tip(self.panel.close_button, 'Hide the jog window (Laser Control toolbar: show it again)',
                           'Hide')
        self.keyboard.enter_enabled = True             # Enter on a PID line: stabilize here
        from .quick_panel import QuickPanel
        self.quick = QuickPanel(app, compact=True)
        self.quick.tip = self.panel.tip                # one-line tooltips, verbose / concise as the panel
        self.panel.set_top_widget(self.quick)
        self.quick.height_changed.connect(lambda: QtCore.QTimer.singleShot(0, self._fit_window))
        self.manual.add_listener(self._on_manual_position)
        self._event_token = app.core.events.subscribe(self._on_event, kinds=MESSAGE_KINDS, min_level=Level.WARNING)
        self._shortcuts = []
        for key in (str(app.estop_shortcut_text().split(' / ')[0]), 'Pause'):
            sc = QtWidgets.QShortcut(QtGui.QKeySequence(key), window)
            sc.setContext(QtCore.Qt.WindowShortcut)
            sc.activated.connect(lambda: self.app.emergency_stop('jog window (keyboard)'))
            self._shortcuts.append(sc)
        shake = QtWidgets.QShortcut(QtGui.QKeySequence(QtCore.Qt.Key_Space), window)
        shake.setContext(QtCore.Qt.WindowShortcut)
        shake.setAutoRepeat(False)                    # held: one shake
        shake.activated.connect(self.shake)
        self._shortcuts.append(shake)
        window.setWindowTitle(WINDOW_TITLE)

    # ---------------------------------------------------------------- Keyboard Jog hooks
    def _storage_folder(self):
        return self.app.paths.data / 'jog' / 'setups'

    def _port_sources(self) -> list:
        """The roles present on this machine, one per motor module (the one of the configuration if several roles
        name the same module), then the PID setpoints"""
        roles = [r for r in self.manual.actuator_roles() if self.manual.exists(r)]
        by_module: Dict[str, str] = {}
        for r in roles:
            if is_virtual(r):
                continue
            module = self.manual.module(r)
            if module not in by_module or (r in self._configured and by_module[module] not in self._configured):
                by_module[module] = r
        keep = set(by_module.values())
        return [r for r in roles if is_virtual(r) or r in keep]

    def _sources_signature(self, sources: list):
        return tuple((r, self.manual.module(r)) for r in sources)

    def _build_ports(self, sources: list) -> Dict[str, ActuatorPort]:
        return {r: LaserJogPort(self.manual, r) for r in sources}

    def _check_actuators(self):
        if not self._closing:
            self.refresh_actuators()

    def refresh_actuators(self, force: bool = False):
        before = set(self.ports)
        super().refresh_actuators(force)
        new_virtual = [n for n in self.ports if is_virtual(n) and n not in before and n not in self._configured]
        if new_virtual:              # a PID setpoint appears hidden: shown from the settings if wanted
            self._loading = True
            try:
                for name in new_virtual:
                    jog_settings.set_actuator_value(self.settings, name, 'pair', HIDDEN)
            finally:
                self._loading = False
            self.apply_settings()
        for name in self.ports:      # the broker knows the positions already
            value = self.manual.position(name)
            if value is not None and math.isfinite(value):
                self._on_value(name, value)

    def _load_startup_setup(self):
        pass                         # the configuration comes with the Laser Control preset

    def _set_dirty(self, dirty: bool):
        self._dirty = dirty
        if dirty and not self._applying and not self._loading:
            self.app._mark_dirty()
        self._refresh_setup_group(lists=False)

    def value_changed(self, param):
        path = self.settings.childPath(param) or []
        if path and path[0] == 'lc_setup':
            return
        super().value_changed(param)

    # ---------------------------------------------------------------- preset, Keyboard Jog setups
    def _refresh_setup_group(self, lists: bool = True):
        if getattr(self, 'jog_store', None) is None:
            return                   # Keyboard Jog __init__: the group is not there yet
        loading, self._loading = self._loading, True
        try:
            name = str(self.app.preset.get('name', '') or '(no name)')
            self.settings.child('lc_setup', 'preset').setValue(f'{name} *' if self.app.preset_dirty else name)
            if lists:
                param = self.settings.child('lc_setup', 'jog_setups')
                names = self.jog_store.names() or ['']
                current = param.value()
                param.setLimits(names)
                param.setValue(current if current in names else names[0])
        finally:
            self._loading = loading

    def save_preset(self):
        self.app.save_preset()
        self._refresh_setup_group(lists=False)
        self.show_message(f"Preset '{self.app.preset.get('name', '')}' saved (with the jog configuration)")

    def _module_of_role(self) -> Dict[str, str]:
        """role -> Dashboard module, for the motors of this window (not the PID setpoints)"""
        out = {}
        for role in self.ports:
            module = None if is_virtual(role) else self.manual.module(role)
            if module:
                out[role] = module
        return out

    def import_jog_setup(self, name: str) -> List[str]:
        """Use a setup of the Dashboard's Keyboard Jog: its modules become the roles; the preset is modified (saved
        with it). Returns the warnings (modules absent here)"""
        role_of = {module: role for role, module in self._module_of_role().items()}
        setup = rename_actuators(self.jog_store.load(name), role_of)
        self._configured = set(setup.used_actuators())
        setup.hidden += [n for n in self.ports if is_virtual(n) and n not in self._configured
                         and n not in setup.hidden]
        preset_name = self.setup_name
        warnings = self.load_setup(name, setup)
        self.setup_name = preset_name
        self._set_dirty(True)
        if not warnings:
            self.show_message(f"Keyboard Jog setup '{name}' imported: save the preset to keep it")
        return warnings

    def export_jog_setup(self, name: str) -> str:
        """Save this configuration as a setup of the Dashboard's Keyboard Jog (roles -> modules)"""
        module_of = self._module_of_role()
        setup, _ = rename_actuators(self._read_setup(), module_of).restricted_to(list(module_of.values()))
        name = self.jog_store.save(name, setup)
        self._refresh_setup_group()
        self.show_message(f"Exported as the Keyboard Jog setup '{name}'")
        return name

    def _import_selected(self):
        name = self.settings['lc_setup', 'jog_setups']
        if not name:
            self.show_message('No Keyboard Jog setup saved yet (Dashboard > Keyboard Jog > Settings > Save as)',
                              warning=True)
            return
        if not self._ask('Import setup', f"Replace the jog configuration by the Keyboard Jog setup '{name}'?"):
            return
        try:
            self.import_jog_setup(name)
        except Exception as e:
            logger.warning(f"Keyboard Jog setup '{name}' not imported: {e}")
            self.show_message(f"Setup '{name}' not imported: {e}", warning=True)

    def _export(self):
        name = clean_name(self.settings['lc_setup', 'export_name'])
        if not name:
            self.show_message("Type a name in 'Export as' first", warning=True)
            return
        if self.jog_store.exists(name) and not self._ask('Export setup', f"Replace the Keyboard Jog setup '{name}'?"):
            return
        self.export_jog_setup(name)
        self._loading = True
        self.settings.child('lc_setup', 'export_name').setValue('')
        self._loading = False

    def _decorate_window(self):
        super()._decorate_window()
        if self.mainwindow is not None:
            self.mainwindow.setWindowTitle(WINDOW_TITLE)

    def show_dashboard(self, show: bool = None):
        pass

    def _fit_window(self):
        # the automation strip is below the panel: its layouts are refreshed first (Keyboard Jog refreshes the
        # layouts from the panel up to the window only)
        if self.panel is not None and getattr(self, 'quick', None) is not None:
            for widget in (self.quick, self.panel.top_container):
                layout = QtWidgets.QWidget.layout(widget)
                if layout is not None:
                    layout.invalidate()
                    layout.activate()
        super()._fit_window()

    # ---------------------------------------------------------------- PIDs on the lines of their setpoints
    def help_text(self) -> str:
        return (super().help_text() + '\n\nLaser Control:\n'
                'PID setpoint line (SP:…, shown from Settings > Actuators): W A S D change the setpoint, PID running '
                'or not.\n'
                'Its key pressed twice: start / stop the PID (as a click on its card).\n'
                'Enter on a PID line: stabilize here (setpoints = current values, then start).\n'
                'Space: shake. Cards above: click start / stop, right click: more.')

    def group_pids(self, index: int) -> List[str]:
        """Ids of the PIDs whose setpoints are on the group ``index``"""
        if not 0 <= index < len(self.groups):
            return []
        pids = (self.app.pid_of_setpoint(name) for name in self.groups[index].actuators)
        return list(dict.fromkeys(p for p in pids if p))

    def _pid_label(self, pid_id: str) -> str:
        w = self.app.tabs['pid'].widgets.get(pid_id)
        return w.label() if w is not None else f'PID {pid_id}'

    def toggle_pids(self, index: int):
        """Start / stop the PIDs of the group, as a click on their cards"""
        for pid_id in self.group_pids(index):
            was_on = self.app.pid_engaged(pid_id)
            ok, msg = self.app.quick_click(f'PID:{pid_id}')
            label = self._pid_label(pid_id)
            if ok:
                self.show_message(f'{label} {"stopped" if was_on else "started"}')
            else:
                self.show_message(f'{label}: {msg}', warning=True, duration_ms=8000)
        self.refresh_pids()

    def stabilize(self, index: int) -> bool:
        """Stabilize here: the setpoints of the PIDs of the group take the current values, the PIDs start"""
        pids = self.group_pids(index)
        if not pids:
            self.show_message('Enter: select a PID setpoint line to stabilize here')
            return False
        done = True
        for pid_id in pids:
            ok, msg = self.app.stabilize_pid(pid_id)
            label = self._pid_label(pid_id)
            if ok:
                self.show_message(f'{label}: stabilizing here')
            else:
                done = False
                self.show_message(f'{label}: not stabilized, {msg}', warning=True, duration_ms=8000)
        self.refresh_pids()
        return done

    def on_group_double_press(self, index: int):
        if self.group_pids(index):
            self.toggle_pids(index)

    def on_enter(self, index: int):
        self.stabilize(index)

    def group_menu(self, index: int, actuator: str = '') -> Optional[QtWidgets.QMenu]:
        menu = super().group_menu(index, actuator)
        pids = self.group_pids(index)
        if menu is None or not pids:
            return menu
        first = menu.actions()[0] if menu.actions() else None
        on = any(self.app.pid_engaged(p) for p in pids)
        label = ' + '.join(self._pid_label(p) for p in pids)
        for text, slot in ((f'Stabilize here ({label})\tEnter', lambda: self.stabilize(index)),
                           (f"{'Stop' if on else 'Start'} {label}\tkey twice", lambda: self.toggle_pids(index))):
            action = QtWidgets.QAction(text, menu) if hasattr(QtWidgets, 'QAction') else QtGui.QAction(text, menu)
            action.triggered.connect(lambda *_, s=slot: s())
            menu.insertAction(first, action)
        menu.insertSeparator(first)
        return menu

    def _actuator_detail(self, group, name: str):
        """A PID setpoint: its measured value and error after its step"""
        item = super()._actuator_detail(group, name)
        pid_id = self.app.pid_of_setpoint(name)
        if pid_id is None:
            return item
        w = self.app.tabs['pid'].widgets.get(pid_id)
        key = name[len('SP:'):].partition('/')[2]
        k = int(key) - 1 if key.isdigit() else 0
        if w is None or not 0 <= k < len(w.loops()):
            return item
        pv = self.app.core.signals.value(self.app.core.roles.channel_for(w.loops()[k]['signal']))
        setpoint = self.values.get(name)
        if pv is not None and math.isfinite(pv):
            d = self.decimals(name)
            extra = f'PV {pv:.{d}f}'
            if setpoint is not None:
                extra += f' err {setpoint - pv:+.{d}f}'
            item.text = f'{item.text} {extra}' + (' PID on' if self.app.pid_engaged(pid_id) else '')
        return item

    def refresh_pids(self):
        """Lines of the setpoints green while their PID runs; detail line (PV, error) of a selected PID line"""
        if self.panel is None or self._disposed:
            return
        for name in self.ports:
            pid_id = self.app.pid_of_setpoint(name)
            if pid_id is not None:
                self.panel.set_active(name, self.app.pid_engaged(pid_id))
        group = self.selected_group_object()
        if group is not None and any(self.app.pid_of_setpoint(a) for a in group.actuators):
            self._update_detail()

    # ---------------------------------------------------------------- shaker (space bar, as the old Alignment tab)
    def shake(self) -> bool:
        """Space: fire the piezo shaker, only while the window is armed (green border), like the movement keys"""
        if self.panel is None or not self.panel.armed:
            return False
        self.app.shake('jog window (space)')
        self.show_message('Shake')
        return True

    # ---------------------------------------------------------------- invert keys (those of Keyboard Jog)
    @property
    def inverted(self) -> set:
        return set(self.setup.inverted)

    def set_inverted(self, name: str, inverted: bool):
        self.set_actuator_setting(name, 'invert', bool(inverted))

    # ---------------------------------------------------------------- broker -> ports
    def _on_manual_position(self, role: str, value: float, done: bool):
        port = self.ports.get(role)
        if port is None or self._disposed:
            return
        value = float(value) if value is not None and math.isfinite(value) else None
        if done and port.on_done is not None:
            port.on_done(value)
        if value is not None and port.on_value is not None:
            port.on_value(value)

    def _on_event(self, ev):
        if self._disposed or self.panel is None:
            return
        if ev.kind == EventKind.ERROR and ev.source != 'SHAKER':
            return                           # the other errors are in the Laser Control window
        self.show_message(ev.message, warning=True, duration_ms=8000)

    # ---------------------------------------------------------------- Laser Control API
    def load_from_preset(self, preset: dict):
        cfg = preset.get('jog') or {}
        message = ''
        if cfg.get('setup'):
            setup = setup_from_dict(cfg['setup'])
            inverted = [str(r) for r in cfg.get('invert') or []]          # Laser Control < 0.3.10
        else:
            setup, inverted = setup_from_alignment(preset.get('alignment'))
            if setup.pair_numbers:
                message = ('Jog: groups taken from the axes of the old Alignment tab, the other motors are hidden '
                           '(Settings > Actuators). Check them, then save the preset')
        setup.inverted += [r for r in inverted if r not in setup.inverted]
        converted = not cfg.get('setup') and bool(setup.pair_numbers)
        self._configured = set(setup.used_actuators())
        names = self._port_sources()
        setup.hidden += [n for n in names if (converted or is_virtual(n)) and n not in self._configured
                         and n not in setup.hidden]
        self._applying = True
        try:
            self._sources_key = None
            self.refresh_actuators(force=True)
            self.setup = setup
            self.load_setup(preset.get('name', '') or 'preset', setup)
        finally:
            self._applying = False
        self._dirty = False
        if message:
            self.show_message(message, duration_ms=0)

    def write_to_preset(self, preset: dict):
        setup = self._read_setup()
        preset['jog'] = {'setup': setup_to_dict(setup),       # 'invert': also read by Laser Control < 0.3.10
                         'invert': sorted(r for r in setup.inverted if r in self.ports)}

    def set_hardware(self):
        self.refresh_actuators()

    def show_window(self):
        if self.window is None or self._disposed:
            return
        self.window.show()
        self.window.raise_()
        self.window.activateWindow()
        self._decorate_window()
        self.panel.setFocus(QtCore.Qt.OtherFocusReason)

    def refresh(self):
        if not self._disposed and self.window is not None and self.window.isVisible():
            self.quick.refresh()
            self.refresh_pids()
            if self.panel.settings_visible():
                self._refresh_setup_group(lists=False)      # the preset may be saved from the Presets tab

    def release(self, stop: bool = True):
        """Forget the held keys; with ``stop``, stop the motors this window is moving"""
        if self.panel is not None:
            self.keyboard.reset()
            self.controller.release_all(stop=stop)

    # ---------------------------------------------------------------- closing: hide, dispose with Laser Control
    def eventFilter(self, obj, event):
        if obj is getattr(self, 'mainwindow', None) and event.type() == QtCore.QEvent.Close and not self._disposed:
            self.release(stop=True)          # hidden, not destroyed: shown again from the Laser Control toolbar
            self.history.save()
            return False
        return QtCore.QObject.eventFilter(self, obj, event)

    def quit_fun(self) -> bool:
        if self.mainwindow is not None:
            self.mainwindow.close()
        return True

    def lc_shutdown(self):
        """Laser Control closes: stop the moves started here, save the history, close the window"""
        if self._disposed:
            return
        self.shutdown()
        self._disposed = True
        self.manual.remove_listener(self._on_manual_position)
        self.app.core.events.unsubscribe(self._event_token)
        if self.window is not None:
            self.window.close()
            self.window.deleteLater()
