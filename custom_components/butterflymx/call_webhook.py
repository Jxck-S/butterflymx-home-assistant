"""Instant call and door-release alerts: a ButterflyMX tenant webhook delivered through a Nabu Casa cloudhook.

ButterflyMX offers no push feed to a resident app token. What it does offer is
a webhook integration on the tenant that POSTs as soon as someone buzzes
(`call` / `create`) and as soon as a door is unlocked by app, PIN or QR code
(`door_release` / `create`). ButterflyMX has no event for a call being
answered or ended, so a door release is the earliest sign that someone let
the visitor in. Home Assistant needs a public HTTPS address for that; this
uses the Home Assistant Cloud cloudhook, so nothing is exposed but one random
webhook URL. Without a logged-in Home Assistant Cloud, nothing here runs and
the 30-second poll stays the only source of new calls.

ButterflyMX doesn't sign deliveries, so the integration is created with a
random secret in a custom header, and every request without it gets a 401.
"""

from __future__ import annotations

import hmac
import json
import logging
import secrets
from typing import Any

from aiohttp.web import Request, Response
from homeassistant.components import webhook
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import (
    CONF_BMX_EVENTS,
    CONF_BMX_INTEGRATIONS,
    CONF_WEBHOOK_ID,
    CONF_WEBHOOK_SECRET,
    CONF_WEBHOOK_URL,
    DOMAIN,
    SIGNAL_WEBHOOK_CALL,
    SIGNAL_WEBHOOK_DOOR_RELEASE,
    WEBHOOK_SECRET_HEADER,
    WEBHOOK_TENANT_PARAM,
)
from .coordinator import ButterflyMXConfigEntry, ButterflyMXCoordinator
from .integrations_api import TenantWebhooks, binding_names, tenant_number

_LOGGER = logging.getLogger(__name__)


def _cloud() -> Any:
    """The cloud component, imported only when it is loaded (it pulls in a lot)."""
    from homeassistant.components import cloud

    return cloud


def cloud_ready(hass: HomeAssistant) -> bool:
    """Home Assistant Cloud is set up with an active subscription (cloudhooks need one)."""
    return "cloud" in hass.config.components and _cloud().async_active_subscription(hass)


def tenant_url(base: str, tenant_id: str) -> str:
    return f"{base}?{WEBHOOK_TENANT_PARAM}={tenant_number(tenant_id)}"


async def async_setup_call_webhook(
    hass: HomeAssistant, entry: ButterflyMXConfigEntry, coordinator: ButterflyMXCoordinator
) -> bool:
    """Register the local webhook and, in the background, the cloudhook and ButterflyMX integration.

    Returns False (polling only) when Home Assistant Cloud isn't available.
    Failures after that are logged and leave polling running.
    """
    if not cloud_ready(hass):
        _LOGGER.info("Home Assistant Cloud isn't logged in; ButterflyMX calls are found by polling only")
        return False

    data = dict(entry.data)
    if not data.get(CONF_WEBHOOK_ID) or not data.get(CONF_WEBHOOK_SECRET):
        data[CONF_WEBHOOK_ID] = data.get(CONF_WEBHOOK_ID) or webhook.async_generate_id()
        data[CONF_WEBHOOK_SECRET] = data.get(CONF_WEBHOOK_SECRET) or secrets.token_urlsafe(32)
        hass.config_entries.async_update_entry(entry, data=data)
    webhook_id = data[CONF_WEBHOOK_ID]

    webhook.async_register(
        hass,
        DOMAIN,
        "ButterflyMX calls",
        webhook_id,
        _make_handler(entry, coordinator),
        allowed_methods=["POST"],
    )
    entry.async_on_unload(lambda: webhook.async_unregister(hass, webhook_id))

    cloud = _cloud()

    async def connect() -> None:
        try:
            await async_link_tenants(hass, entry, coordinator)
        except Exception:  # noqa: BLE001 - never break setup; polling keeps working
            _LOGGER.warning("Couldn't set up the ButterflyMX call webhook; using polling only", exc_info=True)

    if cloud.async_is_connected(hass):
        entry.async_create_background_task(hass, connect(), "butterflymx_call_webhook")
    else:
        # Right after a restart the cloud connects a little later than this entry loads
        @callback
        def on_change(state: Any) -> None:
            if state == cloud.CloudConnectionState.CLOUD_CONNECTED:
                remove()
                entry.async_create_background_task(hass, connect(), "butterflymx_call_webhook")

        remove = cloud.async_listen_connection_change(hass, on_change)
        entry.async_on_unload(lambda: remove())
    return True


async def async_link_tenants(
    hass: HomeAssistant, entry: ButterflyMXConfigEntry, coordinator: ButterflyMXCoordinator
) -> None:
    """Get the cloudhook URL and make sure each tenant has exactly our webhook, delivering every event we use."""
    base = await _cloud().async_get_or_create_cloudhook(hass, entry.data[CONF_WEBHOOK_ID])
    api = TenantWebhooks(coordinator.client, async_get_clientsession(hass))
    linked = dict(entry.data.get(CONF_BMX_INTEGRATIONS) or {})
    events = dict(entry.data.get(CONF_BMX_EVENTS) or {})
    wanted = binding_names()
    for tenant in coordinator.tenants:
        # A webhook recorded with fewer events (calls only, from an earlier version) gets replaced
        current = linked.get(tenant.id) if events.get(tenant.id) == wanted else None
        linked[tenant.id] = await api.ensure_call_webhook(
            tenant.id, tenant_url(base, tenant.id), entry.data[CONF_WEBHOOK_SECRET], current=current
        )
        events[tenant.id] = wanted
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_WEBHOOK_URL: base, CONF_BMX_INTEGRATIONS: linked, CONF_BMX_EVENTS: events}
    )
    _LOGGER.info("ButterflyMX call webhook active for %d tenant(s)", len(linked))


async def async_remove_call_webhook(hass: HomeAssistant, entry: ButterflyMXConfigEntry, client: Any) -> None:
    """Delete the ButterflyMX integrations and the cloudhook. Logs, never raises."""
    linked: dict[str, str] = entry.data.get(CONF_BMX_INTEGRATIONS) or {}
    if linked and client is not None:
        api = TenantWebhooks(client, async_get_clientsession(hass))
        for tenant_id, integration_id in linked.items():
            try:
                await api.delete(tenant_id, integration_id)
            except Exception:  # noqa: BLE001
                _LOGGER.warning(
                    "Couldn't delete ButterflyMX webhook integration %s on tenant %s; "
                    "delete it with DELETE /v4/tenants/%s/integrations/%s",
                    integration_id,
                    tenant_id,
                    tenant_number(tenant_id),
                    integration_id,
                    exc_info=True,
                )
    webhook_id = entry.data.get(CONF_WEBHOOK_ID)
    if webhook_id and "cloud" in hass.config.components:
        try:
            await _cloud().async_delete_cloudhook(hass, webhook_id)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("No cloudhook to delete for %s", webhook_id, exc_info=True)


# Fields only a door release carries, and the names a door release goes by. A delivery
# with any of them is a door release wherever they sit in it, and never a call: the
# call parsing below accepts nearly anything with an id.
RELEASE_FIELDS = (
    "release_method",  # the live deliveries: a flat record with these two, not the documented envelope
    "door_release_type",
    "release_status",  # the documented example
    "entry_method",
    "releaseMethod",
    "doorReleaseType",
    "releaseStatus",
    "entryMethod",
)
RELEASE_LABELS = ("door_release", "door_releases", "doorRelease", "DoorRelease")
_LABEL_KEYS = ("resource_type", "resourceType", "type")
# A call has to say so: a "call" label, or a field only a call has. An id alone isn't enough,
# since the same webhook also delivers door releases (each one used to ring as a call).
CALL_LABELS = ("call", "calls", "Call")
CALL_FIELDS = ("guid", "notification_type", "panel_name", "source_name", "device_name", "notificationType", "panelName")
# Values worth showing when logging a delivery's shape; everything else becomes its type.
_SHAPE_VALUES = ("resource_type", "resourceType", "type", "action")


def _dicts(value: Any, depth: int = 3) -> Any:
    """`value` and the dicts nested in it (in lists too), outermost first, up to `depth` levels."""
    if isinstance(value, list):
        for item in value:
            yield from _dicts(item, depth)
        return
    if not isinstance(value, dict):
        return
    yield value
    if depth:
        for child in value.values():
            yield from _dicts(child, depth - 1)


def _release_part(body: Any) -> dict[str, Any] | None:
    """The part of a delivery that holds a door release, wherever it is; None if it isn't one."""
    labelled = None
    for part in _dicts(body):
        if any(key in part for key in RELEASE_FIELDS):
            return part
        if labelled is None and any(part.get(key) in RELEASE_LABELS for key in _LABEL_KEYS):
            inner = next((part[k] for k in ("data", "attributes") if isinstance(part.get(k), dict)), None)
            labelled = inner if inner is not None else part
    if labelled is None and isinstance(body, dict):
        labelled = next((body[k] for k in RELEASE_LABELS if isinstance(body.get(k), dict)), None)
    return labelled


def delivery_shape(body: Any, depth: int = 4) -> Any:
    """A delivery with its values replaced by their types (except event names), safe to log."""
    if isinstance(body, dict):
        if depth == 0:
            return "{...}"
        return {
            key: value if key in _SHAPE_VALUES and isinstance(value, str) else delivery_shape(value, depth - 1)
            for key, value in body.items()
        }
    if isinstance(body, list):
        return [delivery_shape(body[0], depth - 1)] if body else []
    return type(body).__name__


def extract_call(body: Any) -> dict[str, str | None] | None:
    """Pull call details out of a delivery. Returns None for non-call events.

    Documented envelope: {"event": {"resource_type": "call", "action": "create", "data": {...}}}.
    Older deliveries put the call at the top level or under "call"; those are accepted too.
    A delivery has to be labelled a call or carry a call-only field; a door release is never a call.
    """
    if not isinstance(body, dict) or _release_part(body) is not None:
        return None
    event = body["event"] if isinstance(body.get("event"), dict) else body
    if event.get("resource_type") not in (None, "call"):
        return None
    if isinstance(event.get("data"), dict):
        data = event["data"]
    elif isinstance(event.get("call"), dict):
        data = event["call"]
    else:
        data = event
    call_id, guid = data.get("id"), data.get("guid")
    if call_id is None and guid is None:
        return None
    labelled = any(part.get(key) in CALL_LABELS for part in (body, event) for key in _LABEL_KEYS)
    if not labelled and not any(key in data for key in CALL_FIELDS):
        return None

    def upper(value: Any) -> str | None:
        return str(value).upper() if value else None

    return {
        "id": str(call_id) if call_id is not None else None,
        "guid": guid,
        "status": upper(data.get("status") or body.get("status")) or "INITIALIZING",
        "type": upper(data.get("notification_type")),
        "device": data.get("panel_name") or data.get("source_name") or data.get("device_name"),
        "logged_at": data.get("logged_at") or data.get("created_at"),
        "image_url": data.get("image_url") or data.get("medium_url") or data.get("thumb_url"),
    }


def extract_door_release(body: Any) -> dict[str, str | None] | None:
    """Pull door-release details out of a delivery. Returns None for anything else.

    Live deliveries are a flat record: {"id", "logged_at", "release_method", "door_release_type",
    "access_point_id", "panel_id", "call_guid", "name", "image_url", ...}; `call_guid` is set when
    the door was opened from a call. The documented envelope is different:
    {"event": {"resource_type": "door_release", "action": "create", "data": {"id", "logged_at",
    "access_point", "entry_method", "release_status", "name", "image_url"}}}. Both are read, as
    are the fields under another key or in camelCase.
    """
    data = _release_part(body)
    if data is None:
        return None

    def text(*keys: str) -> str | None:
        for key in keys:
            value = data.get(key)
            if value not in (None, "") and not isinstance(value, (dict, list)):
                return str(value)
        return None

    return {
        "release_id": text("id", "release_id", "releaseId"),
        "logged_at": text("logged_at", "created_at", "loggedAt", "createdAt"),
        "access_point": text("access_point", "access_point_id", "access_point_name", "accessPoint", "accessPointId"),
        "entry_method": text("release_method", "entry_method", "releaseMethod", "entryMethod"),
        "release_status": text("release_status", "releaseStatus"),
        "release_type": text("door_release_type", "doorReleaseType"),
        "call_guid": text("call_guid", "callGuid"),
        "name": text("name"),
        "image_url": text("image_url", "imageUrl"),
    }


def _make_handler(entry: ButterflyMXConfigEntry, coordinator: ButterflyMXCoordinator):
    async def handle(hass: HomeAssistant, webhook_id: str, request: Request) -> Response:
        expected = entry.data.get(CONF_WEBHOOK_SECRET) or ""
        given = request.headers.get(WEBHOOK_SECRET_HEADER, "")
        if not expected or not hmac.compare_digest(given.encode(), expected.encode()):
            _LOGGER.warning("Rejected a ButterflyMX webhook delivery without the right secret")
            return Response(status=401)

        number = request.query.get(WEBHOOK_TENANT_PARAM)
        tenants = coordinator.tenants
        tenant = next((t for t in tenants if number and tenant_number(t.id) == number), None)
        if tenant is None and number is None and len(tenants) == 1:
            tenant = tenants[0]
        if tenant is None:
            return Response(status=404)

        try:
            body = await request.json()
        except ValueError:
            body = None
        _LOGGER.debug("ButterflyMX delivery: %s", json.dumps(delivery_shape(body)))
        release = extract_door_release(body)
        if release is not None:
            _LOGGER.debug(
                "ButterflyMX door release %s at access point %s (%s, %s)",
                release["release_id"],
                release["access_point"],
                release["entry_method"],
                release["release_status"],
            )
            async_dispatcher_send(
                hass, SIGNAL_WEBHOOK_DOOR_RELEASE.format(entry_id=entry.entry_id, tenant_id=tenant.id), release
            )
        call = extract_call(body) if release is None else None
        if call is not None:
            async_dispatcher_send(hass, SIGNAL_WEBHOOK_CALL.format(entry_id=entry.entry_id, tenant_id=tenant.id), call)
        elif release is None:
            # Not rung: if it was a call after all, the refresh below finds it
            _LOGGER.warning(
                "ButterflyMX sent a webhook delivery that is neither a call nor a door release; "
                "please report its shape: %s",
                json.dumps(delivery_shape(body)),
            )
        # Fetch full details (image, door name) now rather than at the next poll
        entry.async_create_background_task(hass, coordinator.async_request_refresh(), "butterflymx_refresh")
        return Response(status=200)

    return handle
