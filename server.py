# -*- coding:utf-8 -*-
"""TCP bridge between Blender and MCP clients (blender-mcp 1.6.x compatible).

Wire protocol (matches blender-mcp 1.6.x):

* Server (this module) listens on ``localhost:PORT`` (default 9876).
* Client connects, sends one JSON document per request::

      {"type": "<command>", "params": {...}}

* Server replies with one JSON document::

      {"status": "success", "result": <handler return value>}
      {"status": "error",   "message": "<str>"}

There is **no framing byte** — the client accumulates received bytes and tries
``json.loads`` until it parses whole. We do the same when reading requests.

Thread-safety: the socket runs on background threads, but ``bpy`` is only
safe on the main thread. Each request is therefore handed to
``bpy.app.timers.register`` with ``first_interval=0.0``; the timer callback
only queues the reply. Sending is done by the connection's own writer thread,
so a slow or dead client can never block Blender's UI.
"""

from __future__ import annotations

import inspect
import json
import queue
import socket
import sys
import threading
import time
import traceback
from typing import Any, Dict, Optional

import bpy

from . import handlers, queries, sessions

_TAG = "[MCP_Socket]"

# Default loopback bind. 9876 matches blender-mcp's DEFAULT_PORT so the existing
# MCP Socket config (no path/port changes) keeps working.
_DEFAULT_HOST = "localhost"
_DEFAULT_PORT = 9876

# How many ports past the preferred one to try when it is busy. Lets a second
# Blender instance (9877, 9878, ...) run its own bridge side by side with the
# first; clients discover the actual port via the instance registry
# (queries.list_instances / get_bridge_info).
_PORT_OFFSETS = 10

# SO_REUSEADDR + accept() timeout so the server loop can notice self.running
# flipping to False within this many seconds.
_ACCEPT_TIMEOUT = 1.0

# Per-request recv buffer. JSON is accumulated until it parses whole.
_RECV_CHUNK = 8192

# How long a single main-thread handler may block before we give up on it.
# (bpy.app.timers have no hard deadline; this is a soft watchdog for logging.)
_HANDLER_WARN_SECONDS = 30.0

# Idle gap that separates two agent "sessions". Before the first mutating
# command after such a gap the bridge drops an undo checkpoint, so the panel's
# Undo button (or one Ctrl+Z) reverts everything the agent changed in that
# session. Read-only queries never trigger checkpoints.
_SESSION_GAP_SECONDS = 10.0
_UNDO_GUARDED_TYPES = {"execute_code"}

# Idle read timeout per client connection. blender-mcp.exe opens a fresh
# socket per command and closes it after the reply, so a socket that has been
# silent for this long *with no command in flight* is a half-closed zombie —
# drop it so the active-client counter returns to zero. While a command is
# still running the timeout only re-arms, so long renders/exports survive.
_CLIENT_IDLE_TIMEOUT = 30.0

# Replies are written from the connection's own writer thread. Keep a single
# send attempt short: a client that stopped reading must not pin a thread.
_SEND_TIMEOUT = 5.0

# Hard cap on one request document. 5 MB is far above any real bpy snippet
# and stops a broken client from growing the buffer without bound.
_MAX_REQUEST_BYTES = 5 * 1024 * 1024

# How long to wait for in-flight replies after the client half-closed (EOF).
_DRAIN_WAIT_SECONDS = 300.0


class _ClientConnection:
    """One accepted socket: a reader thread plus a writer thread.

    The reader owns ``recv`` and dispatches commands; Blender's main thread
    only queues replies here, and the writer thread owns ``sendall``. That
    keeps a slow or dead client from blocking the UI, and a command running
    longer than the idle timeout no longer loses its socket.
    """

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self.replies: "queue.Queue" = queue.Queue()
        self._lock = threading.Lock()
        self._pending = 0
        self._drained = threading.Event()
        self._drained.set()
        self.writer = threading.Thread(target=self._write_loop, daemon=True)

    def start(self) -> None:
        self.writer.start()

    @property
    def pending(self) -> int:
        with self._lock:
            return self._pending

    def expect_reply(self) -> None:
        with self._lock:
            self._pending += 1
            self._drained.clear()

    def deliver(self, response: Dict[str, Any], meta: Dict[str, Any]) -> None:
        self.replies.put((response, meta))

    def wait_drained(self, timeout: float) -> bool:
        return self._drained.wait(timeout)

    def close(self) -> None:
        self.replies.put(None)
        try:
            self.sock.close()
        except OSError:
            pass

    def _write_loop(self) -> None:
        while True:
            item = self.replies.get()
            if item is None:
                return
            response, meta = item
            delivered = False
            try:
                self.sock.settimeout(_SEND_TIMEOUT)
                self.sock.sendall(json.dumps(response).encode("utf-8"))
                delivered = True
            except OSError as exc:
                print(f"{_TAG} reply not delivered: {exc}")
            finally:
                with self._lock:
                    self._pending = max(0, self._pending - 1)
                    if self._pending == 0:
                        self._drained.set()
                if meta.get("type"):
                    sessions.record_command(meta["type"], meta.get("params") or {},
                                            meta.get("status", "error"),
                                            meta.get("elapsed", 0.0),
                                            reply_delivered=delivered)


class MCPSocketServer:
    """Single-connection TCP server bridging to Blender's main thread."""

    def __init__(self, host: str = _DEFAULT_HOST, port: int = _DEFAULT_PORT,
                 auto_offset: bool = True) -> None:
        self.host = host
        self.port = port
        self.preferred_port = port
        self.auto_offset = auto_offset
        self.running = False
        self.socket: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None

        # Thread-safe observability state for the UI panel.
        # Written from background client threads, read from Blender's main
        # thread by status_snapshot(). _state_lock guards every access.
        self._state_lock = threading.Lock()
        self._active_clients = 0
        self._last_command: Optional[str] = None        # e.g. "get_scene_info"
        self._last_status: Optional[str] = None         # "success" | "error"
        self._last_command_ts: float = 0.0              # monotonic seconds
        self._total_commands: int = 0

        # Live connections: stop() closes their sockets so the reader/writer
        # threads cannot outlive an add-on reload.
        self._connections: set = set()
        self._connections_lock = threading.Lock()

    # ── lifecycle ─────────────────────────────────────────────────────────

    def start(self) -> bool:
        if bpy.app.background:
            # In headless mode timers never run, so commands would hang forever.
            print(f"{_TAG} cannot start server in background mode (run Blender with a GUI)")
            return False
        if self.running:
            print(f"{_TAG} server already running on {self.host}:{self.port}")
            return True

        candidates = [self.port + i for i in range(_PORT_OFFSETS + 1)] \
            if self.auto_offset else [self.port]
        sock: Optional[socket.socket] = None
        last_error: Optional[OSError] = None
        for candidate in candidates:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((self.host, candidate))
            except OSError as exc:
                s.close()
                last_error = exc
                continue
            sock = s
            self.port = candidate
            break

        if sock is None:
            # Most common: EADDRINUSE because an old bridge/addon still holds
            # every candidate port. The user must free it first.
            print(f"{_TAG} failed to bind {self.host}:{candidates[0]}"
                  f"-{candidates[-1]}: {last_error}")
            print(f"{_TAG} another addon may already own this port "
                  "(remove the old 'Blender MCP' addon and restart Blender)")
            return False

        if self.port != self.preferred_port:
            print(f"{_TAG} port {self.preferred_port} busy — "
                  f"bound to {self.port} instead (second instance?)")

        sock.listen(1)
        sock.settimeout(_ACCEPT_TIMEOUT)
        self.socket = sock
        self.running = True
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()
        print(f"{_TAG} server started on {self.host}:{self.port}")
        queries.write_instance_file(self)
        return True

    def stop(self) -> None:
        self.running = False
        if self.socket is not None:
            try:
                self.socket.close()
            except OSError:
                pass
            self.socket = None
        # Close live connections too: their reader/writer threads must not
        # survive an add-on reload holding an old socket.
        with self._connections_lock:
            connections = list(self._connections)
        for conn in connections:
            conn.close()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None
        queries.remove_instance_file()
        print(f"{_TAG} server stopped")

    # ── accept loop (background thread) ───────────────────────────────────

    def _accept_loop(self) -> None:
        sock = self.socket
        if sock is None:
            return
        while self.running:
            try:
                client, address = self.socket.accept()
            except socket.timeout:
                continue
            except OSError:
                if not self.running:
                    break
                time.sleep(0.25)
                continue
            print(f"{_TAG} client connected: {address}")
            client_thread = threading.Thread(
                target=self._handle_client, args=(client,), daemon=True
            )
            client_thread.start()

    # ── per-client loop (background thread) ───────────────────────────────

    def _handle_client(self, client: socket.socket) -> None:
        # The idle timeout only applies between commands: while one is running
        # the loop just re-arms it, so a long render never loses the socket.
        client.settimeout(_CLIENT_IDLE_TIMEOUT)
        conn = _ClientConnection(client)
        conn.start()
        with self._connections_lock:
            self._connections.add(conn)
        buffer = b""
        framer = _DocFramer()
        try:
            with self._state_lock:
                self._active_clients += 1
            while self.running:
                try:
                    data = client.recv(_RECV_CHUNK)
                except socket.timeout:
                    if conn.pending:
                        continue  # command still running — not a zombie
                    print(f"{_TAG} client idle, closing connection")
                    break
                if not data:
                    # Client half-closed: let queued replies go out first.
                    if conn.pending:
                        conn.wait_drained(_DRAIN_WAIT_SECONDS)
                    break
                buffer += data
                if len(buffer) > _MAX_REQUEST_BYTES:
                    self._reject(
                        conn,
                        f"Request too large: over {_MAX_REQUEST_BYTES} bytes. "
                        f"Split it into several commands.",
                    )
                    break
                # The wire has no delimiter: cut every complete document out
                # of the buffer (one linear scan, not a re-parse per split).
                while buffer:
                    end = framer.scan(buffer)
                    if end == -1:
                        break
                    if end < 0:
                        self._reject(conn, "Expected a JSON object or array")
                        return
                    raw, buffer = buffer[:end], buffer[end:]
                    framer.reset()
                    try:
                        command = json.loads(raw.decode("utf-8"))
                    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                        self._reject(conn, f"Malformed JSON: {exc}")
                        return
                    if not isinstance(command, dict):
                        self._reject(conn, "Command must be a JSON object")
                        return
                    self._record_command_seen(command.get("type"))
                    conn.expect_reply()
                    self._dispatch(conn, command)
        except (ConnectionError, OSError) as exc:
            if self.running:
                print(f"{_TAG} connection error: {exc}")
        except Exception as exc:  # noqa: BLE001 — never let a client thread die silently
            print(f"{_TAG} handler thread crashed: {exc}")
            traceback.print_exc()
        finally:
            with self._connections_lock:
                self._connections.discard(conn)
            with self._state_lock:
                self._active_clients = max(0, self._active_clients - 1)
            conn.close()
            if conn.writer.is_alive() and conn.writer is not threading.current_thread():
                conn.writer.join(timeout=2.0)
            print(f"{_TAG} client handler stopped")

    def _reject(self, conn: "_ClientConnection", message: str) -> None:
        """Answer an unusable request with one clear error, then drop it."""
        conn.expect_reply()
        conn.deliver(
            {"status": "error", "message": message},
            {"type": None, "params": {}, "status": "error", "elapsed": 0.0},
        )
        conn.wait_drained(_SEND_TIMEOUT + 1.0)

    # ── command execution (main thread) ───────────────────────────────────

    def _dispatch(self, conn: "_ClientConnection",
                  command: Dict[str, Any]) -> None:
        """Schedule ``command`` on the main thread and queue the reply."""
        cmd_type = command.get("type")
        meta = {
            "type": cmd_type if isinstance(cmd_type, str) else None,
            "params": command.get("params") or {},
            "status": "error",
            "elapsed": 0.0,
        }

        def run_on_main_thread():
            started = time.monotonic()
            try:
                response = self.execute_command(command)
            except Exception as exc:  # noqa: BLE001 — surface as protocol error
                print(f"{_TAG} command failed: {exc}")
                traceback.print_exc()
                response = {"status": "error", "message": str(exc)}
            elapsed = time.monotonic() - started
            # Record final outcome (success/error) for the UI.
            self._record_command_done(cmd_type, response.get("status", "error"))
            # The reply is sent (and the session log written) by the writer
            # thread, so a slow client never blocks Blender's main thread.
            meta["status"] = response.get("status", "error")
            meta["elapsed"] = elapsed
            conn.deliver(response, meta)
            return None  # timers must return None to not repeat

        # Execute on Blender's main thread; bpy is not thread-safe.
        try:
            bpy.app.timers.register(run_on_main_thread, first_interval=0.0)
        except ValueError:
            # Timer already registered (shouldn't happen with a fresh function);
            # queue an error so the client doesn't hang.
            conn.deliver({"status": "error",
                          "message": "Could not schedule command on main thread"},
                         meta)

    def execute_command(self, command: Dict[str, Any],
                        checkpoint: bool = True) -> Dict[str, Any]:
        cmd_type = command.get("type")
        params = command.get("params") or {}
        if not isinstance(cmd_type, str):
            return {"status": "error", "message": "Missing 'type' in command"}

        handler = handlers.HANDLERS.get(cmd_type)
        if handler is None:
            return {
                "status": "error",
                "message": (
                    f"Unknown command type: {cmd_type!r}. "
                    f"Known: {sorted(handlers.HANDLERS)}"
                ),
            }

        if checkpoint:
            self._drop_undo_checkpoint(cmd_type)

        # Validate the call before invoking the handler: a TypeError raised
        # *inside* the handler is an execution error, not a bad request.
        try:
            inspect.signature(handler).bind(**params)
        except TypeError as exc:
            return {"status": "error",
                    "message": f"Bad params for {cmd_type!r}: {exc}"}
        except (ValueError, AttributeError):
            pass  # builtins without an introspectable signature

        started = time.monotonic()
        try:
            result = handler(**params) if isinstance(params, dict) else handler()
        except Exception as exc:  # noqa: BLE001 — protocol error, not a crash
            return _error_response(exc)
        elapsed = time.monotonic() - started
        if elapsed > _HANDLER_WARN_SECONDS:
            print(f"{_TAG} slow command {cmd_type!r}: {elapsed:.1f}s")
        return {"status": "success", "result": result}

    def _undo_checkpoint_enabled(self) -> bool:
        """Live-read the preference so toggling it doesn't need a restart.

        Extension addons live in preferences under their full
        ``bl_ext.<repo>.<id>`` key; fall back to the bare id defensively.
        """
        for key in ("bl_ext.user_default.mcp_socket", "mcp_socket"):
            try:
                addon = bpy.context.preferences.addons.get(key)
                if addon is not None:
                    return bool(addon.preferences.undo_checkpoint)
            except (AttributeError, KeyError):
                continue
        return True

    def _drop_undo_checkpoint(self, cmd_type: str, force: bool = False) -> None:
        """Push an undo checkpoint before the first command of an agent session.

        Script-level changes are invisible to Blender's undo stack until the
        next push; dropping a checkpoint right before the mutating command
        snapshots the pre-session state, so one undo returns everything the
        agent did after it. Runs on the main thread (we are inside
        execute_command).

        ⚠ Prints go to ``sys.stderr`` on purpose: the stdout tee can be
        re-established mid-execution by an addon reinstall (redirect_stdout
        restores the tee captured at exec start), while the stderr tee stays
        stable — and the ring self-heals from the heartbeat either way.
        """
        if cmd_type not in _UNDO_GUARDED_TYPES or not self._undo_checkpoint_enabled():
            return
        if not force:
            if self._last_command_ts:
                gap = time.monotonic() - self._last_command_ts
            else:
                gap = _SESSION_GAP_SECONDS + 1.0  # first command of the process
            if gap <= _SESSION_GAP_SECONDS:
                return  # same session — the earlier checkpoint still covers it
        else:
            gap = _SESSION_GAP_SECONDS + 1.0
        try:
            bpy.ops.ed.undo_push(message="MCP Socket: agent session checkpoint")
            print(f"{_TAG} undo checkpoint (session gap {gap:.0f}s)", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001 — never block the command
            print(f"{_TAG} undo checkpoint failed: {exc}", file=sys.stderr)

    # ── observability (thread-safe) ───────────────────────────────────────

    def _record_command_seen(self, cmd_type: Optional[str]) -> None:
        """Note that a command arrived. Called from the background thread."""
        if not cmd_type:
            return
        with self._state_lock:
            self._total_commands += 1

    def _record_command_done(self, cmd_type: Optional[str], status: str) -> None:
        """Record a completed command's outcome. Called from the main thread."""
        if not cmd_type:
            return
        with self._state_lock:
            self._last_command = cmd_type
            self._last_status = status
            self._last_command_ts = time.monotonic()

    def status_snapshot(self) -> Dict[str, Any]:
        """Thread-safe snapshot of server state for the UI panel.

        Returns a plain dict the main thread can render without touching the
        background threads. Safe to call from draw().
        """
        with self._state_lock:
            last_ts = self._last_command_ts
            return {
                "running": self.running,
                "host": self.host,
                "port": self.port,
                "active_clients": self._active_clients,
                "last_command": self._last_command,
                "last_status": self._last_status,
                "last_command_age": (time.monotonic() - last_ts) if last_ts else None,
                "total_commands": self._total_commands,
            }


# ── module helpers ────────────────────────────────────────────────────────

# Error replies carry a short traceback: enough for the agent to fix the
# command without a second round-trip. The full one is in the console ring.
_TRACEBACK_TAIL_LINES = 30


def _error_response(exc: BaseException) -> Dict[str, Any]:
    """Protocol error payload: message, short traceback and captured stderr."""
    tb = getattr(exc, "mcp_traceback", None) or "".join(
        traceback.format_exception(type(exc), exc, exc.__traceback__))
    response: Dict[str, Any] = {
        "status": "error",
        "message": str(exc) or type(exc).__name__,
        "traceback": "\n".join(tb.splitlines()[-_TRACEBACK_TAIL_LINES:]),
    }
    stderr = getattr(exc, "mcp_stderr", "")
    if stderr:
        response["stderr"] = stderr
    return response


class _DocFramer:
    """Incremental JSON document boundary scanner.

    The wire has no delimiter and no length prefix (blender-mcp protocol), so
    the reader has to find where each document ends. Tracking bracket depth
    over the bytes seen so far is linear; the old parser re-ran ``json.loads``
    on every prefix and went quadratic on large or pipelined payloads.
    """

    __slots__ = ("i", "depth", "in_string", "escaped", "started")

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.i = 0
        self.depth = 0
        self.in_string = False
        self.escaped = False
        self.started = False

    def scan(self, buf: bytes) -> int:
        """Index just past the first complete document, or -1 if incomplete.

        -2 means the buffer does not start with a JSON object/array, which is
        not a valid bridge request.
        """
        i = self.i
        n = len(buf)
        while i < n:
            c = buf[i]
            if not self.started:
                if c in (0x20, 0x09, 0x0D, 0x0A):  # space \t \r \n
                    i += 1
                    continue
                if c not in (0x7B, 0x5B):         # { [
                    self.i = n
                    return -2
                self.started = True
                self.depth = 0
            if self.in_string:
                if self.escaped:
                    self.escaped = False
                elif c == 0x5C:                   # backslash
                    self.escaped = True
                elif c == 0x22:                   # closing quote
                    self.in_string = False
            elif c == 0x22:                       # opening quote
                self.in_string = True
            elif c in (0x7B, 0x5B):               # { [
                self.depth += 1
            elif c in (0x7D, 0x5D):               # } ]
                self.depth -= 1
                if self.depth == 0:
                    self.i = i + 1
                    return i + 1
            i += 1
        self.i = n
        return -1
