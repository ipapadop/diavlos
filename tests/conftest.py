# SPDX-License-Identifier: Apache-2.0
import sys
import tempfile

import pytest

if sys.platform == "darwin":
    # Before pytest makes `tmp_path`: a socket under the temporary directory of a user has too long
    # a path there.
    tempfile.tempdir = "/tmp"


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--run-integration",
        action="store_true",
        default=False,
        help="run tests that use real external capabilities",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if config.getoption("--run-integration"):
        return

    skip = pytest.mark.skip(reason="integration tests require --run-integration")
    for item in items:
        if "integration" in item.keywords:
            item.add_marker(skip)
