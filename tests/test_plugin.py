"""Runs the whole plugin against a stand-in for EDDiscovery (its side of the
ZeroMQ socket) and one for the site."""

import http.server
import json
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import zmq

import clipboard
import eddb2


def wait(what: Callable[[], Any], seconds: float = 8) -> Any:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if got := what():
            return got
        time.sleep(0.02)
    raise AssertionError("it didn't happen in time")


class FakeEdd:
    """Answers as EDDiscovery's panel does."""

    def __init__(self) -> None:
        self.socket = zmq.Context.instance().socket(zmq.ROUTER)
        self.port = self.socket.bind_to_random_port("tcp://127.0.0.1")
        self.controls: dict[str, Any] = {}
        self.visible: dict[str, bool] = {}
        self.log = ""
        self.journal: list[str] | None = None
        self.history = 0
        self.got: list[dict[str, Any]] = []
        self.exited = False
        self.out: list[dict[str, Any]] = []
        self.peer = b""
        self.stop = False
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self) -> None:
        while not self.stop:
            while self.out and self.peer:
                self.socket.send_multipart([self.peer, json.dumps(self.out.pop(0)).encode()])
            if not self.socket.poll(10):
                continue
            self.peer, raw = self.socket.recv_multipart()
            m = json.loads(raw)
            self.got.append(m)
            self.handle(m["requesttype"], m)
        self.socket.close(0)

    def handle(self, kind: str, m: dict[str, Any]) -> None:
        if kind == "start":
            self.push("start", eddversion="20.1.1.0", apiversion=1, historylength=self.history, commander="Jameson", config="")
        elif kind == "journal":
            self.push("journal", last=0, count=2, commander="Jameson", journal=self.journal)
        elif kind == "uiadd":
            for d in m["controldefinitions"]:
                name, type_, rest = d.split(",", 2)
                self.controls[name] = rest[-1] if type_ == "CheckBox" else rest.split('"')[1]
        elif kind == "uiset":
            self.controls[m["control"]] = m["value"]
        elif kind == "uiget":
            self.push("uiget", control=m["control"], value=self.controls.get(m["control"]))
        elif kind == "uiaddtext":
            self.log += m["value"]
        elif kind == "uivisible":
            self.visible[m["control"]] = m["state"]
        elif kind == "exit":
            self.exited = True

    def push(self, responsetype: str, **fields: Any) -> None:
        self.out.append({"responsetype": responsetype, **fields})

    def click(self, control: str, value: Any = None) -> None:
        if value is not None:
            self.controls[control] = value
        self.push("uievent", control=control)


class Site:
    """The endpoints of eddb2 the plugin uses."""

    def __init__(self) -> None:
        self.reports: list[tuple[dict[str, str], dict[str, Any]]] = []
        self.copied: list[dict[str, Any]] = []
        self.copies: list[dict[str, str]] = []
        self.live: list[dict[str, str]] = []
        self.supported = True
        self.next: Any = None
        self.used = True
        self.status: Any = {"programs": []}  # None: an error
        site = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:
                pass

            def answer(self, code: int, body: Any) -> None:
                b = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self) -> None:
                if self.path == "/api/v1/plugin/check":
                    self.answer(200, {"supported": site.supported})
                    return
                if self.path == "/api/v1/plugin/status":
                    self.answer(200 if site.status else 500, site.status)
                    return
                site.live.append(dict(self.headers))
                mine = len(site.live)
                self.send_response(200)
                self.end_headers()
                try:
                    while True:
                        while site.copies and mine == len(site.live):  # not a connection the plugin left
                            self.wfile.write(f"event: copy\ndata: {json.dumps(site.copies.pop(0))}\n\n".encode())
                        self.wfile.write(b"event: ping\ndata: {}\n\n")
                        self.wfile.flush()
                        time.sleep(0.05)
                except OSError:
                    pass

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path == "/api/v1/plugin/copied":
                    site.copied.append(body)
                    self.answer(200, {})
                elif self.headers["Authorization"] != "Bearer secret-key":
                    self.answer(401, {})
                elif not site.supported:
                    self.answer(426, {})
                else:
                    site.reports.append((dict(self.headers), body))
                    self.answer(200, {"next": site.next, "used": site.used})

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def events(self) -> list[dict[str, Any]]:
        return [e for _, body in list(self.reports) for e in body["events"]]

    def named(self, name: str) -> list[dict[str, Any]]:
        return [e for e in self.events() if e["event"] == name]


class Game:
    """Writes a journal as the game does, and has EDDiscovery say so."""

    def __init__(self, folder: Path, edd: FakeEdd, name: str = "Journal.2026-12-20T100000.01.log") -> None:
        self.path, self.edd, self.second = folder / name, edd, 0
        self.path.touch()

    def write(self, event: str, push: bool = True, **fields: Any) -> dict[str, Any]:
        self.second += 1
        e = {"timestamp": f"2026-12-20T10:00:{self.second:02}Z", "event": event, **fields}
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(e) + "\r\n")
        if push:
            self.push(e)
        return e

    def push(self, e: dict[str, Any]) -> None:
        self.edd.push(
            "journalpush", commander="Someone else", journalEntry={"EventTimeUTC": e["timestamp"], "FullPath": str(self.path), "EventTypeID": e["event"]}
        )

    def login(self, cmdr: str = "Jameson", version: str = "4.5.0.0") -> None:
        self.write("Fileheader", gameversion=version)
        self.write("Commander", Name=cmdr, FID="F1")
        self.write("Loadout", Ship="python", ShipID=3, ShipName="Secret name", ShipIdent="SE-01", CargoCapacity=200)
        self.write("Location", StarSystem="Lave", SystemAddress=7, Docked=True, StationName="Lave Station", MarketID=5, SystemFaction={"Name": "x"})


@pytest.fixture
def edd() -> Iterator[FakeEdd]:
    e = FakeEdd()
    yield e
    e.stop = True
    e.thread.join()


@pytest.fixture
def site() -> Iterator[Site]:
    s = Site()
    yield s
    s.server.shutdown()


@pytest.fixture
def copied(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    out: list[str] = []
    monkeypatch.setattr(clipboard, "copy", lambda t: out.append(t) or True)
    return out


@pytest.fixture
def settings(tmp_path: Path, site: Site) -> eddb2.Settings:
    s = eddb2.Settings(tmp_path / "settings" / "eddiscovery.json")
    s.set("key", "secret-key")
    s.set("url", site.url)
    return s


@pytest.fixture
def start(edd: FakeEdd, settings: eddb2.Settings, copied: list[str]) -> Iterator[Callable[[], eddb2.Plugin]]:
    threads: list[threading.Thread] = []

    def go() -> eddb2.Plugin:
        plugin = eddb2.Plugin(eddb2.Edd(str(edd.port)), settings)
        threads.append(threading.Thread(target=plugin.run, daemon=True))
        threads[-1].start()
        wait(lambda: "LOG" in edd.controls)
        return plugin

    yield go
    edd.push("terminate")
    for t in threads:
        t.join(5)
        assert not t.is_alive(), "the plugin didn't stop when asked"
    wait(lambda: edd.exited)


@pytest.fixture
def game(tmp_path: Path, edd: FakeEdd) -> Game:
    return Game(tmp_path, edd)


def test_reports_a_session(start: Any, game: Game, site: Site, edd: FakeEdd, settings: eddb2.Settings) -> None:
    start()
    game.login()
    wait(lambda: site.named("Location") and site.named("Loadout"))
    headers, body = site.reports[0]
    assert headers["User-Agent"] == f"eddb2-edd/{eddb2.VERSION}"
    assert headers["X-Eddb2-EDDN"] == "0" and headers["X-Eddb2-Copy"] == "1"
    assert body["cmdr_id"] == settings.cmdr_id("Jameson") == edd.controls["ID"]
    assert "cmdr" not in body and "Secret" not in json.dumps(site.reports) and "Jameson" not in json.dumps(site.reports)
    assert site.named("Location") == [
        {
            "event": "Location",
            "timestamp": "2026-12-20T10:00:04Z",
            "StarSystem": "Lave",
            "SystemAddress": 7,
            "Docked": True,
            "StationName": "Lave Station",
            "MarketID": 5,
        }
    ]
    game.write("Market", MarketID=5, StarSystem="Lave")  # marks are off
    game.write("FSDJump", StarSystem="Diso", SystemAddress=8, StarPos=[1, 2, 3])
    wait(lambda: site.named("FSDJump"))
    assert not site.named("Market")
    assert len(site.named("Location")) == len(site.named("Loadout")) == 1  # nothing twice


def test_starting_midway_says_where_things_stand(start: Any, game: Game, site: Site, edd: FakeEdd) -> None:
    game.login()
    edd.out.clear()
    game.write("FSDJump", push=False, StarSystem="Diso", SystemAddress=8)
    game.write("Docked", push=False, StarSystem="Diso", SystemAddress=8, StationName="Shifnalport", MarketID=9)
    edd.journal, edd.history = game.path.read_text().splitlines(), 100
    start()
    place = wait(lambda: site.named("Location"))
    assert [(p["StarSystem"], p["StationName"], p["MarketID"], p["Docked"], p["timestamp"]) for p in place] == [
        ("Diso", "Shifnalport", 9, True, "2026-12-20T10:00:06Z")
    ]
    assert len(site.named("Loadout")) == 1 and not site.named("FSDJump")
    game.write("Undocked", StationName="Shifnalport", MarketID=9)
    wait(lambda: site.named("Undocked"))
    time.sleep(1.5)
    assert sorted(e["event"] for e in site.events()) == ["Loadout", "Location", "Undocked"]


def test_first_seen_midway_through_the_file(start: Any, game: Game, site: Site, edd: FakeEdd) -> None:
    game.login()
    edd.out.clear()
    start()
    game.write("FSDJump", StarSystem="Diso", SystemAddress=8)
    wait(lambda: site.named("FSDJump"))
    assert [e["event"] for e in site.events()] == ["FSDJump"]


def test_looking_at_another_commander(start: Any, game: Game, site: Site, edd: FakeEdd, settings: eddb2.Settings) -> None:
    start()
    game.login()
    wait(lambda: site.named("Location"))
    edd.journal = [json.dumps({"timestamp": "2026-01-01T00:00:00Z", "event": "Commander", "Name": "Other"})]
    edd.push("historyload", historylength=5, commander="Other")
    game.write("FSDJump", StarSystem="Diso", SystemAddress=8)
    wait(lambda: site.named("FSDJump"))
    assert {b["cmdr_id"] for _, b in site.reports} == {settings.cmdr_id("Jameson")}


def test_file_out_of_reach(start: Any, game: Game, site: Site, edd: FakeEdd) -> None:
    start()
    game.login()
    wait(lambda: site.named("Location"))
    real = game.path
    for i, system in enumerate(("Diso", "Zaonce")):
        e = game.write("FSDJump", push=False, StarSystem=system, SystemAddress=8 + i)
        edd.journal = real.read_text().splitlines()
        game.path = Path("/nowhere/Journal.log")
        game.push(e)
        game.path = real
        wait(lambda i=i: len(site.named("FSDJump")) == i + 1)
    assert [e["StarSystem"] for e in site.named("FSDJump")] == ["Diso", "Zaonce"]


def test_nothing_in_beta(start: Any, game: Game, site: Site) -> None:
    plugin = start()
    game.login(version="4.6.0.0-Beta 1")
    wait(lambda: plugin.game.place)
    time.sleep(0.3)
    assert plugin.queue.empty() and not site.reports


def test_route(start: Any, game: Game, site: Site, tmp_path: Path) -> None:
    start()
    game.login()
    (tmp_path / "NavRoute.json").write_text(
        json.dumps({"Route": [{"StarSystem": "Lave", "SystemAddress": 7, "StarPos": [1, 2, 3], "StarClass": "G"}, {"StarSystem": "Diso", "SystemAddress": 8}]})
    )
    game.write("NavRoute")
    (route,) = wait(lambda: site.named("NavRoute"))
    assert route["Route"] == [{"StarSystem": "Lave", "SystemAddress": 7}, {"StarSystem": "Diso", "SystemAddress": 8}]
    game.write("NavRouteClear")
    wait(lambda: site.named("NavRouteClear"))


def test_settings_in_the_panel(start: Any, game: Game, site: Site, edd: FakeEdd, settings: eddb2.Settings) -> None:
    settings.set("key", "")
    start()
    wait(lambda: "No API key" in edd.controls["STATUS"])
    assert [edd.controls[b[0]] for b in eddb2.Plugin.BOXES] == ["0", "1", "1", "1", "0", "1", "1"]
    game.login()
    wait(lambda: edd.controls["ID"])
    edd.click("CBSHIP", "0")
    edd.click("CBEDDN", "1")
    edd.click("CBNAME", "1")
    wait(lambda: settings["name"] and settings["eddn"] and not settings["ship"])
    time.sleep(1.5)  # what came before the key is dropped
    edd.controls.update(KEY="secret-key", ID="0123456789ABCDEF")
    edd.click("SAVE")
    wait(lambda: edd.controls["HASKEY"] == "Saved key ends in -key" and edd.controls["KEY"] == "")
    game.write("Market", MarketID=5, StarSystem="Lave", StationName="Lave Station")
    (market,) = wait(lambda: site.named("Market"))
    assert "StationName" not in market
    headers, body = site.reports[-1]
    assert headers["X-Eddb2-EDDN"] == "1"
    assert body["cmdr"] == "Jameson" and body["cmdr_id"] == "0123456789abcdef"
    assert site.named("Location") and not site.named("Loadout")
    # Kept for next time.
    again = eddb2.Settings(settings.path)
    assert again["key"] == "secret-key" and again["eddn"] and again.cmdr_id("Jameson") == "0123456789abcdef"


def test_refuses_plain_http(start: Any, edd: FakeEdd, settings: eddb2.Settings) -> None:
    start()
    before = settings["url"]
    edd.controls["URL"] = "http://eddb2.example"
    edd.click("SAVE")
    wait(lambda: "must start with https" in edd.log)
    assert settings["url"] == before


def test_copies_the_next_stop(start: Any, game: Game, site: Site, edd: FakeEdd, copied: list[str]) -> None:
    site.next = {"plan": 1, "system": "Diso", "station": "Shifnalport"}
    start()
    game.login()
    wait(lambda: copied == ["Diso"])
    wait(lambda: edd.controls["STATUS"] == "Next stop: Shifnalport, Diso (system copied)")
    site.next = {"plan": 1, "system": "rm -rf $HOME;", "station": ""}
    game.write("FSDJump", StarSystem="Diso", SystemAddress=8)
    wait(lambda: "see the flight plan" in edd.controls["STATUS"])
    assert copied == ["Diso"]


def test_takes_copies_from_the_site(start: Any, site: Site, edd: FakeEdd, copied: list[str]) -> None:
    start()
    wait(lambda: site.live)
    assert site.live[0]["X-Eddb2-Clipboard"] == "1" and site.live[0]["Authorization"] == "Bearer secret-key"
    site.copies += [{"id": "a1", "text": "Colonia"}, {"id": "a2", "text": "=cmd|' /C calc'!A0"}]
    wait(lambda: len(site.copied) == 2)
    assert site.copied == [{"id": "a1", "ok": True}, {"id": "a2", "ok": False}] and copied == ["Colonia"]
    edd.click("CBCOPIES", "0")
    wait(lambda: len(site.live) > 1)
    assert site.live[-1]["X-Eddb2-Clipboard"] == "0"
    site.copies.append({"id": "a3", "text": "Lave"})
    wait(lambda: len(site.copied) == 3)
    assert not site.copied[-1]["ok"] and copied == ["Colonia"]


def test_copy_rate_limit(start: Any, site: Site, copied: list[str]) -> None:
    start()
    site.copies += [{"id": f"b{i}", "text": "Lave"} for i in range(12)]
    wait(lambda: len(site.copied) == 12)
    assert len(copied) == eddb2.COPY_RATE[0]


def test_unsupported_version(start: Any, game: Game, site: Site, edd: FakeEdd) -> None:
    site.supported = False
    start()
    wait(lambda: edd.visible.get("UPDATE"))
    assert "no longer supported" in edd.controls["STATUS"]
    game.login()
    time.sleep(1.5)
    assert not site.reports and not site.live


EDMC = {"app": "eddb2-edmc", "connected": True}


def test_stands_by_for_edmc(start: Any, game: Game, site: Site, edd: FakeEdd, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(eddb2, "OTHER_EVERY", 0.2)
    site.status = {"programs": [EDMC], "source": None}
    start()
    wait(lambda: edd.controls["STATUS"] == eddb2.STANDING_BY)
    game.login()
    time.sleep(1.5)
    assert not site.reports and not site.live
    site.status = {"programs": [{**EDMC, "connected": False}], "source": None}  # EDMC closed
    wait(lambda: site.live and site.named("Location") and site.named("Loadout"))
    site.status = {"programs": [EDMC], "source": None}  # and started again
    wait(lambda: edd.controls["STATUS"] == eddb2.STANDING_BY)
    sent = len(site.reports)
    game.write("FSDJump", StarSystem="Diso", SystemAddress=8)
    time.sleep(1.5)
    assert len(site.reports) == sent


@pytest.mark.parametrize(
    "status",
    [
        {"programs": [EDMC], "source": "eddb2-edd"},
        {"programs": [EDMC], "source": "eddb2-edmc"},  # eddb2 leaves the reports out itself
        {"programs": [{**EDMC, "connected": False}]},
        {"programs": [{"app": "ED-Outrider", "connected": True}, {"app": "eddb2-edd", "connected": True}]},
        {"programs": "?"},
        None,
    ],
)
def test_does_not_stand_by(start: Any, game: Game, site: Site, status: Any) -> None:
    site.status = status
    start()
    game.login()
    wait(lambda: site.live and site.named("Location"))


def test_says_when_reports_are_not_used(start: Any, game: Game, site: Site, edd: FakeEdd, copied: list[str]) -> None:
    site.used, site.next = False, {"plan": 1, "system": "Diso", "station": ""}
    start()
    game.login()
    wait(lambda: edd.controls["STATUS"] == eddb2.NOT_USED)
    assert not copied


def test_journal_waits_for_whole_lines(tmp_path: Path) -> None:
    f, j = tmp_path / "j.log", eddb2.Journal()
    f.write_bytes(b'{"a":1}\r\n{"b"')
    assert j.new_lines(str(f)) == ['{"a":1}']
    f.write_bytes(b'{"a":1}\r\n{"b":2}\r\n')
    assert j.new_lines(str(f)) == ['{"b":2}']
    assert j.new_lines(str(f)) == []


@pytest.mark.parametrize("text", ["Lave", "Sagittarius A*", "Eowyg Auscs FG-Y d34", "Gagnon's Progress", "Öpik"])
def test_copyable(text: str) -> None:
    assert eddb2.copyable(text)


@pytest.mark.parametrize("text", ["", " Lave", "a\nb", "=1+1", "+1", "https://x.y", "www.x.y", "a;b", "`x`", "$x", "x" * 101, None, "a\u202eb"])
def test_not_copyable(text: Any) -> None:
    assert not eddb2.copyable(text)


def test_broken_settings_file(tmp_path: Path) -> None:
    p = tmp_path / "s.json"
    p.write_text("{half")
    assert eddb2.Settings(p)["url"] == eddb2.DEFAULT_URL
    p.write_text(json.dumps({"url": 5, "key": "k", "ship": False, "other": 1}))
    s = eddb2.Settings(p)
    assert s["url"] == eddb2.DEFAULT_URL and s["key"] == "k" and s["ship"] is False and "other" not in s.values


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_windows_clipboard() -> None:
    for text in ("Sagittarius A*", "\u00d6pik"):
        assert clipboard.copy(text)
        got = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-Clipboard"],
            capture_output=True,
            check=True,
            timeout=60,
        )
        assert got.stdout.decode().strip() == text
