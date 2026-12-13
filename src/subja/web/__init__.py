"""Optional local Web API."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .server import create_app, run_web_server

__all__ = ["create_app", "run_web_server"]


def __getattr__(name: str):
    if name in __all__:
        from . import server

        return getattr(server, name)
    raise AttributeError(name)
