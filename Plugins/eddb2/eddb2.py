#!/usr/bin/env python3
"""eddb2 plugin for EDDiscovery: links your commander to your eddb2 account.

EDDiscovery starts this program when its panel opens and stops it when the
panel closes. They talk over a local ZeroMQ socket (class Edd): EDDiscovery
says when the game wrote to its journal, and draws the panel.

Each feature has its own setting in the panel:

- Your location (on by default): the system, and station while docked
  (Location, FSDJump, CarrierJump, Docked, Undocked).
- Your ship (on by default): the Loadout event, for cargo, jump range and pad.
- Your plotted route (on by default): the systems of NavRoute only.
- Your EDDN messages (off by default): when and where of what EDDiscovery
  sends to EDDN, so eddb2 can find your own messages in its EDDN log.
- While you fly a flight plan (on by default): the next stop's system is
  copied to the clipboard each time you reach a stop.
- Copy buttons (on by default, but only used once you turn it on in your eddb2
  account): a name you copy on eddb2 goes to this computer's clipboard.

Your commander's name isn't sent unless you turn that on: the plugin makes a
random ID for each commander and sends that instead.
"""

import json
import logging
import logging.handlers
import os
import queue
import random
import re
import secrets
import sys
import threading
import time
import webbrowser
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests
import zmq

import clipboard

VERSION = "0.1.0"
AGENT = f"eddb2-edd/{VERSION}"
DEFAULT_URL = "https://eddb2.io"
RELEASES = "https://github.com/stroebs/eddb2-eddiscovery-plugin/releases"
OTHER = "eddb2-edmc"  # the program this one stands by for
OTHER_EVERY = 60  # seconds between asking whether it is connected
STANDING_BY = "Standing by: EDMC is connected to eddb2"
NOT_USED = "Not used: another program is your data source"
CHECK_AGAIN = 3600  # seconds between asking whether an unsupported version is supported after all
SILENCE = 300  # seconds without a word from EDDiscovery before taking it to be gone

EVENTS = {"Location", "FSDJump", "CarrierJump", "Docked", "Undocked"}
# The events EDDiscovery also sends to EDDN: only when and where.
MARKS = {
    "Scan", "SAASignalsFound", "Market", "Outfitting", "Shipyard", "FCMaterials", "ApproachSettlement",
    "CodexEntry", "FSSAllBodiesFound", "FSSBodySignals", "FSSDiscoveryScan", "FSSSignalDiscovered",
    "NavBeaconScan", "ScanBaryCentre", "DockingGranted", "DockingDenied",
}  # fmt: skip
FIELDS = ("event", "timestamp", "StarSystem", "SystemAddress", "Docked", "StationName", "MarketID")
MARK_FIELDS = ("event", "timestamp", "StarSystem", "SystemName", "System", "SystemAddress", "MarketID")
SHIP_NAMES = ("ShipName", "ShipIdent")  # free text, so only sent along with the commander's name

# The connection to eddb2 (see Plugin.link). The site sends something every 15 s.
LINK_QUIET = 45  # seconds without hearing anything before connecting again
LINE_MAX = 4096  # the longest line taken from it, in bytes

# The clipboard is written, never read. What goes in comes from the site, so
# it's checked here too, as if the site couldn't be trusted: see copyable().
COPY_MAX = 100  # characters; the longest station name is 72
COPY_PUNCTUATION = set(" '\u2019().,+*/#:[]!?-")
COPY_RATE = (10, 10.0)  # at most this many copies from the site in this many seconds

logger = logging.getLogger("eddb2")


def data_dir() -> Path:
    """Where the settings and the log live: not in the plugin's own folder,
    which an update replaces."""
    base = os.environ.get("LOCALAPPDATA")
    return Path(base) / "eddb2" if base else Path.home() / ".eddb2"


def copyable(text: Any) -> bool:
    """Whether text may go in the clipboard: only what a system or station
    name looks like. One line, so pasting it never runs anything by itself,
    and nothing with a meaning to a shell, a spreadsheet or a browser."""
    return (
        isinstance(text, str)
        and 0 < len(text) <= COPY_MAX
        and text == text.strip()
        and all(c.isalpha() or c in "0123456789" or c in COPY_PUNCTUATION for c in text)
        and text[0] not in "+-"
        and "//" not in text
        and not re.search(r"\bwww\.", text, re.IGNORECASE)
    )


def trusted(url: str) -> bool:
    """Whether what comes from this site may go in the clipboard: not over
    plain http, where anyone on the way could change it (this computer aside)."""
    u = urlsplit(url)
    return u.scheme == "https" or (u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1", "::1"))


class Settings:
    """Kept in a file, written each time something changes."""

    DEFAULTS: dict[str, Any] = {
        "key": "", "url": DEFAULT_URL, "cmdr_ids": {},
        "position": True, "ship": True, "route": True, "copy_next": True, "take_copies": True,
        "eddn": False, "name": False,
    }  # fmt: skip

    def __init__(self, path: Path) -> None:
        self.path = path
        self.values = dict(self.DEFAULTS, cmdr_ids={})
        try:
            stored = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            logger.exception("couldn't read the settings; using the defaults")
            return
        if isinstance(stored, dict):
            self.values.update({k: v for k, v in stored.items() if k in self.DEFAULTS and type(v) is type(self.DEFAULTS[k])})

    def __getitem__(self, name: str) -> Any:
        return self.values[name]

    def set(self, name: str, value: Any) -> None:
        self.values = {**self.values, name: value}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.values, indent=2), encoding="utf-8")
        tmp.replace(self.path)  # never half a file

    def cmdr_id(self, cmdr: str) -> str:
        if cmdr not in self["cmdr_ids"]:
            self.set("cmdr_ids", {**self["cmdr_ids"], cmdr: secrets.token_hex(8)})
        return self["cmdr_ids"][cmdr]


class Edd:
    """The connection to EDDiscovery: JSON messages over a local socket. Only
    used from the main thread. Described in EDDiscovery's ZMQInterface.txt."""

    def __init__(self, port: str) -> None:
        self.socket = zmq.Context.instance().socket(zmq.DEALER)
        self.socket.setsockopt(zmq.LINGER, 500)
        self.socket.connect(f"tcp://127.0.0.1:{int(port)}")

    def send(self, requesttype: str, **fields: Any) -> None:
        self.socket.send_string(json.dumps({"requesttype": requesttype, **fields}))

    def receive(self, ms: int) -> dict[str, Any] | None:
        if not self.socket.poll(ms):
            return None
        try:
            message = json.loads(self.socket.recv_string())
        except ValueError:
            logger.warning("couldn't read a message from EDDiscovery")
            return {}
        return message if isinstance(message, dict) else {}

    def close(self) -> None:
        self.socket.close()


class Journal:
    """Reads what the game adds to its journal. EDDiscovery's own copies of
    the events are reshaped, so the file itself is read."""

    def __init__(self) -> None:
        self.path = ""
        self.offset = 0

    def new_lines(self, path: str) -> list[str]:
        """The lines added since the last call; all of them for another file."""
        offset = self.offset if path == self.path else 0
        with open(path, "rb") as f:
            f.seek(offset)
            data = f.read()
        data = data[: data.rfind(b"\n") + 1]  # the game may be halfway through a line
        self.path, self.offset = path, offset + len(data)
        return data.decode("utf-8", "replace").splitlines()


class Game:
    """What the journal says about the session: who, where and in which ship."""

    def __init__(self) -> None:
        self.cmdr = ""
        self.beta = False
        self.place: dict[str, Any] = {}  # as a Location event
        self.loadout: dict[str, Any] = {}

    def update(self, e: dict[str, Any]) -> None:
        ev = e.get("event")
        if ev == "Fileheader":
            self.beta = any(w in str(e.get("gameversion", "")).lower() for w in ("beta", "alpha"))
        elif ev in ("Commander", "LoadGame"):
            name = str(e.get("Name") or e.get("Commander") or "")
            if name != self.cmdr:
                self.cmdr, self.place, self.loadout = name, {}, {}
        elif ev == "Loadout":
            self.loadout = e
        elif ev == "Undocked":
            self.place.update(Docked=False, StationName="", MarketID=0, timestamp=e.get("timestamp"))
        elif ev in EVENTS:
            self.place = {
                "event": "Location", "timestamp": e.get("timestamp"),
                "StarSystem": e.get("StarSystem") or self.place.get("StarSystem"),
                "SystemAddress": e.get("SystemAddress") or self.place.get("SystemAddress"),
                "Docked": ev == "Docked" or bool(e.get("Docked")),
                "StationName": e.get("StationName") or "", "MarketID": e.get("MarketID") or 0,
            }  # fmt: skip


class Plugin:
    # name, setting, what the panel says
    BOXES = (
        ("CBNAME", "name", "Send commander and ship names (off: random ID only)"),
        ("CBPOSITION", "position", "Send location (system and docked station)"),
        ("CBSHIP", "ship", "Send ship loadout"),
        ("CBROUTE", "route", "Send plotted route (systems only)"),
        ("CBEDDN", "eddn", "Find my EDDN messages (sends time and place of EDDN uploads)"),
        ("CBNEXT", "copy_next", "Copy the next flight plan stop (needs location)"),
        ("CBCOPIES", "take_copies", "Let eddb2's copy buttons copy to this computer (enable in your eddb2 account first)"),
    )

    def __init__(self, edd: Edd, settings: Settings) -> None:
        self.edd = edd
        self.settings = settings
        self.journal = Journal()
        self.game = Game()
        self.asked_since: str | None = None  # waiting for EDDiscovery's copy of the journal, for events from this time on
        self.copy_seen = ("", 0)  # its first line, and how many of its lines were handled
        self.sent_place: dict[str, Any] = {}
        self.sent_ship: dict[str, Any] = {}
        self.queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self.ui: queue.Queue[Callable[[], None]] = queue.Queue()  # work for the main thread, the only one to use edd
        self.link_changed = threading.Event()  # the settings changed, or the panel is closing
        self.stopping = False
        self.outdated = False  # the site no longer supports this version: do nothing
        self.standing_by = False  # EDMC is connected: it reports, not this
        self.copied_at: list[float] = []  # when the last copies from the site came
        self.last_next: tuple | None = None  # the flight plan's next stop, as last copied

    # ------------------------------------------------------------- the panel

    def draw(self) -> None:
        s = self.settings
        y = 6

        def add(name: str, kind: str, text: str, x: int, w: int, tip: str = "", more: str = "", h: int = 20) -> None:
            self.edd.send("uiadd", controldefinitions=[f'{name},{kind},"{text}",{x},{y},{w},{h},"{tip}"{more}'])

        add("STATUS", "Label", "Starting", 8, 600)
        add("UPDATE", "Button", "Get the latest version", 612, 160)
        self.edd.send("uivisible", control="UPDATE", state=False)
        y += 28
        add("LKEY", "Label", "API key", 8, 100)
        add("KEY", "TextBox", "", 112, 380, "From your eddb2 account page")
        add("HASKEY", "Label", self.key_text(), 500, 270)
        y += 26
        add("LURL", "Label", "Site", 8, 100)
        add("URL", "TextBox", s["url"].replace('"', ""), 112, 380, "Default: https://eddb2.io")
        y += 26
        add("LID", "Label", "Commander ID", 8, 100)
        add("ID", "TextBox", "", 112, 380, "Use the same ID in EDMC and on other computers")
        add("SAVE", "Button", "Save", 500, 80, "Save key, site and commander ID")
        add("ACCOUNT", "Button", "My eddb2 account", 588, 140, "Open in browser")
        y += 32
        for name, setting, text in self.BOXES:
            add(name, "CheckBox", text, 8, 760, "", f",{int(s[setting])}")
            y += 22
        y += 6
        add("LOG", "RichTextBox", "", 8, 760, "Log", h=140)

    def key_text(self) -> str:
        key = self.settings["key"]
        return f"Saved key ends in {key[-4:]}" if key else "No key saved"

    def status(self, text: str) -> None:
        if self.outdated:
            text = f"Version {VERSION} is no longer supported. Update the plugin."
        self.ui.put(lambda: self.edd.send("uiset", control="STATUS", value=text))

    def say(self, text: str) -> None:
        """One line in the panel's log, and in the log file."""
        logger.info(text)
        self.ui.put(lambda: self.edd.send("uiaddtext", control="LOG", value=f"{time.strftime('%H:%M:%S')} {text}\r\n"))

    def on_ui(self, control: str) -> None:
        if control == "SAVE":
            for box in ("KEY", "URL", "ID"):
                self.edd.send("uiget", control=box)  # answered in on_value
        elif control == "ACCOUNT":
            webbrowser.open(f"{self.settings['url']}/account")
        elif control == "UPDATE":
            webbrowser.open(RELEASES)  # always the plugin's own page, not one the site names
        elif any(control == name for name, _, _ in self.BOXES):
            self.edd.send("uiget", control=control)

    def on_value(self, control: str, value: Any) -> None:
        """What a control holds, after on_ui asked."""
        text = str(value if value is not None else "").strip()
        for name, setting, _ in self.BOXES:
            if control == name:
                self.settings.set(setting, text.lower() in ("1", "true", "checked"))
                self.changed()
                return
        if control == "KEY" and text:
            self.settings.set("key", text)
            self.edd.send("uiset", control="KEY", value="")
            self.edd.send("uiset", control="HASKEY", value=self.key_text())
            self.say("key saved")
            self.changed()
        elif control == "URL":
            url = (text or DEFAULT_URL).rstrip("/")
            if url == self.settings["url"]:
                return
            if not trusted(url):
                self.say("site must start with https://")
                self.edd.send("uiset", control="URL", value=self.settings["url"])
                return
            self.settings.set("url", url)
            self.changed()
        elif control == "ID" and self.game.cmdr and text.lower() != self.settings.cmdr_id(self.game.cmdr):
            if re.fullmatch(r"[0-9a-f]{16}", text.lower()):
                self.settings.set("cmdr_ids", {**self.settings["cmdr_ids"], self.game.cmdr: text.lower()})
                self.say("commander ID saved")
                self.changed()
            else:
                self.say("commander ID must be 16 hexadecimal digits; not changed")
            self.show_id()

    def show_id(self) -> None:
        if self.game.cmdr:
            self.edd.send("uiset", control="ID", value=self.settings.cmdr_id(self.game.cmdr))

    def changed(self) -> None:
        """The settings changed: connect again, and report afresh."""
        self.link_changed.set()
        self.report_afresh()

    def report_afresh(self) -> None:
        self.sent_place, self.sent_ship = {}, {}
        self.report()

    # ------------------------------------------------------------ the journal

    def on_message(self, m: dict[str, Any]) -> bool:
        """Handles a message from EDDiscovery. False when it's time to stop."""
        kind = m.get("responsetype")
        if kind == "terminate":
            return False
        if kind == "start":
            logger.info("EDDiscovery %s, API %s", m.get("eddversion"), m.get("apiversion"))
            if m.get("historylength"):
                self.edd.send("journal", last=0)
        elif kind == "historyload" and not self.journal.path:
            # Later on the game's own file says more: this also comes when the
            # user looks at another commander, who isn't the one playing.
            self.edd.send("journal", last=0)
        elif kind == "journalpush":
            self.on_push(m.get("journalEntry") or {})
        elif kind == "journal":
            self.on_journal(m.get("journal") or [])
        elif kind == "uievent":
            self.on_ui(str(m.get("control")))
        elif kind == "uiget":
            self.on_value(str(m.get("control")), m.get("value"))
        return True

    def on_push(self, entry: dict[str, Any]) -> None:
        """The game wrote to its journal."""
        since = str(entry.get("EventTimeUTC") or "")
        path = str(entry.get("FullPath") or "")
        known = path == self.journal.path
        try:
            lines = self.journal.new_lines(path)
        except (OSError, ValueError):
            # Can't get at the file: ask EDDiscovery for its copy.
            if self.asked_since is None:
                self.asked_since = since
                self.edd.send("journal", last=0)
            return
        # A file seen for the first time also holds what came before this event.
        self.handle(lines, "" if known else since)

    def on_journal(self, lines: list[str]) -> None:
        """EDDiscovery's copy of the latest journal: for where things stand
        when it starts, or in place of the file."""
        if not lines or (self.asked_since is None and self.journal.path):
            self.asked_since = None
            return
        first, seen = self.copy_seen
        if first != lines[0]:
            seen = 0
        self.copy_seen = (lines[0], len(lines))
        since, self.asked_since = self.asked_since, None
        # Nothing new to pass on at the start: only where things stand.
        self.handle(lines[seen:], "9999" if since is None else since if seen == 0 else "")
        self.report()

    def handle(self, lines: list[str], since: str) -> None:
        """Takes in journal lines, and passes on those from `since` on."""
        cmdr = self.game.cmdr
        for line in lines:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if not isinstance(e, dict):
                continue
            self.game.update(e)
            if str(e.get("timestamp") or "") >= since:
                self.pass_on(e)
        if self.game.cmdr != cmdr:
            self.show_id()

    def put(self, event: dict[str, Any]) -> None:
        self.queue.put({"cmdr": self.game.cmdr, "event": event})

    def pass_on(self, e: dict[str, Any]) -> None:
        if self.game.beta or not self.game.cmdr or self.outdated or self.standing_by:
            return
        s, ev = self.settings, e.get("event")
        if ev in MARKS and s["eddn"]:
            self.put({k: e[k] for k in MARK_FIELDS if k in e})
        if ev == "Loadout" and s["ship"]:
            self.put(e)
            self.sent_ship = e
        elif ev in ("NavRoute", "NavRouteClear") and s["route"]:
            self.put(self.nav_route(e))
        elif ev in EVENTS and s["position"]:
            self.put({k: e[k] for k in FIELDS if k in e})
            self.sent_place = dict(self.game.place)

    def report(self) -> None:
        """Where things stand, if eddb2 wasn't told yet: after starting in the
        middle of a session, or a change in the settings."""
        g = self.game
        if g.beta or not g.cmdr or self.outdated or self.standing_by:
            return
        if self.settings["ship"] and g.loadout and g.loadout != self.sent_ship:
            self.put(g.loadout)
            self.sent_ship = g.loadout
        if self.settings["position"] and g.place.get("SystemAddress") and g.place != self.sent_place:
            self.put(dict(g.place))
            self.sent_place = dict(g.place)

    def nav_route(self, e: dict[str, Any]) -> dict[str, Any]:
        """The route plotted in the galaxy map: the systems only. The journal
        only says there is one; NavRoute.json beside it has the route."""
        out: dict[str, Any] = {"event": e.get("event"), "timestamp": e.get("timestamp")}
        if e.get("event") != "NavRoute":
            return out
        route = e.get("Route")
        if not route:
            folder = Path(self.journal.path).parent if self.journal.path else Path.home() / "Saved Games/Frontier Developments/Elite Dangerous"
            try:
                route = json.loads((folder / "NavRoute.json").read_text(encoding="utf-8")).get("Route")
            except (OSError, ValueError, AttributeError):
                logger.info("couldn't read NavRoute.json", exc_info=True)
        out["Route"] = [{"StarSystem": r.get("StarSystem"), "SystemAddress": r.get("SystemAddress")} for r in route or []]
        return out

    # ------------------------------------------------------ sending to eddb2

    def worker(self) -> None:
        """Runs in its own thread: sends what's queued, a burst at a time."""
        session = requests.Session()
        session.headers["User-Agent"] = AGENT
        pending: dict[str, list[dict[str, Any]]] = {}
        while not self.stopping:
            item = self.queue.get()
            pending.setdefault(item["cmdr"], []).append(item["event"])
            time.sleep(1)  # let a burst of events (e.g. Location and Docked) go in one request
            while not self.queue.empty():
                item = self.queue.get()
                pending.setdefault(item["cmdr"], []).append(item["event"])
            while pending and not self.stopping:
                for cmdr, events in list(pending.items()):
                    try:
                        done = self.send(session, cmdr, events[-500:])
                    except Exception:
                        logger.exception("sending failed")
                        done = True
                    if done:
                        del pending[cmdr]
                if pending:
                    time.sleep(30)

    def send(self, session: requests.Session, cmdr: str, events: list[dict[str, Any]]) -> bool:
        """Sends events to the site. False to try again later."""
        s = self.settings
        if self.outdated or self.standing_by:
            return True
        if not s["key"]:
            self.status("No API key: create one on your eddb2 account page")
            return True
        who = {"cmdr_id": s.cmdr_id(cmdr)}
        if s["name"]:
            who["cmdr"] = cmdr
        else:
            events = [{k: v for k, v in e.items() if k not in SHIP_NAMES} for e in events]
        try:
            r = session.post(
                f"{s['url']}/api/v1/plugin/events",
                headers={
                    "Authorization": f"Bearer {s['key']}",
                    "X-Eddb2-Copy": "1" if s["copy_next"] and trusted(s["url"]) else "0",
                    "X-Eddb2-EDDN": "1" if s["eddn"] else "0",
                },
                json={**who, "events": events},
                timeout=15,
            )
        except requests.RequestException as e:
            logger.info("couldn't reach the site: %s", e)
            self.status("Can't reach eddb2, retrying")
            return False
        if r.status_code == 401:
            self.status("API key rejected")
            return True
        if r.status_code == 426:
            self.set_outdated(True)
            self.link_changed.set()
            return True
        if not r.ok:
            logger.warning("the site answered %d: %s", r.status_code, r.text[:200])
            again = r.status_code >= 500 or r.status_code == 429
            self.status(f"eddb2 answered {r.status_code}" + (", retrying" if again else ""))
            return not again
        self.say("sent " + ", ".join(sorted({str(e.get("event")) for e in events})))
        try:
            answer = r.json()
        except ValueError:
            return True
        if isinstance(answer, dict) and answer.get("used") is False:
            self.status(NOT_USED)
            return True
        # Every address on the way, if the site redirected.
        self.follow_plan(answer, all(trusted(x.url) for x in [*r.history, r]))
        return True

    def follow_plan(self, answer: Any, secure: bool) -> None:
        """Copies the flight plan's next system when it changes."""
        nxt = answer.get("next") if isinstance(answer, dict) else None
        if not isinstance(nxt, dict):
            self.last_next = None
            return
        if nxt.get("done"):
            if self.last_next != ("done", nxt.get("plan")):
                self.last_next = ("done", nxt.get("plan"))
                self.status("Flight plan done")
            return
        system, station = nxt.get("system") or "", nxt.get("station") or ""
        key = (nxt.get("plan"), system, station)
        if not system or key == self.last_next:
            return
        self.last_next = key
        if not (secure and copyable(system) and (not station or copyable(station))):
            self.status("Next stop: see the flight plan on the site")
            return
        where = f"{station}, {system}" if station else system
        if self.settings["copy_next"] and clipboard.copy(system):
            self.status(f"Next stop: {where} (system copied)")
        else:
            self.status(f"Next stop: {where}")

    # ------------------------------------------------ the connection to eddb2

    def set_outdated(self, outdated: bool) -> None:
        if outdated == self.outdated:
            return
        self.outdated = outdated
        self.ui.put(lambda: self.edd.send("uivisible", control="UPDATE", state=outdated))
        self.status("Ready")
        if not outdated:
            self.ui.put(self.changed)  # what happened meanwhile wasn't sent

    def check_version(self) -> bool:
        """Asks the site whether this version is supported. Without an answer
        it stays as it was: the site refuses unsupported versions anyway."""
        try:
            r = requests.get(f"{self.settings['url']}/api/v1/plugin/check", headers={"User-Agent": AGENT}, timeout=10)
            answer = r.json() if r.status_code == 200 else None
            if isinstance(answer, dict) and isinstance(answer.get("supported"), bool):
                self.set_outdated(not answer["supported"])
        except (requests.RequestException, ValueError) as e:
            logger.info("couldn't ask whether this version is supported: %s", e)
        return not self.outdated

    def other_reports(self) -> bool:
        """Whether EDMC is connected to the account, and so reports instead.
        Not if the user chose a data source: eddb2 then picks. Without an
        answer this one reports, as reporting twice does no harm."""
        s = self.settings
        try:
            r = requests.get(f"{s['url']}/api/v1/plugin/status", headers={"User-Agent": AGENT, "Authorization": f"Bearer {s['key']}"}, timeout=10)
            answer = r.json() if r.status_code == 200 else None
        except (requests.RequestException, ValueError) as e:
            logger.info("couldn't ask which programs are connected: %s", e)
            return False
        if not isinstance(answer, dict) or answer.get("source") or not isinstance(answer.get("programs"), list):
            return False
        return any(isinstance(p, dict) and p.get("app") == OTHER and p.get("connected") is True for p in answer["programs"])

    def set_standing_by(self, standing_by: bool) -> None:
        if standing_by == self.standing_by:
            return
        self.standing_by = standing_by
        if standing_by:
            self.say("standing by: EDMC is connected")
            self.status(STANDING_BY)
        else:
            self.say("reporting again: EDMC is no longer connected")
            self.ui.put(self.report_afresh)  # what happened meanwhile wasn't sent

    def link(self) -> None:
        """Runs in its own thread: stays connected to eddb2, so the site can
        show that the plugin runs, and takes what the user copies there."""
        failures = 0
        while not self.stopping:
            self.link_changed.clear()
            if not self.check_version():
                self.link_changed.wait(CHECK_AGAIN)
                continue
            if not self.settings["key"]:
                self.status("No API key: create one on your eddb2 account page")
                self.link_changed.wait()
                continue
            self.set_standing_by(self.other_reports())
            if self.standing_by:
                self.link_changed.wait(OTHER_EVERY)
                continue
            began = time.monotonic()
            try:
                wait = self.link_once()
            except requests.RequestException as e:
                logger.info("the connection was lost: %s", e)
                self.status("Not connected, retrying")
                wait = None
            except Exception:
                logger.exception("the connection failed")
                wait = None
            if time.monotonic() - began > 60:
                failures = 0  # it had worked
            if wait is None:
                failures += 1
                wait = min(5 * 2 ** (failures - 1), 300)
            # Not all plugins at the same moment after the site restarts.
            self.link_changed.wait(wait * random.uniform(1, 1.5))

    def link_once(self) -> float | None:
        """One connection, until it ends. Returns how long to wait before the
        next one, or None if it failed."""
        key, url = self.settings["key"], self.settings["url"]
        with requests.Session() as session:
            session.headers.update({"User-Agent": AGENT, "Authorization": f"Bearer {key}"})
            with session.get(
                f"{url}/api/v1/plugin/live",
                # Uncompressed, so nothing on the way holds events back to compress them.
                headers={
                    "Accept": "text/event-stream",
                    "Accept-Encoding": "identity",
                    "X-Eddb2-Clipboard": "1" if self.settings["take_copies"] and trusted(url) else "0",
                },
                stream=True,
                allow_redirects=False,
                timeout=(15, LINK_QUIET),
            ) as r:
                if r.status_code == 401:
                    self.status("API key rejected")
                    return 600
                if r.status_code == 426:
                    self.set_outdated(True)
                    return 60
                if r.status_code != 200:
                    logger.info("not connected: the site answered %d", r.status_code)
                    self.status(f"Not connected: eddb2 answered {r.status_code}, trying again")
                    return None
                self.status("Connected to eddb2")
                asked = time.monotonic()
                for event, data in sse(r):
                    # Checked with every event, so within 15 s of a change.
                    if self.stopping or self.link_changed.is_set():
                        return 0
                    if event == "copy":
                        self.copy_from_site(session, url, data)
                    if time.monotonic() - asked >= OTHER_EVERY:
                        asked = time.monotonic()
                        if self.other_reports():
                            return 0  # link() asks again, and stands by
        return 1  # the site ended it: a restart, or the hour is up

    def copy_from_site(self, session: requests.Session, url: str, data: str) -> None:
        """Puts what the user copied on the site in the clipboard, and says whether it worked."""
        try:
            msg = json.loads(data)
            copy_id, text = msg["id"], msg["text"]
            if not re.fullmatch(r"[0-9a-f-]{1,36}", copy_id):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            logger.warning("couldn't read a copy from the site")
            return
        ok = False
        now = time.monotonic()
        most, seconds = COPY_RATE
        self.copied_at = [t for t in self.copied_at if now - t < seconds]
        # What was refused isn't logged: it could be anything.
        if self.outdated or not self.settings["take_copies"]:
            self.say("refused a copy from the site: turned off")
        elif not trusted(url):
            self.say("refused a copy from the site: not https")
        elif not copyable(text):
            self.say("refused a copy from the site: not a system or station name")
        elif len(self.copied_at) >= most:
            self.say(f"refused a copy from the site: more than {most} in {seconds:.0f} seconds")
        else:
            self.copied_at.append(now)
            ok = clipboard.copy(text)
            self.say(f"copied from the site: {text}" if ok else "couldn't copy to the clipboard")
        try:
            session.post(f"{url}/api/v1/plugin/copied", json={"id": copy_id, "ok": ok}, timeout=5)
        except requests.RequestException as e:
            logger.info("couldn't tell the site about the copy: %s", e)

    # ----------------------------------------------------------------- running

    def run(self) -> None:
        """Until the panel closes, or EDDiscovery is gone."""
        self.edd.send("start", version=VERSION, apiversion=1)
        self.draw()
        for target in (self.worker, self.link):
            threading.Thread(target=target, daemon=True).start()
        heard = asked = time.monotonic()
        while True:
            m = self.edd.receive(100)
            now = time.monotonic()
            if m is not None:
                heard = now
                try:
                    if not self.on_message(m):
                        break
                except Exception:
                    logger.exception("handling %s failed", m.get("responsetype"))
            while not self.ui.empty():
                try:
                    self.ui.get()()
                except Exception:
                    logger.exception("updating the panel failed")
            if now - asked > 30:
                asked = now
                self.edd.send("uiget", control="STATUS")  # it answers while it's there
            if now - heard > SILENCE:
                logger.info("EDDiscovery is gone")
                break
        self.stopping = True
        self.link_changed.set()
        self.edd.send("exit", reason="", config="", close=False)
        self.edd.close()


def sse(r: requests.Response) -> Iterator[tuple[str, str]]:
    """The events of a server-sent event stream, as (event, data)."""
    event, data = "message", ""
    raw = bytearray()
    for byte in r.iter_content(1):  # bigger chunks would wait to fill up
        if byte != b"\n":
            raw += byte
            if len(raw) > LINE_MAX:
                raise requests.RequestException("a line from the site was too long")
            continue
        line = raw.decode("utf-8", "replace").rstrip("\r")
        raw.clear()
        if not line:
            if data:
                yield event, data
            event, data = "message", ""
        elif line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data = line[5:].strip()  # the site sends one per event


def main() -> None:
    folder = data_dir()
    folder.mkdir(parents=True, exist_ok=True)
    log = logging.handlers.RotatingFileHandler(folder / "eddiscovery.log", maxBytes=500_000, backupCount=1, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=[log])
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logger.info("eddb2 plugin %s starting", VERSION)
    try:
        Plugin(Edd(sys.argv[1]), Settings(folder / "eddiscovery.json")).run()
    except Exception:
        logger.exception("the plugin stopped")
        raise


if __name__ == "__main__":
    main()
