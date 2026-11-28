"""Manual-mode import buttons for Origin Energy.

In Manual mode nothing is imported automatically. These two buttons pull in
the day chosen on the "Day to import" date entity from one source and replace
that whole day with it (see OriginEnergyCoordinator.async_import_day). They
are unavailable in Auto mode.
"""
from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import OriginEnergyConfigEntry, OriginEnergyCoordinator
from .sensor import _device_info

SOURCES = ("origin", "united_energy")


async def async_setup_entry(
    hass,
    entry: OriginEnergyConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    async_add_entities(
        OriginEnergyImportButton(entry.runtime_data, source) for source in SOURCES
    )


class OriginEnergyImportButton(CoordinatorEntity[OriginEnergyCoordinator], ButtonEntity):
    """Replace the chosen day with one source's data."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:database-import"

    def __init__(self, coordinator: OriginEnergyCoordinator, source: str) -> None:
        super().__init__(coordinator)
        self._source = source
        self._attr_translation_key = f"import_{source}"
        self._attr_unique_id = f"{coordinator.agreement_id}_import_{source}"
        self._attr_device_info = _device_info(coordinator)

    @property
    def available(self) -> bool:
        return self.coordinator.manual_mode

    async def async_press(self) -> None:
        await self.coordinator.async_import_day(self.coordinator.import_day, self._source)
