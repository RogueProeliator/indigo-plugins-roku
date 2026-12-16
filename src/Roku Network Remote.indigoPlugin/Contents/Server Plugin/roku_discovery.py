#! /usr/bin/env python
# -*- coding: utf-8 -*-
"""
Roku UPnP Discovery Module

Implements SSDP (Simple Service Discovery Protocol) to find Roku devices on the local network.
Roku devices respond to SSDP M-SEARCH requests with their location URL and USN containing
their serial number.
"""

# region Python Imports
import re
import socket
import threading
import time
from dataclasses import dataclass
from typing import Optional, List, Dict, Tuple
import logging
# endregion


@dataclass
class RokuInfo:
    """Information about a discovered Roku device."""
    serial_number: str
    ip_address: str
    port: int
    location: str
    usn: str  # Full USN string


class RokuDiscovery:
    """
    UPnP SSDP discovery for Roku devices.
    
    Roku devices respond to SSDP M-SEARCH requests with their location URL
    and a USN (Unique Service Name) that contains their serial number.
    
    Example USN: uuid:roku:ecp:YN00H12345678
    Example Location: http://192.168.1.100:8060/
    """
    
    # SSDP multicast address and port
    SSDP_ADDR = '239.255.255.250'
    SSDP_PORT = 1900
    
    # Roku-specific URN
    ROKU_URN = 'roku:ecp'
    
    # Default timeouts
    DEFAULT_TIMEOUT = 5.0
    CACHE_TIMEOUT = 300  # 5 minutes
    
    # UDP messages can be lost, so the search request is sent more than once
    SEARCH_REQUEST_COUNT = 3
    SEARCH_REQUEST_INTERVAL = 0.5

    def __init__(self, logger: logging.Logger):
        """
        Initialize the discovery module.
        
        Args:
            logger: Logger instance from the plugin
        """
        self.logger = logger
        
        # Cache for discovered devices. Each device thread and the configuration dialogs use
        # this object, so only one search runs at a time.
        self._search_lock = threading.Lock()
        self._cache: Dict[str, RokuInfo] = {}
        self._cache_time: float = float('-inf')  # time.monotonic() of the last search

    def discover_devices(self, timeout: float = DEFAULT_TIMEOUT) -> List[RokuInfo]:
        """
        Discover Roku devices on the local network using SSDP.
        
        Args:
            timeout: How long to wait for responses (seconds)
            
        Returns:
            List of RokuInfo objects for discovered devices
        """
        with self._search_lock:
            return self._search(timeout)

    def _search(self, timeout: float) -> List[RokuInfo]:
        """
        Search the network and update the cache; the caller must hold the search lock.
        
        Args:
            timeout: How long to wait for responses (seconds)
            
        Returns:
            List of RokuInfo objects for discovered devices
        """
        devices: Dict[str, RokuInfo] = {}
        search_request = self._build_search_request().encode('utf-8')
        
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                self.logger.debug(f"Sending SSDP search for {self.ROKU_URN}")
                
                now = time.monotonic()
                deadline = now + timeout
                next_request_time = now
                requests_left = self.SEARCH_REQUEST_COUNT
                
                while now < deadline:
                    if requests_left and now >= next_request_time:
                        sock.sendto(search_request, (self.SSDP_ADDR, self.SSDP_PORT))
                        requests_left -= 1
                        next_request_time = now + self.SEARCH_REQUEST_INTERVAL
                    
                    # Wait for a response until it is time to repeat the request or finish
                    wait_until = min(deadline, next_request_time) if requests_left else deadline
                    sock.settimeout(max(wait_until - time.monotonic(), 0.01))
                    try:
                        response, addr = sock.recvfrom(4096)
                    except socket.timeout:
                        pass
                    else:
                        self.logger.debug(f"SSDP response from {addr[0]}")
                        roku_info = self._parse_response(response.decode('utf-8', errors='ignore'))
                        if roku_info and roku_info.serial_number not in devices:
                            devices[roku_info.serial_number] = roku_info
                            self.logger.debug(
                                f"Found Roku: {roku_info.serial_number} at {roku_info.ip_address}"
                            )
                    
                    now = time.monotonic()
                    
        except OSError as e:
            self.logger.error(f"SSDP discovery error: {e}")
        
        self._cache = devices
        self._cache_time = time.monotonic()
        
        return list(devices.values())

    def resolve_serial_to_ip(self, serial_number: str) -> Optional[str]:
        """
        Resolve a Roku serial number to an IP address.
        
        First checks cache, then performs discovery if needed.
        
        Args:
            serial_number: The Roku device serial number
            
        Returns:
            IP address string, or None if not found
        """
        request_time = time.monotonic()
        device = self._get_cached(serial_number)
        
        if device is None:
            self.logger.debug(f"Cache miss for {serial_number}, performing discovery")
            with self._search_lock:
                # Another thread may have completed a search while this one was waiting
                if self._cache_time < request_time:
                    self._search(self.DEFAULT_TIMEOUT)
                device = self._get_cached(serial_number)
        
        if device is None:
            self.logger.debug(f"Serial number {serial_number} not found on network")
            return None
        return device.ip_address

    def _build_search_request(self) -> str:
        """
        Build an SSDP M-SEARCH request.
        
        Returns:
            The M-SEARCH request string
        """
        return (
            f"M-SEARCH * HTTP/1.1\r\n"
            f"HOST: {self.SSDP_ADDR}:{self.SSDP_PORT}\r\n"
            f"MAN: \"ssdp:discover\"\r\n"
            f"MX: 3\r\n"
            f"ST: {self.ROKU_URN}\r\n"
            f"\r\n"
        )

    def _parse_response(self, response_text: str) -> Optional[RokuInfo]:
        """
        Parse an SSDP response into RokuInfo.
        
        Args:
            response_text: The raw SSDP response
            
        Returns:
            RokuInfo object or None if parsing fails
        """
        try:
            # Check if this is a Roku device response
            if self.ROKU_URN not in response_text.lower():
                return None
            
            # Extract headers
            headers = self._parse_headers(response_text)
            
            location = headers.get('location', headers.get('LOCATION', ''))
            usn = headers.get('usn', headers.get('USN', ''))
            
            if not location or not usn:
                return None
            
            # Parse location URL for IP and port
            ip_address, port = self._parse_location(location)
            if not ip_address:
                return None
            
            # Parse USN for serial number
            serial_number = self._parse_usn(usn)
            if not serial_number:
                return None
            
            return RokuInfo(
                serial_number=serial_number,
                ip_address=ip_address,
                port=port,
                location=location,
                usn=usn
            )
            
        except Exception as e:
            self.logger.debug(f"Error parsing SSDP response: {e}")
            return None

    def _parse_headers(self, response_text: str) -> Dict[str, str]:
        """
        Parse HTTP headers from response text.
        
        Args:
            response_text: Raw HTTP response
            
        Returns:
            Dictionary of header names to values
        """
        headers = {}
        lines = response_text.split('\r\n')
        
        for line in lines[1:]:  # Skip status line
            if ':' in line:
                key, value = line.split(':', 1)
                headers[key.strip().lower()] = value.strip()
        
        return headers

    def _parse_location(self, location: str) -> Tuple[Optional[str], int]:
        """
        Parse IP address and port from SSDP location URL.
        
        Args:
            location: Location URL (e.g., 'http://192.168.1.100:8060/')
            
        Returns:
            Tuple of (ip_address, port) or (None, 0) on failure
        """
        # Pattern to match http://IP:PORT/
        pattern = r'http://(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}):?(\d+)?/?'
        match = re.match(pattern, location, re.IGNORECASE)
        
        if match:
            ip = match.group(1)
            port = int(match.group(2)) if match.group(2) else 8060
            return (ip, port)
        
        return (None, 0)

    def _parse_usn(self, usn: str) -> Optional[str]:
        """
        Parse serial number from USN string.
        
        Args:
            usn: USN string (e.g., 'uuid:roku:ecp:YN00H12345678')
            
        Returns:
            Serial number string or None
        """
        # USN format: uuid:roku:ecp:SERIALNUMBER
        usn_lower = usn.lower()
        
        if 'uuid:roku:ecp:' in usn_lower:
            # Extract everything after the prefix
            parts = usn.split(':')
            if len(parts) >= 4:
                return parts[3]
        
        return None

    def _get_cached(self, serial_number: str) -> Optional[RokuInfo]:
        """Get a device from the cache, or None if it is missing or the cache has expired."""
        if time.monotonic() - self._cache_time >= self.CACHE_TIMEOUT:
            return None
        return self._cache.get(serial_number)

    def forget(self, serial_number: str) -> None:
        """Remove a device from the cache, so that the next lookup searches the network."""
        self._cache.pop(serial_number, None)


# ============================================================================
# Stand-alone testing
# ============================================================================
if __name__ == '__main__':
    """Test discovery when run directly."""
    # Set up logging
    logging.basicConfig(
        level=logging.DEBUG,
        format='%(asctime)s - %(levelname)s - %(message)s'
    )
    logger = logging.getLogger(__name__)
    
    # Create discovery instance
    discovery = RokuDiscovery(logger)
    
    # Run discovery
    print("Searching for Roku devices...")
    devices = discovery.discover_devices(timeout=10)
    
    if devices:
        print(f"\nFound {len(devices)} device(s):")
        for device in devices:
            print(f"  Serial: {device.serial_number}")
            print(f"  IP: {device.ip_address}:{device.port}")
            print(f"  Location: {device.location}")
            print()
    else:
        print("No Roku devices found.")
