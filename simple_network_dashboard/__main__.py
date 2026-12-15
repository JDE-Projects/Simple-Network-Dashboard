"""Run the Simple Network Dashboard server."""

import sys

import uvicorn

from simple_network_dashboard.main import _parse_port, set_shutdown_handler


config = uvicorn.Config(
    "simple_network_dashboard.main:app",
    host="127.0.0.1",
    port=_parse_port(sys.argv[1:]),
    reload=False,
)
server = uvicorn.Server(config)


def request_shutdown() -> None:
    server.should_exit = True


set_shutdown_handler(request_shutdown)
server.run()
