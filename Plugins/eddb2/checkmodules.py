#!/usr/bin/env python3
"""EDDiscovery runs this first. If it fails, it installs the modules named in
config.json and tries again."""

import requests  # noqa: F401
import zmq  # noqa: F401

print("Module Check OK")  # EDDiscovery looks for this
