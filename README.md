# eddb2 plugin for EDDiscovery

Links [EDDiscovery](https://github.com/EDDiscovery/EDDiscovery) to an
[eddb2.io](https://eddb2.io) account: current location, ship and flight plans.
While the [EDMC plugin](https://github.com/stroebs/eddb2-edmc-plugin) is connected
to the same account, this one stands by and sends nothing, unless you chose a data
source on eddb2.

**Test version**: not yet tested in EDDiscovery itself.

## Requirements

- EDDiscovery 19 or later, on Windows
- [Python](https://www.python.org/downloads/windows/) 3.13 or later, with its
  launcher (`py.exe`)
- An eddb2 account

## Install

1. Download `eddb2-eddiscovery-plugin-….zip` from
   [releases](https://github.com/stroebs/eddb2-eddiscovery-plugin/releases).
2. Close EDDiscovery and unzip into `%LOCALAPPDATA%\EDDiscovery`. Check that
   `%LOCALAPPDATA%\EDDiscovery\Actions\eddb2.act` and
   `%LOCALAPPDATA%\EDDiscovery\Plugins\eddb2\eddb2.py` exist.
3. Start EDDiscovery and add the **eddb2** panel from the panel selector (**+**).
   The first start installs the Python packages `pyzmq` and `requests`.
4. Create an API key on [your account page](https://eddb2.io/account), paste it
   into the panel and press **Save**.

The plugin only runs while its panel is open. To update, close EDDiscovery and
unzip the new version over the old one.

## Settings

| Setting | Default | Data sent |
|---|---|---|
| Commander and ship names | off | Names; a random ID if off |
| Location | on | System, and station while docked |
| Ship loadout | on | The `Loadout` event |
| Plotted route | on | Systems of the route |
| Find my EDDN messages | off | Time and place of EDDiscovery's EDDN uploads |
| Copy the next flight plan stop | on | None |
| Let eddb2's copy buttons copy to this computer | on | None. Must also be enabled on your account page |

- Beta versions of the game send nothing.
- The clipboard is only written, never read. Text from the site is copied only
  over https, if it is one line of at most 100 letters, digits and plain
  punctuation, and at most 10 times in 10 seconds.
- With EDMC or a second computer, use the same **Commander ID** everywhere.
- The API key and settings are stored as plain text in
  `%LOCALAPPDATA%\eddb2\eddiscovery.json`. The log is `eddiscovery.log` beside it.

## How it works

EDDiscovery starts [`eddb2.py`](Plugins/eddb2/eddb2.py) when the panel opens and
connects over a local ZeroMQ socket
([documentation](https://github.com/EDDiscovery/EDDiscovery/wiki/5.2-Python-Plugins)).
It reports journal writes; the plugin reads the new lines from the journal file.

## Development

```bash
python -m pip install -r requirements-dev.txt
ruff check .
pytest
python scripts/build.py      # dist/eddb2-eddiscovery-plugin-<version>.zip
```

Debugging: start EDDiscovery with `-zmqport 5000`, open the panel, then run
`eddb2.py 5000 1`.

Releasing: raise the version in `eddb2.py` and both `.act` files, add a section
to [`CHANGELOG.md`](CHANGELOG.md), merge to `main`, then tag that commit
`v<version>` and push the tag. Versions below 1.0.0 are published as
pre-releases.

## License

[MIT](LICENSE).
