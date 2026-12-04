import socket
from dataclasses import dataclass

SYS_UPTIME = "1.3.6.1.2.1.1.3.0"
PANEL_TEXT = "1.3.6.1.2.1.43.16.5.1.2.1.1"

_INTEGER_TAGS = {0x02, 0x41, 0x42, 0x43}
_OCTET_STRING = 0x04
_SEQUENCE = 0x30
_GET_REQUEST = 0xA0


@dataclass(frozen=True)
class PrinterState:
    uptime_s: float
    panel_text: str
    awake: bool


class SnmpPrinter:
    """Reads the printer's uptime and the first line of its control panel over SNMPv1 (RFC 1157, Printer MIB
    prtConsoleDisplayBufferText). The network controller answers these queries while the printer sleeps without
    waking it, so the receiver can poll them every few seconds."""

    def __init__(self, host, community, sleep_text, timeout_s=1.0):
        self.host = host
        self.community = community
        self.sleep_text = sleep_text
        self.timeout_s = timeout_s

    def read(self):
        """Return a PrinterState, or None when the printer does not answer."""
        try:
            values = snmp_get(self.host, self.community, [SYS_UPTIME, PANEL_TEXT], self.timeout_s)
        except (OSError, ValueError):
            return None
        uptime_ticks, panel_text = values[SYS_UPTIME], values[PANEL_TEXT]
        if not isinstance(uptime_ticks, int) or not isinstance(panel_text, str):
            return None
        panel_text = panel_text.strip()
        return PrinterState(uptime_ticks / 100, panel_text, self.sleep_text.lower() not in panel_text.lower())


def snmp_get(host, community, oids, timeout_s):
    request = encode_get_request(community, oids)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout_s)
        sock.sendto(request, (host, 161))
        response, _ = sock.recvfrom(65535)
    return decode_response(response)


def encode_get_request(community, oids):
    varbinds = b"".join(_tlv(_SEQUENCE, _encode_oid(oid) + b"\x05\x00") for oid in oids)
    pdu = _tlv(_GET_REQUEST, _tlv(0x02, b"\x01") + _tlv(0x02, b"\x00") + _tlv(0x02, b"\x00")
               + _tlv(_SEQUENCE, varbinds))
    return _tlv(_SEQUENCE, _tlv(0x02, b"\x00") + _tlv(_OCTET_STRING, community.encode()) + pdu)


def decode_response(data):
    _, message, _ = _read_tlv(data, 0)
    _, _, offset = _read_tlv(message, 0)
    _, _, offset = _read_tlv(message, offset)
    _, pdu, _ = _read_tlv(message, offset)
    _, _, offset = _read_tlv(pdu, 0)
    _, error_status, offset = _read_tlv(pdu, offset)
    if int.from_bytes(error_status, "big"):
        raise ValueError("SNMP error status %d" % int.from_bytes(error_status, "big"))
    _, _, offset = _read_tlv(pdu, offset)
    _, varbinds, _ = _read_tlv(pdu, offset)
    values = {}
    offset = 0
    while offset < len(varbinds):
        _, varbind, offset = _read_tlv(varbinds, offset)
        _, oid, value_offset = _read_tlv(varbind, 0)
        value_tag, value, _ = _read_tlv(varbind, value_offset)
        if value_tag in _INTEGER_TAGS:
            value = int.from_bytes(value, "big")
        elif value_tag == _OCTET_STRING:
            value = value.decode(errors="replace")
        values[_decode_oid(oid)] = value
    return values


def _tlv(tag, body):
    length = len(body)
    if length < 0x80:
        encoded_length = bytes([length])
    else:
        length_bytes = length.to_bytes((length.bit_length() + 7) // 8, "big")
        encoded_length = bytes([0x80 | len(length_bytes)]) + length_bytes
    return bytes([tag]) + encoded_length + body


def _read_tlv(data, offset):
    if offset + 2 > len(data):
        raise ValueError("truncated SNMP message")
    tag, length = data[offset], data[offset + 1]
    offset += 2
    if length & 0x80:
        length_size = length & 0x7F
        length = int.from_bytes(data[offset:offset + length_size], "big")
        offset += length_size
    if offset + length > len(data):
        raise ValueError("truncated SNMP message")
    return tag, data[offset:offset + length], offset + length


def _encode_oid(oid):
    parts = [int(part) for part in oid.split(".")]
    body = bytes([parts[0] * 40 + parts[1]])
    for part in parts[2:]:
        chunk = [part & 0x7F]
        part >>= 7
        while part:
            chunk.insert(0, 0x80 | (part & 0x7F))
            part >>= 7
        body += bytes(chunk)
    return _tlv(0x06, body)


def _decode_oid(body):
    parts = [body[0] // 40, body[0] % 40]
    value = 0
    for byte in body[1:]:
        value = (value << 7) | (byte & 0x7F)
        if not byte & 0x80:
            parts.append(value)
            value = 0
    return ".".join(map(str, parts))
