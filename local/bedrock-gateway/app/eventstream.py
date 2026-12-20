"""Encoder for the AWS event-stream binary framing (application/vnd.amazon.eventstream).

ConverseStream answers with this framing; botocore decodes it into the event dicts
callers iterate. Each message is:

    prelude:  total_length (u32) | headers_length (u32) | prelude_crc (u32)
    headers:  name_len (u8) | name | type (u8, 7 = string) | value_len (u16) | value
    payload
    message_crc (u32, CRC32 of everything before it)
"""

from __future__ import annotations

import json
import struct
import zlib
from typing import Any

_STRING = 7


def _header(name: str, value: str) -> bytes:
    n = name.encode()
    v = value.encode()
    return struct.pack("!B", len(n)) + n + struct.pack("!BH", _STRING, len(v)) + v


def encode_message(headers: dict[str, str], payload: bytes) -> bytes:
    hdr = b"".join(_header(k, v) for k, v in headers.items())
    total = 12 + len(hdr) + len(payload) + 4
    prelude = struct.pack("!II", total, len(hdr))
    prelude += struct.pack("!I", zlib.crc32(prelude) & 0xFFFFFFFF)
    body = prelude + hdr + payload
    return body + struct.pack("!I", zlib.crc32(body) & 0xFFFFFFFF)


def event(event_type: str, body: dict[str, Any]) -> bytes:
    """One ConverseStream event, e.g. event("messageStart", {"role": "assistant"})."""
    return encode_message(
        {":event-type": event_type, ":content-type": "application/json", ":message-type": "event"},
        json.dumps(body).encode(),
    )


def exception(error_type: str, message: str) -> bytes:
    """An in-stream modeled exception (e.g. throttlingException)."""
    return encode_message(
        {":exception-type": error_type, ":content-type": "application/json", ":message-type": "exception"},
        json.dumps({"message": message}).encode(),
    )
