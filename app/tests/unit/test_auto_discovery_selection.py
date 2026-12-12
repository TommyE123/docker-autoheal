"""
Unit tests for the pure selection rules of ``AutoDiscovery``.

A wrong answer here either monitors a container the user excluded, or silently skips one that
carries the monitoring label, so each identifier and each list is exercised on its own.
"""

import pytest

from app.config.config_manager import config_manager
from app.monitor.auto_discovery import AutoDiscovery

STABLE_ID = "stack_web"
CONTAINER_ID = "a" * 64
NAME = "stack-web-1"


def _select() -> bool:
    return AutoDiscovery._select_labelled_container(
        stable_id=STABLE_ID, container_id=CONTAINER_ID, container_name=NAME, label="autoheal=true"
    )


class TestAutoMonitorStableId:
    def test_monitoring_id_label_wins(self):
        labels = {
            "monitoring.id": "custom",
            "com.docker.compose.project": "stack",
            "com.docker.compose.service": "web",
        }

        assert AutoDiscovery._auto_monitor_stable_id(labels, NAME) == "custom"

    def test_empty_monitoring_id_falls_back_to_the_compose_identity(self):
        labels = {
            "monitoring.id": "",
            "com.docker.compose.project": "stack",
            "com.docker.compose.service": "web",
        }

        assert AutoDiscovery._auto_monitor_stable_id(labels, NAME) == "stack_web"

    @pytest.mark.parametrize(
        "labels",
        [
            {"com.docker.compose.project": "stack"},
            {"com.docker.compose.service": "web"},
            {},
        ],
    )
    def test_incomplete_compose_labels_fall_back_to_the_name(self, labels):
        assert AutoDiscovery._auto_monitor_stable_id(labels, NAME) == NAME


class TestSelectLabelledContainer:
    def test_unknown_container_is_added_under_its_stable_id(self, update_config):
        update_config(lambda config: setattr(config.containers, "selected", ["other"]))

        assert _select() is True

        assert config_manager.get_config().containers.selected == ["other", STABLE_ID]

    @pytest.mark.parametrize("identifier", [STABLE_ID, NAME, CONTAINER_ID])
    def test_already_selected_by_any_identifier_is_skipped(self, update_config, identifier):
        update_config(lambda config: setattr(config.containers, "selected", [identifier]))

        assert _select() is False

        assert config_manager.get_config().containers.selected == [identifier]

    @pytest.mark.parametrize("identifier", [STABLE_ID, NAME, CONTAINER_ID])
    def test_excluded_by_any_identifier_is_skipped(self, update_config, identifier):
        update_config(lambda config: setattr(config.containers, "excluded", [identifier]))
        update_config(lambda config: setattr(config.containers, "selected", []))

        assert _select() is False

        assert config_manager.get_config().containers.selected == []

    def test_other_selected_and_excluded_entries_do_not_block_the_container(self, update_config):
        def mutate(config):
            config.containers.selected = ["unrelated"]
            config.containers.excluded = ["someone-else"]

        update_config(mutate)

        assert _select() is True
