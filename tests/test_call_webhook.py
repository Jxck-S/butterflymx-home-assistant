"""Instant call alerts through the ButterflyMX tenant webhook and a Home Assistant Cloud cloudhook."""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from butterflymx import ButterflyMXConnectionError, Call
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import callback
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.butterflymx.const import (
    CONF_BMX_EVENTS,
    CONF_BMX_INTEGRATIONS,
    CONF_WEBHOOK_ID,
    CONF_WEBHOOK_SECRET,
    CONF_WEBHOOK_URL,
    SCAN_INTERVAL,
    WEBHOOK_SECRET_HEADER,
)

ENTITY = "event.unit_101_intercom_call"
DOOR = "event.unit_101_door_release"
BOTH = ["call/create", "door_release/create"]
CLOUDHOOK = "https://hooks.nabu.casa/test-hook"
LIST_URL = "https://api.butterflymx.com/v4/tenants/1/integrations"
OUR_URL = f"{CLOUDHOOK}?tenant=1"


@pytest.fixture
def cloud(hass):
    """A logged-in, connected Home Assistant Cloud."""
    fake = SimpleNamespace(
        async_active_subscription=MagicMock(return_value=True),
        async_is_connected=MagicMock(return_value=True),
        async_get_or_create_cloudhook=AsyncMock(return_value=CLOUDHOOK),
        async_delete_cloudhook=AsyncMock(),
        async_listen_connection_change=MagicMock(return_value=MagicMock()),
        CloudConnectionState=SimpleNamespace(CLOUD_CONNECTED="cloud_connected"),
    )
    hass.config.components.add("cloud")
    with patch("custom_components.butterflymx.call_webhook._cloud", return_value=fake):
        yield {"create": fake.async_get_or_create_cloudhook, "delete": fake.async_delete_cloudhook, "fake": fake}


@pytest.fixture
def api_client(mock_client):
    mock_client.ensure_token = AsyncMock()
    mock_client.access_token = "api-token"
    mock_client.USER_AGENT = "test-agent"
    return mock_client


async def _setup(hass, config_entry):
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


def _rings(hass) -> list[dict]:
    fired: list[dict] = []

    @callback
    def record(event) -> None:
        new = event.data["new_state"]
        if event.data["entity_id"] == ENTITY and new and new.attributes.get("event_type") == "ring":
            fired.append(dict(new.attributes))

    hass.bus.async_listen("state_changed", record)
    return fired


def _releases(hass) -> list[dict]:
    fired: list[dict] = []

    @callback
    def record(event) -> None:
        new = event.data["new_state"]
        if event.data["entity_id"] == DOOR and new and new.attributes.get("event_type") == "release":
            fired.append(dict(new.attributes))

    hass.bus.async_listen("state_changed", record)
    return fired


def _release(release_id: int = 9, logged_at: str | None = None) -> dict:
    """A door-release delivery, shaped like ButterflyMX's documented example."""
    return {
        "event": {
            "resource_type": "door_release",
            "action": "create",
            "data": {
                "id": release_id,
                "logged_at": logged_at or dt_util.utcnow().isoformat(),
                "access_point": 3001,
                "entry_method": "Swipe to open",
                "release_status": "Unlocked",
                "name": "John Tenant",
                "image_url": "https://cdn.butterflymx.com/snapshot.png",
            },
        }
    }


def _delivery(logged_at: str | None = None) -> dict:
    """A call delivery timestamped now, so it is inside the freshness window."""
    return {
        "event": {
            "resource_type": "call",
            "action": "create",
            "data": {
                "id": 555,
                "guid": "g-555",
                "logged_at": logged_at or dt_util.utcnow().isoformat(),
                "notification_type": "visitor",
                "panel_name": "Main Entrance",
                "image_url": "https://img.example/555",
            },
        }
    }


async def test_setup_creates_call_webhook_once(hass, config_entry, api_client, cloud, aioclient_mock):
    aioclient_mock.get(LIST_URL, json={"data": []})
    aioclient_mock.post(LIST_URL, json={"data": {"id": "77", "type": "integrations"}})
    await _setup(hass, config_entry)

    posts = [c for c in aioclient_mock.mock_calls if c[0] == "POST"]
    assert len(posts) == 1
    body = posts[0][2]
    attrs = body["data"]["attributes"]
    assert attrs["integrator"] == "webhook"
    assert attrs["configuration"]["url"] == OUR_URL
    assert attrs["configuration"]["method"] == "post"
    assert attrs["configuration"]["headers"] == {WEBHOOK_SECRET_HEADER: config_entry.data[CONF_WEBHOOK_SECRET]}
    assert attrs["bindings"] == [
        {"resource_type": "call", "actions": ["create"]},
        {"resource_type": "door_release", "actions": ["create"]},
    ]
    assert posts[0][3]["Authorization"] == "Bearer api-token"
    assert len(config_entry.data[CONF_WEBHOOK_SECRET]) >= 40
    assert config_entry.data[CONF_WEBHOOK_URL] == CLOUDHOOK
    assert config_entry.data[CONF_BMX_INTEGRATIONS] == {"tenant-1": "77"}
    assert config_entry.data[CONF_BMX_EVENTS] == {"tenant-1": BOTH}
    cloud["create"].assert_awaited_once_with(hass, config_entry.data[CONF_WEBHOOK_ID])


async def test_secret_never_logged(hass, config_entry, api_client, cloud, aioclient_mock, caplog):
    aioclient_mock.get(LIST_URL, json={"data": []})
    aioclient_mock.post(LIST_URL, status=422, json={"errors": [{"detail": "echo"}]})
    caplog.set_level("DEBUG")
    await _setup(hass, config_entry)
    assert "Couldn't set up the ButterflyMX call webhook" in caplog.text
    assert config_entry.data[CONF_WEBHOOK_SECRET] not in caplog.text


def _record(hass, config_entry, integration_id: str, events: list[str]) -> None:
    hass.config_entries.async_update_entry(
        config_entry,
        data={
            **config_entry.data,
            CONF_BMX_INTEGRATIONS: {"tenant-1": integration_id},
            CONF_BMX_EVENTS: {"tenant-1": events},
        },
    )


def _calls(aioclient_mock, method: str) -> list[str]:
    return [str(c[1]) for c in aioclient_mock.mock_calls if c[0] == method]


async def test_calls_only_webhook_is_replaced_once(hass, config_entry, api_client, cloud, aioclient_mock):
    """A webhook made by an earlier version delivers calls only: make the new one, then delete the old."""
    aioclient_mock.get(
        LIST_URL,
        json={
            "data": [
                {"id": "12", "attributes": {"configuration": {"url": "https://elsewhere.example/hook"}}},
                {"id": "34", "attributes": {"configuration": {"url": OUR_URL}}},
            ]
        },
    )
    aioclient_mock.post(LIST_URL, json={"data": {"id": "77"}})
    aioclient_mock.delete(f"{LIST_URL}/34", status=204)
    _record(hass, config_entry, "34", ["call/create"])
    await _setup(hass, config_entry)
    assert _calls(aioclient_mock, "POST") == [LIST_URL]
    assert _calls(aioclient_mock, "DELETE") == [f"{LIST_URL}/34"]  # never someone else's webhook
    post = next(c for c in aioclient_mock.mock_calls if c[0] == "POST")
    delete = next(c for c in aioclient_mock.mock_calls if c[0] == "DELETE")
    assert aioclient_mock.mock_calls.index(post) < aioclient_mock.mock_calls.index(delete)  # no gap
    assert config_entry.data[CONF_BMX_INTEGRATIONS] == {"tenant-1": "77"}
    assert config_entry.data[CONF_BMX_EVENTS] == {"tenant-1": BOTH}


async def test_unrecorded_webhook_in_live_list_shape_is_replaced(hass, config_entry, api_client, cloud, aioclient_mock):
    """The real list endpoint returns flat items with `config`, and doesn't say what they're bound to."""
    aioclient_mock.get(
        LIST_URL,
        json={
            "data": [
                {"id": "a-1", "config": {"url": "https://elsewhere.example/hook"}, "integrator": "webhook"},
                {"id": "b-2", "config": {"method": "post", "url": OUR_URL}, "integrator": "webhook"},
            ]
        },
    )
    aioclient_mock.post(LIST_URL, json={"data": {"id": "c-3"}})
    aioclient_mock.delete(f"{LIST_URL}/b-2", status=204)
    await _setup(hass, config_entry)
    assert _calls(aioclient_mock, "DELETE") == [f"{LIST_URL}/b-2"]
    assert config_entry.data[CONF_BMX_INTEGRATIONS] == {"tenant-1": "c-3"}


async def test_recorded_webhook_is_reused_not_duplicated(hass, config_entry, api_client, cloud, aioclient_mock):
    aioclient_mock.get(
        LIST_URL,
        json={
            "data": [
                {"id": "12", "attributes": {"configuration": {"url": "https://elsewhere.example/hook"}}},
                {"id": "77", "config": {"url": OUR_URL}},
            ]
        },
    )
    _record(hass, config_entry, "77", BOTH)
    await _setup(hass, config_entry)
    assert not _calls(aioclient_mock, "POST")
    assert not _calls(aioclient_mock, "DELETE")
    assert config_entry.data[CONF_BMX_INTEGRATIONS] == {"tenant-1": "77"}


async def test_leftover_duplicate_is_cleaned_up(hass, config_entry, api_client, cloud, aioclient_mock):
    aioclient_mock.get(
        LIST_URL, json={"data": [{"id": "77", "config": {"url": OUR_URL}}, {"id": "34", "config": {"url": OUR_URL}}]}
    )
    aioclient_mock.delete(f"{LIST_URL}/34", status=204)
    _record(hass, config_entry, "77", BOTH)
    await _setup(hass, config_entry)
    assert not _calls(aioclient_mock, "POST")
    assert _calls(aioclient_mock, "DELETE") == [f"{LIST_URL}/34"]


async def test_recorded_webhook_gone_is_recreated(hass, config_entry, api_client, cloud, aioclient_mock):
    """Deleted on ButterflyMX's side (or by hand): make a new one."""
    aioclient_mock.get(LIST_URL, json={"data": []})
    aioclient_mock.post(LIST_URL, json={"data": {"id": "88"}})
    _record(hass, config_entry, "77", BOTH)
    await _setup(hass, config_entry)
    assert config_entry.data[CONF_BMX_INTEGRATIONS] == {"tenant-1": "88"}


async def test_old_webhook_delete_failure_keeps_new_one(hass, config_entry, api_client, cloud, aioclient_mock, caplog):
    aioclient_mock.get(LIST_URL, json={"data": [{"id": "34", "config": {"url": OUR_URL}}]})
    aioclient_mock.post(LIST_URL, json={"data": {"id": "77"}})
    aioclient_mock.delete(f"{LIST_URL}/34", status=500)
    await _setup(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.data[CONF_BMX_INTEGRATIONS] == {"tenant-1": "77"}
    assert "Couldn't delete older ButterflyMX webhook 34" in caplog.text
    assert config_entry.data[CONF_WEBHOOK_SECRET] not in caplog.text


async def test_without_cloud_only_polls(hass, config_entry, api_client, aioclient_mock):
    with patch("custom_components.butterflymx.call_webhook.cloud_ready", return_value=False):
        await _setup(hass, config_entry)
    assert aioclient_mock.call_count == 0
    assert CONF_WEBHOOK_ID not in config_entry.data
    assert hass.states.get(ENTITY) is not None


async def test_create_failure_keeps_polling(hass, config_entry, api_client, cloud, aioclient_mock):
    aioclient_mock.get(LIST_URL, status=500)
    await _setup(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED
    assert CONF_BMX_INTEGRATIONS not in config_entry.data
    assert hass.states.get(ENTITY) is not None


async def _linked(hass, config_entry, aioclient_mock):
    aioclient_mock.get(LIST_URL, json={"data": []})
    aioclient_mock.post(LIST_URL, json={"data": {"id": "77"}})
    await _setup(hass, config_entry)


async def test_good_secret_fires_ring_immediately(
    hass, config_entry, api_client, cloud, aioclient_mock, hass_client_no_auth
):
    await _linked(hass, config_entry, aioclient_mock)
    rings = _rings(hass)
    delivery = _delivery()
    client = await hass_client_no_auth()
    resp = await client.post(
        f"/api/webhook/{config_entry.data[CONF_WEBHOOK_ID]}?tenant=1",
        json=delivery,
        headers={WEBHOOK_SECRET_HEADER: config_entry.data[CONF_WEBHOOK_SECRET]},
    )
    assert resp.status == 200
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(rings) == 1
    ring = rings[0]
    assert ring["call_id"] == "prod-call-555"
    assert ring["status"] == "INITIALIZING"
    assert ring["type"] == "VISITOR"
    assert ring["device"] == "Main Entrance"
    assert ring["logged_at"] == delivery["event"]["data"]["logged_at"]
    assert ring["image_url"] == "https://img.example/555"


@pytest.mark.parametrize("headers", [{}, {WEBHOOK_SECRET_HEADER: "wrong"}])
async def test_bad_secret_is_rejected(
    hass, config_entry, api_client, cloud, aioclient_mock, hass_client_no_auth, headers
):
    await _linked(hass, config_entry, aioclient_mock)
    rings = _rings(hass)
    overview_calls = api_client.tenant.get_overview.await_count
    client = await hass_client_no_auth()
    resp = await client.post(
        f"/api/webhook/{config_entry.data[CONF_WEBHOOK_ID]}?tenant=1", json=_delivery(), headers=headers
    )
    assert resp.status == 401
    await hass.async_block_till_done(wait_background_tasks=True)
    assert rings == []
    assert api_client.tenant.get_overview.await_count == overview_calls  # no refresh either


async def test_duplicate_delivery_and_later_poll_fire_once(
    hass, config_entry, api_client, cloud, aioclient_mock, hass_client_no_auth
):
    await _linked(hass, config_entry, aioclient_mock)
    rings = _rings(hass)
    client = await hass_client_no_auth()
    delivery = json.dumps(_delivery())
    for _ in range(2):  # ButterflyMX retries deliveries
        resp = await client.post(
            f"/api/webhook/{config_entry.data[CONF_WEBHOOK_ID]}?tenant=1",
            data=delivery,
            headers={WEBHOOK_SECRET_HEADER: config_entry.data[CONF_WEBHOOK_SECRET]},
        )
        assert resp.status == 200
    await hass.async_block_till_done(wait_background_tasks=True)

    # The poll then sees the same call under its GraphQL id
    original = api_client.tenant.get_overview.side_effect

    def with_call():
        overview = original()
        overview.calls = [
            Call({"id": "prod-call-555", "displayStatus": "OPENED_DOOR", "device": {"name": "Main Entrance"}}),
            *overview.calls,
        ]
        return overview

    api_client.tenant.get_overview.side_effect = with_call
    async_fire_time_changed(hass, dt_util.utcnow() + SCAN_INTERVAL + timedelta(seconds=1))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [r["call_id"] for r in rings] == ["prod-call-555"]


async def _post(hass_client_no_auth, config_entry, body, headers=None):
    client = await hass_client_no_auth()
    return await client.post(
        f"/api/webhook/{config_entry.data[CONF_WEBHOOK_ID]}?tenant=1",
        data=json.dumps(body),
        headers={WEBHOOK_SECRET_HEADER: config_entry.data[CONF_WEBHOOK_SECRET]} if headers is None else headers,
    )


async def test_door_release_fires_release_not_ring(
    hass, config_entry, api_client, cloud, aioclient_mock, hass_client_no_auth
):
    await _linked(hass, config_entry, aioclient_mock)
    rings, releases = _rings(hass), _releases(hass)
    delivery = _release()
    resp = await _post(hass_client_no_auth, config_entry, delivery)
    assert resp.status == 200
    await hass.async_block_till_done(wait_background_tasks=True)
    assert rings == []
    assert len(releases) == 1
    release = releases[0]
    assert release["release_id"] == "9"
    assert release["logged_at"] == delivery["event"]["data"]["logged_at"]
    assert release["access_point"] == "3001"
    assert release["entry_method"] == "Swipe to open"
    assert release["release_status"] == "Unlocked"
    assert release["name"] == "John Tenant"
    assert release["image_url"] == "https://cdn.butterflymx.com/snapshot.png"
    assert hass.states.get(DOOR).attributes["friendly_name"] == "Unit 101 Door Release"


async def test_door_release_retry_fires_once(
    hass, config_entry, api_client, cloud, aioclient_mock, hass_client_no_auth
):
    await _linked(hass, config_entry, aioclient_mock)
    releases = _releases(hass)
    delivery = _release(release_id=10)
    for _ in range(2):  # ButterflyMX retries deliveries
        assert (await _post(hass_client_no_auth, config_entry, delivery)).status == 200
    await _post(hass_client_no_auth, config_entry, _release(release_id=11))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [r["release_id"] for r in releases] == ["10", "11"]


async def test_old_door_release_does_not_fire(
    hass, config_entry, api_client, cloud, aioclient_mock, hass_client_no_auth
):
    """A delivery retried long after the door opened is history, not news."""
    await _linked(hass, config_entry, aioclient_mock)
    releases = _releases(hass)
    stale = (dt_util.utcnow() - timedelta(minutes=10)).isoformat()
    assert (await _post(hass_client_no_auth, config_entry, _release(logged_at=stale))).status == 200
    await hass.async_block_till_done(wait_background_tasks=True)
    assert releases == []


@pytest.mark.parametrize("headers", [{}, {WEBHOOK_SECRET_HEADER: "wrong"}])
async def test_door_release_with_bad_secret_is_rejected(
    hass, config_entry, api_client, cloud, aioclient_mock, hass_client_no_auth, headers
):
    await _linked(hass, config_entry, aioclient_mock)
    releases = _releases(hass)
    assert (await _post(hass_client_no_auth, config_entry, _release(), headers)).status == 401
    await hass.async_block_till_done(wait_background_tasks=True)
    assert releases == []


async def test_door_release_survives_a_failed_poll(
    hass, config_entry, api_client, cloud, aioclient_mock, hass_client_no_auth
):
    """A failed poll doesn't make it unavailable, and the recovery doesn't republish the last release."""
    await _linked(hass, config_entry, aioclient_mock)
    await _post(hass_client_no_auth, config_entry, _release(release_id=12))
    await hass.async_block_till_done(wait_background_tasks=True)
    before = hass.states.get(DOOR).state
    releases = _releases(hass)
    original = api_client.tenant.get_overview.side_effect
    api_client.tenant.get_overview.side_effect = ButterflyMXConnectionError("down")
    async_fire_time_changed(hass, dt_util.utcnow() + SCAN_INTERVAL + timedelta(seconds=1))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(DOOR).state == before
    api_client.tenant.get_overview.side_effect = original
    async_fire_time_changed(hass, dt_util.utcnow() + 2 * SCAN_INTERVAL + timedelta(seconds=2))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(DOOR).state == before
    assert releases == []


@pytest.mark.parametrize(
    ("label", "body"),
    [
        (
            "fields at the top level",
            {"id": 5, "logged_at": None, "access_point": 1, "entry_method": "App", "release_status": "Unlocked"},
        ),
        (
            "camelCase under data",
            {"data": {"id": 6, "loggedAt": None, "entryMethod": "PIN", "releaseStatus": "Unlocked"}},
        ),
        ("under a door_release key", {"door_release": {"id": 7, "logged_at": None}}),
        (
            "labelled by type, under attributes",
            {"event": {"type": "door_releases", "attributes": {"id": 8, "logged_at": None}}},
        ),
    ],
)
async def test_door_release_in_other_layouts_never_rings(
    hass, config_entry, api_client, cloud, aioclient_mock, hass_client_no_auth, label, body
):
    """ButterflyMX's real door-release deliveries don't match its documented envelope."""
    now = dt_util.utcnow().isoformat()
    for part in [body, *[v for v in body.values() if isinstance(v, dict)]]:
        for inner in [part, *[v for v in part.values() if isinstance(v, dict)]]:
            for key in ("logged_at", "loggedAt"):
                if key in inner:
                    inner[key] = now
    await _linked(hass, config_entry, aioclient_mock)
    rings, releases = _rings(hass), _releases(hass)
    assert (await _post(hass_client_no_auth, config_entry, body)).status == 200
    await hass.async_block_till_done(wait_background_tasks=True)
    assert rings == [], label
    assert len(releases) == 1, label


def _live_release(release_id: int = 1000000001, call_guid: str | None = None) -> dict:
    """A door release as ButterflyMX really delivers it: a flat record, not the documented envelope."""
    return {
        "id": release_id,
        "panel_id": 401,
        "qr_key_id": None,
        "release_method": "mobile_app",
        "door_release_type": "release",
        "call_guid": call_guid,
        "name": "John Tenant",
        "units_user_id": 201,
        "delivery_authorization_id": None,
        "logged_at": dt_util.utcnow().isoformat(),
        "image": {"id": "abc.jpg", "storage": "store", "metadata": {}},
        "device_id": 301,
        "building_id": 120,
        "access_point_id": 3001,
        "delivery_guid": None,
        "unit": {"id": 5501, "label": "4B", "floor_number": 4},
        "image_url": "https://cdn.butterflymx.com/snapshot.png",
    }


@pytest.mark.parametrize("call_guid", [None, "c0ffee-guid"])
async def test_live_door_release_fires_release_not_ring(
    hass, config_entry, api_client, cloud, aioclient_mock, hass_client_no_auth, caplog, call_guid
):
    await _linked(hass, config_entry, aioclient_mock)
    rings, releases = _rings(hass), _releases(hass)
    assert (await _post(hass_client_no_auth, config_entry, _live_release(call_guid=call_guid))).status == 200
    await hass.async_block_till_done(wait_background_tasks=True)
    assert rings == []
    assert len(releases) == 1
    release = releases[0]
    assert release["release_id"] == "1000000001"
    assert release["access_point"] == "3001"
    assert release["entry_method"] == "mobile_app"
    assert release["release_type"] == "release"
    assert release["call_guid"] == call_guid
    assert release["name"] == "John Tenant"
    assert "neither a call nor a door release" not in caplog.text


async def test_delivery_with_only_an_id_does_not_ring(
    hass, config_entry, api_client, cloud, aioclient_mock, hass_client_no_auth, caplog
):
    """An id alone isn't a call. It is logged with its shape (no values) and left to the poll."""
    await _linked(hass, config_entry, aioclient_mock)
    rings, releases = _rings(hass), _releases(hass)
    overview_calls = api_client.tenant.get_overview.await_count
    body = {"id": 1000000002, "logged_at": dt_util.utcnow().isoformat(), "who": {"name": "Jane Resident"}}
    assert (await _post(hass_client_no_auth, config_entry, body)).status == 200
    await hass.async_block_till_done(wait_background_tasks=True)
    assert rings == [] and releases == []
    assert "neither a call nor a door release" in caplog.text
    assert '{"id": "int", "logged_at": "str", "who": {"name": "str"}}' in caplog.text
    assert "Jane Resident" not in caplog.text and "1000000002" not in caplog.text
    assert api_client.tenant.get_overview.await_count > overview_calls  # the poll gets a look right away


async def test_call_at_the_top_level_still_rings(
    hass, config_entry, api_client, cloud, aioclient_mock, hass_client_no_auth
):
    """Older call deliveries without the envelope still ring: they carry call-only fields."""
    await _linked(hass, config_entry, aioclient_mock)
    rings = _rings(hass)
    body = {
        "id": 556,
        "logged_at": dt_util.utcnow().isoformat(),
        "notification_type": "visitor",
        "panel_name": "Lobby",
    }
    assert (await _post(hass_client_no_auth, config_entry, body)).status == 200
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [(r["call_id"], r["type"], r["device"]) for r in rings] == [("prod-call-556", "VISITOR", "Lobby")]


async def test_remove_deletes_integration_and_cloudhook(hass, config_entry, api_client, cloud, aioclient_mock):
    await _linked(hass, config_entry, aioclient_mock)
    webhook_id = config_entry.data[CONF_WEBHOOK_ID]
    aioclient_mock.delete(f"{LIST_URL}/77", status=204)

    assert await hass.config_entries.async_remove(config_entry.entry_id)
    await hass.async_block_till_done()

    deletes = [c for c in aioclient_mock.mock_calls if c[0] == "DELETE"]
    assert [str(c[1]) for c in deletes] == [f"{LIST_URL}/77"]
    cloud["delete"].assert_awaited_once_with(hass, webhook_id)


async def test_remove_survives_api_failure(hass, config_entry, api_client, cloud, aioclient_mock):
    await _linked(hass, config_entry, aioclient_mock)
    aioclient_mock.delete(f"{LIST_URL}/77", status=500)
    assert await hass.config_entries.async_remove(config_entry.entry_id)
    await hass.async_block_till_done()
    cloud["delete"].assert_awaited_once()


async def test_waits_for_cloud_connection_after_restart(hass, config_entry, api_client, cloud, aioclient_mock):
    """Cloud logged in but not yet connected: link once it connects."""
    cloud["fake"].async_is_connected.return_value = False
    aioclient_mock.get(LIST_URL, json={"data": []})
    aioclient_mock.post(LIST_URL, json={"data": {"id": "77"}})
    await _setup(hass, config_entry)
    assert CONF_BMX_INTEGRATIONS not in config_entry.data

    on_change = cloud["fake"].async_listen_connection_change.call_args[0][1]
    on_change("cloud_connected")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert config_entry.data[CONF_BMX_INTEGRATIONS] == {"tenant-1": "77"}
