"""Tests for the plugin's actions, dialogs and device handling."""

import logging
from types import SimpleNamespace
from unittest import mock

from tests.fakes import FakeDevice, RokuTestCase

import indigo
from plugin import Plugin


class PluginTestCase(RokuTestCase):
    """Base class that creates the plugin."""

    def setUp(self):
        super().setUp()
        self.start_patch(mock.patch.object(
            Plugin, "variables", {"1": "5.1", "2": "a@b", "3": "news", "4": ""}
        ))
        self.plugin = self.create_plugin()
        self.addCleanup(self.plugin.shutdown)

    def create_plugin(self, **prefs):
        """Create a plugin object with the given saved preferences."""
        return Plugin("id", "Roku", "1.0", indigo.Dict(prefs))


class LoggingTests(PluginTestCase):

    def test_debug_setting(self):
        for saved, level in ((None, logging.INFO), ("0", logging.INFO), ("2", logging.DEBUG)):
            with self.subTest(saved=saved):
                prefs = {} if saved is None else {"debugLevel": saved}
                plugin = self.create_plugin(**prefs)
                self.assertEqual(plugin.indigo_log_handler.level, level)

    def test_former_low_setting_becomes_off(self):
        plugin = self.create_plugin(debugLevel="1")
        self.assertEqual(plugin.indigo_log_handler.level, logging.INFO)
        self.assertEqual(plugin.pluginPrefs["debugLevel"], "0")


class DeviceTests(PluginTestCase):

    def test_restart_does_not_turn_power_off(self):
        dev = FakeDevice(httpAddress="127.0.0.1")
        for _ in range(2):
            dev.history.clear()
            self.plugin.deviceStartComm(dev)
            self.wait_until(lambda: dev.values_of("isPoweredOn"))
            self.plugin.deviceStopComm(dev)
            self.assertNotIn(False, dev.values_of("isPoweredOn"))
        self.assertEqual(self.plugin.managed_devices, {})

    def test_second_start_replaces_the_first(self):
        dev = FakeDevice(httpAddress="127.0.0.1")
        self.plugin.deviceStartComm(dev)
        first = self.plugin.managed_devices[dev.id]
        self.plugin.deviceStartComm(dev)
        self.assertFalse(first.thread.is_alive())
        self.assertIsNot(self.plugin.managed_devices[dev.id], first)

    def validate(self, address):
        """Validate a device dialog with the given address."""
        return self.plugin.validateDeviceConfigUi(
            indigo.Dict(httpAddress=address, updateInterval="10"), "rokuRemoteDevice", 0
        )

    def test_address_is_saved_without_spaces(self):
        is_valid, values = self.validate(" 10.0.0.5 ")
        self.assertTrue(is_valid)
        self.assertEqual((values["httpAddress"], values["address"]), ("10.0.0.5", "10.0.0.5"))

    def test_address_validation(self):
        for address in ("10.0.0.5", "roku.local", "living-room", "YN00H1234", "12345678"):
            with self.subTest(address=address):
                self.assertTrue(self.validate(address)[0])
        for address in ("", "999.1.1.1", "10.0.0", "10.0 .0.5"):
            with self.subTest(address=address):
                self.assertIn("httpAddress", self.validate(address)[2])


class ActionTests(PluginTestCase):

    VALID = (
        ("remoteButtonToRoku", {"buttonSelect": "Up", "repeatCount": "2"}, ["/keypress/Up"] * 2),
        ("remoteButtonToRoku", {"buttonSelect": "Up", "repeatCount": ""}, ["/keypress/Up"]),
        ("remoteButtonToRoku", {"buttonSelect": "Up"}, ["/keypress/Up"]),
        ("sendKeyboardString", {"rokuKeyboardText": "%%v:2%%"},
         ["/keypress/Lit_a", "/keypress/Lit_%40", "/keypress/Lit_b"]),
        ("launchChannel", {"rokuAppId": "12"}, ["/launch/12"]),
        ("launchChannel", {"rokuAppId": 12}, ["/launch/12"]),
        ("launchChannel", {"rokuAppId": "12", "customAppId": "13"}, ["/launch/13"]),
        ("launchChannel", {"rokuAppId": "12", "customAppId": "%%v:4%%"}, ["/launch/12"]),
        ("tuneToStation", {"rokuTVChannel": " 7 "}, ["/launch/tvinput.dtv?ch=7"]),
        ("tuneToStation", {"rokuTVChannel": "%%v:1%%"}, ["/launch/tvinput.dtv?ch=5.1"]),
        ("sendArbitraryCommand", {"commandToSend": "keypress/Home"}, ["/keypress/Home"])
    )
    INVALID = (
        ("remoteButtonToRoku", {"buttonSelect": ""}, "buttonSelect"),
        ("remoteButtonToRoku", {"buttonSelect": "Up", "repeatCount": "0"}, "repeatCount"),
        ("remoteButtonToRoku", {"buttonSelect": "Up", "repeatCount": "x"}, "repeatCount"),
        ("sendKeyboardString", {}, "rokuKeyboardText"),
        ("sendKeyboardString", {"rokuKeyboardText": "%%v:99%%"}, "rokuKeyboardText"),
        ("launchChannel", {}, "rokuAppId"),
        ("tuneToStation", {"rokuTVChannel": "abc"}, "rokuTVChannel"),
        ("downloadChannelIcons", {"destinationOverride": "/no/such/folder"}, "destinationOverride"),
        ("sendArbitraryCommand", {"commandToSend": " "}, "commandToSend")
    )

    def setUp(self):
        super().setUp()
        # Without updates, only the actions send requests to the Roku
        self.dev = FakeDevice(httpAddress="127.0.0.1")
        with mock.patch("roku_device.RokuDevice.queue_status_update"):
            self.plugin.deviceStartComm(self.dev)
        self.manager = self.plugin.managed_devices[self.dev.id]

    def execute(self, action_id, props):
        """Run an action and wait for its commands to be sent."""
        self.roku.paths.clear()
        action = SimpleNamespace(pluginTypeId=action_id, props=indigo.Dict(props))
        self.plugin.execute_action(action, self.dev)

    def test_valid_actions(self):
        for action_id, props, paths in self.VALID:
            with self.subTest(action_id=action_id, props=props):
                self.assertTrue(
                    self.plugin.validateActionConfigUi(indigo.Dict(props), action_id, 1)[0]
                )
                self.execute(action_id, props)
                self.wait_until(lambda: len(self.roku.paths) >= len(paths))
                self.assertEqual(self.roku.paths, paths)
        self.assertEqual(self.warnings, [])

    def test_invalid_actions(self):
        for action_id, props, field_id in self.INVALID:
            with self.subTest(action_id=action_id, props=props):
                result = self.plugin.validateActionConfigUi(indigo.Dict(props), action_id, 1)
                self.assertFalse(result[0])
                self.assertIn(field_id, result[2])

                self.records.clear()
                self.execute(action_id, props)
                self.assertEqual(len(self.warnings), 1)
                self.assertTrue(self.manager.queue.empty())

    def test_variable_value_is_checked_when_the_action_runs(self):
        props = {"rokuTVChannel": "%%v:3%%"}
        self.assertTrue(
            self.plugin.validateActionConfigUi(indigo.Dict(props), "tuneToStation", 1)[0]
        )
        self.execute("tuneToStation", props)
        self.assertEqual(len(self.warnings), 1)

    def test_launch_menu_keeps_an_app_that_is_no_longer_listed(self):
        menu = self.plugin.retrieve_roku_apps(
            values_dict=indigo.Dict(rokuAppId="99"), target_id=self.dev.id
        )
        self.assertEqual(menu, [("99", "Application 99"), ("12", "Netflix")])
