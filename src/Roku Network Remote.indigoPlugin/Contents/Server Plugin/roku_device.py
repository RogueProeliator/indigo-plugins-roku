#! /usr/bin/env python
# -*- coding: utf-8 -*-
"""
Roku Device Communication Class

Manages communication with a single Roku device via the External Control Protocol (ECP).
This class handles all HTTP communication, command queuing, and state updates for a
single Roku device or Roku TV.

Command structure based on Roku's External Control Protocol documentation:
https://developer.roku.com/docs/developer-program/debugging/external-control-api.md
"""

# region Python Imports
import itertools
import os
import re
import socket
import time
import threading
import unicodedata
import urllib.parse
import xml.etree.ElementTree as ET
from queue import PriorityQueue
from typing import Optional, Tuple, List, Dict, Set, Any, TYPE_CHECKING
from dataclasses import dataclass
from enum import Enum

import requests
import indigo

if TYPE_CHECKING:
    from plugin import Plugin
# endregion


class RokuUnreachableError(Exception):
    """The Roku could not be found on the network or did not answer."""


class RokuHttpError(Exception):
    """The Roku answered, but refused or could not complete the request."""

    def __init__(self, status_code: int):
        self.status_code = status_code
        message = f"HTTP {status_code}"
        if self.access_refused:
            message += (
                " - on the Roku, check that Settings > System > Advanced system settings > "
                "Control by mobile apps is set to Enabled"
            )
        super().__init__(message)

    @property
    def access_refused(self) -> bool:
        """True if the Roku is blocking network control."""
        return self.status_code in (401, 403)


class CommandType(Enum):
    """Types of commands that can be queued."""
    STATUS_UPDATE = "status_update"
    KEYPRESS = "keypress"
    KEYBOARD_STRING = "keyboard_string"
    LAUNCH_APP = "launch_app"
    TUNE_CHANNEL = "tune_channel"
    DOWNLOAD_ICONS = "download_icons"
    ARBITRARY = "arbitrary"


@dataclass
class Command:
    """A command to be executed on the Roku device."""
    command_type: CommandType
    payload: Any = None

    @property
    def description(self) -> str:
        """Readable name for log messages."""
        return self.command_type.value.replace('_', ' ')


class RokuDevice:
    """
    Manages communication with a single Roku device.
    
    Features:
    - Threaded command processing via queue
    - Status polling
    - Keypress/keyboard input
    - App launching
    - TV tuner control (Roku TV)
    - Channel icon downloads
    
    All commands are queued and processed in a separate thread to avoid
    blocking the main Indigo thread.
    """
    
    ROKU_PORT = 8060
    DEFAULT_TIMEOUT = 5

    # Consecutive failures before the Roku is reported as disconnected. A single missed
    # request is common on Wi-Fi and must not fire "power turned off" triggers.
    OFFLINE_THRESHOLD = 3

    # Queue priorities - commands run before any waiting status update
    PRIORITY_STOP = 0
    PRIORITY_COMMAND = 1
    PRIORITY_STATUS_UPDATE = 2

    # Minimum time between network searches for a serial number. A search takes several
    # seconds, during which this device's other commands have to wait.
    SEARCH_INTERVAL = 60

    # Media states to apply when nothing is known to be playing
    EMPTY_MEDIA_STATES = [
        {"key": "mediaPlayerState", "value": "close"},
        {"key": "mediaPlayerApp", "value": ""},
        {"key": "mediaPositionSeconds", "value": 0},
        {"key": "mediaDurationSeconds", "value": 0},
        {"key": "mediaIsLive", "value": False},
        {"key": "mediaAudioFormat", "value": ""},
        {"key": "mediaVideoFormat", "value": ""},
        {"key": "mediaVideoResolution", "value": ""}
    ]

    def __init__(self, plugin: 'Plugin', device: indigo.Device):
        """
        Initialize the Roku device manager.
        
        Args:
            plugin: Reference to the main plugin instance
            device: The Indigo device this manager controls
        """
        self.host_plugin = plugin
        self.device = device
        self.logger = plugin.logger
        
        # Address configuration - can be an IP address, hostname or serial number
        self._address = device.pluginProps.get('httpAddress', '').strip()
        self._resolved_ip = ''  # IP currently in use for a hostname or serial number
        self._last_known_ip = device.states.get('lastDiscoveredIPAddress', '')
        self._next_search_time: float = 0
        
        # Command timing configuration
        self.ir_command_pause = float(device.pluginProps.get('rokuIRCommandPause', '0.3'))
        self.literal_command_pause = float(device.pluginProps.get('rokuLiteralCommandPause', '0.05'))
        
        # Threading infrastructure
        # Queue entries are (priority, sequence, command); the sequence number keeps
        # commands of equal priority in the order they were sent
        self.queue: PriorityQueue = PriorityQueue()
        self._queue_sequence = itertools.count()
        self.thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        
        # A slow or offline Roku must not build up a backlog of status updates, so only
        # one may be waiting or running at a time
        self._status_update_lock = threading.Lock()
        self._status_update_pending = False
        
        # Status tracking
        self.bad_calls = 0
        self.last_update_time: float = 0  # time.monotonic() when the last attempt finished
        self._is_offline = False
        self._error_shown = False  # True while the device shows an error state in Indigo
        self._failed_queries: Set[str] = set()  # Queries whose failure was already logged

        # self.device is a copy whose states are not refreshed as we update the server, so
        # values needed again later are tracked here
        self._is_tv = False
        
        # Last app list received, for use in dialogs while the Roku is asleep
        self._app_list: List[Tuple[str, str, str]] = []
        self._app_list_requested = False
        
        self.logger.debug(f"RokuDevice initialized for {device.name}")

    # ========================================================================
    # region Lifecycle Methods
    # ========================================================================
    def start(self) -> None:
        """Start the device communication thread."""
        self.thread = threading.Thread(
            target=self._process_queue,
            name=f"Roku-{self.device.id}",
            daemon=True
        )
        self.thread.start()
        self.logger.debug(f"Device thread started for {self.device.name}")
        
        # Queue an initial status update
        self.queue_status_update()

    def request_stop(self) -> None:
        """
        Tell the device communication thread to stop, without waiting for it.
        
        A network request in progress cannot be interrupted, but nothing is sent and no
        device state is changed once this returns.
        """
        self._stop_event.set()
        
        # Wake up the thread if it is waiting for a command
        self._enqueue(self.PRIORITY_STOP, None)

    def stop(self) -> None:
        """Stop the device communication thread."""
        self.request_stop()
        
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=2.0)
            
        self.logger.debug(f"Device thread stopped for {self.device.name}")

    def _enqueue(self, priority: int, command: Optional[Command]) -> None:
        """Add a command to the queue."""
        self.queue.put((priority, next(self._queue_sequence), command))

    def _process_queue(self) -> None:
        """Main thread loop - processes commands from queue."""
        while not self._stop_event.is_set():
            _priority, _sequence, command = self.queue.get()
            if command is not None and not self._stop_event.is_set():
                self._execute_command(command)

    def _execute_command(self, command: Command) -> None:
        """
        Execute a command from the queue.
        
        Args:
            command: The command to execute
        """
        try:
            if command.command_type == CommandType.STATUS_UPDATE:
                self._do_status_update()
                
            elif command.command_type == CommandType.KEYPRESS:
                key, repeat = command.payload
                self._do_keypress(key, repeat)
                
            elif command.command_type == CommandType.KEYBOARD_STRING:
                self._do_keyboard_string(command.payload)
                
            elif command.command_type == CommandType.LAUNCH_APP:
                self._do_launch_app(command.payload)
                
            elif command.command_type == CommandType.TUNE_CHANNEL:
                self._do_tune_channel(command.payload)
                
            elif command.command_type == CommandType.DOWNLOAD_ICONS:
                self._do_download_icons(command.payload)
                
            elif command.command_type == CommandType.ARBITRARY:
                self._do_arbitrary_command(command.payload)
                
        except RokuUnreachableError as e:
            # Failed polls are reported once, when the device is marked as disconnected
            if command.command_type != CommandType.STATUS_UPDATE:
                self.logger.warning(
                    f"Could not send {command.description} to {self.device.name}: {e}"
                )
        except RokuHttpError as e:
            self.logger.warning(
                f"{self.device.name} rejected {command.description}: {e}"
            )
        except Exception as e:
            self.logger.error(
                f"Error executing {command.description} for {self.device.name}: {e}"
            )
        finally:
            if command.command_type == CommandType.STATUS_UPDATE:
                # Count failed attempts too, so that an offline Roku is polled at the
                # normal interval
                self.last_update_time = time.monotonic()
                self._status_update_pending = False

    # endregion
    # ========================================================================
    
    # ========================================================================
    # region Public Command Methods
    # ========================================================================
    def queue_status_update(self) -> None:
        """Queue a status update, unless one is already waiting or running."""
        with self._status_update_lock:
            if self._status_update_pending:
                return
            self._status_update_pending = True
        
        self._enqueue(self.PRIORITY_STATUS_UPDATE, Command(CommandType.STATUS_UPDATE))

    def send_keypress(self, key: str, repeat_count: int = 1) -> None:
        """
        Queue a keypress command.
        
        Args:
            key: The key to press (e.g., 'Home', 'Select', 'Up')
            repeat_count: Number of times to repeat the keypress
        """
        self._enqueue(self.PRIORITY_COMMAND, Command(
            CommandType.KEYPRESS,
            payload=(key, repeat_count)
        ))
        self.logger.debug(f"Queued keypress: {key} (x{repeat_count})")

    def send_keyboard_string(self, text: str) -> None:
        """
        Queue a keyboard string command.
        
        Args:
            text: The text to send as keypresses
        """
        self._enqueue(self.PRIORITY_COMMAND, Command(
            CommandType.KEYBOARD_STRING,
            payload=text
        ))
        self.logger.debug(f"Queued keyboard string: {text[:20]}...")

    def launch_app(self, app_id: str) -> None:
        """
        Queue an app launch command.
        
        Args:
            app_id: The Roku app ID to launch
        """
        self._enqueue(self.PRIORITY_COMMAND, Command(
            CommandType.LAUNCH_APP,
            payload=app_id
        ))
        self.logger.debug(f"Queued app launch: {app_id}")

    def tune_channel(self, channel: str) -> None:
        """
        Queue a TV tuner channel command.
        
        Args:
            channel: The channel number to tune to
        """
        self._enqueue(self.PRIORITY_COMMAND, Command(
            CommandType.TUNE_CHANNEL,
            payload=channel
        ))
        self.logger.debug(f"Queued tune channel: {channel}")

    def download_channel_icons(self, destination: str) -> None:
        """
        Queue a channel icons download command.
        
        Args:
            destination: Directory path to save icons
        """
        self._enqueue(self.PRIORITY_COMMAND, Command(
            CommandType.DOWNLOAD_ICONS,
            payload=destination
        ))
        self.logger.debug(f"Queued icon download to: {destination}")

    def send_arbitrary_command(self, command: str) -> None:
        """
        Queue an arbitrary ECP command.
        
        Args:
            command: The raw command path (e.g., '/keypress/Home')
        """
        self._enqueue(self.PRIORITY_COMMAND, Command(
            CommandType.ARBITRARY,
            payload=command
        ))
        self.logger.debug(f"Queued arbitrary command: {command}")

    # endregion
    # ========================================================================
    
    # ========================================================================
    # region Command Implementations
    # ========================================================================
    def _do_status_update(self) -> None:
        """Execute status update queries."""
        # Every Roku supports device-info, so without it there is no point in continuing
        device_info = self._query("device-info")
        if device_info is None:
            return

        self._clear_device_error()
        self._parse_device_info(device_info)

        active_app = self._query("active-app")
        if active_app is not None:
            self._parse_active_app(active_app)

        # Query TV channel if this is a Roku TV
        if self._is_tv:
            tv_channel = self._query("tv-active-channel")
            if tv_channel is not None:
                self._parse_tv_channel(tv_channel)

        media_player = self._query("media-player")
        if media_player is not None:
            self._parse_media_player(media_player)

        # Get the app list once, so that it is available if the Roku is asleep later
        if not self._app_list_requested:
            app_list = self._query("apps")
            self._app_list_requested = True
            if app_list is not None:
                self._parse_app_list(app_list)

    def _query(self, name: str) -> Optional[str]:
        """
        Run a status query.

        A query the Roku rejects is logged once, until that query works again.

        Args:
            name: Query name, such as 'device-info'

        Returns:
            The response text, or None if the Roku rejected the query

        Raises:
            RokuUnreachableError: If the Roku did not answer
        """
        try:
            response = self._get(f"{self._base_url()}/query/{name}")
        except RokuHttpError as e:
            # Some models do not support every query; only a blocked query or a missing
            # device-info needs the user's attention
            needs_attention = e.access_refused or name == "device-info"
            if name not in self._failed_queries:
                self._failed_queries.add(name)
                log = self.logger.warning if needs_attention else self.logger.debug
                log(f"{self.device.name} rejected the {name} query: {e}")
            if name == "device-info":
                self._show_device_error("access refused" if e.access_refused else "query failed")
            return None

        self._failed_queries.discard(name)
        return response.text

    def _do_keypress(self, key: str, repeat_count: int) -> None:
        """Execute keypress command."""
        for i in range(repeat_count):
            self._post(f"{self._base_url()}/keypress/{key}")
            self.logger.debug(f"Keypress {key} sent successfully")

            # Returns early if the device is stopped, in which case the next request is refused
            if i < repeat_count - 1:
                self._stop_event.wait(self.ir_command_pause)

    def _do_keyboard_string(self, text: str) -> None:
        """Execute keyboard string command."""
        # Combine letters with their accents, so that each is sent as a single character, and
        # drop line breaks and other characters that cannot be typed
        printable_text = ''.join(
            char for char in unicodedata.normalize('NFC', text) if char.isprintable()
        )
        
        if not printable_text:
            self.logger.warning(f"No text to send to {self.device.name}")
            return
        
        self.logger.debug(f"Sending keyboard text: {printable_text}")
        
        for char in printable_text:
            # Encode every reserved character, including "/", as UTF-8
            encoded_char = urllib.parse.quote(char, safe='')
            self._post(f"{self._base_url()}/keypress/Lit_{encoded_char}")
            self._stop_event.wait(self.literal_command_pause)

    def _do_launch_app(self, app_id: str) -> None:
        """Execute app launch command."""
        self._post(f"{self._base_url()}/launch/{app_id}")
        self.logger.info(f"Launched app {app_id}")

    def _do_tune_channel(self, channel: str) -> None:
        """Execute TV tuner command."""
        self._post(f"{self._base_url()}/launch/tvinput.dtv?ch={channel}")
        self.logger.info(f"Tuned to channel {channel}")

    def _do_download_icons(self, destination: str) -> None:
        """Execute channel icon download command."""
        # Use the Control Page images folder if no destination is specified
        destination = os.path.expanduser(destination.strip()) or os.path.join(
            indigo.server.getInstallFolderPath(),
            "Web Assets/images/controls/static"
        )
        if not os.path.isdir(destination):
            self.logger.error(f"Cannot download channel icons; folder not found: {destination}")
            return
        
        apps = self._fetch_app_list()
        saved_count = 0
        
        for app_id, _version, name in apps:
            try:
                self.logger.debug(f"Downloading icon for {name} ({app_id})")
                response = self._get(f"{self._base_url()}/query/icon/{app_id}")
                
                # Content type is, for example, "image/png"
                content_type = response.headers.get("content-type", "image/png")
                extension = content_type.split(";")[0].strip().replace("image/", "")
                # Both values come from the network, so keep path separators out of the name
                filename = re.sub(r'[^\w.-]', '_', f"RokuChannelIcon_{app_id}.{extension}")
                filepath = os.path.join(destination, filename)
                
                with open(filepath, "wb") as icon_file:
                    icon_file.write(response.content)
                
                saved_count += 1
                self.logger.debug(f"Saved icon to {filepath}")
                
            except (RokuHttpError, OSError) as e:
                self.logger.warning(f"Failed to download icon for {name}: {e}")
        
        self.logger.info(f"Saved {saved_count} of {len(apps)} channel icons to {destination}")

    def _do_arbitrary_command(self, command: str) -> None:
        """Execute arbitrary command."""
        # Ensure command starts with /
        if not command.startswith('/'):
            command = '/' + command
        
        # Determine if this is a GET (query) or POST (command) based on path
        is_query = command.startswith('/query/')
        if is_query:
            response = self._get(f"{self._base_url()}{command}")
        else:
            response = self._post(f"{self._base_url()}{command}")
        
        self.logger.info(f"Arbitrary command result: {response.status_code}")
        
        # Show what a query returned, except for binary data such as icons
        if is_query and not response.headers.get("content-type", "").startswith("image/"):
            self.logger.info(f"Response to {command}:\n{response.text}")

    # endregion
    # ========================================================================
    
    # ========================================================================
    # region Query Methods (Synchronous)
    # ========================================================================
    def get_app_list(self) -> List[Tuple[str, str, str]]:
        """
        Get list of installed apps, or the last known list if the Roku does not answer.
        
        This method is synchronous and should be called from a concurrent thread
        when used for action callbacks.
        
        Returns:
            List of (app_id, version, name) tuples
        """
        try:
            return self._fetch_app_list()
        except (RokuUnreachableError, RokuHttpError) as e:
            self.logger.warning(f"Could not get the app list from {self.device.name}: {e}")
        except Exception as e:
            self.logger.error(f"Error retrieving app list from {self.device.name}: {e}")
        
        if self._app_list:
            self.logger.info(f"Using the last known app list for {self.device.name}")
        return self._app_list

    def _fetch_app_list(self) -> List[Tuple[str, str, str]]:
        """
        Request the list of installed apps.
        
        Returns:
            List of (app_id, version, name) tuples
        """
        response = self._get(f"{self._base_url()}/query/apps")
        self._parse_app_list(response.text)
        return self._app_list

    def _parse_app_list(self, xml_text: str) -> None:
        """
        Parse app list response and save it for later use.
        
        Args:
            xml_text: XML response from /query/apps
        """
        # Format: <apps><app id="123" type="appl" version="1.0">App Name</app></apps>
        # TV inputs are listed as well, with IDs such as tvinput.hdmi1
        root = ET.fromstring(xml_text)
        self._app_list = [
            (app.get("id"), app.get("version", ""), (app.text or "").strip() or app.get("id"))
            for app in root.iter("app")
            if app.get("id")
        ]

    # endregion
    # ========================================================================
    
    # ========================================================================
    # region Response Parsers
    # ========================================================================
    def _parse_device_info(self, xml_text: str) -> None:
        """
        Parse device info response and update states.
        
        Args:
            xml_text: XML response from /query/device-info
        """
        try:
            root = ET.fromstring(xml_text)
            
            if root.tag != "device-info":
                return
            
            states_to_update = []
            
            # Power state
            power_mode_elem = root.find("power-mode")
            if power_mode_elem is not None:
                is_powered_on = power_mode_elem.text == 'PowerOn'
                states_to_update.append({
                    "key": "isPoweredOn",
                    "value": is_powered_on,
                    "uiValue": "On" if is_powered_on else "Off"
                })
                
                # The mode as reported, such as PowerOn, DisplayOff, Ready or Headless
                states_to_update.append({
                    "key": "powerMode",
                    "value": power_mode_elem.text or ""
                })
            
            # Serial number
            serial_elem = root.find("serial-number")
            if serial_elem is not None and serial_elem.text:
                states_to_update.append({
                    "key": "serialNumber",
                    "value": serial_elem.text
                })
            
            # Model
            model_elem = root.find("model-name")
            if model_elem is not None and model_elem.text:
                states_to_update.append({
                    "key": "deviceModel",
                    "value": model_elem.text
                })
            
            # Is TV
            is_tv_elem = root.find("is-tv")
            if is_tv_elem is not None:
                is_tv = is_tv_elem.text == 'true'
                self._is_tv = is_tv
                states_to_update.append({
                    "key": "isTV",
                    "value": is_tv
                })
                
                # Set default TV channel state if not a TV
                if not is_tv:
                    states_to_update.append({
                        "key": "activeTunerChannel",
                        "value": "n/a"
                    })
            
            # Batch update states
            if states_to_update:
                self._update_states(states_to_update)
            
        except ET.ParseError as e:
            self.logger.error(f"Error parsing device-info XML: {e}")
        except Exception as e:
            self.logger.error(f"Error processing device info: {e}")

    def _parse_active_app(self, xml_text: str) -> None:
        """
        Parse active app response and update states.
        
        Args:
            xml_text: XML response from /query/active-app
        """
        try:
            root = ET.fromstring(xml_text)
            
            if root.tag != "active-app":
                return
            
            states_to_update = []
            
            # Active app name
            app_elem = root.find("app")
            if app_elem is not None:
                app_name = app_elem.text or ""
                states_to_update.append({
                    "key": "activeChannel",
                    "value": app_name
                })
                
                # Matches the ID in the channel icon file names; the Home screen may have none
                states_to_update.append({
                    "key": "activeAppId",
                    "value": app_elem.get("id", "")
                })
            
            # Screensaver state
            screensaver_elem = root.find("screensaver")
            screensaver_active = screensaver_elem is not None
            states_to_update.append({
                "key": "screensaverActive",
                "value": screensaver_active
            })
            
            # Batch update states
            if states_to_update:
                self._update_states(states_to_update)
            
        except ET.ParseError:
            self.logger.debug("Failed to parse active-app response")
            self._update_states([
                {"key": "activeChannel", "value": "-- error --"},
                {"key": "activeAppId", "value": ""},
                {"key": "screensaverActive", "value": False}
            ])
        except Exception as e:
            self.logger.error(f"Error processing active app: {e}")

    def _parse_tv_channel(self, xml_text: str) -> None:
        """
        Parse TV channel response and update states.
        
        Args:
            xml_text: XML response from /query/tv-active-channel
        """
        try:
            root = ET.fromstring(xml_text)
            
            if root.tag != "tv-channel":
                return
            
            channel_number = ""
            
            channel_node = root.find("channel")
            if channel_node is not None:
                number_elem = channel_node.find("number")
                if number_elem is not None and number_elem.text:
                    channel_number = number_elem.text
            
            self._update_states([{"key": "activeTunerChannel", "value": channel_number}])
            
        except ET.ParseError:
            self._update_states([{"key": "activeTunerChannel", "value": "-- error --"}])
        except Exception as e:
            self.logger.error(f"Error processing TV channel: {e}")

    def _parse_media_player(self, xml_text: str) -> None:
        """
        Parse media player response and update states.
        
        Args:
            xml_text: XML response from /query/media-player
            
        Example response:
        <player error="false" state="play">
            <plugin bandwidth="44692475 bps" id="dev" name="AppName"/>
            <format audio="aac" captions="none" container="mp4" drm="none" video="mpeg4_15" video_res="1280x546"/>
            <buffering current="1000" max="1000" target="0"/>
            <position>6916 ms</position>
            <duration>887999 ms</duration>
            <is_live>false</is_live>
            <runtime>887999 ms</runtime>
        </player>
        """
        try:
            root = ET.fromstring(xml_text)
            
            if root.tag != "player":
                return
            
            states_to_update = []
            
            # Player state (play, pause, stop, close, etc.)
            player_state = root.get("state", "close")
            player_error = root.get("error", "false") == "true"
            
            if player_error:
                player_state = "error"
            
            states_to_update.append({
                "key": "mediaPlayerState",
                "value": player_state
            })
            
            # Plugin/app info
            plugin_elem = root.find("plugin")
            if plugin_elem is not None:
                app_name = plugin_elem.get("name", "")
                states_to_update.append({
                    "key": "mediaPlayerApp",
                    "value": app_name
                })
            else:
                states_to_update.append({
                    "key": "mediaPlayerApp",
                    "value": ""
                })
            
            # Position (convert from ms to seconds)
            position_elem = root.find("position")
            if position_elem is not None and position_elem.text:
                # Format is "6916 ms" - extract the number
                position_text = position_elem.text.replace(" ms", "").strip()
                try:
                    position_ms = int(position_text)
                    position_sec = position_ms // 1000
                    states_to_update.append({
                        "key": "mediaPositionSeconds",
                        "value": position_sec
                    })
                except ValueError:
                    states_to_update.append({
                        "key": "mediaPositionSeconds",
                        "value": 0
                    })
            else:
                states_to_update.append({
                    "key": "mediaPositionSeconds",
                    "value": 0
                })
            
            # Duration (convert from ms to seconds)
            duration_elem = root.find("duration")
            if duration_elem is not None and duration_elem.text:
                duration_text = duration_elem.text.replace(" ms", "").strip()
                try:
                    duration_ms = int(duration_text)
                    duration_sec = duration_ms // 1000
                    states_to_update.append({
                        "key": "mediaDurationSeconds",
                        "value": duration_sec
                    })
                except ValueError:
                    states_to_update.append({
                        "key": "mediaDurationSeconds",
                        "value": 0
                    })
            else:
                states_to_update.append({
                    "key": "mediaDurationSeconds",
                    "value": 0
                })
            
            # Is live content
            is_live_elem = root.find("is_live")
            if is_live_elem is not None and is_live_elem.text:
                is_live = is_live_elem.text.lower() == "true"
                states_to_update.append({
                    "key": "mediaIsLive",
                    "value": is_live
                })
            else:
                states_to_update.append({
                    "key": "mediaIsLive",
                    "value": False
                })
            
            # Format info
            format_elem = root.find("format")
            if format_elem is not None:
                audio_format = format_elem.get("audio", "")
                video_format = format_elem.get("video", "")
                video_res = format_elem.get("video_res", "")
                
                states_to_update.append({
                    "key": "mediaAudioFormat",
                    "value": audio_format
                })
                states_to_update.append({
                    "key": "mediaVideoFormat",
                    "value": video_format
                })
                states_to_update.append({
                    "key": "mediaVideoResolution",
                    "value": video_res
                })
            else:
                states_to_update.append({"key": "mediaAudioFormat", "value": ""})
                states_to_update.append({"key": "mediaVideoFormat", "value": ""})
                states_to_update.append({"key": "mediaVideoResolution", "value": ""})
            
            # Batch update states
            if states_to_update:
                self._update_states(states_to_update)
            
        except ET.ParseError:
            self.logger.debug("Failed to parse media-player response")
            # Set default/empty values on parse error
            self._update_states(self.EMPTY_MEDIA_STATES)
        except Exception as e:
            self.logger.error(f"Error processing media player: {e}")

    # endregion
    # ========================================================================
    
    # ========================================================================
    # region HTTP Methods
    # ========================================================================
    def _get(self, url: str) -> requests.Response:
        """Perform an HTTP GET request; see _request."""
        return self._request("GET", url)

    def _post(self, url: str) -> requests.Response:
        """Perform an HTTP POST request; see _request."""
        return self._request("POST", url)

    def _request(self, method: str, url: str) -> requests.Response:
        """
        Perform an HTTP request and track whether the Roku is reachable.

        Args:
            method: HTTP method
            url: Full URL to request

        Returns:
            The successful response

        Raises:
            RokuUnreachableError: If the Roku did not answer
            RokuHttpError: If the Roku answered with an error status
        """
        if self._stop_event.is_set():
            raise RokuUnreachableError("communication with the device was stopped")
        
        self.logger.debug(f"HTTP {method}: {url}")
        try:
            response = requests.request(method, url, timeout=self.DEFAULT_TIMEOUT)
        except requests.exceptions.RequestException as e:
            self.logger.debug(f"HTTP {method} failed: {e}")
            self._record_failure()
            raise RokuUnreachableError("the device may be off or unreachable") from e

        # Any answer, even an error, means the Roku is on the network
        self._record_success()

        # A Response is falsy for 4xx/5xx statuses, so test ok rather than the response itself
        if not response.ok:
            raise RokuHttpError(response.status_code)
        return response

    # endregion
    # ========================================================================
    
    # ========================================================================
    # region Address Resolution
    # ========================================================================
    def _base_url(self) -> str:
        """
        Get the root URL of the Roku's control service.

        Raises:
            RokuUnreachableError: If the Roku's address cannot be determined
        """
        address = self._get_address()
        if not address:
            self._record_failure()
            raise RokuUnreachableError(f"{self._address} was not found on the network")

        ip, port = address
        return f"http://{ip}:{port}"

    def _get_address(self) -> Optional[Tuple[str, int]]:
        """
        Get the IP address and port for the Roku device.
        
        A hostname or serial number is resolved to an IP address, which is then kept
        until the Roku stops answering on it.
        
        Returns:
            Tuple of (ip_address, port) or None if not found
        """
        if self._is_valid_ip(self._address):
            return (self._address, self.ROKU_PORT)
        
        if not self._resolved_ip:
            if self._is_hostname(self._address):
                self._resolved_ip = self._resolve_hostname()
            else:
                self._resolved_ip = self._resolve_serial_number()
        
        if not self._resolved_ip:
            return None
        return (self._resolved_ip, self.ROKU_PORT)

    def _resolve_hostname(self) -> str:
        """
        Look up the configured hostname.
        
        Requests are sent to the IP address rather than the hostname because a Roku may
        refuse requests that are addressed to a name.
        
        Returns:
            IP address, or an empty string if the lookup failed
        """
        try:
            return socket.gethostbyname(self._address)
        except (OSError, UnicodeError) as e:
            self.logger.debug(f"Could not look up {self._address}: {e}")
            return ''

    def _resolve_serial_number(self) -> str:
        """
        Find the configured serial number on the network.
        
        Returns:
            The current IP address, the last known one if the Roku did not answer the
            search, or an empty string if it has never been found
        """
        if time.monotonic() >= self._next_search_time:
            ip_address = self.host_plugin.discovery.resolve_serial_to_ip(self._address)
            self._next_search_time = time.monotonic() + self.SEARCH_INTERVAL
            
            if ip_address:
                self.logger.debug(f"Found IP address {ip_address} for serial #{self._address}")
                self._last_known_ip = ip_address
                self._update_states([{"key": "lastDiscoveredIPAddress", "value": ip_address}])
        
        return self._last_known_ip

    def _forget_address(self) -> None:
        """Forget a resolved IP address, in case the Roku has been given a new one."""
        if self._resolved_ip:
            self._resolved_ip = ''
            self.host_plugin.discovery.forget(self._address)

    @staticmethod
    def _is_hostname(address: str) -> bool:
        """
        Check if a non-IP address is a hostname rather than a Roku serial number.
        
        Serial numbers contain only letters and digits.
        """
        return not address.isalnum()

    @staticmethod
    def _is_valid_ip(address: str) -> bool:
        """
        Check if address is a valid IPv4 address.
        
        Args:
            address: Address string to check
            
        Returns:
            True if valid IPv4 address
        """
        pattern = r'^(\d{1,3}\.){3}\d{1,3}$'
        if re.match(pattern, address):
            parts = address.split('.')
            return all(0 <= int(part) <= 255 for part in parts)
        return False

    # endregion
    # ========================================================================
    
    # ========================================================================
    # region Connection Tracking and Device States
    # ========================================================================
    def _record_success(self) -> None:
        """Note that the Roku answered, and recover if it was marked as disconnected."""
        self.bad_calls = 0

        if self._is_offline:
            self._is_offline = False
            self.logger.info(f"Connection restored to {self.device.name}")
            
            # Replace the disconnected states, even if periodic updates are turned off
            self.queue_status_update()

    def _record_failure(self) -> None:
        """Note that the Roku did not answer, and mark it disconnected after repeated failures."""
        if self._stop_event.is_set():
            return
        
        self.bad_calls += 1
        self._forget_address()

        if self.bad_calls < self.OFFLINE_THRESHOLD or self._is_offline:
            return

        self._is_offline = True
        self.logger.warning(
            f"{self.device.name} is not responding; it may be off or unreachable"
        )
        self._clear_device_error()
        self._update_states([
            {"key": "activeChannel", "value": ""},
            {"key": "activeAppId", "value": ""},
            {"key": "screensaverActive", "value": False},
            {"key": "isPoweredOn", "value": False, "uiValue": "Disconnected"},
            {"key": "powerMode", "value": "Disconnected"}
        ] + self.EMPTY_MEDIA_STATES)

    def _update_states(self, states: List[Dict[str, Any]]) -> None:
        """Update device states on the Indigo server."""
        # A request may finish after the device was stopped
        if not self._stop_event.is_set():
            self.device.updateStatesOnServer(states)

    def _show_device_error(self, message: str) -> None:
        """Show an error on the device in Indigo without changing its last known states."""
        if not self._error_shown and not self._stop_event.is_set():
            self._error_shown = True
            self.device.setErrorStateOnServer(message)

    def _clear_device_error(self) -> None:
        """Remove an error shown by _show_device_error."""
        if self._error_shown:
            self._error_shown = False
            self.device.setErrorStateOnServer(None)

    # endregion
    # ========================================================================
