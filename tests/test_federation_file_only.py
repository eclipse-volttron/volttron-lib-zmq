"""Tests for FederationService running without a platform-lookup service (file-only mode).

In file-only mode federation_config.json belongs to the operator: the service must read it and never
rewrite it, except to create an empty one when it does not exist.
"""
import json
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import gevent
import pytest

from volttron.messagebus.zmq.routing import federation_service as fs_module
from volttron.messagebus.zmq.routing.federation_service import FederationService

CONFIG_NAME = "federation_config.json"


def _peer(platform_id, port):
    return {
        "id": platform_id,
        "address": f"tcp://127.0.0.1:{port}",
        "public_credentials": f"{platform_id}-public-key-0123456789",
        "group": "default",
    }


def _options(volttron_home, federation_url=None):
    return SimpleNamespace(
        volttron_home=str(volttron_home),
        enable_federation=True,
        federation_url=federation_url,
        federation_password=None,
        instance_name="local-platform",
        address=["tcp://127.0.0.1:22916"],
    )


def _routing_service():
    routing = MagicMock()
    routing.add_external_route.return_value = True
    routing.remove_external_route.return_value = True
    return routing


def _create_service(volttron_home, routing=None):
    service = FederationService(
        options=_options(volttron_home),
        auth_service=MagicMock(),
        routing_service=routing or _routing_service(),
        messagebus=MagicMock(),
        enable_cache=False,
    )
    # let the startup greenlet that applies the existing config run
    gevent.sleep(0.2)
    return service


def _write(path, data):
    path.write_text(json.dumps(data, indent=2))


def test_missing_config_is_created_empty(tmp_path):
    service = _create_service(tmp_path)
    try:
        config = json.loads((tmp_path / CONFIG_NAME).read_text())
        assert config["platforms"] == []
    finally:
        service.shutdown()


def test_removed_peer_stays_removed_after_shutdown(tmp_path):
    config_path = tmp_path / CONFIG_NAME
    peer_a, peer_b = _peer("peer-a", 22917), _peer("peer-b", 22918)
    _write(config_path, {"platforms": [peer_a, peer_b]})

    routing = _routing_service()
    service = _create_service(tmp_path, routing)
    try:
        connected = {c.kwargs["platform_id"] for c in routing.add_external_route.call_args_list}
        assert connected == {"peer-a", "peer-b"}

        # operator removes peer-b while the platform runs
        _write(config_path, {"platforms": [peer_a]})
        edited = config_path.read_text()
        service.process_federation_config()
        routing.remove_external_route.assert_called_once_with("peer-b")
    finally:
        service.shutdown()

    # shutdown must not restore peer-b or add runtime fields
    assert config_path.read_text() == edited
    platforms = json.loads(config_path.read_text())["platforms"]
    assert [p["id"] for p in platforms] == ["peer-a"]
    assert "connected" not in platforms[0]
    assert "last_heartbeat" not in platforms[0]


def test_malformed_config_is_left_untouched(tmp_path, caplog):
    config_path = tmp_path / CONFIG_NAME
    malformed = '{"platforms": [ {"id": "peer-a", '  # truncated / hand-edit mistake
    config_path.write_text(malformed)

    routing = _routing_service()
    with caplog.at_level(logging.ERROR, logger=fs_module.__name__):
        service = _create_service(tmp_path, routing)
        try:
            assert config_path.read_text() == malformed
            routing.add_external_route.assert_not_called()
        finally:
            service.shutdown()

    assert config_path.read_text() == malformed
    assert any("Unable to read federation config" in r.getMessage() for r in caplog.records)


def test_deleting_config_clears_connections(tmp_path):
    config_path = tmp_path / CONFIG_NAME
    _write(config_path, {"platforms": [_peer("peer-a", 22917), _peer("peer-b", 22918)]})

    routing = _routing_service()
    service = _create_service(tmp_path, routing)
    try:
        assert routing.add_external_route.call_count == 2

        config_path.unlink()
        # give the watchdog observer time to deliver the delete event
        for _ in range(20):
            gevent.sleep(0.1)
            if routing.remove_external_route.call_count == 2:
                break

        removed = {c.args[0] for c in routing.remove_external_route.call_args_list}
        assert removed == {"peer-a", "peer-b"}
        assert service._federation_platforms == {}
    finally:
        service.shutdown()


def test_atomic_save_is_picked_up(tmp_path):
    """Editors and config tools often write a temp file and rename it over the target"""
    config_path = tmp_path / CONFIG_NAME
    _write(config_path, {"platforms": [_peer("peer-a", 22917)]})

    routing = _routing_service()
    service = _create_service(tmp_path, routing)
    try:
        assert routing.add_external_route.call_count == 1

        tmp_file = tmp_path / ".federation_config.json.tmp"
        _write(tmp_file, {"platforms": [_peer("peer-a", 22917), _peer("peer-b", 22918)]})
        tmp_file.replace(config_path)
        for _ in range(20):
            gevent.sleep(0.1)
            if routing.add_external_route.call_count == 2:
                break

        added = [c.kwargs["platform_id"] for c in routing.add_external_route.call_args_list]
        assert added == ["peer-a", "peer-b"]
        assert set(service._federation_platforms) == {"peer-a", "peer-b"}
    finally:
        service.shutdown()


def test_falls_back_to_polling_when_watcher_fails(tmp_path, monkeypatch):
    def broken_observer():
        raise OSError("inotify watch limit reached")

    monkeypatch.setattr(fs_module, "Observer", broken_observer)
    monkeypatch.setattr(fs_module, "CONFIG_POLL_INTERVAL", 0.1)

    config_path = tmp_path / CONFIG_NAME
    routing = _routing_service()
    service = _create_service(tmp_path, routing)
    try:
        assert service._federation_observer is None
        assert service._config_poll_greenlet is not None
        routing.add_external_route.assert_not_called()

        _write(config_path, {"platforms": [_peer("peer-a", 22917)]})
        gevent.sleep(0.5)

        routing.add_external_route.assert_called_once()
        assert routing.add_external_route.call_args.kwargs["platform_id"] == "peer-a"
    finally:
        service.shutdown()
    assert service._config_poll_greenlet.dead
