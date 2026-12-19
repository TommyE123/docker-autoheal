"""
Unit tests for the Uptime-Kuma integration endpoints in
``app/api/routes/uptime_kuma.py``.

Endpoint functions are called directly (matching ``test_events_api.py``)
rather than through an HTTP client - ``config_manager`` is isolated per test
(see ``conftest.py``), and ``FakeUptimeKumaClient`` stands in for the real
Uptime-Kuma client so no outbound HTTP request is ever attempted.
"""

from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import docker.errors
import pytest
from fastapi import HTTPException

from app.api.errors import get_docker_client
from app.api.routes.uptime_kuma import (
    create_uptime_kuma_mapping,
    delete_uptime_kuma_mapping,
    disable_uptime_kuma_integration,
    enable_uptime_kuma_integration,
    get_uptime_kuma_mappings,
    get_uptime_kuma_monitors,
)
from app.api.routes.uptime_kuma import (
    test_uptime_kuma_connection as api_test_uptime_kuma_connection,
)
from app.config.config_manager import UptimeKumaMapping, config_manager
from app.docker_client.docker_client_wrapper import DockerClientWrapper
from app.tests.unit.conftest import FakeDockerClient, FakeUptimeKumaClient, make_container


@pytest.fixture
def wired_api(monkeypatch, docker_client, engine):
    """Point the API module's shared state at the fake Docker client/engine."""
    monkeypatch.setattr("app.api.state.docker_client", docker_client)
    monkeypatch.setattr("app.api.state.monitoring_engine", engine)
    return docker_client, engine


class WrapperLikeDockerClient(FakeDockerClient):
    """Fails a listing like the real wrapper: ``[]`` unless ``raise_errors=True`` (#490)."""

    def list_containers(self, all_containers=False, *, raise_errors=False):
        if self.list_containers_error is not None and not raise_errors:
            return []
        return super().list_containers(all_containers, raise_errors=raise_errors)


@pytest.fixture
def wrapper_like_api(monkeypatch, engine):
    docker_client = WrapperLikeDockerClient()
    monkeypatch.setattr("app.api.state.docker_client", docker_client)
    monkeypatch.setattr("app.api.state.monitoring_engine", engine)
    return docker_client


@pytest.mark.asyncio
class TestUptimeKumaConnection:
    async def test_successful_connection_reports_monitor_count(self, monkeypatch):
        fake_client = FakeUptimeKumaClient(connect_result=True, monitors=[{"id": 1}, {"id": 2}])
        monkeypatch.setattr(
            "app.uptime_kuma.uptime_kuma_client.UptimeKumaClient",
            lambda *a, **k: fake_client,
        )

        result = await api_test_uptime_kuma_connection(
            {"server_url": "http://kuma.example", "api_token": "token"}
        )

        assert result["success"] is True
        assert result["monitor_count"] == 2
        assert fake_client.close_calls == 1

    async def test_connection_test_strips_surrounding_whitespace(self, monkeypatch):
        captured = []

        def build_client(*args):
            captured.append(args)
            return FakeUptimeKumaClient(connect_result=True)

        monkeypatch.setattr("app.uptime_kuma.uptime_kuma_client.UptimeKumaClient", build_client)

        await api_test_uptime_kuma_connection(
            {"server_url": " http://kuma.example\n", "api_token": "\ttoken ", "username": " user "}
        )

        assert captured == [("http://kuma.example", "token", "user")]

    async def test_failed_monitor_fetch_reports_failure(self, monkeypatch):
        fake_client = FakeUptimeKumaClient(connect_result=True, get_all_monitors_fails=True)
        monkeypatch.setattr(
            "app.uptime_kuma.uptime_kuma_client.UptimeKumaClient",
            lambda *a, **k: fake_client,
        )

        result = await api_test_uptime_kuma_connection(
            {"server_url": "http://kuma.example", "api_token": "token"}
        )

        assert result == {
            "success": False,
            "message": "Unable to fetch monitors from Uptime-Kuma",
        }

    async def test_empty_monitor_list_reports_success(self, monkeypatch):
        fake_client = FakeUptimeKumaClient(connect_result=True, monitors=[])
        monkeypatch.setattr(
            "app.uptime_kuma.uptime_kuma_client.UptimeKumaClient",
            lambda *a, **k: fake_client,
        )

        result = await api_test_uptime_kuma_connection(
            {"server_url": "http://kuma.example", "api_token": "token"}
        )

        assert result == {
            "success": True,
            "message": "Connection successful",
            "monitor_count": 0,
        }

    async def test_failed_connection_reports_failure_without_raising(self, monkeypatch):
        fake_client = FakeUptimeKumaClient(connect_result=False)
        monkeypatch.setattr(
            "app.uptime_kuma.uptime_kuma_client.UptimeKumaClient",
            lambda *a, **k: fake_client,
        )

        result = await api_test_uptime_kuma_connection({"server_url": "http://kuma.example"})

        assert result["success"] is False

    async def test_client_error_reports_connection_error(self, monkeypatch):
        monkeypatch.setattr(
            "app.uptime_kuma.uptime_kuma_client.UptimeKumaClient",
            MagicMock(side_effect=RuntimeError("connection exploded http://kuma.example token")),
        )

        result = await api_test_uptime_kuma_connection({"server_url": "http://kuma.example"})

        # The exception type only: its text can carry the server URL or token.
        assert result == {"success": False, "message": "Connection error: RuntimeError"}


def _store_kuma_credentials(server_url: str = "http://kuma.example") -> None:
    config = config_manager.get_config()
    config.uptime_kuma.server_url = server_url
    config.uptime_kuma.api_token = "stored-token"
    config_manager.update_config(config)


def _record_clients(monkeypatch) -> list:
    captured = []

    def build_client(*args):
        captured.append(args)
        return FakeUptimeKumaClient(connect_result=True)

    monkeypatch.setattr("app.uptime_kuma.uptime_kuma_client.UptimeKumaClient", build_client)
    return captured


@pytest.mark.asyncio
class TestUptimeKumaMaskedToken:
    """The UI sends the masked token back; it only resolves for the stored server URL."""

    @pytest.mark.parametrize(
        ("stored_url", "sent_url"),
        [
            ("http://kuma.example", "http://kuma.example"),
            ("http://kuma.example", " http://kuma.example\n"),
        ],
        ids=["same-url", "same-url-with-whitespace"],
    )
    async def test_connection_test_uses_the_stored_token(self, monkeypatch, stored_url, sent_url):
        _store_kuma_credentials(stored_url)
        captured = _record_clients(monkeypatch)

        result = await api_test_uptime_kuma_connection(
            {"server_url": sent_url, "api_token": "********", "username": "user"}
        )

        assert result["success"] is True
        assert captured == [("http://kuma.example", "stored-token", "user")]

    async def test_connection_test_rejects_the_masked_token_for_a_non_string_url(self, monkeypatch):
        _store_kuma_credentials()
        captured = _record_clients(monkeypatch)

        with pytest.raises(HTTPException) as exc_info:
            await api_test_uptime_kuma_connection({"server_url": 123, "api_token": "********"})

        assert exc_info.value.status_code == 422
        assert captured == []

    async def test_connection_test_rejects_the_masked_token_for_another_url(self, monkeypatch):
        _store_kuma_credentials()
        captured = _record_clients(monkeypatch)

        with pytest.raises(HTTPException) as exc_info:
            await api_test_uptime_kuma_connection(
                {"server_url": "http://attacker.example", "api_token": "********"}
            )

        assert exc_info.value.status_code == 422
        assert exc_info.value.detail.startswith("uptime_kuma.api_token: ")
        assert captured == []

    async def test_enable_saves_the_stored_token_not_the_placeholder(self, wired_api, monkeypatch):
        _store_kuma_credentials()
        captured = _record_clients(monkeypatch)

        await enable_uptime_kuma_integration(
            get_docker_client(),
            {"server_url": "http://kuma.example ", "api_token": " ********"},
        )

        saved = config_manager.get_config().uptime_kuma
        assert (saved.enabled, saved.api_token) == (True, "stored-token")
        assert captured == [("http://kuma.example", "stored-token", "")]

    async def test_enable_rejects_the_masked_token_for_another_url(self, wired_api, monkeypatch):
        _store_kuma_credentials()
        captured = _record_clients(monkeypatch)
        before = config_manager.get_config().uptime_kuma

        with pytest.raises(HTTPException) as exc_info:
            await enable_uptime_kuma_integration(
                get_docker_client(),
                {"server_url": "http://attacker.example", "api_token": "********"},
            )

        assert exc_info.value.status_code == 422
        assert exc_info.value.detail.startswith("uptime_kuma.api_token: ")
        assert captured == []
        assert config_manager.get_config().uptime_kuma == before

    async def test_enable_does_not_undo_a_token_rotated_while_fetching(
        self, wired_api, monkeypatch, update_config
    ):
        _store_kuma_credentials()

        class RotatingClient(FakeUptimeKumaClient):
            async def get_all_monitors(self):
                update_config(lambda c: setattr(c.uptime_kuma, "api_token", "rotated-token"))
                return await super().get_all_monitors()

        monkeypatch.setattr(
            "app.uptime_kuma.uptime_kuma_client.UptimeKumaClient",
            lambda *a, **k: RotatingClient(connect_result=True),
        )

        with pytest.raises(HTTPException) as exc_info:
            await enable_uptime_kuma_integration(
                get_docker_client(), {"server_url": "http://kuma.example", "api_token": "********"}
            )

        assert exc_info.value.status_code == 409
        assert config_manager.get_config().uptime_kuma.api_token == "rotated-token"

    async def test_enable_does_not_restore_a_token_cleared_while_fetching(
        self, wired_api, monkeypatch, update_config
    ):
        _store_kuma_credentials()

        class ClearingClient(FakeUptimeKumaClient):
            async def get_all_monitors(self):
                update_config(lambda c: setattr(c.uptime_kuma, "api_token", ""))
                return await super().get_all_monitors()

        monkeypatch.setattr(
            "app.uptime_kuma.uptime_kuma_client.UptimeKumaClient",
            lambda *a, **k: ClearingClient(connect_result=True),
        )

        with pytest.raises(HTTPException) as exc_info:
            await enable_uptime_kuma_integration(
                get_docker_client(), {"server_url": "http://kuma.example", "api_token": "********"}
            )

        assert exc_info.value.status_code == 422
        assert config_manager.get_config().uptime_kuma.api_token == ""

    async def test_enable_saves_a_new_token_for_a_new_url(self, wired_api, monkeypatch):
        _store_kuma_credentials()
        captured = _record_clients(monkeypatch)

        await enable_uptime_kuma_integration(
            get_docker_client(), {"server_url": "http://new.example", "api_token": "new-token"}
        )

        saved = config_manager.get_config().uptime_kuma
        assert (saved.server_url, saved.api_token) == ("http://new.example", "new-token")
        assert captured == [("http://new.example", "new-token", "")]


@pytest.mark.asyncio
class TestUptimeKumaIntegration:
    async def test_enable_auto_maps_containers_by_matching_name(self, wired_api, monkeypatch):
        docker_client, _engine = wired_api
        container, info = make_container(name="web", container_id="a" * 64)
        docker_client.add_container(container, info)
        fake_client = FakeUptimeKumaClient(
            monitors=[{"friendly_name": "web"}, {"friendly_name": "unrelated"}]
        )
        monkeypatch.setattr(
            "app.uptime_kuma.uptime_kuma_client.UptimeKumaClient",
            lambda *a, **k: fake_client,
        )

        result = await enable_uptime_kuma_integration(
            get_docker_client(), {"server_url": "http://kuma.example", "api_token": "token"}
        )

        assert result["success"] is True
        assert len(result["auto_mappings"]) == 1
        assert result["auto_mappings"][0]["monitor_friendly_name"] == "web"
        assert config_manager.get_config().uptime_kuma.enabled is True

    @pytest.mark.parametrize(
        "integration_config",
        [
            {},
            {"server_url": "http://kuma.example"},
            {"api_token": "token"},
            {"server_url": "", "api_token": "token"},
            {"server_url": "http://kuma.example", "api_token": "   "},
            {"server_url": None, "api_token": "token"},
            {"server_url": "http://kuma.example", "api_token": 123},
        ],
        ids=[
            "empty",
            "missing-token",
            "missing-url",
            "blank-url",
            "whitespace-token",
            "null-url",
            "non-string-token",
        ],
    )
    async def test_enable_without_valid_connection_fields_returns_400_and_stays_disabled(
        self, wired_api, integration_config
    ):
        with pytest.raises(HTTPException) as exc_info:
            await enable_uptime_kuma_integration(get_docker_client(), integration_config)

        assert exc_info.value.status_code == 400
        assert config_manager.get_config().uptime_kuma.enabled is False

    @pytest.mark.parametrize(
        ("field", "value"),
        [("auto_restart_on_down", "abc"), ("username", None), ("username", 5)],
        ids=["auto-restart-not-bool", "username-null", "username-not-string"],
    )
    async def test_enable_with_invalid_field_returns_422_before_contacting_kuma(
        self, wired_api, monkeypatch, field, value
    ):
        def build_client(*_args):
            raise AssertionError("Uptime-Kuma must not be contacted for an invalid body")

        monkeypatch.setattr("app.uptime_kuma.uptime_kuma_client.UptimeKumaClient", build_client)
        before = config_manager.get_config().uptime_kuma.model_dump()

        with pytest.raises(HTTPException) as exc_info:
            await enable_uptime_kuma_integration(
                get_docker_client(),
                {"server_url": "http://kuma.example", "api_token": "token", field: value},
            )

        assert exc_info.value.status_code == 422
        assert field in exc_info.value.detail
        assert config_manager.get_config().uptime_kuma.model_dump() == before

    async def test_enable_strips_surrounding_whitespace_before_saving(self, wired_api, monkeypatch):
        captured = []

        def build_client(*args):
            captured.append(args)
            return FakeUptimeKumaClient()

        monkeypatch.setattr("app.uptime_kuma.uptime_kuma_client.UptimeKumaClient", build_client)

        await enable_uptime_kuma_integration(
            get_docker_client(),
            {"server_url": " http://kuma.example ", "api_token": "token\n", "username": " user "},
        )

        saved = config_manager.get_config().uptime_kuma
        assert saved.server_url == "http://kuma.example"
        assert saved.api_token == "token"
        assert saved.username == "user"
        assert captured == [("http://kuma.example", "token", "user")]

    async def test_enable_auto_maps_compose_containers_by_service_name(
        self, wired_api, monkeypatch
    ):
        docker_client, _engine = wired_api
        container, info = make_container(
            name="vpn-apps-trawl-1",
            container_id="b" * 64,
            labels={
                "autoheal": "true",
                "com.docker.compose.project": "vpn-apps",
                "com.docker.compose.service": "trawl",
            },
        )
        docker_client.add_container(container, info)
        assert info["stable_id"] == "vpn-apps_trawl"
        fake_client = FakeUptimeKumaClient(monitors=[{"friendly_name": "Trawl"}])
        monkeypatch.setattr(
            "app.uptime_kuma.uptime_kuma_client.UptimeKumaClient",
            lambda *a, **k: fake_client,
        )

        result = await enable_uptime_kuma_integration(
            get_docker_client(), {"server_url": "http://kuma.example", "api_token": "token"}
        )

        assert result["success"] is True
        assert result["auto_mappings"] == [
            {
                "container_id": "vpn-apps_trawl",
                "monitor_friendly_name": "Trawl",
                "auto_mapped": True,
            }
        ]
        persisted = config_manager.get_config().uptime_kuma_mappings
        assert len(persisted) == 1
        assert persisted[0].container_id == "vpn-apps_trawl"
        assert persisted[0].monitor_friendly_name == "Trawl"
        assert persisted[0].auto_mapped is True

    async def test_enable_preserves_manual_mappings_and_refreshes_auto_mappings(
        self, wired_api, monkeypatch
    ):
        docker_client, _engine = wired_api
        for name, cid in (("web", "a"), ("db", "b"), ("newsvc", "c")):
            container, info = make_container(name=name, container_id=cid * 64)
            docker_client.add_container(container, info)
        config = config_manager.get_config()
        config.uptime_kuma_mappings = [
            UptimeKumaMapping(
                container_id="web",
                monitor_friendly_name="Manual Web",
                auto_mapped=False,
            ),
            UptimeKumaMapping(
                container_id="db", monitor_friendly_name="Stale DB", auto_mapped=True
            ),
            UptimeKumaMapping(
                container_id="old_service",
                monitor_friendly_name="Old Service",
                auto_mapped=True,
            ),
        ]
        config_manager.update_config(config)
        fake_client = FakeUptimeKumaClient(
            monitors=[
                {"friendly_name": "web"},
                {"friendly_name": "db"},
                {"friendly_name": "newsvc"},
            ]
        )
        monkeypatch.setattr(
            "app.uptime_kuma.uptime_kuma_client.UptimeKumaClient",
            lambda *a, **k: fake_client,
        )

        result = await enable_uptime_kuma_integration(
            get_docker_client(), {"server_url": "http://kuma.example", "api_token": "token"}
        )

        persisted = {
            m.container_id: (m.monitor_friendly_name, m.auto_mapped)
            for m in config_manager.get_config().uptime_kuma_mappings
        }
        assert persisted == {
            "web": ("Manual Web", False),  # manual preserved, beats auto match
            "db": ("db", True),  # stale auto replaced by fresh auto
            "newsvc": ("newsvc", True),  # new container auto-mapped
        }
        assert len(config_manager.get_config().uptime_kuma_mappings) == 3
        assert {m["container_id"] for m in result["auto_mappings"]} == {"db", "newsvc"}

    async def test_enable_keeps_changes_made_while_fetching_monitors(
        self, wired_api, monkeypatch, update_config
    ):
        """A manual mapping and another setting changed while the monitors are being
        fetched survive the enable, and the manual mapping still wins (#436)."""
        docker_client, _engine = wired_api
        for name, cid in (("web", "a"), ("db", "b")):
            container, info = make_container(name=name, container_id=cid * 64)
            docker_client.add_container(container, info)

        class ConcurrentChangeClient(FakeUptimeKumaClient):
            async def get_all_monitors(self):
                update_config(
                    lambda c: (
                        c.uptime_kuma_mappings.append(
                            UptimeKumaMapping(
                                container_id="web",
                                monitor_friendly_name="Manual Web",
                                auto_mapped=False,
                            )
                        ),
                        setattr(c.monitor, "interval_seconds", 45),
                    )
                )
                return await super().get_all_monitors()

        fake_client = ConcurrentChangeClient(
            monitors=[{"friendly_name": "web"}, {"friendly_name": "db"}]
        )
        monkeypatch.setattr(
            "app.uptime_kuma.uptime_kuma_client.UptimeKumaClient",
            lambda *a, **k: fake_client,
        )

        result = await enable_uptime_kuma_integration(
            get_docker_client(), {"server_url": "http://kuma.example", "api_token": "token"}
        )

        config = config_manager.get_config()
        assert config.monitor.interval_seconds == 45
        assert config.uptime_kuma.enabled is True
        assert config.uptime_kuma.server_url == "http://kuma.example"
        assert {
            m.container_id: (m.monitor_friendly_name, m.auto_mapped)
            for m in config.uptime_kuma_mappings
        } == {"web": ("Manual Web", False), "db": ("db", True)}
        assert [m["container_id"] for m in result["auto_mappings"]] == ["db"]

    async def test_enable_with_failed_monitor_fetch_changes_nothing(self, wired_api, monkeypatch):
        docker_client, _engine = wired_api
        container, info = make_container(name="web", container_id="a" * 64)
        docker_client.add_container(container, info)
        config = config_manager.get_config()
        config.uptime_kuma.enabled = False
        config.uptime_kuma.server_url = "http://old.example"
        config.uptime_kuma_mappings = [
            UptimeKumaMapping(container_id="a" * 64, monitor_friendly_name="web", auto_mapped=True)
        ]
        config_manager.update_config(config)
        fake_client = FakeUptimeKumaClient(get_all_monitors_fails=True)
        monkeypatch.setattr(
            "app.uptime_kuma.uptime_kuma_client.UptimeKumaClient",
            lambda *a, **k: fake_client,
        )

        with pytest.raises(HTTPException) as exc_info:
            await enable_uptime_kuma_integration(
                get_docker_client(), {"server_url": "http://kuma.example", "api_token": "token"}
            )

        assert exc_info.value.status_code == 502
        after = config_manager.get_config()
        assert after.uptime_kuma.enabled is False
        assert after.uptime_kuma.server_url == "http://old.example"
        assert [(m.container_id, m.auto_mapped) for m in after.uptime_kuma_mappings] == [
            ("a" * 64, True)
        ]

    async def test_enable_with_genuinely_empty_monitor_list_succeeds(self, wired_api, monkeypatch):
        fake_client = FakeUptimeKumaClient(monitors=[])
        monkeypatch.setattr(
            "app.uptime_kuma.uptime_kuma_client.UptimeKumaClient",
            lambda *a, **k: fake_client,
        )

        result = await enable_uptime_kuma_integration(
            get_docker_client(), {"server_url": "http://kuma.example", "api_token": "token"}
        )

        assert result["success"] is True
        assert result["monitors"] == []
        assert result["auto_mappings"] == []

    async def test_get_monitors_when_integration_disabled_returns_400(self):
        with pytest.raises(HTTPException) as exc_info:
            await get_uptime_kuma_monitors()

        assert exc_info.value.status_code == 400

    async def test_get_monitors_client_error_propagates(self, monkeypatch):
        config = config_manager.get_config()
        config.uptime_kuma.enabled = True
        config_manager.update_config(config)
        fake_client = FakeUptimeKumaClient(
            get_all_monitors_error=RuntimeError("server unavailable")
        )
        monkeypatch.setattr(
            "app.uptime_kuma.uptime_kuma_client.UptimeKumaClient",
            lambda *a, **k: fake_client,
        )

        with pytest.raises(RuntimeError, match="server unavailable"):
            await get_uptime_kuma_monitors()

        assert fake_client.close_calls == 1

    async def test_get_monitors_returns_502_when_fetch_fails(self, monkeypatch):
        config = config_manager.get_config()
        config.uptime_kuma.enabled = True
        config_manager.update_config(config)
        fake_client = FakeUptimeKumaClient(get_all_monitors_fails=True)
        monkeypatch.setattr(
            "app.uptime_kuma.uptime_kuma_client.UptimeKumaClient",
            lambda *a, **k: fake_client,
        )

        with pytest.raises(HTTPException) as exc_info:
            await get_uptime_kuma_monitors()

        assert exc_info.value.status_code == 502
        assert exc_info.value.detail == "Unable to fetch monitors from Uptime-Kuma"

    async def test_get_monitors_with_genuinely_empty_monitor_list_succeeds(self, monkeypatch):
        config = config_manager.get_config()
        config.uptime_kuma.enabled = True
        config_manager.update_config(config)
        fake_client = FakeUptimeKumaClient(monitors=[])
        monkeypatch.setattr(
            "app.uptime_kuma.uptime_kuma_client.UptimeKumaClient",
            lambda *a, **k: fake_client,
        )

        result = await get_uptime_kuma_monitors()

        assert result == {"monitors": []}

    async def test_get_monitors_returns_fetched_monitors(self, monkeypatch):
        config = config_manager.get_config()
        config.uptime_kuma.enabled = True
        config_manager.update_config(config)
        monitors = [{"friendly_name": "web"}]
        fake_client = FakeUptimeKumaClient(monitors=monitors)
        monkeypatch.setattr(
            "app.uptime_kuma.uptime_kuma_client.UptimeKumaClient",
            lambda *a, **k: fake_client,
        )

        result = await get_uptime_kuma_monitors()

        assert result == {"monitors": monitors}

    async def test_enable_client_error_propagates(self, wired_api, monkeypatch):
        fake_client = FakeUptimeKumaClient(
            get_all_monitors_error=RuntimeError("server unavailable")
        )
        monkeypatch.setattr(
            "app.uptime_kuma.uptime_kuma_client.UptimeKumaClient",
            lambda *a, **k: fake_client,
        )

        with pytest.raises(RuntimeError, match="server unavailable"):
            await enable_uptime_kuma_integration(
                get_docker_client(), {"server_url": "http://kuma.example", "api_token": "token"}
            )

        assert fake_client.close_calls == 1

    async def test_enable_restarts_initialized_monitor(self, wired_api, monkeypatch):
        _docker_client, engine = wired_api
        engine.uptime_kuma_monitor = MagicMock()
        engine.uptime_kuma_monitor.stop = AsyncMock()
        engine.uptime_kuma_monitor.start = AsyncMock()
        fake_client = FakeUptimeKumaClient()
        monkeypatch.setattr(
            "app.uptime_kuma.uptime_kuma_client.UptimeKumaClient",
            lambda *a, **k: fake_client,
        )

        result = await enable_uptime_kuma_integration(
            get_docker_client(), {"server_url": "http://kuma.example", "api_token": "token"}
        )

        assert result["success"] is True
        engine.uptime_kuma_monitor.stop.assert_awaited_once_with()
        engine.uptime_kuma_monitor.start.assert_awaited_once_with()

    async def test_create_and_list_and_delete_mapping(self, wired_api):
        docker_client, _engine = wired_api
        container, info = make_container(name="web", container_id="a" * 64)
        docker_client.add_container(container, info)

        created = await create_uptime_kuma_mapping(
            get_docker_client(), {"container_id": "a" * 64, "monitor_friendly_name": "web"}
        )
        assert created["success"] is True

        listed = await get_uptime_kuma_mappings()
        assert [m["container_id"] for m in listed["mappings"]] == ["web"]

        deleted = await delete_uptime_kuma_mapping("web")
        assert deleted["success"] is True
        assert (await get_uptime_kuma_mappings())["mappings"] == []

    async def test_delete_mapping_log_line_cannot_be_forged(self, caplog):
        with caplog.at_level("INFO", logger="app.api.routes.uptime_kuma"):
            await delete_uptime_kuma_mapping("web\nFORGED log line")

        message = next(
            r.getMessage()
            for r in caplog.records
            if "Deleted Uptime-Kuma mapping" in r.getMessage()
        )
        assert "\n" not in message
        assert "web\\nFORGED log line" in message

    async def test_create_mapping_log_line_cannot_be_forged(self, wired_api, caplog):
        docker_client, _engine = wired_api
        container, info = make_container(name="web", container_id="a" * 64)
        docker_client.add_container(container, info)

        with caplog.at_level("INFO", logger="app.api.routes.uptime_kuma"):
            await create_uptime_kuma_mapping(
                get_docker_client(),
                {"container_id": "a" * 64, "monitor_friendly_name": "web\nFORGED log line"},
            )

        message = next(
            r.getMessage()
            for r in caplog.records
            if "Created Uptime-Kuma mapping" in r.getMessage()
        )
        assert "\n" not in message
        assert "web\\nFORGED log line" in message

    @pytest.mark.parametrize(
        "body",
        [
            {},
            {"container_id": "web"},
            {"monitor_friendly_name": "Monitor"},
            {"container_id": "", "monitor_friendly_name": "Monitor"},
            {"container_id": "web", "monitor_friendly_name": "   "},
            {"container_id": 7, "monitor_friendly_name": "Monitor"},
            {"container_id": "web", "monitor_friendly_name": None},
        ],
        ids=[
            "empty",
            "missing-monitor",
            "missing-container",
            "blank-container",
            "blank-monitor",
            "non-string-container",
            "null-monitor",
        ],
    )
    async def test_create_mapping_without_valid_fields_returns_400(self, wired_api, body):
        with pytest.raises(HTTPException) as exc_info:
            await create_uptime_kuma_mapping(get_docker_client(), body)

        assert exc_info.value.status_code == 400
        assert (await get_uptime_kuma_mappings())["mappings"] == []

    async def test_create_mapping_for_unknown_container_returns_404(self, wired_api):
        with pytest.raises(HTTPException) as exc_info:
            await create_uptime_kuma_mapping(
                get_docker_client(),
                {
                    "container_id": "missing",
                    "monitor_friendly_name": "Monitor",
                },
            )

        assert exc_info.value.status_code == 404
        assert exc_info.value.detail == "Container not found"

    async def test_create_mapping_without_stable_id_returns_500(self, wired_api):
        docker_client, _engine = wired_api
        container, info = make_container(name="web", container_id="a" * 64)
        del info["stable_id"]
        docker_client.add_container(container, info)

        with pytest.raises(HTTPException) as exc_info:
            await create_uptime_kuma_mapping(
                get_docker_client(), {"container_id": "a" * 64, "monitor_friendly_name": "Monitor"}
            )

        assert exc_info.value.status_code == 500
        assert config_manager.get_config().uptime_kuma_mappings == []

    async def test_create_mapping_twice_does_not_duplicate(self, wired_api):
        docker_client, _engine = wired_api
        container, info = make_container(name="web", container_id="a" * 64)
        docker_client.add_container(container, info)
        body = {"container_id": "a" * 64, "monitor_friendly_name": "web"}

        await create_uptime_kuma_mapping(get_docker_client(), body)
        await create_uptime_kuma_mapping(get_docker_client(), body)

        mappings = config_manager.get_config().uptime_kuma_mappings
        assert [(m.container_id, m.monitor_friendly_name) for m in mappings] == [("web", "web")]

    async def test_create_mapping_replaces_existing_mapping_for_container(self, wired_api):
        docker_client, _engine = wired_api
        container, info = make_container(name="web", container_id="a" * 64)
        docker_client.add_container(container, info)
        with config_manager.mutate() as config:
            config.uptime_kuma_mappings = [
                UptimeKumaMapping(
                    container_id="web", monitor_friendly_name="old", auto_mapped=True
                ),
                UptimeKumaMapping(container_id="db", monitor_friendly_name="db-mon"),
            ]

        created = await create_uptime_kuma_mapping(
            get_docker_client(), {"container_id": "a" * 64, "monitor_friendly_name": "new"}
        )

        assert created["mapping"]["monitor_friendly_name"] == "new"
        assert created["mapping"]["auto_mapped"] is False
        mappings = config_manager.get_config().uptime_kuma_mappings
        assert {(m.container_id, m.monitor_friendly_name, m.auto_mapped) for m in mappings} == {
            ("db", "db-mon", False),
            ("web", "new", False),
        }
        assert len(mappings) == 2

    async def test_create_mapping_with_no_container_info_returns_500(self, wired_api, monkeypatch):
        docker_client, _engine = wired_api
        container, info = make_container(name="web", container_id="a" * 64)
        docker_client.add_container(container, info)
        monkeypatch.setattr(docker_client, "get_container_info", lambda _container: None)

        with pytest.raises(HTTPException) as exc_info:
            await create_uptime_kuma_mapping(
                get_docker_client(), {"container_id": "a" * 64, "monitor_friendly_name": "Monitor"}
            )

        assert exc_info.value.status_code == 500
        assert config_manager.get_config().uptime_kuma_mappings == []

    async def test_delete_mapping_persistence_error_propagates(self, monkeypatch):
        monkeypatch.setattr(
            config_manager,
            "update_config",
            MagicMock(side_effect=RuntimeError("disk error")),
        )

        with pytest.raises(RuntimeError, match="disk error"):
            await delete_uptime_kuma_mapping("web")

    async def test_disable_turns_off_integration_flag(self):
        config = config_manager.get_config()
        config.uptime_kuma.enabled = True
        config_manager.update_config(config)

        result = await disable_uptime_kuma_integration()

        assert result["success"] is True
        assert config_manager.get_config().uptime_kuma.enabled is False

    async def test_disable_stops_initialized_monitor(self, wired_api):
        _docker_client, engine = wired_api
        config = config_manager.get_config()
        config.uptime_kuma.enabled = True
        config_manager.update_config(config)
        engine.uptime_kuma_monitor = MagicMock()
        engine.uptime_kuma_monitor.stop = AsyncMock()

        await disable_uptime_kuma_integration()

        engine.uptime_kuma_monitor.stop.assert_awaited_once_with()

    async def test_disable_persistence_error_propagates(self, monkeypatch):
        monkeypatch.setattr(
            config_manager,
            "update_config",
            MagicMock(side_effect=RuntimeError("disk error")),
        )

        with pytest.raises(RuntimeError, match="disk error"):
            await disable_uptime_kuma_integration()


ENABLE_BODY = {"server_url": "http://kuma.example", "api_token": "token"}


def _seed_mappings():
    config = config_manager.get_config()
    config.uptime_kuma_mappings = [
        UptimeKumaMapping(container_id="web", monitor_friendly_name="web", auto_mapped=True),
        UptimeKumaMapping(container_id="db", monitor_friendly_name="Manual DB", auto_mapped=False),
    ]
    config_manager.update_config(config)
    return list(config.uptime_kuma_mappings)


@pytest.fixture
def kuma_monitors(monkeypatch):
    monkeypatch.setattr(
        "app.uptime_kuma.uptime_kuma_client.UptimeKumaClient",
        lambda *a, **k: FakeUptimeKumaClient(
            monitors=[{"friendly_name": "web"}, {"friendly_name": "db"}]
        ),
    )


@pytest.mark.asyncio
class TestUptimeKumaEnableDockerFailures:
    """Enabling never drops an automatic mapping because of a Docker problem (#490)."""

    async def test_failed_listing_is_a_503_and_changes_nothing(
        self, wrapper_like_api, kuma_monitors, caplog
    ):
        container, info = make_container(name="web", container_id="a" * 64)
        wrapper_like_api.add_container(container, info)
        error = ConnectionError("daemon gone")
        wrapper_like_api.list_containers_error = error
        before = _seed_mappings()
        before_config = config_manager.get_config().model_dump()

        with pytest.raises(HTTPException) as caught:
            await enable_uptime_kuma_integration(get_docker_client(), dict(ENABLE_BODY))

        assert caught.value.status_code == 503
        assert caught.value.detail == (
            "Unable to list Docker containers to map them; try again once Docker responds"
        )
        assert caught.value.__cause__ is error
        assert (
            "Could not list Docker containers to auto-map Uptime-Kuma monitors: daemon gone"
            in caplog.messages
        )
        assert config_manager.get_config().uptime_kuma_mappings == before
        assert config_manager.get_config().model_dump() == before_config
        assert config_manager.get_config().uptime_kuma.enabled is False

    async def test_failed_inspection_is_a_503_and_keeps_the_mapping(
        self, wrapper_like_api, kuma_monitors, monkeypatch
    ):
        container, info = make_container(name="web", container_id="a" * 64)
        wrapper_like_api.add_container(container, info)
        monkeypatch.setattr(wrapper_like_api, "get_container_info", lambda _container: {})
        before = _seed_mappings()

        with pytest.raises(HTTPException) as caught:
            await enable_uptime_kuma_integration(get_docker_client(), dict(ENABLE_BODY))

        assert caught.value.status_code == 503
        assert caught.value.detail == (
            "Unable to inspect container 'web' to map it; try again once Docker responds"
        )
        assert config_manager.get_config().uptime_kuma_mappings == before
        assert config_manager.get_config().uptime_kuma.enabled is False

    async def test_inspection_without_a_stable_id_is_a_503_and_keeps_the_mapping(
        self, wrapper_like_api, kuma_monitors, monkeypatch
    ):
        container, info = make_container(name="web", container_id="a" * 64)
        wrapper_like_api.add_container(container, info)
        monkeypatch.setattr(
            wrapper_like_api, "get_container_info", lambda _container: {**info, "stable_id": ""}
        )
        before = _seed_mappings()

        with pytest.raises(HTTPException) as caught:
            await enable_uptime_kuma_integration(get_docker_client(), dict(ENABLE_BODY))

        assert caught.value.status_code == 503
        assert config_manager.get_config().uptime_kuma_mappings == before

    async def test_stopped_container_keeps_its_automatic_mapping(
        self, wrapper_like_api, kuma_monitors
    ):
        container, info = make_container(name="web", container_id="a" * 64, status="exited")
        wrapper_like_api.add_container(container, info)
        _seed_mappings()

        result = await enable_uptime_kuma_integration(get_docker_client(), dict(ENABLE_BODY))

        assert [m["container_id"] for m in result["auto_mappings"]] == ["web"]
        persisted = {
            m.container_id: m.auto_mapped for m in config_manager.get_config().uptime_kuma_mappings
        }
        assert persisted == {"web": True, "db": False}

    async def test_empty_docker_host_enables_and_keeps_manual_mappings(
        self, wrapper_like_api, kuma_monitors
    ):
        _seed_mappings()

        result = await enable_uptime_kuma_integration(get_docker_client(), dict(ENABLE_BODY))

        assert result["success"] is True
        assert result["auto_mappings"] == []
        assert config_manager.get_config().uptime_kuma.enabled is True
        persisted = config_manager.get_config().uptime_kuma_mappings
        assert [(m.container_id, m.auto_mapped) for m in persisted] == [("db", False)]

    async def test_manual_mapping_still_wins_over_a_stopped_container_match(
        self, wrapper_like_api, kuma_monitors
    ):
        container, info = make_container(name="db", container_id="b" * 64, status="exited")
        wrapper_like_api.add_container(container, info)
        _seed_mappings()

        result = await enable_uptime_kuma_integration(get_docker_client(), dict(ENABLE_BODY))

        assert result["auto_mappings"] == []
        persisted = {m.container_id: m for m in config_manager.get_config().uptime_kuma_mappings}
        assert persisted["db"].monitor_friendly_name == "Manual DB"
        assert persisted["db"].auto_mapped is False

    async def test_stopped_replica_of_a_service_makes_its_monitor_ambiguous(
        self, wrapper_like_api, monkeypatch
    ):
        """Including stopped containers means a stopped replica sharing a Compose service
        with a running one leaves that monitor unmapped, as the matcher does for any two
        containers claiming one monitor (documented in configuration.md)."""
        labels = {
            "autoheal": "true",
            "com.docker.compose.project": "vpn-apps",
            "com.docker.compose.service": "trawl",
        }
        for name, cid, status in (
            ("vpn-apps-trawl-1", "a", "running"),
            ("vpn-apps-trawl-2", "b", "exited"),
        ):
            container, info = make_container(
                name=name, container_id=cid * 64, status=status, labels=labels
            )
            wrapper_like_api.add_container(container, info)
        monkeypatch.setattr(
            "app.uptime_kuma.uptime_kuma_client.UptimeKumaClient",
            lambda *a, **k: FakeUptimeKumaClient(monitors=[{"friendly_name": "Trawl"}]),
        )

        result = await enable_uptime_kuma_integration(get_docker_client(), dict(ENABLE_BODY))

        assert result["auto_mappings"] == []

    async def test_stopped_container_with_a_removed_image_is_still_mapped(
        self, monkeypatch, kuma_monitors
    ):
        """A pruned image fails ``Container.image``, not the inspection that enable needs."""
        sdk_client = MagicMock()
        container = MagicMock()
        container.name = "web"
        container.id = "a" * 64
        container.status = "exited"
        container.attrs = {
            "Config": {"Labels": {}, "Image": "web:1.0"},
            "State": {"Status": "exited", "ExitCode": 0},
            "Image": "sha256:" + "b" * 64,
            "NetworkSettings": {"Networks": {}},
        }
        type(container).image = PropertyMock(side_effect=docker.errors.ImageNotFound("pruned"))
        sdk_client.containers.list.return_value = [container]
        monkeypatch.delenv("DOCKER_HOST", raising=False)
        with patch(
            "app.docker_client.docker_client_wrapper.docker.DockerClient", return_value=sdk_client
        ):
            wrapper = DockerClientWrapper(base_url="unix://var/run/docker.sock")
        monkeypatch.setattr("app.api.state.docker_client", wrapper)
        monkeypatch.setattr("app.api.state.monitoring_engine", None)

        result = await enable_uptime_kuma_integration(get_docker_client(), dict(ENABLE_BODY))

        assert [m["container_id"] for m in result["auto_mappings"]] == ["web"]
        sdk_client.containers.list.assert_called_once_with(all=True)

    async def test_listing_asks_for_stopped_containers_and_errors(self, monkeypatch, kuma_monitors):
        docker_client = MagicMock()
        docker_client.list_containers.return_value = []
        monkeypatch.setattr("app.api.state.docker_client", docker_client)
        monkeypatch.setattr("app.api.state.monitoring_engine", None)

        await enable_uptime_kuma_integration(get_docker_client(), dict(ENABLE_BODY))

        docker_client.list_containers.assert_called_once_with(
            all_containers=True, raise_errors=True
        )

    async def test_real_wrapper_listing_failure_fails_the_request(self, monkeypatch, kuma_monitors):
        """The real wrapper turns a failed listing into ``[]`` unless errors are requested."""
        sdk_client = MagicMock()
        sdk_client.containers.list.side_effect = docker.errors.APIError("daemon gone")
        monkeypatch.delenv("DOCKER_HOST", raising=False)
        with patch(
            "app.docker_client.docker_client_wrapper.docker.DockerClient", return_value=sdk_client
        ):
            wrapper = DockerClientWrapper(base_url="unix://var/run/docker.sock")
            sdk_client.ping.side_effect = docker.errors.APIError("daemon gone")
            monkeypatch.setattr("app.api.state.docker_client", wrapper)
            monkeypatch.setattr("app.api.state.monitoring_engine", None)
            before = _seed_mappings()

            with pytest.raises(HTTPException) as caught:
                await enable_uptime_kuma_integration(get_docker_client(), dict(ENABLE_BODY))

        assert caught.value.status_code == 503
        assert config_manager.get_config().uptime_kuma_mappings == before
