"""Hold the runtime listener before publishing the runtime endpoint."""

from __future__ import annotations

import os
import socket
from socketserver import TCPServer
from typing import cast

from werkzeug.serving import ThreadedWSGIServer

from .launcher_network import candidate_ports
from .launcher_shutdown import RuntimeHostStopTransport
from .workbench_request_lifecycle import WorkbenchRequestHandler


class RuntimeBindError(RuntimeError):
    """Keep Werkzeug from exiting before the launcher can record bind errors."""


class _RuntimeServer(ThreadedWSGIServer):
    request_queue_size = 256
    host_stop_transport: RuntimeHostStopTransport

    def server_bind(self):
        try:
            # HTTPServer resolves getfqdn here. The runtime publishes the bound
            # address itself and does not need a reverse DNS lookup at startup.
            TCPServer.server_bind(self)
            host, self.server_port = self.server_address[:2]
            self.server_name = cast(str, host)
        except OSError as exc:
            raise RuntimeBindError(str(exc)) from exc

    def server_activate(self):
        try:
            super().server_activate()
        except OSError as exc:
            raise RuntimeBindError(str(exc)) from exc


class _WindowsRuntimeServer(_RuntimeServer):
    allow_reuse_address = False

    def server_bind(self):
        try:
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        except OSError as exc:
            raise RuntimeBindError(str(exc)) from exc
        super().server_bind()


def create_runtime_server(app, host, port, *, restart_supported: bool = False):
    transport = RuntimeHostStopTransport(app, restart_supported=restart_supported)
    server_cls = _WindowsRuntimeServer if os.name == "nt" else _RuntimeServer
    server = server_cls(host, int(port), transport, handler=WorkbenchRequestHandler)
    transport.server = server
    server.host_stop_transport = transport
    server.daemon_threads = False
    return server


def prepare_runtime_server(app, host, preferred_port, *, restart_supported: bool = False):
    candidates = [port for port in candidate_ports(preferred_port) if port <= 65535]
    hosts = [host] if host == "127.0.0.1" else [host, "127.0.0.1"]
    endpoints = [(bind_host, port) for bind_host in hosts for port in candidates]
    endpoints.extend((bind_host, 0) for bind_host in hosts)
    last_error = None
    for bind_host, port in endpoints:
        try:
            return create_runtime_server(app, bind_host, port, restart_supported=restart_supported)
        except RuntimeBindError as exc:
            last_error = exc
            app.logger.warning("Runtime bind failed: host=%s port=%s error=%s", bind_host, port, exc)
    raise RuntimeBindError(f"No available runtime listener: {last_error}")
