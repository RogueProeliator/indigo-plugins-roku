"""Tests for communication with a single Roku."""

import logging
import os
import tempfile
import time
from types import SimpleNamespace
from unittest import mock

from tests.fakes import FakeDevice, RokuTestCase

import indigo
from roku_device import Command, CommandType, RokuDevice


class RokuDeviceTestCase(RokuTestCase):
    """Base class that creates RokuDevice objects."""

    def create(self, address="127.0.0.1", **device_args):
        """Create a manager for a new device; its thread is not started."""
        self.discovery = mock.Mock()
        self.discovery.resolve_serial_to_ip.return_value = None
        plugin = SimpleNamespace(logger=self.logger, discovery=self.discovery)
        self.dev = FakeDevice(httpAddress=address, **device_args)
        self.manager = RokuDevice(plugin, self.dev)
        self.addCleanup(self.manager.stop)
        return self.manager

    def run_command(self, command_type, payload=None):
        """Run a command on this thread."""
        self.manager._execute_command(Command(command_type, payload))

    def poll(self, count=1):
        """Run status updates on this thread."""
        for _ in range(count):
            self.run_command(CommandType.STATUS_UPDATE)


class StatusTests(RokuDeviceTestCase):

    def test_first_poll_sets_all_states(self):
        self.create()
        self.poll()
        states = self.dev.server_states
        self.assertIs(states["isPoweredOn"], True)
        self.assertEqual(states["powerMode"], "PowerOn")
        self.assertEqual(states["activeChannel"], "Netflix")
        self.assertEqual(states["activeAppId"], "12")
        self.assertEqual(states["activeTunerChannel"], "5.1")
        self.assertEqual(states["mediaPlayerState"], "play")
        self.assertEqual(states["mediaPositionSeconds"], 6)
        self.assertEqual(states["mediaDurationSeconds"], 887)

    def test_display_off_is_not_powered_on(self):
        self.create()
        self.roku.responses["/query/device-info"] = (
            "<device-info><power-mode>DisplayOff</power-mode></device-info>"
        )
        self.poll()
        self.assertIs(self.dev.server_states["isPoweredOn"], False)
        self.assertEqual(self.dev.server_states["powerMode"], "DisplayOff")

    def test_home_screen_without_app_id(self):
        self.create()
        self.roku.responses["/query/active-app"] = "<active-app><app>Roku</app></active-app>"
        self.poll()
        self.assertEqual(self.dev.server_states["activeChannel"], "Roku")
        self.assertEqual(self.dev.server_states["activeAppId"], "")


class ConnectionTests(RokuDeviceTestCase):

    def test_brief_failures_do_not_turn_power_off(self):
        self.create()
        self.poll()
        for _ in range(3):
            self.roku.is_offline = True
            self.poll(2)
            self.roku.is_offline = False
            self.poll()
        self.assertNotIn(False, self.dev.values_of("isPoweredOn"))
        self.assertEqual(self.warnings, [])

    def test_repeated_failures_mark_device_disconnected_once(self):
        self.create()
        self.poll()
        self.roku.is_offline = True
        self.poll(6)
        self.assertEqual(self.dev.values_of("isPoweredOn"), [True, False])
        self.assertEqual(self.dev.server_states["mediaPlayerState"], "close")
        self.assertEqual(self.dev.server_states["activeAppId"], "")
        self.assertEqual(len(self.warnings), 1)

        self.roku.is_offline = False
        self.poll()
        self.assertIs(self.dev.server_states["isPoweredOn"], True)

    def test_refused_access_is_explained_once(self):
        self.create()
        self.roku.statuses["*"] = 403
        self.poll(3)
        self.assertEqual(len(self.warnings), 1)
        self.assertIn("Control by mobile apps", self.warnings[0])
        self.assertEqual(self.dev.error, "access refused")
        self.assertEqual(self.dev.values_of("isPoweredOn"), [])

        self.roku.statuses.clear()
        self.poll()
        self.assertIsNone(self.dev.error)
        self.assertIs(self.dev.server_states["isPoweredOn"], True)

    def test_unsupported_query_does_not_stop_the_update(self):
        self.create()
        self.roku.statuses["/query/tv-active-channel"] = 404
        self.poll()
        self.assertEqual(self.warnings, [])
        self.assertEqual(self.dev.server_states["mediaPlayerState"], "play")

    def test_failed_command_is_reported_and_not_repeated(self):
        self.create()
        self.roku.is_offline = True
        self.run_command(CommandType.KEYPRESS, ("Up", 5))
        self.assertEqual(len(self.warnings), 1)
        self.assertEqual(self.manager.bad_calls, 1)


class AddressTests(RokuDeviceTestCase):

    def test_address_is_trimmed(self):
        self.create(" 127.0.0.1 ")
        self.poll()
        self.assertIs(self.dev.server_states["isPoweredOn"], True)

    def test_hostname_is_looked_up(self):
        self.create("roku.local")
        with mock.patch("socket.gethostbyname", return_value="127.0.0.1") as lookup:
            self.poll(2)
        # The HTTP library looks up the resulting IP address as well
        self.assertEqual(lookup.mock_calls.count(mock.call("roku.local")), 1)
        self.discovery.resolve_serial_to_ip.assert_not_called()
        self.assertIs(self.dev.server_states["isPoweredOn"], True)

    def test_serial_number_is_searched_again_after_a_failure(self):
        self.create("YN00H1234")
        self.discovery.resolve_serial_to_ip.return_value = "127.0.0.1"
        self.poll(3)
        self.discovery.resolve_serial_to_ip.assert_called_once_with("YN00H1234")

        self.roku.is_offline = True
        self.poll()
        self.discovery.forget.assert_called_once_with("YN00H1234")
        self.manager._next_search_time = 0
        self.poll()
        self.assertEqual(self.discovery.resolve_serial_to_ip.call_count, 2)

    def test_searches_are_limited_while_offline(self):
        self.create("YN00H1234", states={"lastDiscoveredIPAddress": "127.0.0.1"})
        self.roku.is_offline = True
        self.poll(10)
        self.assertEqual(self.discovery.resolve_serial_to_ip.call_count, 1)

        # The last known address still works if the Roku returns on it
        self.roku.is_offline = False
        self.poll()
        self.assertIs(self.dev.server_states["isPoweredOn"], True)


class CommandTests(RokuDeviceTestCase):

    def test_text_is_encoded(self):
        self.create()
        self.run_command(CommandType.KEYBOARD_STRING, "a@b/ %é€é\n")
        sent = [path.replace("/keypress/Lit_", "") for path in self.roku.paths]
        self.assertEqual(
            sent, ["a", "%40", "b", "%2F", "%20", "%25", "%C3%A9", "%E2%82%AC", "%C3%A9"]
        )

    def test_query_response_is_logged(self):
        self.create()
        self.run_command(CommandType.ARBITRARY, "query/active-app")
        self.assertIn("Netflix", self.messages(logging.INFO)[-1])


class AppListTests(RokuDeviceTestCase):

    APPS = (
        '<apps><app id="12" subtype="ndka" type="appl" version="4.1.218">Netflix</app>'
        '<app version="1.0-b2" id="14" type="appl">Beta</app>'
        '<app id="tvinput.hdmi1" type="tvin" version="1.0.0">HDMI 1</app>'
        '<app id="291097" type="appl" version="1.2">A&amp;E</app></apps>'
    )

    def test_all_kinds_of_app_are_listed(self):
        self.create()
        self.roku.responses["/query/apps"] = self.APPS
        self.assertEqual(self.manager.get_app_list(), [
            ("12", "4.1.218", "Netflix"),
            ("14", "1.0-b2", "Beta"),
            ("tvinput.hdmi1", "1.0.0", "HDMI 1"),
            ("291097", "1.2", "A&E")
        ])

    def test_last_known_list_is_used_while_offline(self):
        self.create()
        self.poll(2)
        self.assertEqual(self.roku.paths.count("/query/apps"), 1)
        self.roku.is_offline = True
        self.assertEqual(self.manager.get_app_list(), [("12", "4.1.218", "Netflix")])

    def test_icons_are_saved_to_the_default_folder(self):
        self.create()
        self.roku.responses["/query/apps"] = self.APPS
        self.roku.statuses["/query/icon/14"] = 404
        with tempfile.TemporaryDirectory() as install_path:
            folder = os.path.join(install_path, "Web Assets/images/controls/static")
            os.makedirs(folder)
            with mock.patch.object(
                indigo.server, "getInstallFolderPath", return_value=install_path
            ):
                self.run_command(CommandType.DOWNLOAD_ICONS, "")
            self.assertEqual(sorted(os.listdir(folder)), [
                "RokuChannelIcon_12.png",
                "RokuChannelIcon_291097.png",
                "RokuChannelIcon_tvinput.hdmi1.png"
            ])

    def test_icon_cannot_be_saved_outside_the_folder(self):
        self.create()
        self.roku.responses["/query/apps"] = '<apps><app id="../../x">Bad</app></apps>'
        with tempfile.TemporaryDirectory() as parent:
            folder = os.path.join(parent, "a", "b")
            os.makedirs(folder)
            self.run_command(CommandType.DOWNLOAD_ICONS, folder)
            self.assertEqual(len(os.listdir(folder)), 1)
            self.assertEqual(os.listdir(parent), ["a"])


class ThreadTests(RokuDeviceTestCase):

    def test_commands_run_in_order_before_a_waiting_status_update(self):
        self.create()
        self.manager.queue_status_update()
        self.manager.send_keypress("A")
        self.manager.send_keypress("B")
        self.manager.start()
        self.wait_until(lambda: len(self.roku.paths) >= 3)
        self.assertEqual(
            self.roku.paths[:3], ["/keypress/A", "/keypress/B", "/query/device-info"]
        )

    def test_only_one_status_update_is_queued(self):
        self.create()
        for _ in range(5):
            self.manager.queue_status_update()
        self.assertEqual(self.manager.queue.qsize(), 1)

    def test_failed_poll_counts_towards_the_interval(self):
        self.create()
        self.roku.is_offline = True
        self.poll()
        self.assertAlmostEqual(self.manager.last_update_time, time.monotonic(), delta=1)

    def test_states_refresh_when_a_command_reaches_a_disconnected_roku(self):
        self.create()
        self.roku.is_offline = True
        self.poll(3)
        self.roku.is_offline = False
        self.manager.start()
        self.wait_until(lambda: self.dev.server_states["isPoweredOn"])

    def test_stop_interrupts_repeated_key_presses(self):
        self.create(rokuIRCommandPause="5")
        self.manager.start()
        self.manager.send_keypress("Up", 50)
        self.wait_until(lambda: "/keypress/Up" in self.roku.paths)
        self.manager.stop()
        self.assertFalse(self.manager.thread.is_alive())
        self.assertEqual(self.roku.paths.count("/keypress/Up"), 1)

    def test_request_that_outlives_stop_changes_nothing(self):
        self.create()
        self.roku.delay = 0.3
        self.manager.start()
        self.wait_until(lambda: self.roku.paths)
        self.manager.request_stop()
        self.manager.thread.join(5)
        self.assertFalse(self.manager.thread.is_alive())
        self.assertEqual(self.dev.history, [])
        self.assertEqual(self.roku.paths, ["/query/device-info"])
