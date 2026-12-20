# eddb2 plugin for EDDiscovery

Links [EDDiscovery](https://github.com/EDDiscovery/EDDiscovery) to your
[eddb2.io](https://eddb2.io) account, so the trade tools start from where you
are, use your ship, and your flight plans follow you. It does what the
[EDMC plugin](https://github.com/stroebs/eddb2-edmc-plugin) does; use one or the
other, not both at the same time.

**This is a test version.** It's tested against a stand-in for EDDiscovery, not
yet in EDDiscovery itself.

## What you need

- EDDiscovery 19 or later, on Windows.
- [Python](https://www.python.org/downloads/windows/) 3.13 or later, installed
  with its launcher (`py.exe`). EDDiscovery runs Python plugins with it.
- An eddb2 account.

## Install

1. Download `eddb2-eddiscovery-plugin-….zip` from the
   [releases page](https://github.com/stroebs/eddb2-eddiscovery-plugin/releases).
2. Close EDDiscovery and unzip it into its data folder,
   `%LOCALAPPDATA%\EDDiscovery`, so that you have
   `%LOCALAPPDATA%\EDDiscovery\Actions\eddb2.act` and
   `%LOCALAPPDATA%\EDDiscovery\Plugins\eddb2\eddb2.py`.
3. Start EDDiscovery, open the panel selector (the **+** tab) and add **eddb2**,
   as a tab or a pop-out window. The first time, EDDiscovery installs the two
   Python packages the plugin uses, `pyzmq` and `requests`.
4. Create an API key on [your account page](https://eddb2.io/account), paste it
   into the panel and press **Save**.

The plugin runs while its panel is open, so leave the panel open while you play.
To update, unzip the new version over the old one with EDDiscovery closed.

## What it sends

Each feature has its own checkbox in the panel.

| Setting | | What it sends |
|---|---|---|
| My commander's name and my ships' names | off | Otherwise eddb2 gets a random ID |
| My location | on | Your system, and station while docked |
| My ship's outfit | on | The game's Loadout event |
| The route I plot | on | The route's systems only |
| Find my EDDN messages | off | When and where EDDiscovery sent to EDDN |
| Copy the next stop's system | on | Nothing: it copies to your clipboard as you reach each stop |
| Let eddb2's copy buttons copy to this computer | on | Nothing. Only used once you turn it on on your account page |

Nothing is sent from beta versions of the game. The clipboard only goes one way:
the plugin writes to it and never reads it. Whatever the site sends, it only
copies what looks like a system or station name: one line of at most 100 letters,
digits and plain punctuation, over https only, and at most 10 copies in 10
seconds.

If you also play with EDMC, or on another computer, copy the **Commander ID**
from one to the other, so eddb2 sees one commander.

Your API key and settings are in `%LOCALAPPDATA%\eddb2\eddiscovery.json`, as
plain text, and the plugin's log is `eddiscovery.log` beside it.

## How it works

EDDiscovery starts [`eddb2.py`](Plugins/eddb2/eddb2.py) when the panel opens and
talks to it over a local ZeroMQ socket
([their description](https://github.com/EDDiscovery/EDDiscovery/wiki/5.2-Python-Plugins)).
It says when the game wrote to its journal; the plugin then reads the new lines
from the journal itself, since EDDiscovery's copies of the events are reshaped.

## Development

```bash
python -m pip install -r requirements-dev.txt
ruff check .
pytest
python scripts/build.py      # dist/eddb2-eddiscovery-plugin-<version>.zip
```

To run it in a debugger, start EDDiscovery with `-zmqport 5000`, open the panel,
then run `eddb2.py 5000 1`.

To release: raise the version in `eddb2.py` and both `.act` files, add a section
to [`CHANGELOG.md`](CHANGELOG.md), merge to `main`, then tag that commit
`v<version>` and push the tag. Versions below 1.0.0 are published as
pre-releases.

## License

[MIT](LICENSE).
