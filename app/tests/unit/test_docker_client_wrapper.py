"""
Unit tests for :class:`DockerClientWrapper`.

The Docker SDK is mocked out entirely - these tests never talk to a Docker
daemon. They focus on the boundary behaviour the monitoring engine relies on:
inspection results and graceful handling of Docker API failures.
"""

import logging
import socket
import threading
import time
from typing import Any
from unittest.mock import MagicMock, PropertyMock, create_autospec, patch

import docker
import docker.errors
import pytest
import requests
from docker.models.containers import Container, ContainerCollection, ExecResult

from app.docker_client.docker_client_wrapper import (
    DockerClientWrapper,
    SkipReason,
    _container_id_from_mountinfo,
    _container_ip,
    _own_container_id,
    _require_container_id,
    _uses_host_networking,
)

OWN_ID = "f" * 64
OWNER_ID = "e" * 64
WRAPPER = "app.docker_client.docker_client_wrapper"


def api_error(status: int) -> docker.errors.APIError:
    """The error docker-py raises for this HTTP status from the daemon."""
    response = requests.Response()
    response.status_code = status
    error_type = docker.errors.NotFound if status == 404 else docker.errors.APIError
    return error_type(f"daemon answered {status}", response=response)


# Docker errors that say nothing about the container's health.
DOCKER_ERRORS = [
    pytest.param(api_error(500), id="500"),
    pytest.param(api_error(403), id="403"),
    pytest.param(api_error(404), id="404"),
    pytest.param(requests.ConnectionError("daemon gone"), id="connection-error"),
    pytest.param(requests.Timeout("daemon slow"), id="timeout"),
]


@pytest.fixture(autouse=True)
def _clean_docker_environment(monkeypatch):
    """Keep the developer's Docker settings out of every test in this module.

    A default wrapper reads DOCKER_HOST, so an inherited value, a rejected one especially,
    would stop the mocked-connection tests before they reach the behaviour they check.
    """
    for name in ("DOCKER_HOST", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def sdk_client() -> MagicMock:
    """A mock Docker SDK client."""
    # create_autospec of the client is slow; ``containers`` is a property, so it is set by hand.
    client = MagicMock(spec=docker.DockerClient)
    client.containers = create_autospec(ContainerCollection, instance=True)
    client.ping.return_value = True
    return client


@pytest.fixture
def wrapper(sdk_client) -> DockerClientWrapper:
    """A wrapper connected to the mock SDK client."""
    with patch(
        "app.docker_client.docker_client_wrapper.docker.DockerClient",
        return_value=sdk_client,
    ):
        return DockerClientWrapper(base_url="unix://var/run/docker.sock")


def make_sdk_container(
    name: str = "web",
    container_id: str = "a" * 64,
    labels: dict[str, str] | None = None,
    state: dict[str, Any] | None = None,
    restart_count: int = 0,
) -> MagicMock:
    """Build a mock Docker SDK container object."""
    # Calls to methods the SDK does not have fail. ``image`` is a property, so it is set by hand.
    container = create_autospec(Container, instance=True)
    container.image = MagicMock()
    container.name = name
    container.id = container_id
    container.status = "running"
    container.image.tags = ["example:latest"]
    container.image.id = "sha256:" + ("b" * 64)
    container.attrs = {
        "Config": {"Labels": labels if labels is not None else {}},
        "State": state if state is not None else {"Status": "running", "ExitCode": 0},
        "Image": "sha256:" + ("b" * 64),
        "NetworkSettings": {"Networks": {"bridge": {"IPAddress": "172.17.0.2"}}},
        "Created": "2024-01-01T00:00:00Z",
        "HostConfig": {"RestartPolicy": {"Name": "no"}},
        "RestartCount": restart_count,
    }
    return container


class TestConnection:
    """Connection handling."""

    def test_connection_failure_is_raised(self):
        with (
            patch(
                "app.docker_client.docker_client_wrapper.docker.DockerClient.from_env",
                side_effect=docker.errors.DockerException("no socket"),
            ),
            pytest.raises(docker.errors.DockerException),
        ):
            DockerClientWrapper()

    def test_docker_cli_context_is_ignored(self):
        """An active CLI context must not point Autoheal at another host's containers."""
        other_host = "tcp://other-host.invalid:2375"

        # The real from_env runs; only the context lookup and the API client are replaced.
        with (
            patch(
                "docker.client.ContextAPI.kwargs_from_context",
                return_value={"base_url": other_host},
            ),
            patch("docker.client.APIClient") as api_client,
        ):
            DockerClientWrapper()

        api_client.assert_called_once()
        assert api_client.call_args.kwargs.get("base_url") != other_host

    def test_is_connected_is_false_when_ping_fails(self, wrapper, sdk_client):
        sdk_client.ping.side_effect = docker.errors.APIError("daemon gone")

        assert wrapper.is_connected() is False

    def test_is_connected_is_false_without_a_client(self, wrapper):
        wrapper._client = None

        assert wrapper.is_connected() is False

    def test_close_closes_the_sdk_client(self, wrapper, sdk_client):
        wrapper.close()

        sdk_client.close.assert_called_once_with()

    def test_close_without_a_client_is_a_no_op(self, wrapper):
        wrapper._client = None

        wrapper.close()

    def test_reconnect_reports_failure(self, wrapper):
        with patch(
            "app.docker_client.docker_client_wrapper.docker.DockerClient",
            side_effect=docker.errors.DockerException("still down"),
        ):
            assert wrapper.reconnect() is False

    def test_reconnect_reports_success(self, wrapper, sdk_client):
        with patch(
            "app.docker_client.docker_client_wrapper.docker.DockerClient",
            return_value=sdk_client,
        ):
            assert wrapper.reconnect() is True


class TestDaemonAddress:
    """The daemon is chosen from DOCKER_HOST when no base_url is passed (#293).

    The real SDK parses the environment here. Only its version lookup, which would
    contact the daemon, is stubbed.
    """

    SDK_CLIENT = "app.docker_client.docker_client_wrapper.docker.DockerClient"
    LOGGER = "app.docker_client.docker_client_wrapper"

    @pytest.fixture(autouse=True)
    def _no_daemon(self, monkeypatch):
        # Inherited TLS settings would make the SDK pick HTTPS and load certificates.
        monkeypatch.delenv("DOCKER_TLS_VERIFY", raising=False)
        monkeypatch.delenv("DOCKER_CERT_PATH", raising=False)
        with (
            patch("docker.api.client.APIClient._retrieve_server_version", return_value="1.45"),
            patch.object(docker.DockerClient, "ping", return_value=True),
        ):
            yield

    def test_unset_docker_host_uses_the_unix_socket(self, monkeypatch):
        monkeypatch.delenv("DOCKER_HOST", raising=False)

        wrapper = DockerClientWrapper()

        assert wrapper.base_url == "unix://var/run/docker.sock"
        assert wrapper._client is not None
        assert wrapper._client.api.base_url == "http+docker://localhost"

    def test_docker_host_is_honoured(self, monkeypatch):
        monkeypatch.setenv("DOCKER_HOST", "tcp://socket-proxy:2375")

        wrapper = DockerClientWrapper()

        assert wrapper.base_url == "tcp://socket-proxy:2375"
        assert wrapper._client is not None
        assert wrapper._client.api.base_url == "http://socket-proxy:2375"

    def test_tls_settings_are_honoured(self, monkeypatch, tmp_path):
        for name in ("ca.pem", "cert.pem", "key.pem"):
            (tmp_path / name).write_text("not a real certificate")
        monkeypatch.setenv("DOCKER_HOST", "tcp://socket-proxy:2376")
        monkeypatch.setenv("DOCKER_TLS_VERIFY", "1")
        monkeypatch.setenv("DOCKER_CERT_PATH", str(tmp_path))

        wrapper = DockerClientWrapper()

        assert wrapper._client is not None
        api = wrapper._client.api
        assert api.base_url == "https://socket-proxy:2376"
        assert api.verify == str(tmp_path / "ca.pem")
        assert api.cert == (str(tmp_path / "cert.pem"), str(tmp_path / "key.pem"))

    def test_empty_docker_host_is_treated_as_unset(self, monkeypatch):
        monkeypatch.setenv("DOCKER_HOST", "")

        wrapper = DockerClientWrapper()

        assert wrapper.base_url == "unix://var/run/docker.sock"
        assert wrapper._client is not None
        assert wrapper._client.api.base_url == "http+docker://localhost"

    def test_explicit_base_url_ignores_docker_host(self, monkeypatch):
        monkeypatch.setenv("DOCKER_HOST", "tcp://socket-proxy:2375")

        wrapper = DockerClientWrapper(base_url="tcp://other-proxy:2375")

        assert wrapper._client is not None
        assert wrapper._client.api.base_url == "http://other-proxy:2375"

    def test_reconnect_reads_the_environment_again(self, monkeypatch):
        monkeypatch.setenv("DOCKER_HOST", "tcp://socket-proxy:2375")
        wrapper = DockerClientWrapper()

        monkeypatch.setenv("DOCKER_HOST", "tcp://second-proxy:2375")
        assert wrapper.reconnect() is True

        assert wrapper._client is not None
        assert wrapper._client.api.base_url == "http://second-proxy:2375"
        assert wrapper.base_url == "tcp://second-proxy:2375"

    def test_padded_docker_host_is_trimmed_like_the_sdk_does(self, monkeypatch):
        monkeypatch.setenv("DOCKER_HOST", "  tcp://socket-proxy:2375 ")

        wrapper = DockerClientWrapper()

        assert wrapper.base_url == "tcp://socket-proxy:2375"
        assert wrapper._client is not None
        assert wrapper._client.api.base_url == "http://socket-proxy:2375"

    @pytest.mark.parametrize(
        "value",
        [
            "tcp://user:s3cret@socket-proxy:2375",
            " tcp://user:s3cret@socket-proxy:2375 ",
            "ssh://user:s3cret@socket-proxy",
            "user:s3cret@socket-proxy:2375",
            "tcp://socket-proxy:2375/?token=s3cret",
            "tcp://user:s3cret@[bad:2375",
        ],
    )
    def test_invalid_docker_host_is_refused_without_repeating_it(self, monkeypatch, caplog, value):
        monkeypatch.setenv("DOCKER_HOST", value)
        caplog.set_level(logging.INFO, logger=self.LOGGER)

        with (
            patch(self.SDK_CLIENT) as sdk_client_cls,
            pytest.raises(docker.errors.DockerException, match="URL is not valid") as excinfo,
        ):
            DockerClientWrapper()

        sdk_client_cls.from_env.assert_not_called()
        for text in (str(excinfo.value), caplog.text):
            assert "s3cret" not in text
            assert "socket-proxy" not in text
        # No original exception is chained or shown, so a traceback cannot carry the URL either.
        assert excinfo.value.__cause__ is None
        assert excinfo.value.__context__ is None or excinfo.value.__suppress_context__
        assert "Failed to connect to Docker daemon" in caplog.text

    def test_explicit_base_url_is_validated_too(self, caplog):
        caplog.set_level(logging.INFO, logger=self.LOGGER)

        with (
            patch(self.SDK_CLIENT) as sdk_client_cls,
            pytest.raises(docker.errors.DockerException, match="URL is not valid"),
        ):
            DockerClientWrapper(base_url="tcp://user:s3cret@socket-proxy:2375")

        sdk_client_cls.assert_not_called()
        assert "s3cret" not in caplog.text

    def test_reconnect_refuses_a_docker_host_that_became_invalid(self, monkeypatch, caplog):
        monkeypatch.setenv("DOCKER_HOST", "tcp://socket-proxy:2375")
        wrapper = DockerClientWrapper()
        monkeypatch.setenv("DOCKER_HOST", "tcp://user:s3cret@second-proxy:2375")
        caplog.set_level(logging.INFO, logger=self.LOGGER)

        assert wrapper.reconnect() is False

        assert "URL is not valid" in caplog.text
        assert "s3cret" not in caplog.text

    def test_empty_password_is_accepted_as_the_sdk_accepts_it(self, monkeypatch):
        monkeypatch.setenv("DOCKER_HOST", "tcp://user:@socket-proxy:2375")

        wrapper = DockerClientWrapper()

        assert wrapper._client is not None

    def test_user_name_without_a_password_is_masked_in_the_log(self, monkeypatch, caplog):
        monkeypatch.setenv("DOCKER_HOST", "tcp://deploy@docker-host:2375")
        caplog.set_level(logging.INFO, logger=self.LOGGER)

        with patch(self.SDK_CLIENT):
            DockerClientWrapper()

        assert "Connected to Docker daemon at tcp://***@docker-host:2375" in caplog.text
        assert "deploy" not in caplog.text

    def test_connection_errors_without_credentials_are_reraised_unchanged(self, monkeypatch):
        monkeypatch.setenv("DOCKER_HOST", "tcp://socket-proxy:2375")
        error = docker.errors.APIError("daemon gone")

        with (
            patch.object(docker.DockerClient, "ping", side_effect=error),
            pytest.raises(docker.errors.APIError) as excinfo,
        ):
            DockerClientWrapper()

        assert excinfo.value is error


class TestClientCleanup:
    """SDK clients are closed when replaced or when their ping fails (#477)."""

    SDK_CLIENT = "app.docker_client.docker_client_wrapper.docker.DockerClient"
    LOGGER = "app.docker_client.docker_client_wrapper"

    @classmethod
    def _messages(cls, caplog) -> list[tuple[int, str]]:
        return [
            (record.levelno, record.getMessage())
            for record in caplog.records
            if record.name == cls.LOGGER
        ]

    def test_reconnect_closes_the_previous_client_before_connecting(self, wrapper, sdk_client):
        new_client = MagicMock()
        events = []
        sdk_client.close.side_effect = lambda: events.append("close old")

        def make_client(**kwargs):
            events.append("create new")
            return new_client

        with patch(self.SDK_CLIENT, side_effect=make_client):
            assert wrapper.reconnect() is True

        assert events == ["close old", "create new"]
        sdk_client.close.assert_called_once_with()
        new_client.close.assert_not_called()
        assert wrapper._client is new_client

    def test_reconnect_succeeds_when_closing_the_previous_client_fails(
        self, wrapper, sdk_client, caplog
    ):
        sdk_client.close.side_effect = OSError("close failed")
        new_client = MagicMock()
        caplog.set_level(logging.DEBUG, logger=self.LOGGER)

        with patch(self.SDK_CLIENT, return_value=new_client):
            assert wrapper.reconnect() is True

        assert wrapper._client is new_client
        assert self._messages(caplog) == [
            (logging.WARNING, "Failed to close Docker client: close failed"),
            (logging.INFO, "Connected to Docker daemon at unix://var/run/docker.sock"),
        ]

    def test_reconnect_without_a_client_does_not_try_to_close_one(self, wrapper, caplog):
        wrapper._client = None
        caplog.set_level(logging.DEBUG, logger=self.LOGGER)

        with patch(self.SDK_CLIENT, return_value=MagicMock()):
            assert wrapper.reconnect() is True

        assert self._messages(caplog) == [
            (logging.INFO, "Connected to Docker daemon at unix://var/run/docker.sock"),
        ]

    def test_failed_ping_on_startup_closes_the_new_client_and_reraises(self):
        client = MagicMock()
        client.ping.side_effect = docker.errors.APIError("daemon gone")

        with (
            patch(self.SDK_CLIENT, return_value=client) as sdk_client_cls,
            pytest.raises(docker.errors.APIError, match="daemon gone"),
        ):
            DockerClientWrapper(base_url="tcp://docker-proxy:2375")

        sdk_client_cls.assert_called_once_with(base_url="tcp://docker-proxy:2375")
        client.close.assert_called_once_with()

    def test_failed_ping_on_reconnect_closes_the_new_client(self, wrapper, sdk_client, caplog):
        new_client = MagicMock()
        new_client.ping.side_effect = docker.errors.APIError("daemon gone")
        caplog.set_level(logging.DEBUG, logger=self.LOGGER)

        with patch(self.SDK_CLIENT, return_value=new_client):
            assert wrapper.reconnect() is False

        sdk_client.close.assert_called_once_with()
        new_client.close.assert_called_once_with()
        # The closed client stays assigned, as the unclosed one did before:
        # a closed docker-py client recreates its pools on the next request.
        assert wrapper._client is new_client
        assert self._messages(caplog) == [
            (logging.ERROR, "Failed to connect to Docker daemon: daemon gone"),
            (logging.ERROR, "Reconnection failed: daemon gone"),
        ]

    def test_close_error_after_failed_ping_does_not_replace_the_ping_error(self, caplog):
        client = MagicMock()
        client.ping.side_effect = docker.errors.APIError("daemon gone")
        client.close.side_effect = OSError("close failed")
        caplog.set_level(logging.DEBUG, logger=self.LOGGER)

        with (
            patch(f"{self.SDK_CLIENT}.from_env", return_value=client),
            pytest.raises(docker.errors.APIError, match="daemon gone"),
        ):
            DockerClientWrapper()

        assert self._messages(caplog) == [
            (logging.WARNING, "Failed to close Docker client: close failed"),
            (logging.ERROR, "Failed to connect to Docker daemon: daemon gone"),
        ]

    def test_client_creation_failure_keeps_the_previous_client(self, wrapper, sdk_client, caplog):
        caplog.set_level(logging.DEBUG, logger=self.LOGGER)

        with patch(self.SDK_CLIENT, side_effect=docker.errors.DockerException("still down")):
            assert wrapper.reconnect() is False

        sdk_client.close.assert_called_once_with()
        assert wrapper._client is sdk_client
        assert self._messages(caplog) == [
            (logging.ERROR, "Failed to connect to Docker daemon: still down"),
            (logging.ERROR, "Reconnection failed: still down"),
        ]


class TestListingAndLookup:
    """Container listing and lookup."""

    def test_list_containers_passes_the_all_flag(self, wrapper, sdk_client):
        container = make_sdk_container()
        sdk_client.containers.list.return_value = [container]

        assert wrapper.list_containers(all_containers=True) == [container]
        sdk_client.containers.list.assert_called_once_with(all=True, ignore_removed=True)

    def test_list_containers_skips_a_container_removed_while_listing(self, wrapper, sdk_client):
        """One container removed while docker-py inspects the listing must not empty the list."""

        def inspect(container_id):
            if container_id == "gone":
                raise docker.errors.NotFound("removed")
            return {"Id": container_id}

        api = MagicMock()
        api.containers.return_value = [{"Id": "gone"}, {"Id": "kept"}]
        api.inspect_container.side_effect = inspect
        sdk_client.containers = ContainerCollection(client=MagicMock(api=api))

        listed = wrapper.list_containers(all_containers=True)

        assert [c.id for c in listed] == ["kept"]

    def test_list_containers_does_not_reconnect_while_the_daemon_is_reachable(
        self, wrapper, sdk_client
    ):
        sdk_client.containers.list.side_effect = docker.errors.APIError("transient")

        with patch.object(wrapper, "reconnect") as reconnect:
            assert wrapper.list_containers() == []

        reconnect.assert_not_called()

    def test_list_containers_returns_empty_list_on_failure(self, wrapper, sdk_client):
        sdk_client.containers.list.side_effect = docker.errors.APIError("daemon gone")
        sdk_client.ping.side_effect = docker.errors.APIError("daemon gone")

        with patch(
            "app.docker_client.docker_client_wrapper.docker.DockerClient",
            return_value=sdk_client,
        ) as sdk_client_cls:
            assert wrapper.list_containers() == []

        sdk_client_cls.assert_called_once()

    def test_list_containers_raises_on_failure_when_asked(self, wrapper, sdk_client):
        """A caller that must tell "no containers" from "unknown" gets the error."""
        sdk_client.containers.list.side_effect = docker.errors.APIError("daemon gone")
        sdk_client.ping.side_effect = docker.errors.APIError("daemon gone")

        with (
            patch(
                "app.docker_client.docker_client_wrapper.docker.DockerClient",
                return_value=sdk_client,
            ),
            pytest.raises(docker.errors.APIError, match="daemon gone"),
        ):
            wrapper.list_containers(all_containers=True, raise_errors=True)

    def test_list_containers_returns_an_empty_inventory_when_asked_to_raise(
        self, wrapper, sdk_client
    ):
        sdk_client.containers.list.return_value = []

        assert wrapper.list_containers(all_containers=True, raise_errors=True) == []
        sdk_client.containers.list.assert_called_once_with(all=True, ignore_removed=True)

    def test_require_client_returns_the_sdk_client(self, wrapper, sdk_client):
        assert wrapper._require_client() is sdk_client

    def test_require_client_raises_when_client_is_missing(self, wrapper):
        wrapper._client = None

        with pytest.raises(RuntimeError, match=r"^Docker client not initialized$"):
            wrapper._require_client()

    def test_missing_client_is_handled_like_any_docker_failure(self, wrapper, sdk_client):
        wrapper._client = None

        with patch(
            "app.docker_client.docker_client_wrapper.docker.DockerClient",
            return_value=sdk_client,
        ):
            assert wrapper.list_containers() == []
        wrapper._client = None
        assert wrapper.get_container("web") is None
        assert wrapper.get_events() is None

    def test_get_container_looks_up_the_given_id(self, wrapper, sdk_client):
        assert wrapper.get_container("web") is sdk_client.containers.get.return_value
        sdk_client.containers.get.assert_called_once_with("web")

    def test_get_container_returns_none_when_not_found(self, wrapper, sdk_client, caplog):
        sdk_client.containers.get.side_effect = docker.errors.NotFound("no such container")

        assert wrapper.get_container("missing") is None
        assert "Container missing not found" in caplog.messages

    def test_get_container_returns_none_on_api_error(self, wrapper, sdk_client):
        sdk_client.containers.get.side_effect = docker.errors.APIError("boom")

        assert wrapper.get_container("web") is None


class TestContainerInfo:
    """``get_container_info`` output, which the monitoring engine consumes."""

    def test_info_contains_the_fields_the_engine_relies_on(self, wrapper):
        container = make_sdk_container(labels={"autoheal": "true"})

        info = wrapper.get_container_info(container)

        assert info["full_id"] == "a" * 64
        assert info["id"] == "a" * 12
        assert info["name"] == "web"
        assert info["stable_id"] == "web"
        assert info["labels"] == {"autoheal": "true"}
        assert info["state"]["Status"] == "running"
        assert info["health"] is None
        container.reload.assert_called_once()

    def test_refresh_false_skips_the_reload_round_trip(self, wrapper):
        container = make_sdk_container(labels={"autoheal": "true"})

        info = wrapper.get_container_info(container, refresh=False)

        assert info["name"] == "web"
        container.reload.assert_not_called()

    def test_restart_count_is_read_from_the_top_level_field(self, wrapper):
        # RestartCount is a sibling of State in the Docker inspect payload, not
        # nested inside it - a real regression, caught by an integration test
        # against a real daemon rather than this fixture's own shape.
        container = make_sdk_container(restart_count=3)

        assert wrapper.get_container_info(container)["restart_count"] == 3

    def test_restart_count_defaults_to_zero_when_absent(self, wrapper):
        container = make_sdk_container()
        del container.attrs["RestartCount"]

        assert wrapper.get_container_info(container)["restart_count"] == 0

    def test_stable_id_prefers_the_monitoring_id_label(self, wrapper):
        container = make_sdk_container(
            labels={
                "monitoring.id": "my-service",
                "com.docker.compose.project": "stack",
                "com.docker.compose.service": "web",
            }
        )

        assert wrapper.get_container_info(container)["stable_id"] == "my-service"

    def test_stable_id_falls_back_to_compose_service(self, wrapper):
        container = make_sdk_container(
            name="stack-web-1",
            labels={
                "com.docker.compose.project": "stack",
                "com.docker.compose.service": "web",
            },
        )

        assert wrapper.get_container_info(container)["stable_id"] == "stack_web"

    @pytest.mark.parametrize(
        ("number", "recovery_id"),
        [("1", "compose:stack:web#1"), ("2", "compose:stack:web#2")],
    )
    def test_recovery_id_is_per_compose_replica(self, wrapper, number, recovery_id):
        container = make_sdk_container(
            name=f"stack-web-{number}",
            labels={
                "com.docker.compose.project": "stack",
                "com.docker.compose.service": "web",
                "com.docker.compose.container-number": number,
            },
        )

        info = wrapper.get_container_info(container)

        assert info["stable_id"] == "stack_web"
        assert info["recovery_id"] == recovery_id

    def test_health_status_is_extracted(self, wrapper):
        container = make_sdk_container(
            state={
                "Status": "running",
                "ExitCode": 0,
                "Health": {
                    "Status": "unhealthy",
                    "FailingStreak": 4,
                    "Log": [{"ExitCode": 1, "Output": "boom"}],
                },
            }
        )

        health = wrapper.get_container_info(container)["health"]

        assert health["status"] == "unhealthy"
        assert health["failing_streak"] == 4
        assert health["log"] == {"ExitCode": 1, "Output": "boom"}

    def test_info_is_the_complete_contract_the_engine_and_api_read(self, wrapper):
        container = make_sdk_container(
            labels={
                "monitoring.id": "my-service",
                "com.docker.compose.project": "stack",
                "com.docker.compose.service": "web",
            },
            state={
                "Status": "exited",
                "ExitCode": 137,
                "StartedAt": "2024-01-01T00:00:01Z",
                "FinishedAt": "2024-01-01T00:00:09Z",
            },
            restart_count=2,
        )
        container.status = "exited"

        info = wrapper.get_container_info(container)

        assert info == {
            "id": "a" * 12,
            "full_id": "a" * 64,
            "name": "web",
            "stable_id": "my-service",
            "recovery_id": "monitoring.id:my-service",
            "image": "example:latest",
            "image_id": "sha256:" + "b" * 64,
            "status": "exited",
            "state": container.attrs["State"],
            "labels": container.attrs["Config"]["Labels"],
            "networks": ["bridge"],
            "created": "2024-01-01T00:00:00Z",
            "started_at": "2024-01-01T00:00:01Z",
            "finished_at": "2024-01-01T00:00:09Z",
            "exit_code": 137,
            "restart_count": 2,
            "health": None,
            "restart_policy": {"Name": "no"},
            "compose_project": "stack",
            "compose_service": "web",
        }

    def test_missing_optional_inspect_sections_fall_back_to_empty_values(self, wrapper):
        container = make_sdk_container()
        container.attrs = {}

        info = wrapper.get_container_info(container)

        assert info["labels"] == {}
        assert info["stable_id"] == "web"
        assert info["image_id"] == ""
        assert info["networks"] == []
        assert info["state"] == {}
        assert info["created"] is None
        assert info["started_at"] is None
        assert info["finished_at"] is None
        assert info["exit_code"] is None
        assert info["restart_policy"] == {}
        assert info["restart_count"] == 0
        assert info["health"] is None

    @pytest.mark.parametrize(
        "labels",
        [
            {"com.docker.compose.project": "stack"},
            {"com.docker.compose.service": "web"},
        ],
    )
    def test_stable_id_needs_both_compose_labels(self, wrapper, labels):
        container = make_sdk_container(name="plain-name", labels=labels)

        assert wrapper.get_container_info(container)["stable_id"] == "plain-name"

    def test_untagged_image_is_reported_by_its_id(self, wrapper):
        container = make_sdk_container()
        container.image.tags = []

        assert wrapper.get_container_info(container)["image"] == "sha256:" + "b" * 64

    @staticmethod
    def _image_lookup_raises(container, error):
        # ``Container.image`` looks the image up through the daemon on every access.
        type(container).image = PropertyMock(side_effect=error)

    def test_removed_image_does_not_fail_the_inspection(self, wrapper):
        container = make_sdk_container(
            name="stack-web-1",
            labels={
                "com.docker.compose.project": "stack",
                "com.docker.compose.service": "web",
            },
        )
        container.attrs["Config"]["Image"] = "example:1.0"
        self._image_lookup_raises(container, docker.errors.ImageNotFound("pruned"))

        info = wrapper.get_container_info(container)

        assert info["image"] == "example:1.0"
        assert info["image_id"] == "sha256:" + "b" * 64
        assert info["stable_id"] == "stack_web"
        assert info["name"] == "stack-web-1"
        assert info["compose_service"] == "web"

    def test_removed_image_without_a_configured_name_is_reported_by_its_id(self, wrapper):
        container = make_sdk_container()
        del container.attrs["Config"]
        self._image_lookup_raises(container, docker.errors.ImageNotFound("pruned"))

        assert wrapper.get_container_info(container)["image"] == "sha256:" + "b" * 64

    def test_other_image_lookup_failures_still_yield_an_empty_info_dict(self, wrapper):
        container = make_sdk_container()
        self._image_lookup_raises(container, docker.errors.APIError("daemon gone"))

        assert wrapper.get_container_info(container) == {}

    def test_container_without_an_image_yields_an_empty_info_dict(self, wrapper):
        container = make_sdk_container()
        container.image = None

        assert wrapper.get_container_info(container) == {}

    def test_disappeared_container_yields_an_empty_info_dict(self, wrapper):
        """This is what the monitoring engine sees when a container is removed."""
        container = make_sdk_container()
        container.reload.side_effect = docker.errors.NotFound("no such container")

        assert wrapper.get_container_info(container) == {}

    @pytest.mark.parametrize(
        ("error", "has_traceback"),
        [
            (docker.errors.APIError("daemon gone"), False),
            (requests.ConnectionError("daemon gone"), False),
            (KeyError("Config"), True),
        ],
        ids=["api_error", "connection_error", "unexpected"],
    )
    def test_only_unexpected_inspect_failures_log_a_traceback(
        self, wrapper, caplog, error, has_traceback
    ):
        container = make_sdk_container()
        container.reload.side_effect = error

        assert wrapper.get_container_info(container) == {}

        [record] = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert record.getMessage() == f"Failed to get container info for web: {error}"
        assert bool(record.exc_info) is has_traceback


class TestContainerActions:
    """Restart/stop/exec behaviour."""

    def test_restart_returns_true_on_success(self, wrapper):
        container = make_sdk_container()

        assert wrapper.restart_container(container) is True
        container.restart.assert_called_once_with(timeout=10)

    def test_restart_returns_false_when_the_container_is_gone(self, wrapper):
        container = make_sdk_container()
        container.restart.side_effect = docker.errors.NotFound("no such container")

        assert wrapper.restart_container(container) is False

    @pytest.mark.parametrize("action", ["restart", "stop"])
    def test_failed_action_logs_a_traceback(self, wrapper, caplog, action):
        container = make_sdk_container()
        getattr(container, action).side_effect = docker.errors.APIError("boom")

        assert getattr(wrapper, f"{action}_container")(container) is False

        [record] = [r for r in caplog.records if r.levelno == logging.ERROR]
        message = f"Failed to {action} container web"
        if action == "restart":
            message += ": boom"
        assert record.getMessage() == message
        assert record.exc_info is not None
        assert record.exc_info[0] is docker.errors.APIError

    @pytest.mark.parametrize("error_type", [docker.errors.NotFound, docker.errors.NullResource])
    def test_restart_of_a_gone_container_logs_no_traceback(self, wrapper, caplog, error_type):
        container = make_sdk_container()
        container.restart.side_effect = error_type("gone")

        assert wrapper.restart_container(container) is False

        [record] = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert record.getMessage() == "Failed to restart container web: gone"
        assert not record.exc_info

    def test_settle_restart_forgets_a_failed_restart_once_a_new_run_is_seen(self, wrapper):
        container = make_sdk_container(state={"StartedAt": "first run"})
        container.restart.side_effect = docker.errors.APIError("boom")
        wrapper.restart_container(container)
        assert wrapper.restart_record(container.id) == (True, "first run")

        wrapper.settle_restart(container.id, running=False, started_at="second run")

        assert wrapper.restart_record(container.id) == (False, None)

    def test_stop_returns_true_on_success(self, wrapper):
        container = make_sdk_container()

        assert wrapper.stop_container(container) is True
        container.stop.assert_called_once_with(timeout=10)

    def test_stop_returns_false_on_api_error(self, wrapper):
        container = make_sdk_container()
        container.stop.side_effect = docker.errors.APIError("boom")

        assert wrapper.stop_container(container) is False

    def test_exec_health_check_runs_the_command_and_passes_on_exit_code_zero(self, wrapper):
        container = make_sdk_container()
        container.exec_run.return_value = ExecResult(0, b"ok")

        assert wrapper.check_exec_health(container, ["pg_isready", "-q"]) is True
        container.exec_run.assert_called_once_with(["pg_isready", "-q"])

    def test_exec_health_check_fails_on_non_zero_exit(self, wrapper):
        container = make_sdk_container()
        container.exec_run.return_value = ExecResult(1, b"nope")

        assert wrapper.check_exec_health(container, ["false"]) is False

    @pytest.mark.parametrize(
        "error", [*DOCKER_ERRORS, pytest.param(ConnectionResetError("reset"), id="reset")]
    )
    def test_exec_health_check_is_skipped_on_a_docker_error(self, wrapper, caplog, error):
        container = make_sdk_container()
        container.exec_run.side_effect = error

        assert wrapper.check_exec_health(container, ["true"]) is SkipReason.DOCKER_ERROR
        assert f"Failed to execute command in container web: {error}" in caplog.text

    def test_exec_health_check_fails_when_the_container_is_not_running(self, wrapper):
        """Docker answers 409 for a stopped container, which must still be restarted."""
        container = make_sdk_container()
        container.exec_run.side_effect = api_error(409)

        assert wrapper.check_exec_health(container, ["true"]) is False
        assert wrapper.execute_command(container, ["true"])[0] == -1

    @pytest.mark.parametrize(
        ("status", "error", "expected"),
        [
            ("exited", api_error(500), False),
            ("stopped", api_error(500), False),
            ("dead", api_error(500), False),
            ("running", api_error(500), SkipReason.DOCKER_ERROR),
            ("exited", api_error(403), SkipReason.DOCKER_ERROR),
            ("exited", requests.ConnectionError("daemon gone"), SkipReason.DOCKER_ERROR),
        ],
    )
    def test_exec_server_error_fails_only_for_an_exited_container(
        self, wrapper, status, error, expected
    ):
        """Podman answers 500, not 409, for a crashed container, which must be restarted."""
        container = make_sdk_container()
        container.status = status
        container.exec_run.side_effect = error

        assert wrapper.check_exec_health(container, ["true"]) is expected

    def test_execute_command_returns_exit_code_and_decoded_output(self, wrapper):
        container = make_sdk_container()
        container.exec_run.return_value = ExecResult(3, "é".encode())

        assert wrapper.execute_command(container, ["x"]) == (3, "é")

    def test_exec_health_check_passes_when_exit_zero_output_is_not_utf8(self, wrapper):
        container = make_sdk_container()
        container.exec_run.return_value = ExecResult(0, b"\xe9")

        assert wrapper.check_exec_health(container, ["true"]) is True
        assert wrapper.execute_command(container, ["x"]) == (0, "\ufffd")

    def test_exec_health_check_fails_when_command_exceeds_timeout(self, wrapper, caplog):
        container = make_sdk_container()
        release = threading.Event()

        def slow_exec(_command):
            release.wait(5)
            return ExecResult(0, b"")

        container.exec_run.side_effect = slow_exec
        try:
            started = time.monotonic()
            with caplog.at_level(logging.WARNING):
                assert wrapper.check_exec_health(container, ["sleep", "30"], timeout=1) is False
            assert time.monotonic() - started < 4
            # A hung command must not block shutdown.
            [worker] = wrapper._exec_in_flight.values()
            assert worker.daemon
        finally:
            release.set()
        assert "timed out after 1 seconds" in caplog.text

    def test_exec_health_check_does_not_start_another_exec_while_one_is_running(
        self, wrapper, caplog
    ):
        container = make_sdk_container()
        release = threading.Event()

        def slow_exec(_command):
            release.wait(5)
            return ExecResult(0, b"")

        container.exec_run.side_effect = slow_exec
        try:
            assert wrapper.check_exec_health(container, ["hang"], timeout=0.2) is False
            with caplog.at_level(logging.WARNING):
                assert wrapper.check_exec_health(container, ["hang"], timeout=0.2) is False
            assert container.exec_run.call_count == 1
            assert "previous run is still in progress" in caplog.text
        finally:
            release.set()

        # Once the original worker finishes, the next check runs normally.
        deadline = time.monotonic() + 2
        while wrapper._exec_in_flight and time.monotonic() < deadline:
            time.sleep(0.01)
        container.exec_run.side_effect = None
        container.exec_run.return_value = ExecResult(0, b"")
        assert wrapper.check_exec_health(container, ["hang"], timeout=1) is True
        assert container.exec_run.call_count == 2

    def test_exec_health_check_releases_guard_when_worker_cannot_start(self, wrapper):
        container = make_sdk_container()
        container.exec_run.return_value = ExecResult(0, b"")

        with (
            patch.object(threading.Thread, "start", side_effect=RuntimeError("no threads")),
            pytest.raises(RuntimeError),
        ):
            wrapper.check_exec_health(container, ["true"])

        assert wrapper.check_exec_health(container, ["true"]) is True

    def test_exec_health_check_guard_is_per_container_and_command(self, wrapper):
        first = make_sdk_container(container_id="a" * 64)
        other = make_sdk_container(name="db", container_id="b" * 64)
        release = threading.Event()
        first.exec_run.side_effect = lambda _c: (release.wait(5), ExecResult(0, b""))[1]
        other.exec_run.return_value = ExecResult(0, b"")
        try:
            assert wrapper.check_exec_health(first, ["hang"], timeout=0.2) is False
            assert wrapper.check_exec_health(other, ["hang"], timeout=1) is True
            assert wrapper.check_exec_health(first, ["other"], timeout=0.2) is False
            assert first.exec_run.call_count == 2
        finally:
            release.set()

    def test_exec_health_check_returns_within_timeout_for_fast_command(self, wrapper):
        container = make_sdk_container()
        container.exec_run.return_value = ExecResult(0, b"")

        assert wrapper.check_exec_health(container, ["true"], timeout=1) is True

    def test_execute_command_rejects_missing_exit_code(self, wrapper):
        container = make_sdk_container()
        container.exec_run.return_value = ExecResult(None, b"ok")

        exit_code, output = wrapper.execute_command(container, ["x"])

        assert exit_code == -1
        assert output == "unexpected exec_run result"

    def test_execute_command_rejects_streamed_output(self, wrapper):
        container = make_sdk_container()
        container.exec_run.return_value = ExecResult(0, iter([b"ok"]))

        assert wrapper.execute_command(container, ["x"]) == (-1, "unexpected exec_run result")

    def test_require_container_id_rejects_a_missing_id(self):
        container = make_sdk_container()
        container.id = None

        with pytest.raises(ValueError, match=r"^container has no id$"):
            _require_container_id(container)

    def test_restart_and_stop_return_false_without_a_container_id(self, wrapper):
        container = make_sdk_container()
        container.id = None

        assert wrapper.restart_container(container) is False
        assert wrapper.stop_container(container) is False
        container.restart.assert_not_called()
        container.stop.assert_not_called()

    def test_container_info_is_empty_without_an_id_or_image(self, wrapper):
        no_id = make_sdk_container()
        no_id.id = None
        no_image = make_sdk_container()
        no_image.image = None

        assert wrapper.get_container_info(no_id) == {}
        assert wrapper.get_container_info(no_image) == {}

    def test_native_health_is_returned(self, wrapper):
        container = make_sdk_container(
            state={"Status": "running", "ExitCode": 0, "Health": {"Status": "healthy"}}
        )

        assert wrapper.get_docker_native_health(container) == "healthy"

    def test_native_health_is_none_without_a_health_check(self, wrapper):
        container = make_sdk_container()

        assert wrapper.get_docker_native_health(container) is None

    def test_exec_health_check_fails_on_malformed_exec_result(self, wrapper):
        # ``output`` is expected to be bytes (``.decode()`` is called on it);
        # a malformed exec result without a usable ``output`` attribute makes
        # ``execute_command`` raise, which ``check_exec_health`` must treat as
        # a failed check rather than propagating the exception.
        container = make_sdk_container()
        container.exec_run.return_value = ExecResult(0, None)

        assert wrapper.check_exec_health(container, ["true"]) is False

    def test_native_health_returns_unexpected_status_value(self, wrapper):
        """Unrecognised health status strings are passed through as-is."""
        container = make_sdk_container(
            state={
                "Status": "running",
                "ExitCode": 0,
                "Health": {"Status": "weird_status"},
            }
        )

        assert wrapper.get_docker_native_health(container) == "weird_status"

    def test_native_health_is_none_when_health_key_missing_from_info(self, wrapper):
        container = make_sdk_container()
        # No "Health" entry under State at all (not merely an empty dict).
        assert "Health" not in container.attrs["State"]

        assert wrapper.get_docker_native_health(container) is None

    def test_native_health_is_none_when_container_disappears_during_inspection(self, wrapper):
        container = make_sdk_container()
        container.reload.side_effect = docker.errors.NotFound("no such container")

        assert wrapper.get_docker_native_health(container) is None


class TestTcpHealth:
    """``check_tcp_health`` - mocked sockets only, no real network access."""

    def test_tcp_health_check_succeeds(self, wrapper):
        container = make_sdk_container()
        mock_sock = MagicMock()
        mock_sock.__enter__.return_value = mock_sock
        mock_sock.connect_ex.return_value = 0

        with patch(
            "app.docker_client.docker_client_wrapper.socket.socket",
            return_value=mock_sock,
        ) as mock_socket_cls:
            assert wrapper.check_tcp_health(container, port=8080) is True

        mock_socket_cls.assert_called_once_with(socket.AF_INET, socket.SOCK_STREAM)
        mock_sock.settimeout.assert_called_once_with(5)
        mock_sock.connect_ex.assert_called_once_with(("172.17.0.2", 8080))
        mock_sock.__exit__.assert_called_once()

    def test_tcp_health_check_fails_when_connection_is_refused(self, wrapper):
        container = make_sdk_container()
        mock_sock = MagicMock()
        mock_sock.__enter__.return_value = mock_sock
        mock_sock.connect_ex.side_effect = ConnectionRefusedError("connection refused")

        with patch(
            "app.docker_client.docker_client_wrapper.socket.socket",
            return_value=mock_sock,
        ):
            assert wrapper.check_tcp_health(container, port=8080) is False
        # Proves the health check actually attempted a connection rather than
        # returning False before ever calling connect_ex.
        mock_sock.connect_ex.assert_called_once_with(("172.17.0.2", 8080))
        # Proves the socket is still closed when connect_ex raises.
        mock_sock.__exit__.assert_called_once()

    def test_tcp_health_check_fails_on_non_zero_connect_result(self, wrapper):
        # connect_ex normally reports failure by returning a non-zero errno
        # rather than raising.
        container = make_sdk_container()
        mock_sock = MagicMock()
        mock_sock.__enter__.return_value = mock_sock
        mock_sock.connect_ex.return_value = 111  # ECONNREFUSED

        with patch(
            "app.docker_client.docker_client_wrapper.socket.socket",
            return_value=mock_sock,
        ):
            assert wrapper.check_tcp_health(container, port=8080) is False
        mock_sock.__exit__.assert_called_once()

    def test_tcp_health_check_fails_on_timeout(self, wrapper):
        container = make_sdk_container()
        mock_sock = MagicMock()
        mock_sock.__enter__.return_value = mock_sock
        mock_sock.connect_ex.side_effect = TimeoutError("timed out")

        with patch(
            "app.docker_client.docker_client_wrapper.socket.socket",
            return_value=mock_sock,
        ):
            assert wrapper.check_tcp_health(container, port=8080) is False
        # Proves the health check actually attempted a connection rather than
        # returning False before ever calling connect_ex.
        mock_sock.connect_ex.assert_called_once_with(("172.17.0.2", 8080))
        # Proves the socket is still closed when connect_ex raises.
        mock_sock.__exit__.assert_called_once()

    def test_tcp_health_check_fails_on_dns_resolution_failure(self, wrapper):
        container = make_sdk_container()
        mock_sock = MagicMock()
        mock_sock.__enter__.return_value = mock_sock
        mock_sock.connect_ex.side_effect = socket.gaierror("name resolution failed")

        with patch(
            "app.docker_client.docker_client_wrapper.socket.socket",
            return_value=mock_sock,
        ):
            assert wrapper.check_tcp_health(container, port=8080) is False
        # Proves the health check actually attempted a connection rather than
        # returning False before ever calling connect_ex.
        mock_sock.connect_ex.assert_called_once_with(("172.17.0.2", 8080))
        # Proves the socket is still closed when connect_ex raises.
        mock_sock.__exit__.assert_called_once()

    def test_tcp_health_check_fails_on_invalid_port(self, wrapper):
        container = make_sdk_container()
        mock_sock = MagicMock()
        mock_sock.__enter__.return_value = mock_sock
        mock_sock.connect_ex.side_effect = OverflowError("port must be 0-65535")

        with patch(
            "app.docker_client.docker_client_wrapper.socket.socket",
            return_value=mock_sock,
        ):
            assert wrapper.check_tcp_health(container, port=99999) is False
        # Proves the caller-supplied invalid port reached connect_ex
        # unmodified, rather than being normalized or ignored.
        mock_sock.connect_ex.assert_called_once_with(("172.17.0.2", 99999))
        # Proves the socket is still closed when connect_ex raises.
        mock_sock.__exit__.assert_called_once()

    def test_tcp_health_check_fails_on_missing_port(self, wrapper):
        container = make_sdk_container()
        mock_sock = MagicMock()
        mock_sock.__enter__.return_value = mock_sock
        mock_sock.connect_ex.side_effect = TypeError("an integer is required")

        with patch(
            "app.docker_client.docker_client_wrapper.socket.socket",
            return_value=mock_sock,
        ):
            assert wrapper.check_tcp_health(container, port=None) is False
        mock_sock.connect_ex.assert_called_once_with(("172.17.0.2", None))
        # Proves the socket is still closed when connect_ex raises.
        mock_sock.__exit__.assert_called_once()

    def test_tcp_health_check_fails_when_container_has_no_ip_address(self, wrapper):
        container = make_sdk_container()
        container.attrs["NetworkSettings"] = {"Networks": {"bridge": {"IPAddress": ""}}}

        with patch("app.docker_client.docker_client_wrapper.socket.socket") as mock_socket_cls:
            assert wrapper.check_tcp_health(container, port=8080) is False

        mock_socket_cls.assert_not_called()

    def test_http_health_check_fails_when_container_has_no_ip_address(self, wrapper):
        container = make_sdk_container()
        container.attrs["NetworkSettings"] = {
            "Networks": {"a": {"IPAddress": ""}, "b": {"IPAddress": None}}
        }

        with patch("app.docker_client.docker_client_wrapper.requests.get") as mock_get:
            assert wrapper.check_http_health(container, "http://localhost:80/health") is False

        mock_get.assert_not_called()

    @pytest.mark.parametrize(
        ("host_config", "networks"),
        [
            ({"NetworkMode": "host"}, {"host": {"IPAddress": ""}}),
            ({"NetworkMode": "host"}, {}),
            ({}, {"host": {"IPAddress": ""}}),
        ],
    )
    def test_http_health_check_cannot_run_on_host_networking(self, wrapper, host_config, networks):
        container = make_sdk_container()
        container.name = "web"
        container.attrs["HostConfig"] = host_config
        container.attrs["NetworkSettings"] = {"Networks": networks}

        with patch("app.docker_client.docker_client_wrapper.requests.get") as mock_get:
            assert (
                wrapper.check_http_health(container, "http://localhost:8080/health")
                is SkipReason.HOST_NETWORK
            )

        mock_get.assert_not_called()

    @pytest.mark.parametrize(
        ("host_config", "networks"),
        [
            ({"NetworkMode": "host"}, {"host": {"IPAddress": ""}}),
            ({"NetworkMode": "host"}, {}),
            ({}, {"host": {"IPAddress": ""}}),
        ],
    )
    def test_tcp_health_check_cannot_run_on_host_networking(self, wrapper, host_config, networks):
        container = make_sdk_container()
        container.name = "web"
        container.attrs["HostConfig"] = host_config
        container.attrs["NetworkSettings"] = {"Networks": networks}

        with patch("app.docker_client.docker_client_wrapper.socket.socket") as mock_socket_cls:
            assert wrapper.check_tcp_health(container, port=8080) is SkipReason.HOST_NETWORK

        mock_socket_cls.assert_not_called()

    @pytest.mark.parametrize("error", DOCKER_ERRORS)
    def test_tcp_health_check_is_skipped_on_a_docker_error(self, wrapper, caplog, error):
        container = make_sdk_container()
        container.reload.side_effect = error

        assert tcp_probe(wrapper, container) == (SkipReason.DOCKER_ERROR, [])
        assert f"Health check for web could not run, Docker error: {error}" in caplog.text


class TestHttpHealth:
    """``check_http_health`` - ``requests.get`` is mocked, no real network access."""

    @pytest.mark.parametrize("error", DOCKER_ERRORS)
    @pytest.mark.parametrize("host", ["localhost", "example.com"])
    def test_http_health_check_is_skipped_on_a_docker_error(self, wrapper, host, error):
        container = make_sdk_container()
        container.reload.side_effect = error

        assert http_probe(wrapper, container, f"http://{host}/health") == (
            SkipReason.DOCKER_ERROR,
            [],
        )

    def test_http_health_check_compares_status_against_the_expected_status(self, wrapper):
        container = make_sdk_container()

        with patch("app.docker_client.docker_client_wrapper.requests.get") as mock_get:
            mock_get.return_value = MagicMock(status_code=200)
            assert wrapper.check_http_health(container, "http://localhost:3131/health") is True

            mock_get.return_value = MagicMock(status_code=503)
            assert wrapper.check_http_health(container, "http://localhost:3131/health") is False

            mock_get.return_value = MagicMock(status_code=204)
            assert (
                wrapper.check_http_health(
                    container, "http://localhost:3131/health", expected_status=204
                )
                is True
            )

        # localhost is rewritten to the container's IP before the request is made.
        mock_get.assert_called_with(
            "http://172.17.0.2:3131/health", timeout=5, allow_redirects=False
        )

    @pytest.mark.parametrize(
        ("endpoint", "expected"),
        [
            (
                "http://localhost:8080/health?redirect=http://localhost/status#localhost",
                "http://172.17.0.2:8080/health?redirect=http://localhost/status#localhost",
            ),
            ("http://127.0.0.1/x", "http://172.17.0.2/x"),
            ("http://user:pw@localhost:81/p", "http://user:pw@172.17.0.2:81/p"),
            ("http://localhost.internal:8080/", "http://localhost.internal:8080/"),
            ("http://example.com/localhost/127.0.0.1", "http://example.com/localhost/127.0.0.1"),
        ],
    )
    def test_http_health_check_rewrites_only_an_exact_loopback_host(
        self, wrapper, endpoint, expected
    ):
        container = make_sdk_container()

        with patch("app.docker_client.docker_client_wrapper.requests.get") as mock_get:
            mock_get.return_value = MagicMock(status_code=200)
            assert wrapper.check_http_health(container, endpoint) is True

        mock_get.assert_called_once_with(expected, timeout=5, allow_redirects=False)

    def test_http_health_check_compares_the_redirect_status_itself(self, wrapper):
        container = make_sdk_container()

        with patch("app.docker_client.docker_client_wrapper.requests.get") as mock_get:
            mock_get.return_value = MagicMock(status_code=302)
            assert (
                wrapper.check_http_health(
                    container, "http://localhost:3131/?next=localhost", expected_status=302
                )
                is True
            )
            assert wrapper.check_http_health(container, "http://localhost:3131/") is False

        assert mock_get.call_args_list[0].args == ("http://172.17.0.2:3131/?next=localhost",)
        assert all(c.kwargs["allow_redirects"] is False for c in mock_get.call_args_list)

    def test_http_health_check_fails_when_the_request_raises(self, wrapper):
        container = make_sdk_container()

        with patch(
            "app.docker_client.docker_client_wrapper.requests.get",
            side_effect=ConnectionError("refused"),
        ):
            assert wrapper.check_http_health(container, "http://localhost:3131/health") is False


class TestContainerNetworkHelpers:
    """``_uses_host_networking`` and ``_container_ip`` on attrs the daemon may leave out."""

    @pytest.mark.parametrize(
        "attrs", [{}, {"NetworkSettings": {}}, {"NetworkSettings": {"Networks": {}}}]
    )
    def test_container_without_network_data_is_not_host_networked_and_has_no_ip(
        self, attrs, caplog
    ):
        container = make_sdk_container()
        container.name = "web"
        container.attrs = attrs

        assert _uses_host_networking(container) is False
        with caplog.at_level(logging.WARNING):
            assert _container_ip(container) is None
        assert [r.getMessage() for r in caplog.records] == [
            "Cannot get IP address for container web"
        ]

    def test_container_ip_is_the_first_network_address(self):
        container = make_sdk_container()
        container.attrs = {
            "NetworkSettings": {
                "Networks": {"a": {"IPAddress": ""}, "b": {"IPAddress": "10.0.0.5"}}
            }
        }

        assert _container_ip(container) == "10.0.0.5"


def net(network_id: str | None, ip: str = "") -> dict[str, Any]:
    """One entry of a container's NetworkSettings.Networks."""
    return {"NetworkID": network_id, "IPAddress": ip}


@pytest.fixture
def identified(monkeypatch):
    """Autoheal identifies its own container as OWN_ID."""
    monkeypatch.setattr(f"{WRAPPER}._own_container_id", lambda: OWN_ID)


def serve_containers(sdk_client, *containers: MagicMock) -> None:
    """Make ``containers.get`` return these containers by ID, and raise NotFound otherwise."""
    by_id = {c.id: c for c in containers}

    def get(container_id):
        if container_id not in by_id:
            raise docker.errors.NotFound("no such container")
        return by_id[container_id]

    sdk_client.containers.get.side_effect = get


def networked(
    name: str, networks: dict[str, Any], container_id: str = "a" * 64, mode: str | None = None
):
    """A container on these networks, with HostConfig.NetworkMode set when given."""
    container = make_sdk_container(name=name, container_id=container_id)
    container.attrs["NetworkSettings"] = {"Networks": networks}
    if mode is not None:
        container.attrs["HostConfig"] = {"NetworkMode": mode}
    return container


def own(networks: dict[str, Any], mode: str | None = None) -> MagicMock:
    """Autoheal's own container, OWN_ID, on these networks."""
    return networked("autoheal", networks, OWN_ID, mode=mode)


# The target sorts a private network first; Autoheal shares only the second one.
TARGET_NETWORKS = {
    "aaa_priv": net("id-priv", "172.20.0.2"),
    "neta": net("id-a", "172.18.0.5"),
}


def http_probe(wrapper, container, endpoint="http://localhost:8080/health", status=200):
    """Run an http check and return (result, the URLs requested)."""
    with patch(f"{WRAPPER}.requests.get") as mock_get:
        mock_get.return_value = MagicMock(status_code=status)
        result = wrapper.check_http_health(container, endpoint)
    return result, [c.args[0] for c in mock_get.call_args_list]


def tcp_probe(wrapper, container, connect_result=0):
    """Run a tcp check on port 8080 and return (result, the addresses connected to)."""
    mock_sock = MagicMock()
    mock_sock.__enter__.return_value = mock_sock
    mock_sock.connect_ex.return_value = connect_result
    with patch(f"{WRAPPER}.socket.socket", return_value=mock_sock):
        result = wrapper.check_tcp_health(container, port=8080)
    return result, [c.args[0] for c in mock_sock.connect_ex.call_args_list]


@pytest.mark.usefixtures("identified")
class TestSharedNetworkSelection:
    """http and tcp checks probe a network Autoheal shares with the container (#489)."""

    def test_http_probes_the_shared_network_when_it_sorts_second(self, wrapper, sdk_client):
        serve_containers(sdk_client, own({"neta": net("id-a")}))
        target = networked("web", TARGET_NETWORKS)

        assert http_probe(wrapper, target) == (True, ["http://172.18.0.5:8080/health"])
        sdk_client.containers.get.assert_called_once_with(OWN_ID)

    def test_tcp_probes_the_shared_network_when_it_sorts_second(self, wrapper, sdk_client):
        serve_containers(sdk_client, own({"neta": net("id-a")}))
        target = networked("web", TARGET_NETWORKS)

        assert tcp_probe(wrapper, target) == (True, [("172.18.0.5", 8080)])

    def test_networks_are_matched_by_id_not_name(self, wrapper, sdk_client):
        autoheal = own({"neta": net("id-b"), "zzz": net("id-x")})
        serve_containers(sdk_client, autoheal)
        target = networked("web", {"neta": net("id-a", "10.0.0.2"), "y": net("id-x", "10.0.0.3")})

        assert tcp_probe(wrapper, target) == (True, [("10.0.0.3", 8080)])

    def test_first_shared_network_with_an_address_is_used_in_dockers_order(
        self, wrapper, sdk_client
    ):
        autoheal = own({"a": net("id-1"), "b": net("id-2"), "c": net("id-3")})
        serve_containers(sdk_client, autoheal)
        target = networked(
            "web",
            {
                "a": net("id-1", ""),
                "b": net("id-2", "10.0.0.2"),
                "c": net("id-3", "10.0.0.3"),
            },
        )

        assert tcp_probe(wrapper, target) == (True, [("10.0.0.2", 8080)])

    def test_default_bridge_counts_as_a_shared_network(self, wrapper, sdk_client):
        serve_containers(sdk_client, own({"bridge": net("id-br")}))
        target = networked("web", {"bridge": net("id-br", "172.17.0.4")})

        assert http_probe(wrapper, target) == (True, ["http://172.17.0.4:8080/health"])

    def test_no_shared_network_skips_both_checks_without_connecting(self, wrapper, sdk_client):
        serve_containers(sdk_client, own({"netc": net("id-c")}))
        target = networked("web", TARGET_NETWORKS)

        assert http_probe(wrapper, target) == (SkipReason.NO_SHARED_NETWORK, [])
        assert tcp_probe(wrapper, target) == (SkipReason.NO_SHARED_NETWORK, [])

    def test_target_without_host_config_uses_its_own_networks(self, wrapper, sdk_client):
        serve_containers(sdk_client, own({"neta": net("id-a")}))
        target = networked("web", TARGET_NETWORKS)
        del target.attrs["HostConfig"]

        assert tcp_probe(wrapper, target) == (True, [("172.18.0.5", 8080)])

    def test_network_mode_none_is_skipped(self, wrapper, sdk_client):
        # Even a network ID Autoheal reports for itself does not make "none" reachable.
        serve_containers(sdk_client, own({"none": net("id-none")}))
        target = networked("web", {"none": net("id-none", "")}, mode="none")

        assert tcp_probe(wrapper, target) == (SkipReason.NO_SHARED_NETWORK, [])

    def test_shared_network_without_an_address_fails_as_before(self, wrapper, sdk_client, caplog):
        serve_containers(sdk_client, own({"neta": net("id-a")}))
        target = networked("web", {"aaa_priv": net("id-priv", "172.20.0.2"), "neta": net("id-a")})

        with caplog.at_level(logging.WARNING, logger=WRAPPER):
            assert http_probe(wrapper, target) == (False, [])
        assert [r.getMessage() for r in caplog.records] == [
            "Cannot get IP address for container web"
        ]

    def test_explicit_http_host_is_requested_without_a_shared_network(self, wrapper, sdk_client):
        serve_containers(sdk_client, own({"netc": net("id-c")}))
        target = networked("web", TARGET_NETWORKS)

        assert http_probe(wrapper, target, "http://web.example:8080/health") == (
            True,
            ["http://web.example:8080/health"],
        )
        sdk_client.containers.get.assert_not_called()

    def test_explicit_http_host_needs_no_address_of_the_container(self, wrapper, sdk_client):
        # A container on another's network reports no networks of its own.
        target = networked("web", {}, mode=f"container:{OWNER_ID}")

        assert http_probe(wrapper, target, "http://web.example:8080/health") == (
            True,
            ["http://web.example:8080/health"],
        )
        sdk_client.containers.get.assert_not_called()

    def test_host_networked_target_is_skipped_before_the_endpoint_is_parsed(self, wrapper):
        # urlsplit raises ValueError for this endpoint, which would otherwise fail the check.
        target = networked("web", {"host": net("id-host")}, mode="host")

        assert http_probe(wrapper, target, "http://[::1/health") == (SkipReason.HOST_NETWORK, [])

    @pytest.mark.parametrize("status", [200, 503])
    def test_http_status_on_a_shared_network_decides_the_result(self, wrapper, sdk_client, status):
        serve_containers(sdk_client, own({"neta": net("id-a")}))
        target = networked("web", TARGET_NETWORKS)

        assert http_probe(wrapper, target, status=status) == (
            status == 200,
            ["http://172.18.0.5:8080/health"],
        )

    def test_failing_request_on_a_shared_network_fails(self, wrapper, sdk_client):
        serve_containers(sdk_client, own({"neta": net("id-a")}))
        target = networked("web", TARGET_NETWORKS)

        with patch(f"{WRAPPER}.requests.get", side_effect=ConnectionError("refused")):
            assert wrapper.check_http_health(target, "http://localhost:8080/") is False

    def test_refused_connection_on_a_shared_network_fails(self, wrapper, sdk_client):
        serve_containers(sdk_client, own({"neta": net("id-a")}))
        target = networked("web", TARGET_NETWORKS)

        assert tcp_probe(wrapper, target, connect_result=111) == (False, [("172.18.0.5", 8080)])

    def test_container_network_mode_uses_the_owners_networks(self, wrapper, sdk_client):
        autoheal = own({"neta": net("id-a")})
        owner = networked("vpn", TARGET_NETWORKS, OWNER_ID)
        serve_containers(sdk_client, autoheal, owner)
        target = networked("web", {}, mode=f"container:{OWNER_ID}")

        assert tcp_probe(wrapper, target) == (True, [("172.18.0.5", 8080)])
        assert sdk_client.containers.get.call_args_list[-1].args == (OWNER_ID,)

    def test_container_network_mode_without_a_shared_network_is_skipped(self, wrapper, sdk_client):
        autoheal = own({"netc": net("id-c")})
        serve_containers(sdk_client, autoheal, networked("vpn", TARGET_NETWORKS, OWNER_ID))
        target = networked("web", {}, mode=f"container:{OWNER_ID}")

        assert tcp_probe(wrapper, target) == (SkipReason.NO_SHARED_NETWORK, [])

    def test_container_network_mode_on_a_host_networked_owner_is_skipped(self, wrapper, sdk_client):
        owner = networked("vpn", {"host": net("id-host")}, OWNER_ID, mode="host")
        serve_containers(sdk_client, own({"neta": net("id-a")}), owner)
        target = networked("web", {}, mode=f"container:{OWNER_ID}")

        assert tcp_probe(wrapper, target) == (SkipReason.HOST_NETWORK, [])

    def test_container_network_mode_with_a_missing_owner_fails_as_before(
        self, wrapper, sdk_client, caplog
    ):
        serve_containers(sdk_client, own({"neta": net("id-a")}))
        target = networked("web", {}, mode=f"container:{OWNER_ID}")

        with caplog.at_level(logging.WARNING, logger=WRAPPER):
            assert tcp_probe(wrapper, target) == (False, [])
        assert [r.getMessage() for r in caplog.records] == [
            f"Container {OWNER_ID} not found",
            "Cannot get IP address for container web",
        ]

    @pytest.mark.parametrize("error", [api_error(500), requests.ConnectionError("daemon gone")])
    @pytest.mark.parametrize("unreadable", [OWN_ID, OWNER_ID])
    def test_docker_error_while_finding_the_address_skips_the_check(
        self, wrapper, sdk_client, unreadable, error
    ):
        """Neither lookup may fall back to an address that is wrong or missing."""
        autoheal = own({"neta": net("id-a")})

        def get(container_id):
            if container_id == unreadable:
                raise error
            return autoheal

        sdk_client.containers.get.side_effect = get
        target = networked("web", TARGET_NETWORKS, mode=f"container:{OWNER_ID}")

        assert tcp_probe(wrapper, target) == (SkipReason.DOCKER_ERROR, [])
        assert http_probe(wrapper, target) == (SkipReason.DOCKER_ERROR, [])

    def test_host_networked_target_is_still_skipped_first(self, wrapper, sdk_client):
        target = networked("web", {"host": net("id-host")}, mode="host")

        assert tcp_probe(wrapper, target) == (SkipReason.HOST_NETWORK, [])
        sdk_client.containers.get.assert_not_called()


class TestFirstAddressFallback:
    """Without Autoheal's own networks, the first network address is probed, as before #489."""

    def test_unidentified_autoheal_uses_the_first_address(self, wrapper, sdk_client):
        target = networked("web", TARGET_NETWORKS)

        assert http_probe(wrapper, target) == (True, ["http://172.20.0.2:8080/health"])
        assert tcp_probe(wrapper, target) == (True, [("172.20.0.2", 8080)])
        sdk_client.containers.get.assert_not_called()

    @pytest.mark.parametrize(
        "error",
        [
            api_error(404),
            api_error(403),
            RuntimeError("Docker client not initialized"),
        ],
    )
    @pytest.mark.usefixtures("identified")
    def test_own_container_that_cannot_be_inspected_uses_the_first_address(
        self, wrapper, sdk_client, caplog, error
    ):
        sdk_client.containers.get.side_effect = error
        target = networked("web", TARGET_NETWORKS)

        with caplog.at_level(logging.DEBUG, logger=WRAPPER):
            assert tcp_probe(wrapper, target) == (True, [("172.20.0.2", 8080)])
        assert [r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG] == [
            f"Cannot inspect Autoheal's own container ffffffffffff: {error}"
        ]

    @pytest.mark.parametrize(
        ("networks", "mode"),
        [
            ({"neta": net("id-a")}, "host"),
            ({"host": net("id-host")}, None),
            ({"neta": {"IPAddress": "172.18.0.9"}}, None),
            ({"neta": net(None), "netb": net("")}, None),
            ({}, None),
        ],
        ids=["host-mode", "host-network", "no-network-id", "empty-network-id", "no-networks"],
    )
    @pytest.mark.usefixtures("identified")
    def test_own_networks_that_are_unknown_use_the_first_address(
        self, wrapper, sdk_client, networks, mode
    ):
        serve_containers(sdk_client, own(networks, mode))
        target = networked("web", TARGET_NETWORKS)

        assert http_probe(wrapper, target) == (True, ["http://172.20.0.2:8080/health"])

    @pytest.mark.usefixtures("identified")
    def test_own_networks_are_read_on_every_check(self, wrapper, sdk_client):
        autoheal = own({"netc": net("id-c")})
        serve_containers(sdk_client, autoheal)
        target = networked("web", TARGET_NETWORKS)
        assert tcp_probe(wrapper, target) == (SkipReason.NO_SHARED_NETWORK, [])

        # ``docker network connect`` adds a network while Autoheal runs.
        autoheal.attrs["NetworkSettings"]["Networks"]["neta"] = net("id-a")

        assert tcp_probe(wrapper, target) == (True, [("172.18.0.5", 8080)])


DOCKER_HOSTNAME = (
    "612 590 259:1 /var/lib/docker/containers/{id}/hostname /etc/hostname "
    "rw,relatime - ext4 /dev/root rw,discard"
)


class TestOwnContainerId:
    """Autoheal reads its own container ID from the /etc/hostname bind mount."""

    @pytest.mark.parametrize(
        "line",
        [
            DOCKER_HOSTNAME,
            # /var/lib/docker on a filesystem of its own
            "612 590 259:1 /containers/{id}/hostname /etc/hostname rw - ext4 /dev/sdb1 rw",
            # Podman
            "701 680 0:52 /home/u/.local/share/containers/storage/overlay-containers/{id}"
            "/userdata/hostname /etc/hostname rw,nosuid - tmpfs tmpfs rw",
        ],
        ids=["docker", "docker-own-filesystem", "podman"],
    )
    def test_id_is_read_from_the_hostname_mount_source(self, line):
        lines = [
            "500 400 0:40 / / rw,relatime - overlay overlay rw",
            "611 590 259:1 /var/lib/docker/containers/{id}/hosts /etc/hosts rw - ext4 x rw",
            line,
        ]

        assert _container_id_from_mountinfo([x.format(id=OWN_ID) for x in lines]) == OWN_ID

    @pytest.mark.parametrize(
        "lines",
        [
            [],
            [""],
            ["garbage"],
            ["1 2 3 /etc/hostname"],
            # A hostname file mounted somewhere else
            [DOCKER_HOSTNAME.format(id=OWN_ID).replace(" /etc/hostname ", " /run/hostname ")],
            # Not a 64-character hexadecimal ID
            [DOCKER_HOSTNAME.format(id="f" * 63)],
            [DOCKER_HOSTNAME.format(id="g" * 64)],
            [DOCKER_HOSTNAME.format(id="F" * 64)],
            # A source that does not end in the hostname file
            [DOCKER_HOSTNAME.format(id=OWN_ID).replace("/hostname ", "/hostname.bak ", 1)],
            # The host's own /etc/hostname
            ["25 1 259:1 /etc/hostname /etc/hostname rw - ext4 /dev/root rw"],
        ],
    )
    def test_no_id_without_a_container_hostname_mount(self, lines):
        assert _container_id_from_mountinfo(lines) is None

    def test_first_hostname_mount_with_an_id_wins(self):
        lines = [
            "25 1 259:1 /etc/hostname /etc/hostname rw - ext4 /dev/root rw",
            DOCKER_HOSTNAME.format(id=OWN_ID),
            DOCKER_HOSTNAME.format(id=OWNER_ID),
        ]

        assert _container_id_from_mountinfo(lines) == OWN_ID

    @pytest.fixture
    def fresh_cache(self):
        _own_container_id.cache_clear()
        yield
        _own_container_id.cache_clear()

    @pytest.mark.usefixtures("fresh_cache")
    def test_id_is_read_once_and_logged(self, caplog):
        with (
            patch(f"{WRAPPER}.Path") as mock_path,
            caplog.at_level(logging.INFO, logger=WRAPPER),
        ):
            mock_path.return_value.read_text.return_value = DOCKER_HOSTNAME.format(id=OWN_ID)
            assert _own_container_id() == OWN_ID
            assert _own_container_id() == OWN_ID

        mock_path.assert_called_once_with("/proc/self/mountinfo")
        mock_path.return_value.read_text.assert_called_once_with(encoding="utf-8")
        assert [r.getMessage() for r in caplog.records] == [
            "Autoheal runs in container ffffffffffff; http and tcp checks prefer a network it "
            "shares with the container when Docker reports Autoheal's own networks"
        ]

    @pytest.mark.parametrize("content", [OSError("no such file"), "500 400 0:40 / / rw - x x rw"])
    @pytest.mark.usefixtures("fresh_cache")
    def test_unidentified_container_is_logged(self, caplog, content):
        with (
            patch(f"{WRAPPER}.Path") as mock_path,
            caplog.at_level(logging.INFO, logger=WRAPPER),
        ):
            mock_path.return_value.read_text.side_effect = [content]
            assert _own_container_id() is None

        assert [r.getMessage() for r in caplog.records] == [
            "Autoheal could not identify its own container; http and tcp checks use the "
            "container's first network address"
        ]


class TestEvents:
    """Docker event stream."""

    def test_events_stream_is_returned(self, wrapper, sdk_client):
        sdk_client.events.return_value = iter([{"status": "start"}])

        stream = wrapper.get_events(decode=True, filters={"type": "container"})

        assert list(stream) == [{"status": "start"}]
        sdk_client.events.assert_called_once_with(
            decode=True, filters={"type": "container"}, since=None
        )

    def test_events_passes_since_to_the_sdk(self, wrapper, sdk_client):
        wrapper.get_events(since=1700000000)

        sdk_client.events.assert_called_once_with(decode=True, filters=None, since=1700000000)

    def test_events_returns_none_on_failure(self, wrapper, sdk_client):
        sdk_client.events.side_effect = docker.errors.APIError("boom")

        assert wrapper.get_events() is None
