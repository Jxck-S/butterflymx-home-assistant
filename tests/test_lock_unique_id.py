"""Door locks are keyed per tenant, so accounts that share a door each get a lock."""

from unittest.mock import AsyncMock, MagicMock, patch

from butterflymx import Door, TenantOverview
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.butterflymx.const import CONF_EMAIL, CONF_PASSWORD, CONF_TOKENS, DOMAIN

from .conftest import PASSWORD, TOKENS


def make_client(tenant_id: str, tenant_name: str, door_ids: dict[str, str]) -> MagicMock:
    client = MagicMock()
    client.tokens = TOKENS
    client.login = AsyncMock()
    client.close = AsyncMock()
    tenant = MagicMock()
    tenant.id = tenant_id
    tenant.name = tenant_name
    tenant.get_overview = AsyncMock(
        side_effect=lambda: TenantOverview(
            doors=[
                Door({"id": door_id, "name": name, "online": True}, tenant_id=tenant_id, client=client)
                for door_id, name in door_ids.items()
            ]
        )
    )
    client.get_tenants = AsyncMock(return_value=[tenant])
    return client


def add_entry(hass, email: str) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=email,
        unique_id=email,
        data={CONF_EMAIL: email, CONF_PASSWORD: PASSWORD, CONF_TOKENS: TOKENS},
    )
    entry.add_to_hass(hass)
    return entry


async def test_accounts_sharing_a_door_each_get_a_lock(hass):
    """Two accounts that can both open a door get one lock each, not just the first."""
    clients = {
        "a@example.com": make_client("tenant-a", "Alice", {"ap-1": "Guest Gate", "ap-2": "Resident Gate"}),
        "b@example.com": make_client("tenant-b", "Bob", {"ap-1": "Guest Gate"}),
    }
    entries = [add_entry(hass, email) for email in clients]

    def factory(email, *args, **kwargs):
        return clients[email]

    with patch("custom_components.butterflymx.ButterflyMXClient", side_effect=factory):
        # Setting up the first entry loads every entry of the domain.
        assert await hass.config_entries.async_setup(entries[0].entry_id)
        await hass.async_block_till_done()

    assert hass.states.get("lock.alice_guest_gate") is not None
    assert hass.states.get("lock.alice_resident_gate") is not None
    assert hass.states.get("lock.bob_guest_gate") is not None

    registry = er.async_get(hass)
    unique_ids = {e.unique_id for e in registry.entities.values() if e.domain == "lock"}
    assert unique_ids == {
        "butterflymx_door_tenant-a_ap-1",
        "butterflymx_door_tenant-a_ap-2",
        "butterflymx_door_tenant-b_ap-1",
    }


async def test_legacy_unique_id_is_migrated_and_entity_id_kept(hass, config_entry, mock_client):
    """A lock registered with the old `butterflymx_door_<door>` ID keeps its entity ID."""
    registry = er.async_get(hass)
    legacy = registry.async_get_or_create(
        "lock",
        DOMAIN,
        "butterflymx_door_ap-1",
        config_entry=config_entry,
        suggested_object_id="unit_101_front_lobby",
    )
    assert legacy.entity_id == "lock.unit_101_front_lobby"

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    migrated = registry.async_get("lock.unit_101_front_lobby")
    assert migrated.unique_id == "butterflymx_door_tenant-1_ap-1"
    assert registry.async_get_entity_id("lock", DOMAIN, "butterflymx_door_ap-1") is None
    assert hass.states.get("lock.unit_101_front_lobby") is not None
    # no duplicate was created for the same door
    assert [e.entity_id for e in registry.entities.values() if e.domain == "lock"].count(
        "lock.unit_101_front_lobby"
    ) == 1
    assert len([e for e in registry.entities.values() if e.domain == "lock"]) == 2
