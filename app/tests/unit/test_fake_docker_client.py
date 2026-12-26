"""
Keep the shared Docker fakes matching the real ``DockerClientWrapper``.

The engine and API tests run against ``FakeDockerClient`` and ``make_container``. If the real
wrapper changes and they don't, those tests still pass while testing something that no longer
exists.
"""

import inspect
from unittest.mock import MagicMock, create_autospec

import pytest
from docker.models.containers import Container

from app.docker_client.docker_client_wrapper import DockerClientWrapper
from app.tests.unit.conftest import FakeDockerClient, make_container

# Set up and inspect the fake; the real wrapper has no equivalent
TEST_HELPERS = {"add_container", "remove_container"}

FAKE_METHODS = sorted(
    name
    for name, _ in inspect.getmembers(FakeDockerClient, inspect.isfunction)
    if not name.startswith("_") and name not in TEST_HELPERS
)


def _call_shape(method):
    """How a method is called: its parameters and defaults, and whether it is awaited."""
    parameters = inspect.signature(method).parameters.values()
    return (
        [(p.name, p.kind, p.default) for p in parameters],
        inspect.iscoroutinefunction(method),
    )


@pytest.mark.parametrize("name", FAKE_METHODS)
def test_fake_method_is_called_like_the_real_one(name):
    real = getattr(DockerClientWrapper, name, None)

    assert real is not None, f"DockerClientWrapper has no {name}()"
    assert _call_shape(getattr(FakeDockerClient, name)) == _call_shape(real)


def test_fake_container_info_has_the_real_keys():
    container = create_autospec(Container, instance=True)
    container.id = "a" * 64
    container.name = "web"
    container.status = "running"
    container.attrs = {}
    container.image = MagicMock(tags=["example:latest"])
    wrapper = DockerClientWrapper.__new__(DockerClientWrapper)  # no daemon to connect to

    real_info = wrapper.get_container_info(container)

    assert make_container()[1].keys() == real_info.keys()
