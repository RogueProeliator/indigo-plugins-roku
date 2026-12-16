"""Checks that the files in the plugin bundle agree with each other."""

import plistlib
import re
import unittest
import xml.etree.ElementTree as ET

from tests.fakes import BUNDLE_PATH, PLUGIN_PATH

from plugin import ACTION_FIELDS, SUBSTITUTION_FIELDS, Plugin


class BundleTests(unittest.TestCase):

    def test_versions_match(self):
        with open(BUNDLE_PATH / "Contents" / "Info.plist", "rb") as plist_file:
            info = plistlib.load(plist_file)
        self.assertEqual(info["CFBundleVersion"], info["PluginVersion"])
        readme = (BUNDLE_PATH.parent.parent / "README.md").read_text(encoding="utf-8")
        self.assertIn(f"## Version {info['PluginVersion']}\n", readme)

    def test_every_updated_state_is_defined(self):
        source = (PLUGIN_PATH / "roku_device.py").read_text(encoding="utf-8")
        updated = set(re.findall(r'"key": "(\w+)"', source))
        defined = {state.get("id") for state in ET.parse(PLUGIN_PATH / "Devices.xml").iter("State")}
        self.assertEqual(updated, defined)

    def test_action_fields_are_defined(self):
        defined = {
            action.get("id"): {
                field.get("id") for field in action.iter("Field")
                if field.get("type") in ("menu", "textfield")
            }
            for action in ET.parse(PLUGIN_PATH / "Actions.xml").iter("Action")
            if action.find("ConfigUI") is not None
        }
        self.assertEqual(defined, {key: set(fields) for key, fields in ACTION_FIELDS.items()})
        self.assertLessEqual(set(SUBSTITUTION_FIELDS), set().union(*defined.values()))

    def test_callbacks_exist(self):
        for path in PLUGIN_PATH.glob("*.xml"):
            root = ET.parse(path)
            names = [element.text for element in root.iter("CallbackMethod")]
            names += [item.get("method") for item in root.iter("List") if item.get("method")]
            for name in names:
                with self.subTest(file=path.name, callback=name):
                    self.assertTrue(callable(getattr(Plugin, name, None)))
