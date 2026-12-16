# Roku Network Remote Plugin for Indigo

Control your Roku streaming devices and Roku TVs from Indigo Home Automation.

## Version 2026.4.1

### New

- Current App ID state, which matches the channel icon file names, and a Power Mode state
- Punctuation and accented letters in text sent to the Roku
- Variable and device state substitutions in the text, channel, app ID and command of an action
- Launching an app by its ID, and an action for sending arbitrary commands
- TV inputs in the list of apps, and hostnames as a device address

### Changed

- Restarting the plugin or a device no longer turns Is Powered On off. A Roku that stops answering is shown as disconnected after three failed attempts rather than one.
- Debug logging is now either Off or On. Off shows normal messages; the former Low setting becomes Off.
- Actions with missing or invalid settings are reported and not sent.

### Fixed

- Channel icons are saved to the current Control Page images folder
- A Roku that refuses network control is reported, along with how to allow it
- Commands are no longer delayed while a Roku is offline
- A Roku that is selected by serial number is found again when its IP address changes

Version 2025 was a complete rewrite that removed the dependency on RPFramework.

## Features

- **Automatic Device Discovery** - Find Roku devices on your network via UPnP/SSDP
- **Remote Control** - Send any button press from the Roku remote
- **Keyboard Input** - Send text strings for search and input fields
- **App Launching** - Launch any installed channel/app
- **TV Tuner Control** - Set channels on Roku TV devices
- **Status Monitoring** - Track power state, current app, current media, and TV channel
- **Channel Icons** - Download app icons for use in Control Pages

## Requirements

- Indigo 2025.1 or later
- Python 3.11 or later (included with Indigo)
- Network access to Roku device(s)
- On each Roku, Settings > System > Advanced system settings > Control by mobile apps set to Enabled

## API Reference

This plugin uses Roku's External Control Protocol (ECP):
https://developer.roku.com/docs/developer-program/debugging/external-control-api.md

## Development

The tests use a simulated Roku, so neither Indigo nor a Roku is needed. Run them from the repository root with the Python that Indigo uses:

```
python3 -m unittest
```

To publish a release, set `PluginVersion` and `CFBundleVersion` in `Info.plist` and the version above, then run the "Release for Indigo" workflow with the version number preceded by `v`, such as `v2026.4.1`.

## Support

- [Full Documentation](https://github.com/RogueProeliator/indigo-plugins-roku/wiki)
- [GitHub Repository](https://github.com/RogueProeliator/indigo-plugins-roku)
- [Help Forum](https://forums.indigodomo.com/viewforum.php?f=61)

## License

MIT License - See LICENSE for details.

## Credits

Developed by RogueProeliator <rp@rogueproeliator.com>

---

_**Previous Indigo Releases**_  
[v2.4.8 Plugin Indigo 7.3 through 2022.1](https://github.com/RogueProeliator/indigo-plugins-roku/releases/tag/v2.4.8)<br>
[v1.6.19 Plugin Indigo 6 - Indigo 7.2](https://github.com/RogueProeliator/indigo-plugins-roku/releases/tag/v1.6.19)