# -*- coding: utf-8 -*-
"""Headless CI smoke for the MCP Socket bridge.

Run inside Blender (GUI or -b):

    blender -b --factory-startup --python tests/ci_smoke.py

Loads the add-on package directly from the checkout (no install needed),
starts the bridge on a scratch port, and talks raw TCP to it. In background
mode ``bpy.app.timers`` never fires (the main loop is blocked by this
script), so the dispatcher is executed synchronously — the full wire
protocol and every handler are still exercised end-to-end.

Read-only + one harmless ``execute_code`` expression; never touches any
user scene file (``--factory-startup`` anyway).

Exits 0 on PASS, 1 on FAIL (via ``os._exit`` — background Blender hangs on
quit in some environments).
"""

import importlib.util
import json
import os
import socket
import sys
import threading
import time

import bpy  # available: this script always runs inside Blender

PORT = 9976
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

PASSED, FAILED = [], []


def check(name, cond, detail=""):
    (PASSED if cond else FAILED).append(name)
    print(("PASS " if cond else "FAIL ") + name + (" | " + detail if detail else ""),
          flush=True)


def load_package():
    """Import the add-on from the checkout under a stable package name."""
    name = "mcp_socket_ci"
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(REPO_ROOT, "__init__.py"),
        submodule_search_locations=[REPO_ROOT])
    pkg = importlib.util.module_from_spec(spec)
    sys.modules[name] = pkg
    spec.loader.exec_module(pkg)
    return pkg


def sync_timers():
    """Execute timer callbacks immediately instead of on the main loop.

    Safe here: nothing else runs in this Blender process, so there is no
    main-thread contention to protect bpy from.
    """
    real_register = bpy.app.timers.register

    def immediate(fn, *args, **kwargs):
        threading.Thread(target=fn, daemon=True).start()
        return None

    immediate.real_register = real_register
    bpy.app.timers.register = immediate


def call(ctype, params=None, timeout=30):
    s = socket.create_connection(("127.0.0.1", PORT), timeout=timeout)
    try:
        s.sendall(json.dumps({"type": ctype, "params": params or {}}).encode())
        buf = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                raise RuntimeError("bridge closed the connection before replying")
            buf += chunk
            try:
                return json.loads(buf.decode())
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
    finally:
        s.close()


def main():
    import types

    pkg = load_package()
    server_mod = importlib.import_module("mcp_socket_ci.server")
    MCPSocketServer = server_mod.MCPSocketServer

    # The server refuses background mode (timers would never fire). We run
    # the dispatcher synchronously (sync_timers below), so tell the server
    # module it is not background by swapping its bpy reference for a shim;
    # every other module keeps the real bpy.
    server_mod.bpy = types.SimpleNamespace(
        app=types.SimpleNamespace(background=False, timers=bpy.app.timers))

    sync_timers()

    server = MCPSocketServer(port=PORT, auto_offset=False)
    check("server.start", server.start(), f"port {PORT}")

    r = call("get_bridge_info")
    result = r.get("result", {})
    check("get_bridge_info", r.get("status") == "success"
          and result.get("bridge_version"), json.dumps(result, default=str)[:120])

    r = call("get_scene_info")
    check("get_scene_info", r.get("status") == "success"
          and "name" in r.get("result", {}), str(r.get("message", ""))[:80])

    r = call("get_hierarchy")
    check("get_hierarchy", r.get("status") == "success"
          and "tree" in r.get("result", {}), str(r.get("message", ""))[:80])

    r = call("list_presets")
    check("list_presets", r.get("status") == "success"
          and "presets" in r.get("result", {}), str(r.get("message", ""))[:80])

    r = call("execute_code", {"code": "print('SMOKE', 40 + 2)"})
    out = json.dumps(r.get("result", {}), default=str)
    check("execute_code", r.get("status") == "success"
          and "SMOKE 42" in out, out[:120])

    r = call("no_such_command")
    check("error_protocol", r.get("status") == "error"
          and "Unknown command" in r.get("message", ""), r.get("message", "")[:80])

    server.stop()
    time.sleep(0.2)
    try:
        call("get_scene_info", timeout=3)
        still_up = True
    except OSError:
        still_up = False
    check("server.stop", not still_up)

    print(f"SMOKE {len(PASSED)}/{len(PASSED) + len(FAILED)}", flush=True)
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0 if not FAILED else 1)


if __name__ == "__main__":
    main()
