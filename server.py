#!/usr/bin/env python3
"""Local WhatsApp-style voice bridge for the current Jules Codex task.

Speech recognition and playback are transport only. Conversational turns are
forwarded to the desktop window that owns the existing task; this service does
not create a replacement Jules session.
"""

from __future__ import annotations

import json
import os
import queue
import re
import socket
import struct
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse


APP_DIR = Path(__file__).resolve().parent
INDEX = APP_DIR / "native-room.html"
HOST = "127.0.0.1"
PORT = int(os.environ.get("JULES_CALL_PORT", "8801"))
THREAD_ID = os.environ.get(
    "JULES_THREAD_ID", "019ff9bc-49ed-7b50-a781-3af9ced21624"
).strip()
IPC_SOCKET = Path.home() / ".codex" / "ipc" / "ipc.sock"
TMP_DIR = Path("/tmp/jules-voice-call")
TMP_DIR.mkdir(mode=0o700, exist_ok=True)

if not re.fullmatch(r"[A-Za-z0-9_-]{16,100}", THREAD_ID):
    raise RuntimeError("JULES_THREAD_ID is invalid")

_WHISPER = None
_WHISPER_LOCK = threading.Lock()


def get_whisper():
    """Load a small local fallback only when browser dictation is unavailable."""
    global _WHISPER
    with _WHISPER_LOCK:
        if _WHISPER is None:
            import warnings

            warnings.filterwarnings("ignore")
            from faster_whisper import WhisperModel

            _WHISPER = WhisperModel("base", device="cpu", compute_type="int8")
    return _WHISPER


def transcribe(blob: bytes, content_type: str) -> dict[str, str]:
    suffix = ".mp4" if "mp4" in content_type else ".webm"
    path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=TMP_DIR, suffix=suffix, delete=False) as handle:
            handle.write(blob)
            path = Path(handle.name)
        segments, info = get_whisper().transcribe(
            str(path),
            vad_filter=True,
            initial_prompt="这是老板与 Jules 的私人语音通话。Jules 是英文名。",
        )
        return {
            "text": "".join(segment.text for segment in segments).strip(),
            "lang": str(getattr(info, "language", "") or ""),
        }
    finally:
        if path:
            path.unlink(missing_ok=True)


class CodexBridge:
    """Follow the desktop-owned task over Codex's local IPC bridge."""

    _VERSIONS = {
        "thread-owner-discovery": 1,
        "thread-follower-start-turn": 1,
        "thread-follower-interrupt-turn": 4,
        "thread-stream-following-changed": 1,
    }
    _MAX_FRAME = 256 * 1024 * 1024

    def __init__(self, thread_id: str) -> None:
        self.thread_id = thread_id
        self._socket: socket.socket | None = None
        self._reader: threading.Thread | None = None
        self._start_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._turn_lock = threading.Lock()
        self._pending: dict[str, queue.Queue[dict[str, object]]] = {}
        self._active_events: queue.Queue[dict[str, object]] | None = None
        self._active_turn_id = ""
        self._active_client_message_id = ""
        self._emitted_by_item: dict[str, str] = {}
        self._done_emitted = False
        self._client_id = "initializing-client"
        self._owner_id = ""
        self._state: dict[str, object] | None = None
        self._revision: int | None = None
        self._state_event = threading.Event()
        self._ready = False

    def _send(self, payload: dict[str, object]) -> None:
        connection = self._socket
        if not connection:
            raise RuntimeError("ChatGPT desktop connection is not running")
        encoded = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")
        ).encode()
        if len(encoded) > self._MAX_FRAME:
            raise RuntimeError("Desktop message is too large")
        frame = struct.pack("<I", len(encoded)) + encoded
        with self._write_lock:
            connection.sendall(frame)

    def _request(
        self,
        method: str,
        params: dict[str, object],
        *,
        target: str = "",
        timeout: float = 30,
    ) -> dict[str, object]:
        request_id = str(uuid.uuid4())
        with self._pending_lock:
            response_queue: queue.Queue[dict[str, object]] = queue.Queue(maxsize=1)
            self._pending[request_id] = response_queue
        payload: dict[str, object] = {
            "type": "request",
            "requestId": request_id,
            "sourceClientId": self._client_id,
            "version": self._VERSIONS.get(method, 0),
            "method": method,
            "params": params,
            "timeoutMs": int(timeout * 1000),
        }
        if target:
            payload["targetClientId"] = target
        try:
            self._send(payload)
            response = response_queue.get(timeout=timeout)
        except queue.Empty as exc:
            raise RuntimeError(f"Desktop request timed out: {method}") from exc
        finally:
            with self._pending_lock:
                self._pending.pop(request_id, None)
        if response.get("resultType") != "success":
            raise RuntimeError(str(response.get("error") or "Desktop request failed"))
        if method == "thread-owner-discovery":
            self._owner_id = str(response.get("handledByClientId") or "")
        result = response.get("result")
        return result if isinstance(result, dict) else {}

    def _reply_unhandled(self, message: dict[str, object]) -> None:
        request_id = str(message.get("requestId") or "")
        if not request_id:
            return
        if message.get("type") == "client-discovery-request":
            self._send({
                "type": "client-discovery-response",
                "requestId": request_id,
                "response": {"canHandle": False},
            })
            return
        self._send({
            "type": "response",
            "requestId": request_id,
            "resultType": "error",
            "error": "no-handler-for-request",
        })

    def _emit(self, event: dict[str, object]) -> None:
        target = self._active_events
        if target is not None:
            target.put(event)

    @staticmethod
    def _patch(document: object, patch: dict[str, object]) -> object:
        path = patch.get("path")
        if not isinstance(path, list):
            return document
        if not path:
            return patch.get("value") if patch.get("op") != "remove" else {}
        parent = document
        for part in path[:-1]:
            if isinstance(parent, list) and isinstance(part, int):
                parent = parent[part]
            elif isinstance(parent, dict):
                parent = parent[str(part)]
            else:
                raise RuntimeError("Invalid desktop state patch")
        key = path[-1]
        operation = str(patch.get("op") or "")
        if isinstance(parent, list):
            index = len(parent) if key == "-" else int(key)
            if operation == "add":
                parent.insert(index, patch.get("value"))
            elif operation == "replace":
                parent[index] = patch.get("value")
            elif operation == "remove":
                parent.pop(index)
        elif isinstance(parent, dict):
            dict_key = str(key)
            if operation == "remove":
                parent.pop(dict_key, None)
            elif operation in {"add", "replace"}:
                parent[dict_key] = patch.get("value")
        return document

    def _inspect_active_locked(self) -> None:
        if not self._active_events or not self._state:
            return
        turn_history = self._state.get("turnHistory")
        if not isinstance(turn_history, dict):
            return
        history = turn_history.get("history")
        entities = history.get("entitiesByKey") if isinstance(history, dict) else None
        if not isinstance(entities, dict):
            return

        active: dict[str, object] | None = None
        for candidate in entities.values():
            if not isinstance(candidate, dict):
                continue
            turn_id = str(candidate.get("turnId") or "")
            params = candidate.get("params")
            client_message_id = (
                str(params.get("clientUserMessageId") or "")
                if isinstance(params, dict)
                else ""
            )
            if (
                self._active_turn_id
                and turn_id == self._active_turn_id
            ) or (
                self._active_client_message_id
                and client_message_id == self._active_client_message_id
            ):
                active = candidate
                if turn_id:
                    self._active_turn_id = turn_id
                break
        if not active:
            return

        items = active.get("items")
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict) or item.get("type") != "agentMessage":
                    continue
                item_id = str(item.get("id") or "")
                text = str(item.get("text") or "")
                previous = self._emitted_by_item.get(item_id, "")
                if text.startswith(previous):
                    delta = text[len(previous):]
                elif not previous:
                    delta = text
                else:
                    delta = ""
                self._emitted_by_item[item_id] = text
                if delta:
                    self._emit({
                        "type": "delta",
                        "text": delta,
                        "phase": str(item.get("phase") or ""),
                    })

        status = str(active.get("status") or "")
        if status and status != "inProgress" and not self._done_emitted:
            self._done_emitted = True
            error = active.get("error")
            error_text = (
                str(error.get("message") or "") if isinstance(error, dict) else ""
            )
            self._emit({"type": "done", "status": status, "error": error_text})

    def _handle_state_broadcast(self, message: dict[str, object]) -> None:
        params = message.get("params")
        if not isinstance(params, dict) or params.get("conversationId") != self.thread_id:
            return
        change = params.get("change")
        if not isinstance(change, dict):
            return
        with self._state_lock:
            if change.get("type") == "snapshot":
                state = change.get("conversationState")
                if isinstance(state, dict):
                    self._state = state
                    self._revision = int(change.get("revision") or 0)
                    self._state_event.set()
                    self._inspect_active_locked()
                return
            if change.get("type") != "patches" or not isinstance(self._state, dict):
                return
            base_revision = int(change.get("baseRevision") or 0)
            if self._revision != base_revision:
                self._state = None
                self._revision = None
                self._state_event.clear()
                self._send_following()
                return
            patches = change.get("patches")
            if isinstance(patches, list):
                for patch in patches:
                    if isinstance(patch, dict):
                        self._state = self._patch(self._state, patch)
            self._revision = int(change.get("revision") or base_revision)
            self._inspect_active_locked()

    def _read_loop(self) -> None:
        connection = self._socket
        if not connection:
            return
        try:
            while True:
                header = self._read_exact(connection, 4)
                size = struct.unpack("<I", header)[0]
                if size <= 0 or size > self._MAX_FRAME:
                    raise RuntimeError("Invalid desktop frame")
                message = json.loads(self._read_exact(connection, size))
                if not isinstance(message, dict):
                    continue
                message_type = message.get("type")
                if message_type == "response":
                    with self._pending_lock:
                        target = self._pending.get(str(message.get("requestId") or ""))
                    if target is not None:
                        target.put(message)
                elif message_type in {"request", "client-discovery-request"}:
                    self._reply_unhandled(message)
                elif (
                    message_type == "broadcast"
                    and message.get("method") == "thread-stream-state-changed"
                ):
                    self._handle_state_broadcast(message)
        except (OSError, RuntimeError, ValueError, json.JSONDecodeError):
            pass
        finally:
            # A stale reader may finish after ensure_ready() has already
            # established a replacement connection. Only the current reader
            # is allowed to clear readiness or fail outstanding requests.
            if self._socket is connection:
                self._ready = False
                self._owner_id = ""
                self._socket = None
                self._emit({"type": "error", "message": "Jules connection closed"})
                with self._pending_lock:
                    for target in self._pending.values():
                        target.put({
                            "resultType": "error",
                            "error": "desktop connection closed",
                        })

    @staticmethod
    def _read_exact(connection: socket.socket, size: int) -> bytes:
        chunks: list[bytes] = []
        received = 0
        while received < size:
            chunk = connection.recv(size - received)
            if not chunk:
                raise RuntimeError("Desktop connection closed")
            chunks.append(chunk)
            received += len(chunk)
        return b"".join(chunks)

    def _send_following(self) -> None:
        self._send({
            "type": "broadcast",
            "method": "thread-stream-following-changed",
            "sourceClientId": self._client_id,
            "version": self._VERSIONS["thread-stream-following-changed"],
            "params": {
                "conversationId": self.thread_id,
                "hostId": "local",
                "following": True,
            },
        })

    def ensure_ready(self) -> None:
        if self._ready and self._socket and self._owner_id:
            return
        with self._start_lock:
            if self._ready and self._socket and self._owner_id:
                return
            if not IPC_SOCKET.exists():
                raise RuntimeError("请先打开 ChatGPT 桌面版和当前 Jules 任务")
            self._ready = False
            self._client_id = "initializing-client"
            self._owner_id = ""
            with self._state_lock:
                self._state = None
                self._revision = None
                self._state_event.clear()
            connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                connection.connect(str(IPC_SOCKET))
            except OSError as exc:
                connection.close()
                raise RuntimeError("无法连接 ChatGPT 桌面版") from exc
            self._socket = connection
            self._reader = threading.Thread(target=self._read_loop, daemon=True)
            self._reader.start()
            try:
                initialized = self._request(
                    "initialize", {"clientType": "jules-voice-call"}, timeout=8
                )
                self._client_id = str(initialized.get("clientId") or "")
                if not self._client_id:
                    raise RuntimeError("ChatGPT desktop handshake failed")
                self._request(
                    "thread-owner-discovery",
                    {"hostId": "local", "conversationId": self.thread_id},
                    timeout=8,
                )
                if not self._owner_id:
                    raise RuntimeError("请在 ChatGPT 桌面版打开当前 Jules 任务")
                self._send_following()
                if not self._state_event.wait(timeout=10):
                    raise RuntimeError("当前 Jules 任务没有返回同步状态")
                self._ready = True
            except Exception:
                connection.close()
                self._socket = None
                self._ready = False
                raise

    def stream_turn(self, user_text: str):
        with self._turn_lock:
            self.ensure_ready()
            events: queue.Queue[dict[str, object]] = queue.Queue()
            self._active_events = events
            self._active_turn_id = ""
            self._active_client_message_id = str(uuid.uuid4())
            self._emitted_by_item.clear()
            self._done_emitted = False
            try:
                with self._state_lock:
                    cwd = (
                        str(self._state.get("cwd") or APP_DIR)
                        if self._state
                        else str(APP_DIR)
                    )
                response = self._request(
                    "thread-follower-start-turn",
                    {
                        "conversationId": self.thread_id,
                        "turnStartParams": {
                            "clientUserMessageId": self._active_client_message_id,
                            "input": [{
                                "type": "text",
                                "text": user_text,
                                "text_elements": [],
                            }],
                            "commentAttachments": [],
                            "cwd": cwd,
                            "attachments": [],
                            "useAppServerPermissionDefault": True,
                        },
                        "localTurnMetadata": {"fileAttachmentCount": 0},
                        "mcpAppModelContextAttachments": None,
                    },
                    target=self._owner_id,
                    timeout=60,
                )
                result = response.get("result")
                turn = result.get("turn") if isinstance(result, dict) else None
                if isinstance(turn, dict):
                    self._active_turn_id = str(turn.get("id") or "")
                self._emit({"type": "status", "state": "thinking"})
                with self._state_lock:
                    self._inspect_active_locked()

                deadline = time.monotonic() + 300
                while time.monotonic() < deadline:
                    try:
                        event = events.get(timeout=5)
                    except queue.Empty:
                        if not self._ready or not self._socket:
                            raise RuntimeError("Jules connection closed")
                        continue
                    yield event
                    if event.get("type") in {"done", "error"}:
                        break
                else:
                    raise RuntimeError("Jules took too long to respond")
            finally:
                self._active_events = None
                self._active_turn_id = ""
                self._active_client_message_id = ""
                self._emitted_by_item.clear()
                self._done_emitted = False

    def interrupt(self) -> None:
        turn_id = self._active_turn_id
        if not turn_id or not self._ready or not self._owner_id:
            return
        try:
            self._request(
                "thread-follower-interrupt-turn",
                {
                    "conversationId": self.thread_id,
                    "mode": "user-stop",
                    "expectedTurnId": turn_id,
                },
                target=self._owner_id,
                timeout=10,
            )
        except RuntimeError:
            pass

    @property
    def connected(self) -> bool:
        return bool(self._ready and self._socket and self._owner_id)


BRIDGE = CodexBridge(THREAD_ID)


class Handler(BaseHTTPRequestHandler):
    server_version = "JulesVoice/3.0"

    def send_bytes(self, body: bytes, content_type: str, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, payload: dict[str, object], status: int = 200) -> None:
        self.send_bytes(
            json.dumps(payload, ensure_ascii=False).encode(),
            "application/json; charset=utf-8",
            status,
        )

    def same_origin(self) -> bool:
        origin = self.headers.get("Origin", "")
        host = self.headers.get("Host", "")
        if not origin:
            return True
        return origin in {f"http://{host}", f"https://{host}"}

    def read_form(self, limit: int = 12_000) -> dict[str, list[str]]:
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length <= 0 or length > limit:
            raise ValueError("invalid request length")
        return parse_qs(self.rfile.read(length).decode("utf-8", "replace"))

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/health":
            error = ""
            try:
                BRIDGE.ensure_ready()
            except RuntimeError as exc:
                error = str(exc)[:160]
            self.send_json({
                "ok": BRIDGE.connected,
                "name": "Jules",
                "thread": "current-desktop-owner",
                "thread_id_suffix": THREAD_ID[-8:],
                "bridge_connected": BRIDGE.connected,
                "speech": "browser-live-with-local-fallback",
                "error": error,
            }, 200 if BRIDGE.connected else 503)
            return
        if path in ("/", "/index.html") and INDEX.is_file():
            self.send_bytes(INDEX.read_bytes(), "text/html; charset=utf-8")
            return
        self.send_error(404)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if not self.same_origin():
            self.send_json({"error": "origin rejected"}, 403)
            return

        if path == "/stt":
            length = int(self.headers.get("Content-Length", 0) or 0)
            if length < 500 or length > 6_000_000:
                self.send_json({"error": "音频长度不正确"}, 400)
                return
            try:
                result = transcribe(
                    self.rfile.read(length), self.headers.get("Content-Type", "")
                )
                self.send_json(result)
            except Exception:
                self.send_json({"error": "语音识别失败"}, 503)
            return

        if path == "/interrupt":
            BRIDGE.interrupt()
            self.send_json({"ok": True})
            return

        if path == "/reply/stream":
            try:
                form = self.read_form()
                user_text = form.get("text", [""])[0].strip()[:4000]
                if not user_text:
                    raise ValueError("missing text")
            except ValueError:
                self.send_json({"error": "缺少通话内容"}, 400)
                return

            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
            self.send_header("Cache-Control", "no-store, no-transform")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            disconnected = False
            try:
                first = {
                    "type": "connected",
                    "thread": "current-desktop-owner",
                    "name": "Jules",
                }
                self.wfile.write(
                    (json.dumps(first, ensure_ascii=False) + "\n").encode()
                )
                self.wfile.flush()
                for event in BRIDGE.stream_turn(user_text):
                    self.wfile.write(
                        (json.dumps(event, ensure_ascii=False) + "\n").encode()
                    )
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                disconnected = True
            except Exception as exc:
                safe = {
                    "type": "error",
                    "message": str(exc)[:300] or "Jules 暂时无法接通",
                }
                try:
                    self.wfile.write(
                        (json.dumps(safe, ensure_ascii=False) + "\n").encode()
                    )
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    disconnected = True
            finally:
                if disconnected:
                    BRIDGE.interrupt()
            return

        self.send_error(404)

    def log_message(self, *_args) -> None:
        pass


if __name__ == "__main__":
    print(
        f"Jules current-task voice call: http://localhost:{PORT} "
        f"(thread …{THREAD_ID[-8:]})",
        flush=True,
    )
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
