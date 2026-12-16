"""Stand-ins for the indigo module, the Indigo server and a Roku."""

import logging
import re
import sys
import threading
import time
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import requests

BUNDLE_PATH = Path(__file__).parent.parent / "src" / "Roku Network Remote.indigoPlugin"
PLUGIN_PATH = BUNDLE_PATH / "Contents" / "Server Plugin"


class FakePluginBase:
    """The parts of indigo.PluginBase that the plugin uses."""

    # Variable values by ID, for substitute()
    variables = {}

    def __init__(self, plugin_id, plugin_display_name, plugin_version, plugin_prefs):
        self.pluginId = plugin_id
        self.pluginDisplayName = plugin_display_name
        self.pluginVersion = plugin_version
        self.pluginPrefs = plugin_prefs
        self.logger = logging.getLogger("Plugin")
        self.indigo_log_handler = logging.NullHandler()
        self.plugin_file_handler = logging.NullHandler()

    def substitute(self, text, validateOnly=False):
        """Replace %%v:ID%% markup, or check that the variables exist."""
        pattern = r"%%v:(\d+)%%"
        if validateOnly:
            is_valid = all(var_id in self.variables for var_id in re.findall(pattern, text))
            return is_valid, "" if is_valid else "Variable not found"
        return re.sub(pattern, lambda match: self.variables[match[1]], text)


def _create_indigo_module():
    """Create the parts of the indigo module that the plugin uses."""
    module = types.ModuleType("indigo")
    module.PluginBase = FakePluginBase
    module.Dict = type("Dict", (dict,), {})
    module.Device = type("Device", (), {})
    module.ActionGroup = type("ActionGroup", (), {})
    module.devices = {}
    module.server = mock.Mock()
    return module


sys.modules["indigo"] = _create_indigo_module()
sys.path.insert(0, str(PLUGIN_PATH))


class FakeDevice:
    """An Indigo device that records the updates made to it."""

    def __init__(self, dev_id=1, states=None, **plugin_props):
        self.id = dev_id
        self.name = f"Roku {dev_id}"
        self.enabled = True
        self.pluginProps = {
            "rokuIRCommandPause": "0", "rokuLiteralCommandPause": "0", **plugin_props
        }
        # As in Indigo, this copy does not change when the server's states are updated
        self.states = states or {}
        self.server_states = {}
        self.history = []
        self.error = None

    def updateStatesOnServer(self, updates):
        """Record state updates, which also clear the device's error."""
        self.error = None
        for update in updates:
            self.server_states[update["key"]] = update["value"]
            self.history.append((update["key"], update["value"]))

    def setErrorStateOnServer(self, message):
        """Record the error shown on the device."""
        self.error = message

    def stateListOrDisplayStateIdChanged(self):
        """Do nothing; the device accepts any state."""

    def values_of(self, state):
        """Get every value a state was set to, in order."""
        return [value for key, value in self.history if key == state]


class FakeRoku:
    """A simulated Roku, listening on a free port of this computer."""

    DEFAULT_RESPONSES = {
        "/query/device-info":
            "<device-info><power-mode>PowerOn</power-mode><is-tv>true</is-tv></device-info>",
        "/query/active-app": '<active-app><app id="12">Netflix</app></active-app>',
        "/query/tv-active-channel":
            "<tv-channel><channel><number>5.1</number></channel></tv-channel>",
        "/query/media-player":
            '<player state="play"><position>6916 ms</position><duration>887999 ms</duration></player>',
        "/query/apps":
            '<apps><app id="12" type="appl" version="4.1.218">Netflix</app></apps>'
    }

    def __init__(self):
        self.responses = dict(self.DEFAULT_RESPONSES)
        self.statuses = {}  # HTTP status by path, or "*" for every other path
        self.delay = 0
        self.paths = []  # Paths requested, in order
        self.is_offline = False
        self._send_request = requests.request

        roku = self

        class Handler(BaseHTTPRequestHandler):
            """Answers requests as a Roku would."""

            def do_GET(self):
                roku.paths.append(self.path)
                time.sleep(roku.delay)
                body = roku.responses.get(self.path, "").encode()
                content_type = "image/png" if "/icon/" in self.path else "text/xml; charset=utf-8"
                self.send_response(roku.statuses.get(self.path, roku.statuses.get("*", 200)))
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_POST = do_GET

            def log_message(self, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_port
        threading.Thread(target=self._server.serve_forever, args=(0.01,), daemon=True).start()

    def request(self, *args, **kwargs):
        """Replacement for requests.request that fails while the Roku is offline."""
        if self.is_offline:
            raise requests.exceptions.ConnectTimeout("timed out")
        return self._send_request(*args, **kwargs)

    def close(self):
        """Stop listening."""
        self._server.shutdown()
        self._server.server_close()


class RokuTestCase(unittest.TestCase):
    """Base class for tests that use a simulated Roku."""

    def setUp(self):
        from roku_device import RokuDevice

        self.roku = FakeRoku()
        self.addCleanup(self.roku.close)
        self.start_patch(mock.patch.object(RokuDevice, "ROKU_PORT", self.roku.port))
        self.start_patch(mock.patch("requests.request", self.roku.request))

        self.records = []
        handler = logging.Handler()
        handler.emit = self.records.append
        self.logger = logging.getLogger("Plugin")
        self.logger.setLevel(logging.DEBUG)
        self.logger.propagate = False
        self.logger.addHandler(handler)
        self.addCleanup(self.logger.removeHandler, handler)

    def start_patch(self, patch):
        """Apply a patch until the end of the test."""
        self.addCleanup(patch.stop)
        return patch.start()

    def messages(self, level):
        """Get the messages logged at a level or above."""
        return [record.getMessage() for record in self.records if record.levelno >= level]

    @property
    def warnings(self):
        """Warnings and errors logged so far."""
        return self.messages(logging.WARNING)

    def wait_until(self, condition, timeout=5):
        """Wait for something to happen on another thread."""
        deadline = time.monotonic() + timeout
        while not condition():
            self.assertLess(time.monotonic(), deadline, "timed out waiting")
            time.sleep(0.01)
