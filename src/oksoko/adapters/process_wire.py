"""Strict v1 wire codec and standalone offline peer (executed by absolute path)."""

from __future__ import annotations

import json
import sys

WIRE_VERSION = 1
MAX_FRAME_BYTES = 65_536
PILOT_OUTPUT = "Offline process adapter pilot completed."


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate wire field")
    return result


def _reject_constant(value: str) -> None:
    raise ValueError("Invalid JSON constant")


def decode_frame(raw: bytes | bytearray, field: str) -> str:
    """Decode one UTF-8 JSON object whose payload is exactly one text field."""
    if not 0 < len(raw) <= MAX_FRAME_BYTES:
        raise ValueError("Invalid wire frame size")
    try:
        message = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_reject_constant,
        )
    except RecursionError as exc:
        raise ValueError("Invalid wire frame nesting") from exc
    if (
        type(message) is not dict or message.keys() != {"version", field}
        or type(message["version"]) is not int or message["version"] != WIRE_VERSION
        or type(message[field]) is not str
    ):
        raise ValueError("Invalid wire frame schema")
    payload = message[field]
    payload.encode("utf-8")  # Reject escaped lone surrogates as well as invalid raw UTF-8.
    return payload


def encode_frame(field: str, payload: str) -> str:
    if type(payload) is not str or len(payload) > MAX_FRAME_BYTES:
        raise ValueError("Invalid wire payload")
    frame = json.dumps({"version": WIRE_VERSION, field: payload}, ensure_ascii=False, separators=(",", ":"))
    if len(frame.encode("utf-8")) > MAX_FRAME_BYTES:
        raise ValueError("Wire frame exceeds byte limit")
    return frame


def main() -> int:
    try:
        decode_frame(sys.stdin.buffer.read(MAX_FRAME_BYTES + 1), "prompt")
    except ValueError:
        return 2
    sys.stdout.buffer.write(encode_frame("output", PILOT_OUTPUT).encode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
