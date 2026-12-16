"""Tests for finding Rokus on the network."""

import logging
import socket
import threading
import time
import unittest
from unittest import mock

from tests import fakes  # noqa: F401 - makes the plugin's modules importable

from roku_discovery import RokuDiscovery

DEVICES = {"SERIAL1": "10.0.0.1", "SERIAL2": "10.0.0.2"}


class DiscoveryTests(unittest.TestCase):

    def setUp(self):
        self.requests_received = 0
        self.requests_to_ignore = 0

        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.socket.bind(("127.0.0.1", 0))
        self.addCleanup(self.socket.close)
        threading.Thread(target=self._answer_searches, daemon=True).start()

        for name, value in (
            ("SSDP_ADDR", "127.0.0.1"),
            ("SSDP_PORT", self.socket.getsockname()[1]),
            ("SEARCH_REQUEST_INTERVAL", 0.05),
            ("DEFAULT_TIMEOUT", 0.4)
        ):
            patch = mock.patch.object(RokuDiscovery, name, value)
            patch.start()
            self.addCleanup(patch.stop)

        logger = logging.getLogger("Discovery")
        logger.addHandler(logging.NullHandler())
        logger.propagate = False
        self.discovery = RokuDiscovery(logger)

    def _answer_searches(self):
        while True:
            try:
                _request, address = self.socket.recvfrom(4096)
            except OSError:
                return
            self.requests_received += 1
            if self.requests_received <= self.requests_to_ignore:
                continue
            for serial_number, ip_address in DEVICES.items():
                self.socket.sendto(
                    (
                        "HTTP/1.1 200 OK\r\n"
                        "ST: roku:ecp\r\n"
                        f"USN: uuid:roku:ecp:{serial_number}\r\n"
                        f"LOCATION: http://{ip_address}:8060/\r\n\r\n"
                    ).encode(),
                    address
                )

    def test_devices_are_found_once_within_the_timeout(self):
        start_time = time.monotonic()
        devices = self.discovery.discover_devices(0.4)
        self.assertLess(time.monotonic() - start_time, 0.6)
        self.assertEqual({d.serial_number: d.ip_address for d in devices}, DEVICES)
        self.assertEqual(len(devices), 2)

    def test_lost_requests_are_repeated(self):
        self.requests_to_ignore = 2
        self.assertEqual(len(self.discovery.discover_devices(0.4)), 2)
        self.assertEqual(self.requests_received, 3)

    def test_threads_share_one_search(self):
        found = {}

        def resolve(serial_number):
            found[serial_number] = self.discovery.resolve_serial_to_ip(serial_number)

        threads = [
            threading.Thread(target=resolve, args=(serial_number,))
            for serial_number in ("SERIAL1", "SERIAL2", "UNKNOWN")
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(found, {**DEVICES, "UNKNOWN": None})
        self.assertEqual(self.requests_received, RokuDiscovery.SEARCH_REQUEST_COUNT)

    def test_forgotten_device_is_searched_for_again(self):
        self.discovery.resolve_serial_to_ip("SERIAL1")
        self.discovery.resolve_serial_to_ip("SERIAL1")
        self.assertEqual(self.requests_received, 3)
        self.discovery.forget("SERIAL1")
        self.assertEqual(self.discovery.resolve_serial_to_ip("SERIAL1"), "10.0.0.1")
        self.assertEqual(self.requests_received, 6)
