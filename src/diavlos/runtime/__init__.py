# SPDX-License-Identifier: Apache-2.0
"""Backend runtimes: starting, inspecting, and releasing what a session runs on."""

from typing import TYPE_CHECKING, Any

from .dtach import DtachRuntime, DtachStartCommand
from .runtime import Runtime, RuntimeStatus
from .screen import ScreenRuntime, ScreenStartCommand
from .tmux import TmuxNewSessionCommand, TmuxRuntime

if TYPE_CHECKING:
    # Typed for checkers only; at runtime `__getattr__` imports it on first use.
    from .docker import DockerRuntime

__all__: list[str] = [
    "DockerRuntime",
    "DtachRuntime",
    "DtachStartCommand",
    "Runtime",
    "RuntimeStatus",
    "ScreenRuntime",
    "ScreenStartCommand",
    "TmuxNewSessionCommand",
    "TmuxRuntime",
]


if not TYPE_CHECKING:
    # Hidden from checkers, for which it would make every name exist.
    def __getattr__(name: str) -> Any:
        """Import `DockerRuntime` on first use, so importing the package skips the Docker SDK.

        Args:
            name: The attribute looked up on the package.

        Returns:
            The Docker runtime class.

        Raises:
            AttributeError: For any other name.
        """
        if name == "DockerRuntime":
            from .docker import DockerRuntime  # noqa: PLC0415

            return DockerRuntime
        msg = f"module {__name__!r} has no attribute {name!r}"
        raise AttributeError(msg)
