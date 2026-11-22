import logging
import re
import socket
import struct
import threading
import time

logger = logging.getLogger("wsd_scan")

SSDP_GROUP = "239.255.255.250"
SSDP_PORT = 1900

_BYEBYE = re.compile(rb"^NTS:\s*ssdp:byebye\s*$", re.IGNORECASE | re.MULTILINE)


class SsdpPresence:
    def __init__(self, device_ip, absent_after_s):
        self.device_ip = device_ip
        self.absent_after_s = absent_after_s
        self._last_alive = None
        self._lock = threading.Lock()

    def start(self, local_ip):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        sock.bind(("", SSDP_PORT))
        membership = struct.pack("4s4s", socket.inet_aton(SSDP_GROUP), socket.inet_aton(local_ip))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, membership)
        threading.Thread(target=self._listen, args=(sock,), daemon=True).start()

    def _listen(self, sock):
        while True:
            message, (sender_ip, _) = sock.recvfrom(4096)
            self.observe(sender_ip, message, time.monotonic())

    def observe(self, sender_ip, message, now):
        if sender_ip != self.device_ip:
            return
        with self._lock:
            if _BYEBYE.search(message):
                logger.info("%s announced ssdp:byebye.", sender_ip)
                self._last_alive = None
            else:
                self._last_alive = now

    def is_present(self, now):
        with self._lock:
            return self._last_alive is not None and now - self._last_alive < self.absent_after_s
