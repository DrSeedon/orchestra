"""Line-delimited JSON-RPC 2.0 protocol helpers for orchestra-runner."""
from __future__ import annotations
import base64, binascii, hashlib, json, re
from typing import Any
PROTOCOL_VERSION = 1
CAPABILITIES = ("proc", "turn", "bg", "spool")
MAX_FRAME_BYTES = 32 * 1024 * 1024
ERR_PARSE, ERR_INVALID_REQUEST, ERR_METHOD_NOT_FOUND, ERR_INVALID_PARAMS, ERR_INTERNAL = (-32700, -32600, -32601, -32602, -32603)
ERR_PROTOCOL_VERSION, ERR_STALE_CONTROLLER, ERR_HELLO_REQUIRED = -32001, -32002, -32003
ERR_UNKNOWN_PROC, ERR_PROC_DEAD, ERR_UNKNOWN_TURN, ERR_DIGEST_MISMATCH = -32010, -32011, -32012, -32013
ERR_SPOOL_GAP, ERR_UNKNOWN_JOB, ERR_SPAWN_FAILED, ERR_CONFLICT = -32014, -32015, -32016, -32017
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
class RpcError(Exception):
    def __init__(self, code: int, message: str, data: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code, self.message, self.data = code, message, data
def fields_of(obj, *names):
    return {key: getattr(obj, key) for key in names}
def encode_message(obj: dict[str, Any]) -> bytes:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8") + b"\n"
def decode_message(line: bytes) -> dict[str, Any]:
    if len(line) > MAX_FRAME_BYTES:
        raise RpcError(ERR_INVALID_REQUEST, "frame exceeds MAX_FRAME_BYTES")
    try:
        parsed = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RpcError(ERR_PARSE, f"invalid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise RpcError(ERR_INVALID_REQUEST, "JSON-RPC message must be an object")
    return parsed
def make_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}
def make_error(req_id: Any, code: int, message: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
    err = {"code": code, "message": message, **({"data": data} if data is not None else {})}
    return {"jsonrpc": "2.0", "id": req_id, "error": err}
def make_notification(method: str, params: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "method": method, "params": params}
def b64_encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")
def b64_decode(data_b64: str) -> bytes:
    if not isinstance(data_b64, str):
        raise RpcError(ERR_INVALID_PARAMS, "expected base64 string")
    try:
        return base64.b64decode(data_b64.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
        raise RpcError(ERR_INVALID_PARAMS, f"invalid base64 payload: {exc}") from exc
def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
def validate_id(field: str, value: Any) -> str:
    if not isinstance(value, str) or not _SAFE_ID_RE.match(value) or ".." in value:
        raise RpcError(ERR_INVALID_PARAMS, f"invalid {field}: {value!r}")
    return value
