# SPDX-License-Identifier: Apache-2.0
"""Creation of a session whose type Diavlos picks.

The types that can start the session are checked with one command on the host, and tried in a fixed
order. The next type is tried only if the tool itself failed and nothing is left of the attempt.
After any other failure, a second attempt could leave two sessions or hide a mistake of the caller.
"""

import logging
import posixpath
from collections.abc import Awaitable, Callable, Iterable, Sequence
from pathlib import PurePosixPath
from typing import Any, NamedTuple

from diavlos.automatic_request import AutomaticRequest
from diavlos.command import exact_directory
from diavlos.exceptions import (
    DiavlosError,
    NoUsableToolError,
    SessionNameError,
    SessionSetupError,
    TransportError,
)
from diavlos.forward import ForwardManager, ForwardSpec, ReverseForwardManager, ReverseForwardSpec
from diavlos.mount import MountSpec, SSHFSConfig
from diavlos.session import Session, SessionFactory
from diavlos.session.lifecycle import validate_mount_config
from diavlos.session_root import validate_session_root_parent
from diavlos.session_type import SessionType, session_type_name
from diavlos.tool_check import check_host
from diavlos.tools import Feature, ToolStatus
from diavlos.transport import Transport

logger = logging.getLogger(__name__)

_TOOL_STEPS = frozenset({"preflight", "runtime"})
"""The steps of a creation that depend on the tool. Another tool fails the others the same way."""


class _Reason(NamedTuple):
    """Why a type was passed over.

    Attributes:
        text: What the caller gets, which can hold the text of an error.
        logged: What the log gets, which never does.
    """

    text: str
    logged: str

    @classmethod
    def of_error(cls, error: Exception) -> "_Reason":
        """Return the reason that an error gives.

        Args:
            error: The error that ruled the type out.
        """
        return cls(str(error), type(error).__name__)


def make_request(
    *,
    workspace: str,
    required_features: Iterable[Feature | str],
    image: str | None,
    mounts: Sequence[MountSpec],
    mount_config: SSHFSConfig | None,
    forwards: Sequence[ForwardSpec],
    reverse_forwards: Sequence[ReverseForwardSpec],
    session_root_parent: str | None,
    name: str | None,
) -> AutomaticRequest:
    """Check the arguments that no type could take, and return them as a request.

    Args:
        workspace: The directory the session starts in.
        required_features: The features that the session must have.
        image: The container image, or `None`.
        mounts: The caller directories the session mounts.
        mount_config: The SSHFS configuration, required when `mounts` is non-empty.
        forwards: The ports of the session to make reachable on the caller's machine.
        reverse_forwards: The ports of the caller's machine to make reachable from the session.
        session_root_parent: The directory that holds the session root, or `None`.
        name: The name of the session, or `None` for a generated one.

    Returns:
        The request.

    Raises:
        ForwardConfigurationError: If two forwards or two reverse forwards ask for the same port.
        MountConfigurationError: If the mounts or their configuration are invalid.
        ValueError: If `workspace` or `name` is empty, `required_features` has an unknown feature,
            `image` is given without isolation, or `session_root_parent` isn't a usable absolute
            path.
    """
    # Some shells enter the current directory for an empty path, and others refuse it.
    if not workspace:
        msg = "workspace must not be empty"
        raise ValueError(msg)
    if name is not None and not name:
        msg = "name must not be empty"
        raise ValueError(msg)
    features = _features(required_features)
    isolation = Feature.ISOLATION in features
    if image is not None and not isolation:
        msg = f"image needs isolation: add {Feature.ISOLATION.value!r} to required_features"
        raise ValueError(msg)
    validate_mount_config("automatic", mounts, mount_config)
    ForwardManager.validate_specs(forwards)
    ReverseForwardManager.validate_specs(reverse_forwards)
    if session_root_parent is not None:
        session_root_parent = validate_session_root_parent(session_root_parent)
    return AutomaticRequest(
        workspace=workspace if isolation else exact_directory(workspace),
        required_features=features,
        image=image,
        mounts=tuple(mounts),
        mount_config=mount_config,
        forwards=tuple(forwards),
        reverse_forwards=tuple(reverse_forwards),
        session_root_parent=session_root_parent,
        name=name,
    )


async def create(
    request: AutomaticRequest,
    *,
    session_types: Iterable[SessionType | str] | None,
    transport: Transport,
    factory: SessionFactory,
    host: str | None,
    user_data: object,
    create_session: Callable[..., Awaitable[Session]],
) -> Session:
    """Create a session with the first type that can start it.

    Args:
        request: The arguments of the caller, from `make_request()`.
        session_types: The types that may be picked, or `None` for all of them.
        transport: The transport reaching the host.
        factory: The factory that knows the session classes.
        host: The host string, such as `user@address`, or `None` for the local machine.
        user_data: The value to store in the registry alongside the session.
        create_session: A coroutine function that creates a session of a named type, as
            `Diavlos.create_session()` does.

    Returns:
        The new session.

    Raises:
        NoUsableToolError: If no type can start the session, and nothing is left of the attempts.
        SessionNameError: If the name is taken, or not valid for a type that could be picked.
        SessionSetupError: If the workspace can't be entered, or a creation fails in a way that
            forbids another attempt.
        TransportError: If the command that checks the host fails.
        ValueError: If `session_types` is empty, or names a type that takes no part.
    """
    allowed = None if session_types is None else _type_names(session_types)
    # Docker is loaded only if it can be picked, or if the caller named it and learns why it can't.
    docker = (
        Feature.ISOLATION in request.required_features
        if allowed is None
        else SessionType.DOCKER in allowed
    )
    classes = await factory.automatic_classes(docker=docker)
    if allowed is not None:
        classes = _only(classes, allowed)
    options, reasons = _candidates(classes, request)
    candidates = [c for c in classes if c.runtime_class.session_type in options]
    workspace_in_mount = _in_mount(request)
    tools = await _check_tools(transport, candidates, request, skip_workspace=workspace_in_mount)

    last_failure: SessionSetupError | None = None
    for session_class in candidates:
        runtime = session_class.runtime_class
        name = runtime.session_type
        # A type without any check is tried, because its class opted in.
        status = await runtime.check_service(host) or tools.get(name)
        if status is not None and status.reason is not None:
            reasons[name] = _Reason(status.reason, status.reason)
            continue
        try:
            session = await create_session(name, host=host, user_data=user_data, **options[name])
        except SessionSetupError as exc:
            if not _allows_next_tool(exc, workspace_in_mount=workspace_in_mount):
                raise
            logger.warning(
                "Could not start an automatic session with %s: %s at the %s step",
                name,
                type(exc).__name__,
                exc.failed_step,
            )
            reasons[name] = _Reason.of_error(exc)
            last_failure = exc
            continue
        _log_choice(session, name, classes, reasons)
        return session
    raise NoUsableToolError(
        [(str(name), reasons[name].text) for name in _names(classes)]
    ) from last_failure


def _features(required_features: Iterable[Feature | str]) -> frozenset[Feature]:
    """Return the features that the caller named.

    Raises:
        ValueError: If one is unknown.
    """
    # A string would be read as one feature for each character.
    names = [required_features] if isinstance(required_features, str) else list(required_features)
    known = set(Feature)
    if isinstance(required_features, str) or not known.issuperset(names):
        msg = (
            f"required_features must be a collection of features ({', '.join(Feature)}): {names!r}"
        )
        raise ValueError(msg)
    return frozenset(map(Feature, names))


def _type_names(session_types: Iterable[SessionType | str]) -> frozenset[str]:
    """Return the session types that the caller named.

    Raises:
        ValueError: If there is none, one is malformed, or `session_types` is a single string.
    """
    # A string would be read as one type for each character.
    names = [session_types] if isinstance(session_types, str) else list(session_types)
    if isinstance(session_types, str) or not names:
        msg = f"session_types must be a collection of at least one session type: {names!r}"
        raise ValueError(msg)
    return frozenset(map(session_type_name, names))


def _only(classes: Sequence[type[Session]], allowed: frozenset[str]) -> list[type[Session]]:
    """Return the classes of the allowed types, in the same order.

    Raises:
        ValueError: If an allowed type isn't among the classes.
    """
    if unknown := allowed.difference(_names(classes)):
        names = ", ".join(map(repr, sorted(unknown)))
        msg = f"session_types has no automatic session type of the name {names}"
        raise ValueError(msg)
    return [c for c in classes if c.runtime_class.session_type in allowed]


def _names(classes: Sequence[type[Session]]) -> list[str]:
    """Return the session type of each class."""
    return [session_class.runtime_class.session_type for session_class in classes]


def _candidates(
    classes: Sequence[type[Session]], request: AutomaticRequest
) -> tuple[dict[str, dict[str, Any]], dict[str, _Reason]]:
    """Return the creation arguments of each type that fits, and why each other type doesn't.

    Raises:
        SessionNameError: If the name isn't valid for a type that fits otherwise.
    """
    options: dict[str, dict[str, Any]] = {}
    reasons: dict[str, _Reason] = {}
    for session_class in classes:
        runtime = session_class.runtime_class
        name = runtime.session_type
        if missing := request.required_features - runtime.features:
            reason = f"has no {', '.join(sorted(missing))}"
        elif Feature.ISOLATION in runtime.features - request.required_features:
            reason = "takes part only if required_features has isolation"
        else:
            try:
                options[name] = session_class.automatic_options(request)
            except SessionNameError:
                # Otherwise, the result would depend on the tools of the host.
                raise
            except (ValueError, DiavlosError) as exc:
                reasons[name] = _Reason.of_error(exc)
            continue
        reasons[name] = _Reason(reason, reason)
    return options, reasons


def _in_mount(request: AutomaticRequest) -> bool:
    """Return whether the workspace is at or below the target of a declared mount."""
    workspace = PurePosixPath(posixpath.normpath(request.workspace))
    return any(
        workspace.is_relative_to(posixpath.normpath(mount.target_path)) for mount in request.mounts
    )


async def _check_tools(
    transport: Transport,
    candidates: Sequence[type[Session]],
    request: AutomaticRequest,
    *,
    skip_workspace: bool,
) -> dict[str, ToolStatus]:
    """Check the shell tools of the candidates, and the workspace, with one command.

    Args:
        transport: The transport reaching the host.
        candidates: The classes that fit the request.
        request: The arguments of the caller.
        skip_workspace: `True` if the workspace can be absent until the mounts are made.

    Returns:
        The status of each shell tool by its session type.

    Raises:
        SessionSetupError: If the workspace isn't a directory that can be entered.
        TransportError: If the command fails.
    """
    if not candidates:
        return {}
    # An isolated session has its workspace in the container.
    skip_workspace = skip_workspace or Feature.ISOLATION in request.required_features
    workspace = None if skip_workspace else request.workspace
    runtimes = [session_class.runtime_class for session_class in candidates]
    check = await check_host(transport, runtimes, workspace=workspace)
    if check.workspace_ok is False:
        msg = f"The workspace {workspace!r} is not a directory that can be entered on the host"
        raise SessionSetupError(msg)
    return check.tools


def _allows_next_tool(error: SessionSetupError, *, workspace_in_mount: bool) -> bool:
    """Return whether a failed creation leaves nothing behind and is the fault of the tool.

    In case of doubt, it returns `False`.

    Args:
        error: The failure.
        workspace_in_mount: `True` if the workspace wasn't checked because of a mount, and can
            therefore be why the runtime didn't start.
    """
    # The caller chose the name, so another tool would only hide that it can't be used.
    if isinstance(error, SessionNameError):
        return False
    if error.failed_step not in _TOOL_STEPS or error.cleanup_error is not None:
        return False
    if workspace_in_mount and error.failed_step == "runtime":
        return False
    cause = error.__cause__
    # In the runtime step, the cause is what the runtime raised. A `SessionSetupError` says that the
    # tool refused, and so does a command that exits. After any other error, such as a lost
    # connection, the tool may still start the session.
    if (
        error.failed_step == "runtime"
        and cause is not None
        and not isinstance(cause, (SessionSetupError, TransportError))
    ):
        return False
    while cause is not None:
        # The host didn't answer, so what the attempt did there isn't known.
        if isinstance(cause, TransportError) and cause.exit_code is None:
            return False
        cause = cause.__cause__
    return True


def _log_choice(
    session: Session, name: str, classes: Sequence[type[Session]], reasons: dict[str, _Reason]
) -> None:
    """Log the picked type and why each type before it was passed over."""
    names = _names(classes)
    earlier = [f"{other} ({reasons[other].logged})" for other in names[: names.index(name)]]
    logger.info(
        "Picked %s for session %r; passed over: %s",
        name,
        session.handle_id,
        ", ".join(earlier) or "none",
    )
