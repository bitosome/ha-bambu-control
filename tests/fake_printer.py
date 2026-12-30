"""A Bambu Lab H2D that exists only in memory, for the real `bambu_lab` integration to talk to.

`install(printer)` puts it in the place of bambu_lab's MQTT client and FTPS connection, so nothing opens a
network socket. No pytest in here: a local Home Assistant can run it as well.

    printer = FakePrinter(hass.loop)
    install(printer)                    # before the bambu_lab entry is set up
    MockConfigEntry(domain="bambu_lab", **entry_data(printer))

The printer keeps its own state through reloads and dropped connections. It answers a command a moment after
it was sent, then changes its status step by step. One second of the printer takes `pace` seconds.

What a test can set, at any time ("*" stands for every command):

    printer.refuse["calibration"] = {"reason": "busy"}      it says no; err_code, errno … go into the answer
    printer.no_reply.add("select_extruder")                 it obeys, but does not answer
    printer.no_effect.add("set_nozzle_temp")                it answers "success", but does nothing
    printer.fault = 0x05008051                              trouble that a print runs into, again after a plain
                                                            resume, until it is ignored or set back to None
    printer.silent = True                                   connected, but not a word (then: watchdog())
    printer.drop() / printer.reconnect()                    the connection breaks / comes back
    printer.storage.files / .fail_uploads / .hold(percent)  the USB stick

    printer.report(gcode_state="PAUSE", …)                  change the status by hand and send the change
    printer.raise_error(code) / .finish() / .dry(unit, 60) / .set_tray(unit, slot, spool("PLA", …))

`printer.commands()` lists what was sent to it. `printer.violations` lists mistakes that a real printer would
punish or misread: a repeated sequence_id, a number instead of true/false, a start during a job.

Behaviour that is known from a real H2D or from Bambu Studio is simulated as known. Guesses are marked so.
"""

from __future__ import annotations

from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import threading
import time
from types import SimpleNamespace
from typing import Any
from urllib.parse import unquote

RIGHT, LEFT = 0, 1  # extruder numbers
SIGNING = 0x20000000
BUSY = 0x05004004
FILE_MISSING = 0x05004002
CANCELLED = 0x0300400C
AMS_IS_DRYING = 83935311  # 0500_C04F
FEED_BY_HAND = {RIGHT: 0x07FF8007, LEFT: 0x07FE8007}  # "watch the nozzle, then choose done or retry"
ROOM = 25  # °C

ASK = -1.0  # a script yields this to wait for `ams_control`
Steps = Generator[float]


class Refusal(Exception):
    """The printer answers "fail"."""

    def __init__(self, reason: str, **fields: Any) -> None:
        super().__init__(reason)
        self.fields = {"reason": reason, **fields}


class Dropped(Exception):
    """The printer reads the command, and neither answers nor acts."""


def spool(
    kind: str,
    color: str,
    *,
    idx: str = "",
    brand: str = "",
    remain: int = -1,
    tag: str = "",
    temperatures: tuple[int, int] = (190, 240),
) -> dict[str, Any]:
    """Return the status of a filled tray. `remain` is only known for a spool with a `tag`."""
    low, high = temperatures
    return {
        "cali_idx": -1,
        "cols": [color],
        "ctype": 0,
        "nozzle_temp_max": str(high),
        "nozzle_temp_min": str(low),
        "remain": remain,
        "state": 11,
        "tag_uid": tag or "0" * 16,
        "tray_color": color,
        "tray_diameter": "1.75",
        "tray_id_name": "",
        "tray_info_idx": idx,
        "tray_sub_brands": brand,
        "tray_type": kind,
        "tray_uuid": "0" * 32,
        "tray_weight": "1000",
    }


def no_spool() -> dict[str, Any]:
    """Return the status of an empty tray."""
    return {"state": 8}


def _ams(unit: int, info: str, trays: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "dry_time": 0,
        "humidity": "4",
        "humidity_raw": "24",
        "id": str(unit),
        "info": info,
        "temp": "26.5",
        "tray": [{"id": str(slot), **tray} for slot, tray in enumerate(trays)],
    }


def _holder(unit: int) -> dict[str, Any]:
    empty = spool("", "00000000", temperatures=(0, 0))
    del empty["state"]
    return {**empty, "id": str(unit), "remain": 0}


def _extruder(number: int, snow: int, info: int, current: int, target: int = 0) -> dict[str, Any]:
    return {
        "filam_bak": [],
        "hnow": number,
        "hpre": number,
        "htar": number,
        "id": number,
        "info": info,
        "snow": snow,
        "spre": snow,
        "star": snow,
        "stat": 0,
        "temp": target << 16 | current,
    }


def first_status() -> dict[str, Any]:
    """Return an idle H2D: AMS 1 feeds the left nozzle, AMS 2 the right one, which holds its tray 3."""
    return {
        "ams": {
            "ams": [
                _ams(
                    0,
                    "2103",
                    [
                        spool("PLA", "FFFFFFFF", idx="GFA00", brand="PLA Basic", remain=64, tag="A1" * 8),
                        spool("PLA", "0A2CA5FF", idx="GFA00", brand="PLA Basic", remain=8, tag="A2" * 8),
                        no_spool(),
                        spool("PETG", "F2F2F2FF", idx="GFG99", temperatures=(220, 260)),
                    ],
                ),
                _ams(
                    1,
                    "2003",
                    [
                        spool("PLA", "000000FF", idx="GFL99"),
                        spool("PETG", "FFFFFFFF", idx="GFG02", remain=90, tag="B2" * 8, temperatures=(230, 260)),
                        spool("PETG", "000000FF", idx="GFG02", remain=71, tag="B3" * 8, temperatures=(230, 260)),
                        spool("", "00000000", temperatures=(0, 0)),  # filled, but nobody said with what
                    ],
                ),
            ],
            "ams_exist_bits": "3",
            "cali_stat": 0,  # 1-4: the AMS are being set up
            "tray_exist_bits": "fb",
            "tray_now": "255",
            "tray_tar": "255",
            "version": 5,
        },
        "ams_status": 768,
        "aux": "2001004",
        "bed_target_temper": 0.0,
        "bed_temper": float(ROOM),
        "big_fan1_speed": "0",
        "big_fan2_speed": "0",
        "chamber_temper": float(ROOM),
        "cfg": "3C5FDAD9",
        "cooling_fan_speed": "0",
        "device": {
            "airduct": {
                "modeCur": 0,
                "modeList": [{"ctrl": [16, 32, 48], "modeId": 0, "off": [96]}, {"ctrl": [16], "modeId": 1, "off": []}],
                "parts": [{"func": 0, "id": 16, "range": 6553600, "state": 0}],
            },
            "bed": {"info": {"temp": ROOM}, "state": 0},
            "bed_temp": ROOM,
            "ctc": {"info": {"temp": ROOM}, "state": 0},
            "ext_tool": {"calib": 0, "low_prec": False, "mount": 0, "th_temp": 0, "type": ""},
            "extruder": {"info": [_extruder(RIGHT, 258, 1102, 31), _extruder(LEFT, 65279, 1048, 30)], "state": 2},
            "nozzle": {
                "exist": 3,
                "info": [
                    {"diameter": 0.4, "id": RIGHT, "tm": 0, "type": "HS01", "wear": 0},
                    {"diameter": 0.4, "id": LEFT, "tm": 0, "type": "HS01", "wear": 0},
                ],
                "state": 0,
            },
            "plate": {"base": 4, "cur_id": "P0101", "mat": 1},
            "type": 1,
        },
        "fun": "27FF18FFF9CB7",
        "fun2": "1001A131F7",
        "gcode_file": "",
        "gcode_file_prepare_percent": "0",
        "gcode_state": "IDLE",
        "heatbreak_fan_speed": "0",
        "hms": [],
        "home_flag": -1066934785,
        "hw_switch_state": 1,
        "ipcam": {"ipcam_dev": "1", "ipcam_record": "enable", "resolution": "1080p", "timelapse": "disable"},
        "job_attr": 18,
        "job_id": "0",
        "layer_num": 0,
        "lights_report": [
            {"mode": "on", "node": "chamber_light"},
            {"mode": "flashing", "node": "work_light"},
            {"mode": "on", "node": "chamber_light2"},
        ],
        "mapping": [],
        "mc_percent": 0,
        "mc_print_stage": "1",
        "mc_remaining_time": 0,
        "model_id": "",
        "nozzle_diameter": "0.4",
        "nozzle_type": "hardened_steel",
        "plate_idx": 1,
        "print_error": 0,
        "print_type": "idle",
        "profile_id": "0",
        "project_id": "0",
        "s_obj": [],
        "sdcard": True,
        "spd_lvl": 2,
        "spd_mag": 100,
        "stat": "16382181F0",
        "stg": [],
        "stg_cur": 255,
        "subtask_id": "0",
        "subtask_name": "",
        "task_id": "6200",
        "total_layer_num": 0,
        "upgrade_state": {  # dis_state 1: there is an update, 2: it is being installed, 3: it is done
            "consistency_request": False, "dis_state": 0, "force_upgrade": False, "message": "", "module": "",
            "new_version_state": 2, "progress": "0", "status": "IDLE",
        },
        "vir_slot": [_holder(254), _holder(255)],
        "wifi_signal": "-46dBm",
    }


def merge(old: dict[str, Any], new: dict[str, Any]) -> None:
    """Write `new` into `old`, block by block."""
    for key, value in new.items():
        if isinstance(value, dict) and isinstance(old.get(key), dict):
            merge(old[key], value)
        else:
            old[key] = deepcopy(value)


def changes(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    """Return what an incremental status holds: changed values, lists as a whole."""
    found = {}
    for key, value in new.items():
        if isinstance(value, dict) and isinstance(old.get(key), dict):
            if part := changes(old[key], value):
                found[key] = part
        elif key not in old or old[key] != value:
            found[key] = deepcopy(value)
    return found


def storage_path(url: Any) -> str | None:
    """Return the path on the USB stick that a start command names, or None for another place."""
    for start in ("file:///media/usb0/", "ftp:///", "ftp://"):
        if isinstance(url, str) and url.startswith(start):
            return "/" + unquote(url.removeprefix(start))
    return None


class FakeStorage:
    """The USB stick, seen through FTPS: what `client.ftp_connection()` returns.

    bambu_lab uses it in worker threads.
    """

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.log: list[str] = []
        self.reachable = True
        self.fail_uploads = False
        self._hold_at: int | None = None
        self._go_on = threading.Event()
        self.held = threading.Event()  # set once an upload stands still

    def connect(self) -> FakeStorage:
        """Open a connection."""
        if not self.reachable:
            raise OSError("no route to the printer")
        return self

    def put(self, path: str, data: bytes) -> None:
        """Lay a file on the stick."""
        self.files["/" + path.strip("/")] = data

    def hold(self, percent: int) -> None:
        """Let the next upload stand still at this percentage until `go_on`."""
        self._hold_at = percent
        self._go_on.clear()
        self.held.clear()

    def go_on(self) -> None:
        """Let a held upload finish."""
        self._hold_at = None
        self._go_on.set()

    # The part of ftplib.FTP_TLS that bambu_lab uses

    def size(self, path: str) -> int:
        self.log.append(f"SIZE {path}")
        if (data := self.files.get("/" + path.strip("/"))) is None:
            raise OSError(f"550 {path} not found")
        return len(data)

    def retrlines(self, command: str, callback: Callable[[str], None]) -> None:
        self.log.append(command)
        folder = "/" + command.removeprefix("LIST").strip().strip("/")
        for path, data in sorted(self.files.items()):
            parent, _, name = path.rpartition("/")
            if (parent or "/") == folder:
                callback(f"-rwxrwxrwx 1 user group {len(data)} Dec 30 12:00 {name}")

    def retrbinary(self, command: str, callback: Callable[[bytes], None]) -> None:
        self.log.append(command)
        callback(self.files["/" + command.removeprefix("RETR").strip().strip("/")])

    def storbinary_no_unwrap(
        self, command: str, file: Any, blocksize: int = 8192, callback: Callable[[bytes], None] | None = None
    ) -> None:
        self.log.append(command)
        path = "/" + command.removeprefix("STOR").strip().strip("/")
        total = file.seek(0, 2) or 1
        file.seek(0)
        data = b""
        while block := file.read(blocksize):
            if self._hold_at is not None and len(data) * 100 // total >= self._hold_at:
                self.held.set()
                self._go_on.wait(30)
            if self.fail_uploads:
                raise OSError("552 storage is full")
            data += block
            self.files[path] = data
            if callback:
                callback(block)

    def mkd(self, path: str) -> None:
        self.log.append(f"MKD {path}")

    def cwd(self, path: str) -> None:
        raise OSError("550 no such folder")

    def quit(self) -> None:
        pass


class FakeMqtt:
    """The part of paho's Client that bambu_lab uses. Each (re)load of its entry makes a new one."""

    def __init__(self, printer: FakePrinter) -> None:
        self.printer = printer
        self.up = False
        self.on_connect: Callable[..., None] | None = None
        self.on_connect_fail: Callable[..., None] | None = None
        self.on_disconnect: Callable[..., None] | None = None
        self.on_message: Callable[..., None] | None = None

    def connect(self, host: str, port: int = 8883, keepalive: int = 60) -> None:
        if not self.printer.reachable:
            raise ConnectionRefusedError("the printer is off")
        self.up = True
        self.printer.connections.append(self)
        self.on_connect(self, None, {}, _reason("Success"), None)

    def disconnect(self) -> None:
        self._down("Success")
        if self in self.printer.connections:
            self.printer.connections.remove(self)

    def _down(self, reason: str) -> None:
        if self.up:
            self.up = False
            self.on_disconnect(self, None, None, _reason(reason), None)

    def publish(self, topic: str, payload: str) -> Any:
        """Answer like paho: 0 is handed over, 4 is no connection, and then the message is gone."""
        if not self.up:
            return SimpleNamespace(rc=4)
        self.printer.take(json.loads(payload))
        return SimpleNamespace(rc=0)

    def subscribe(self, topic: str) -> None:
        pass

    def loop_forever(self, retry_first_connection: bool = True) -> None:
        """Return at once: messages do not come from this thread."""

    def loop_stop(self) -> None:
        pass

    def reconnect_delay_set(self, min_delay: int = 1, max_delay: int = 120) -> None:
        pass

    def tls_set_context(self, context: Any) -> None:
        pass

    def tls_set(self) -> None:
        pass

    def tls_insecure_set(self, value: bool) -> None:
        pass

    def username_pw_set(self, username: str, password: str | None = None) -> None:
        pass


def _reason(name: str) -> Any:
    from paho.mqtt.packettypes import PacketTypes
    from paho.mqtt.reasoncodes import ReasonCode

    kind = PacketTypes.CONNACK if name == "Success" else PacketTypes.DISCONNECT
    return ReasonCode(kind, name)


class FakePrinter:
    """One simulated H2D. Everything in it runs on the event loop, except `take`."""

    reply_after = 0.2  # printer seconds
    heartbeat = 5.0  # loop seconds, not scaled: the printer never stops talking

    def __init__(
        self, loop: Any, serial: str = "MOCK-H2D", *, pace: float = 0.002, threaded: bool = False
    ) -> None:
        """`threaded` hands messages over in a thread of their own, as paho does."""
        self.loop = loop
        self.serial = serial
        self.pace = pace
        self.status = first_status()
        self.storage = FakeStorage()
        self.connections: list[FakeMqtt] = []
        self.published: list[dict[str, Any]] = []
        self.violations: list[str] = []

        self.reachable = True
        self.silent = False
        self.refuse: dict[str, dict[str, Any]] = {}
        self.no_reply: set[str] = set()
        self.no_effect: set[str] = set()
        self.fault: int | None = None
        self.layers = 200
        self.layer_seconds: float | None = None  # None: a print stays in its first layer until `finish`

        self._sent: dict[str, Any] = {}
        self._messages = 0
        self._last_id = 0
        self._timers: set[Any] = set()
        self._warming = False
        self._question: Callable[[], None] | None = None  # goes on with the script that asked
        self._answer: str | None = None
        self._stop_job: Callable[[], None] = lambda: None
        self._thread = ThreadPoolExecutor(1, "fake-printer") if threaded else None
        self._beat = loop.call_later(self.heartbeat, self._heartbeat)

    # The connection

    def connection(self) -> FakeMqtt:
        """Return the MQTT client for a bambu_lab that starts."""
        return FakeMqtt(self)

    def close(self) -> None:
        """Stop everything."""
        self._beat.cancel()
        for timer in self._timers:
            timer.cancel()
        self._timers.clear()
        self.storage.go_on()
        if self._thread is not None:
            self._thread.shutdown()

    def drop(self) -> None:
        """Break the connection without a goodbye."""
        self.reachable = self.storage.reachable = False
        for mqtt in self.connections:
            mqtt._down("Unspecified error")

    def reconnect(self) -> None:
        """Let bambu_lab in again; paho does that by itself after a drop."""
        self.reachable = self.storage.reachable = True
        for mqtt in self.connections:
            if not mqtt.up:
                mqtt.up = True
                mqtt.on_connect(mqtt, None, {}, _reason("Success"), None)

    def watchdog(self) -> None:
        """Do what bambu_lab does after a minute without a message."""
        for mqtt in self.connections:
            mqtt.on_connect.__self__._on_watchdog_fired()

    def take(self, message: dict[str, Any]) -> None:
        """Receive a message, in whichever thread bambu_lab sends it."""
        self.published.append(message)
        self.loop.call_soon_threadsafe(self._receive, message)

    def commands(self, command: str | None = None, section: str = "print") -> list[dict[str, Any]]:
        """Return the commands sent so far, oldest first."""
        bodies = [message[section] for message in self.published if section in message]
        return [body for body in bodies if command is None or body.get("command") == command]

    def deliver(self, message: dict[str, Any]) -> None:
        """Send any message to bambu_lab."""
        if self.silent:
            return
        payload = json.dumps(message).encode()
        if self._thread is not None:
            self._thread.submit(self._hand_over, payload)
        else:
            self._hand_over(payload)

    def _hand_over(self, payload: bytes) -> None:
        message = SimpleNamespace(topic=f"device/{self.serial}/report", payload=payload)
        for mqtt in list(self.connections):
            if mqtt.up:
                mqtt.on_message(mqtt, None, message)

    def _status_message(self, fields: dict[str, Any], *, full: bool) -> None:
        self._messages += 1
        header = {"command": "push_status", "msg": 0 if full else 1, "sequence_id": str(self._messages)}
        self.deliver({"print": {**fields, **header}})

    def push(self) -> None:
        """Send what has changed since the last message."""
        if fields := changes(self._sent, self.status):
            self._sent = deepcopy(self.status)
            self._status_message(fields, full=False)

    def _heartbeat(self) -> None:
        self._status_message({"wifi_signal": self.status["wifi_signal"]}, full=False)
        self._beat = self.loop.call_later(self.heartbeat, self._heartbeat)

    # Time

    def after(self, seconds: float, action: Callable[[], None]) -> None:
        """Do something later, in the printer's time."""

        def run() -> None:
            self._timers.discard(timer)
            action()

        timer = self.loop.call_later(seconds * self.pace, run)
        self._timers.add(timer)

    def play(self, steps: Steps, delay: float = 0.0) -> Callable[[], None]:
        """Run a script: it changes the status and yields the seconds until it goes on. Return a way to stop it."""
        stopped = False

        def step() -> None:
            if stopped:
                return
            pause = next(steps, None)
            self.push()
            if pause == ASK:
                self._question = step
            elif pause is not None:
                self.after(pause, step)

        def stop() -> None:
            nonlocal stopped
            stopped = True

        self.after(delay, step)
        return stop

    # Commands

    def _receive(self, message: dict[str, Any]) -> None:
        for section, body in message.items():
            command = body.get("command")
            if self.silent:
                return
            if command == "get_version":
                answer = {**self._version(), "sequence_id": body["sequence_id"]}
                self.after(0, lambda: self.deliver({"info": answer}))
            elif command == "pushall":
                self.after(0, self._push_all)
            elif section != "pushing":
                self._obey(section, command, body)

    def _obey(self, section: str, command: str, body: dict[str, Any]) -> None:
        self._check(command, body)
        answer: dict[str, Any] = {"result": "success", "reason": "success"}
        steps = None
        try:
            if (refusal := self.refuse.get(command, self.refuse.get("*"))) is not None:
                raise Refusal(**{"reason": "refused", **refusal})
            if not self.no_effect & {command, "*"}:
                steps = getattr(self, f"_on_{command}", lambda _body: None)(body)
                if isinstance(steps, dict):
                    answer |= steps
                    steps = None
        except Refusal as refusal:
            answer = {"result": "fail", **refusal.fields}
        except Dropped:
            return
        if not self.no_reply & {command, "*"}:
            # The answer repeats the command.
            self.after(self.reply_after, lambda: self.deliver({section: {**body, **answer}}))
        self.after(self.reply_after, self.push)
        if steps is not None:
            stop = self.play(steps, 2 * self.reply_after)
            if command in ("project_file", "calibration"):
                self._stop_job = stop

    def _check(self, command: str, body: dict[str, Any]) -> None:
        """Note mistakes in our own commands. bambu_lab numbers all of its commands 0."""
        number = body.get("sequence_id")
        if number in ("0", 0):
            return
        wrong = self.violations.append
        if not isinstance(number, str) or not number.isdigit() or not 0 < int(number) < 20000:
            wrong(f"{command}: sequence_id {number!r}")
        elif int(number) == self._last_id:
            wrong(f"{command}: sequence_id {number} was used twice")
        else:
            self._last_id = int(number)
        if command == "project_file":
            if self.has_job:
                wrong("project_file: sent while a job exists")
            for key in ("timelapse", "bed_leveling", "flow_cali", "vibration_cali", "layer_inspect", "use_ams"):
                if not isinstance(body.get(key), bool):
                    wrong(f"project_file: {key} is not true or false")
            for key in ("auto_bed_leveling", "extrude_cali_flag", "nozzle_offset_cali"):
                if type(body.get(key)) is not int:
                    wrong(f"project_file: {key} is not a number")
            flat, pairs = body.get("ams_mapping") or [], body.get("ams_mapping2") or []
            if len(flat) != len(pairs) or {254, 255} & set(flat):
                wrong(f"project_file: mapping {flat} {pairs}")
        if command in ("set_nozzle_temp", "select_extruder") and body.get("extruder_index") not in (0, 1):
            wrong(f"{command}: extruder_index {body.get('extruder_index')!r}")

    def _version(self) -> dict[str, Any]:
        def module(name: str, serial: str, version: str, **more: str) -> dict[str, Any]:
            return {"name": name, "sn": serial, "sw_ver": version, "hw_ver": "N/A", **more}

        return {
            "command": "get_version",
            "module": [
                module("ota", self.serial, "01.04.20.00", product_name="Bambu Lab H2D"),
                *(
                    module(f"n3f/{unit['id']}", f"{self.serial}-AMS{unit['id']}", "02.00.19.47")
                    for unit in self.status["ams"]["ams"]
                ),
            ],
            "sequence_id": "0",
        }

    def _push_all(self) -> None:
        self._sent = deepcopy(self.status)
        self._status_message(deepcopy(self.status), full=True)

    # The state

    @property
    def has_job(self) -> bool:
        """Return True while a job exists. A paused one counts."""
        return self.status["gcode_state"] not in ("IDLE", "FINISH", "FAILED")

    @property
    def extruders(self) -> list[dict[str, Any]]:
        """Return the live entries of the right and the left extruder."""
        return self.status["device"]["extruder"]["info"]

    @property
    def moving(self) -> bool:
        """Return True while filament moves or the nozzle is switched."""
        return bool(self.status["device"]["extruder"]["state"] >> 12)

    def set(self, **fields: Any) -> None:
        """Change the status without sending it yet."""
        merge(self.status, fields)

    def report(self, **fields: Any) -> None:
        """Change the status by hand and send the change."""
        self.set(**fields)
        self.push()

    def set_extruder(self, number: int, **fields: Any) -> None:
        """Change one extruder and send the change."""
        self.extruders[number].update(fields)
        self.push()

    def set_nozzle(self, number: int, kind: str = "HS01", diameter: float = 0.4) -> None:
        """Put another nozzle in."""
        self.status["device"]["nozzle"]["info"][number].update(type=kind, diameter=diameter)
        self.push()

    def set_tray(self, unit: int, slot: int, tray: dict[str, Any]) -> None:
        """Change the spool in a tray (see `spool` and `no_spool`) or on a holder (unit 254, 255)."""
        if unit >= 254:
            self.status["vir_slot"][unit - 254] = {**tray, "id": str(unit)}
        else:
            ams = self.status["ams"]
            ams["ams"][unit]["tray"][slot] = {**tray, "id": str(slot)}
            bits = int(ams["tray_exist_bits"], 16) & ~(1 << unit * 4 + slot)
            ams["tray_exist_bits"] = f"{bits | (tray['state'] & 1) << unit * 4 + slot:x}"
        self.push()

    def dry(self, unit: int, minutes: int) -> None:
        """Start (or with 0 stop) drying in one AMS."""
        self.status["ams"]["ams"][unit]["dry_time"] = minutes
        self.push()

    def open_door(self, is_open: bool = True) -> None:
        """Open or close the front door."""
        bits = int(self.status["stat"], 16) & ~(1 << 23) | is_open << 23
        self.report(stat=f"{bits:X}")

    def set_storage(self, state: int) -> None:
        """0 no stick, 1 good, 2 faulty, 3 read only."""
        bits = int(self.status["aux"], 16) & ~(3 << 12) | state << 12
        self.report(aux=f"{bits:X}")

    def require_signing(self, required: bool = True) -> None:
        """Turn the Developer LAN mode off or on."""
        bits = int(self.status["fun"], 16) & ~SIGNING | required * SIGNING
        self.report(fun=f"{bits:X}")

    def raise_error(self, code: int) -> None:
        """Show an error; a running job is paused by it."""
        self.report(print_error=code, **({"gcode_state": "PAUSE"} if self.has_job else {}))

    def finish(self) -> None:
        """End the print well."""
        self._stop_job()
        self._cool_down()
        self.report(
            gcode_state="FINISH", print_type="idle", mc_percent=100, mc_remaining_time=0, stg_cur=255,
            layer_num=self.status["total_layer_num"],
        )

    def _cool_down(self) -> None:
        for number in (RIGHT, LEFT):
            self._target_nozzle(number, 0)
        self._target_bed(0)

    def _head(self, active: int, target: int, switch: int = 0, busy_with: int | None = None) -> None:
        """Set device.extruder.state."""
        loading = 0 if busy_with is None else busy_with << 15 | 1 << 19
        self.set(device={"extruder": {"state": 2 | active << 4 | target << 8 | switch << 12 | loading}})

    @property
    def _active(self) -> int:
        return self.status["device"]["extruder"]["state"] >> 4 & 0xF

    # Heat

    def _target_nozzle(self, number: int, target: int) -> None:
        extruder = self.extruders[number]
        extruder["temp"] = target << 16 | extruder["temp"] & 0xFFFF
        self._warm()

    def _target_bed(self, target: int) -> None:
        self._set_bed(self.status["device"]["bed_temp"] & 0xFFFF, target)
        self._warm()

    def _target_chamber(self, target: int) -> None:
        self._set_chamber(self.status["device"]["ctc"]["info"]["temp"] & 0xFFFF, target)
        self._warm()

    def _set_bed(self, current: int, target: int) -> None:
        packed = target << 16 | current
        self.set(
            bed_temper=float(current), bed_target_temper=float(target),
            device={"bed_temp": packed, "bed": {"info": {"temp": packed}, "state": 2 if target else 0}},
        )

    def _set_chamber(self, current: int, target: int) -> None:
        packed = target << 16 | current
        self.set(chamber_temper=float(current), device={"ctc": {"info": {"temp": packed}}})

    def _warm(self) -> None:
        if not self._warming:
            self._warming = True
            self.play(self._warming_steps(), 1)

    def _warming_steps(self) -> Steps:
        def closer(packed: int, step: int) -> tuple[int, int]:
            current, target = packed & 0xFFFF, packed >> 16
            goal = max(target, ROOM)
            return (min(current + step, goal) if current < goal else max(current - step, goal)), target

        while True:
            before = deepcopy(self.status["device"])
            for extruder in self.extruders:
                current, target = closer(extruder["temp"], 15)
                extruder["temp"] = target << 16 | current
            self._set_bed(*closer(self.status["device"]["bed_temp"], 5))
            self._set_chamber(*closer(self.status["device"]["ctc"]["info"]["temp"], 2))
            if self.status["device"] == before:
                self._warming = False
                return
            yield 2

    def _on_set_nozzle_temp(self, body: dict[str, Any]) -> None:
        if not 0 <= body["target_temp"] <= 350:
            raise Refusal("out of range")
        self._target_nozzle(body["extruder_index"], body["target_temp"])

    def _on_set_bed_temp(self, body: dict[str, Any]) -> None:
        self._target_bed(body["temp"])

    def _on_set_ctt(self, body: dict[str, Any]) -> dict[str, Any] | None:
        target = body["ctt_val"]
        if 0 < target < 40:  # the heater does not run below 40 °C
            self._target_chamber(0)
            return {"errno": -4}
        if target:
            self.set(device={"airduct": {"modeCur": 1}})  # it switches from cooling to heating by itself
        self._target_chamber(target)
        return None

    def _on_gcode_line(self, body: dict[str, Any]) -> None:
        for line in str(body.get("param")).splitlines():
            code, _, value = line.strip().partition(" S")
            if code == "M140" and value.isdigit():
                self._target_bed(int(value))

    # Nozzle and filament

    def _refuse_when_busy(self) -> None:
        if self.moving:
            raise Refusal("the tool head is busy")
        if self.status["gcode_state"] not in ("IDLE", "FINISH", "FAILED", "PAUSE"):
            raise Refusal("the printer is printing")

    def _on_select_extruder(self, body: dict[str, Any]) -> Steps:
        self._refuse_when_busy()
        return self._switch(body["extruder_index"])

    def _switch(self, number: int) -> Steps:
        if (before := self._active) == number:
            return
        self._head(before, number, switch=1)
        yield 2
        self._head(0xF, number, switch=2)
        yield 6
        self._head(number, number)

    def _on_ams_change_filament(self, body: dict[str, Any]) -> Steps:
        self._refuse_when_busy()
        unit, slot = body["ams_id"], body["slot_id"]
        if self.has_job and unit < 254:
            raise Refusal("the printer is printing")
        if unit < 254 and self.status["ams"]["ams"][unit]["dry_time"]:
            raise Refusal("", err_code=AMS_IS_DRYING, errno=-9)
        number = self._fed_by(unit)
        if slot == 255:
            holds_it = self.extruders[number]["info"] & 2 and self.extruders[number]["snow"] >> 8 == unit
            return self._change(number, None) if holds_it else iter(())
        if unit < 254 and not self.status["ams"]["ams"][unit]["tray"][slot]["state"] & 1:
            raise Refusal("the tray is empty")
        return self._change(number, (unit, slot))

    def _fed_by(self, unit: int) -> int:
        """Return the extruder that an AMS (`info` bits 8-11) or a holder feeds."""
        if unit >= 254:
            return LEFT if unit == 254 else RIGHT
        return int(self.status["ams"]["ams"][unit]["info"], 16) >> 8 & 0xF

    def _change(self, number: int, source: tuple[int, int] | None) -> Steps:
        """Pull back what is in a nozzle, then push the new filament in. `source` None only unloads."""
        yield from self._switch(number)  # a guess: the head has to use the nozzle it feeds
        extruder = self.extruders[number]
        nothing = (254 if number == LEFT else 255) << 8 | 255
        packed = nothing if source is None else source[0] << 8 | source[1]
        self._head(number, number, busy_with=number)
        self.set(ams_status=0x0102)
        if source is not None:
            extruder.update(snow=packed, star=packed)  # already now, while the old filament is still inside
        before = extruder["temp"] >> 16
        self._target_nozzle(number, max(before, 230))
        yield 15
        if extruder["info"] & 2:
            self.set(ams_status=0x0103)
            yield 3
            self.set(ams_status=0x0104)
            yield 12
            self._sensor(number, False)
            extruder.update(snow=packed, star=packed)
            yield 3
        if source is not None:
            self.set(ams_status=0x0105)
            yield 12
            self._sensor(number, True)
            self._answer = None if source[0] >= 254 and not self.has_job else "done"
            while self._answer != "done":
                self.set(print_error=FEED_BY_HAND[number])
                yield ASK
                self.set(print_error=0)
                yield 5
            self.set(ams_status=0x0107)
            yield 10
        self._target_nozzle(number, before)
        self._head(number, number)
        from_ams = any(entry["info"] & 2 and entry["snow"] >> 8 < 254 for entry in self.extruders)
        self.set(ams_status=0x0300 if from_ams else 0)

    def _sensor(self, number: int, filament: bool) -> None:
        self.extruders[number]["info"] = 1102 if filament else 1048
        bits = self.status["hw_switch_state"] & ~(1 << number)
        self.set(hw_switch_state=bits | filament << number)

    def _on_ams_control(self, body: dict[str, Any]) -> Steps | None:
        """`done` and `resume` (try again) answer the question that is shown."""
        self._answer = body["param"]
        if self._question is not None:
            question, self._question = self._question, None
            self.after(1, question)
            return None
        return self._go_on() if self.status["gcode_state"] == "PAUSE" else self._clear()

    def _on_ams_filament_drying(self, body: dict[str, Any]) -> None:
        self.dry(body["ams_id"], int(body["duration"]) * 60 if body["mode"] else 0)

    # Jobs

    def _on_calibration(self, body: dict[str, Any]) -> Steps:
        self._refuse_when_busy()
        option = body["option"]
        if self.has_job:
            raise Refusal("the printer has a job")
        if not option or option & ~62:
            raise Refusal("option not supported")
        stages = {2: 1, 4: 3, 8: 25, 16: 39, 32: 40}
        return self._calibrate([stage for bit, stage in stages.items() if option & bit])

    def _calibrate(self, stages: list[int]) -> Steps:
        self.set(
            gcode_state="PREPARE", print_type="system", gcode_file="/usr/etc/print/auto_cali_for_user.gcode",
            subtask_name="auto_cali_for_user", task_id=self._next_task(), stg=[13, *stages], stg_cur=13,
            mc_percent=0, mapping=[],
        )
        yield 3
        self.set(gcode_state="RUNNING")
        yield 10
        for done, stage in enumerate(stages, 1):
            self.set(stg_cur=stage)
            yield 120
            self.set(mc_percent=done * 100 // len(stages))
        self.set(gcode_state="FINISH", print_type="idle", stg_cur=0)

    def _next_task(self) -> str:
        return str(int(self.status["task_id"]) + 1)

    def _on_project_file(self, body: dict[str, Any]) -> Steps:
        if self.has_job or self.moving or self.status["print_error"]:
            raise Refusal("the printer is busy", err_code=BUSY)
        return self._print(body)

    def _print(self, body: dict[str, Any]) -> Steps:
        sources = [(pair["ams_id"], pair["slot_id"]) for pair in body.get("ams_mapping2", [])] or [
            (flat >> 2, flat & 3) if flat >= 0 else (255, 255) for flat in body.get("ams_mapping", [])
        ]
        plate = int(body["param"].removeprefix("Metadata/plate_").removesuffix(".gcode"))
        self.set(
            gcode_state="PREPARE", print_type="local", gcode_file=f"/data/{body['param']}", plate_idx=plate,
            subtask_name=body.get("subtask_name", ""), task_id=self._next_task(), job_id="0",
            project_id=body.get("project_id", "0"), subtask_id=body.get("subtask_id", "0"),
            mapping=[unit << 8 | slot for unit, slot in sources], gcode_file_prepare_percent="0",
            mc_percent=0, mc_remaining_time=0, layer_num=0, total_layer_num=0, stg=[], stg_cur=255,
        )
        yield 3
        if storage_path(body.get("url")) not in self.storage.files:
            self.set(gcode_state="FAILED", print_type="idle", print_error=FILE_MISSING)
            return
        self.set(gcode_file_prepare_percent="100", stg=[2, 24, 11, 1], stg_cur=2)
        self._target_bed(70)
        yield 10
        for unit, slot in dict.fromkeys(source for source in sources if source != (255, 255)):
            extruder = self.extruders[self._fed_by(unit)]
            if not extruder["info"] & 2 or extruder["snow"] != unit << 8 | slot:
                self.set(stg_cur=24)
                yield from self._change(self._fed_by(unit), (unit, slot))
            self._target_nozzle(self._fed_by(unit), 220)
        self.set(gcode_state="RUNNING", stg_cur=11)
        yield 5
        if self.fault is not None:
            self.raise_error(self.fault)
            while self.status["gcode_state"] == "PAUSE":
                yield 1
        self.set(stg_cur=1)
        yield 30
        self.set(stg_cur=0, layer_num=1, total_layer_num=self.layers, mc_remaining_time=self.layers // 2)
        while self.layer_seconds is not None:
            yield self.layer_seconds
            if self.status["gcode_state"] != "RUNNING":
                continue
            if (layer := self.status["layer_num"]) == self.layers:
                self.finish()
                return
            left = self.layers - layer
            self.set(layer_num=layer + 1, mc_percent=layer * 100 // self.layers, mc_remaining_time=left // 2)

    def _on_pause(self, body: dict[str, Any]) -> None:
        if self.status["gcode_state"] != "RUNNING":
            raise Refusal("nothing is printing")
        self.set(gcode_state="PAUSE", stg_cur=16)

    def _on_resume(self, body: dict[str, Any]) -> Steps:
        if self.status["gcode_state"] != "PAUSE":
            raise Refusal("nothing is paused")
        self._needs_the_right_error(body)
        return self._go_on()

    def _on_ignore(self, body: dict[str, Any]) -> Steps:
        if "err" not in body:
            raise Dropped
        self._needs_the_right_error(body)
        self.fault = None
        return self._go_on()

    def _needs_the_right_error(self, body: dict[str, Any]) -> None:
        """An `err` that is not the shown error in decimal text (hex, for example) is silently dropped."""
        if "err" in body and body["err"] != str(self.status["print_error"]):
            raise Dropped

    def _go_on(self) -> Steps:
        """Continue a paused job. Trouble that is still there shows again a moment later."""
        yield 1
        self.set(print_error=0, gcode_state="RUNNING", stg_cur=0)
        if self.fault is not None:
            yield 1.5
            self.raise_error(self.fault)

    def _on_stop(self, body: dict[str, Any]) -> Steps:
        if not self.has_job:
            raise Refusal("nothing is printing")
        self._needs_the_right_error(body)
        self._stop_job()
        return self._cancel()

    def _cancel(self) -> Steps:
        yield 1.5
        self._cool_down()
        self.set(gcode_state="FAILED", print_type="idle", print_error=CANCELLED, stg_cur=255)
        yield 3
        self.set(print_error=0)

    def _on_clean_print_error(self, body: dict[str, Any]) -> Steps:
        if type(body.get("print_error")) is not int or body["print_error"] != self.status["print_error"]:
            raise Dropped
        return self._clear()

    def _clear(self) -> Steps:
        """Take the message away. A paused job stays paused."""
        yield 0.5
        self.set(print_error=0)

    # What bambu_lab itself sends

    def _on_ledctrl(self, body: dict[str, Any]) -> None:
        for light in self.status["lights_report"]:
            if light["node"] == body["led_node"]:
                light["mode"] = body["led_mode"]

    def _on_print_speed(self, body: dict[str, Any]) -> None:
        self.set(spd_lvl=int(body["param"]))


def entry_data(printer: FakePrinter) -> dict[str, Any]:
    """Return the config entry of bambu_lab for this printer. "MOCK-…" makes bambu_lab stay off the network."""
    return {
        "title": printer.serial,
        "unique_id": printer.serial,
        "version": 3,
        "data": {"device_type": "H2D", "serial": printer.serial},
        "options": {
            "name": printer.serial,
            "region": "",
            "email": "",
            "username": "",
            "auth_token": "",
            "host": "",
            "local_mqtt": True,
            "access_code": "",
            "print_cache_count": -1,
            "timelapse_cache_count": 0,
            "usage_hours": 0,
            "register_cards": False,
            "enable_camera": False,
        },
    }


def install(*printers: FakePrinter, patch: Callable[[Any, str, Any], None] = setattr) -> None:
    """Let bambu_lab find these printers. `patch` is monkeypatch.setattr in a test, to undo it afterwards."""
    from custom_components.bambu_lab.pybambu import bambu_client, models

    by_serial = {printer.serial: printer for printer in printers}
    client = bambu_client.BambuClient
    create = client.__init__

    def create_with_storage(self: Any, config: dict[str, Any]) -> None:
        create(self, config)
        self._enable_ftp = True  # bambu_lab switches it off for "MOCK-…"

    patch(client, "__init__", create_with_storage)
    patch(client, "ftp_connection", lambda self: by_serial[self._serial].storage.connect())
    patch(bambu_client, "MockMQTTClient", lambda serial: by_serial[serial].connection())
    # bambu_lab waits minutes for a file to appear on the printer.
    pace = printers[0].pace
    waits = SimpleNamespace(
        sleep=lambda seconds: time.sleep(seconds * pace), time=time.time, monotonic=time.monotonic
    )
    patch(models, "time", waits)
