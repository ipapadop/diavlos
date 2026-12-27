# SPDX-License-Identifier: Apache-2.0
"""The Docker session record schema, kept apart from the Docker SDK.

The schema is registered when the session package loads, so a registry holding Docker
records validates them without importing the SDK. The session class itself loads only when
a Docker session is first created, rebuilt, probed, or released.
"""

from typing import NotRequired

from diavlos.registry import SessionRegistry
from diavlos.registry.records import SessionResourceData
from diavlos.session_type import SessionType


class DockerSessionData(SessionResourceData, total=True):
    """Registry data for a Docker session."""

    handle_id: str
    host: str | None
    container_id: str
    image: str
    stop_timeout: int
    late_mount_root: NotRequired[str]


# `DockerRuntime.stages_mounts` says the same; reading it here would import the SDK.
SessionRegistry.register_schema(SessionType.DOCKER, DockerSessionData, stages_mounts=True)
