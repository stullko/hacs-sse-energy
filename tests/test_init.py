"""Config entry migration."""
import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

from custom_components.sse_energy import async_migrate_entry  # noqa: E402
from custom_components.sse_energy.const import (  # noqa: E402
    CONF_POINT,
    CONF_STATISTICS_SUFFIX,
    CONF_VAT,
    DOMAIN,
)


def _entry(hass, point="ELECTRICITY_AAA", **options):
    entry = MockConfigEntry(domain=DOMAIN, unique_id=point, data={CONF_POINT: point}, options=options)
    entry.add_to_hass(hass)
    return entry


@pytest.mark.parametrize(("stored", "expected"), [(1.23, 1.19), (1.2, 1.2), (1.19, 1.19)])
async def test_migration_fixes_only_the_old_default_vat(hass, stored, expected):
    entry = _entry(hass, **{CONF_VAT: stored})
    assert await async_migrate_entry(hass, entry)
    assert entry.options[CONF_VAT] == expected
    assert (entry.version, entry.minor_version) == (1, 2)


async def test_migration_without_stored_vat(hass):
    entry = _entry(hass)
    assert await async_migrate_entry(hass, entry)
    assert CONF_VAT not in entry.options


async def test_migration_separates_statistics_of_further_points(hass):
    first, second = _entry(hass), _entry(hass, "ELECTRICITY_BBB")
    # setup order is not guaranteed
    assert await async_migrate_entry(hass, second)
    assert await async_migrate_entry(hass, first)
    assert first.data[CONF_STATISTICS_SUFFIX] == ""
    assert second.data[CONF_STATISTICS_SUFFIX] == "bbb"


async def test_newer_major_version_is_refused(hass):
    entry = MockConfigEntry(domain=DOMAIN, version=2, data={})
    entry.add_to_hass(hass)
    assert not await async_migrate_entry(hass, entry)
