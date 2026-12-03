"""Incremental decoder for Quick's AWS event-stream WebSocket messages."""

import base64
import json
import struct
from dataclasses import dataclass

MAX_MESSAGE_SIZE = 16 << 20
_FIXED_WIDTH = {0: 0, 1: 0, 2: 1, 3: 2, 4: 4, 5: 8, 8: 8, 9: 16}


@dataclass
class Message:
    headers: dict
    payload: bytes


def _headers(data: bytes) -> dict:
    headers = {}
    offset = 0
    while offset < len(data):
        name_end = offset + 1 + data[offset]
        if name_end >= len(data):
            raise ValueError("Truncated event-stream header")
        name = data[offset + 1 : name_end].decode("utf-8")
        kind = data[name_end]
        offset = name_end + 1
        if kind in (6, 7):
            if offset + 2 > len(data):
                raise ValueError("Truncated event-stream header length")
            width = int.from_bytes(data[offset : offset + 2], "big")
            offset += 2
        elif kind in _FIXED_WIDTH:
            width = _FIXED_WIDTH[kind]
        else:
            raise ValueError("Unknown event-stream header type")
        if offset + width > len(data):
            raise ValueError("Truncated event-stream header value")
        raw = data[offset : offset + width]
        offset += width
        if kind == 7:
            value = raw.decode("utf-8")
        elif kind in (0, 1):
            value = kind == 0
        elif kind in (6, 9):
            value = raw
        else:
            value = int.from_bytes(raw, "big", signed=True)
        headers[name] = value
    return headers


class Decoder:
    """Retain the trailing partial message between WebSocket reads."""

    def __init__(self):
        self.buffer = bytearray()

    def feed(self, data: bytes) -> list[Message]:
        self.buffer.extend(data)
        messages = []
        offset = 0
        while len(self.buffer) - offset >= 12:
            size, header_size = struct.unpack_from(">II", self.buffer, offset)
            if not 16 <= size <= MAX_MESSAGE_SIZE or header_size > size - 16:
                offset += 1
                continue
            end = offset + size
            if end > len(self.buffer):
                break
            header_end = offset + 12 + header_size
            # The desktop transport treats the prelude and trailing CRC as advisory.
            try:
                headers = _headers(self.buffer[offset + 12 : header_end])
            except ValueError:
                offset += 1
                continue
            messages.append(Message(headers, bytes(self.buffer[header_end : end - 4])))
            offset = end
        del self.buffer[:offset]
        return messages


def encode_frame(kind: str, payload: dict) -> bytes:
    inner = json.dumps(
        {"type": kind, "payload": payload}, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    envelope = {
        "eventType": "rawInputEvent",
        "payload": {"payload": base64.b64encode(inner).decode("ascii")},
    }
    return json.dumps(envelope, separators=(",", ":")).encode("utf-8")


def decode_frame(payload: bytes | str) -> dict:
    frame = json.loads(payload)
    if not isinstance(frame, dict):
        raise TypeError("Invalid Quick frame")
    if "eventType" in frame or "type" not in frame:
        encoded = frame.get("payload")
        if isinstance(encoded, dict):
            encoded = encoded.get("payload")
        if not isinstance(encoded, str):
            raise ValueError("Invalid Quick envelope")
        frame = json.loads(base64.b64decode(encoded, validate=True))
    if not isinstance(frame, dict) or not isinstance(frame.get("type"), str):
        raise TypeError("Quick frame has no type")
    return frame
