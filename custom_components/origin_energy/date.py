"""The day the Manual-mode import buttons pull in."""
from __future__ import annotations

from datetime import date

from homeassistant.components.date import DateEntity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import OriginEnergyConfigEntry, OriginEnergyCoordinator
from .sensor import _device_info


async def async_setup_entry(
    hass,
    entry: OriginEnergyConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    async_add_entities([OriginEnergyImportDate(entry.runtime_data)])


class OriginEnergyImportDate(
    CoordinatorEntity[OriginEnergyCoordinator], DateEntity, RestoreEntity
):
    """Which local day the import buttons replace. Defaults to yesterday."""

    _attr_has_entity_name = True
    _attr_translation_key = "import_date"
    _attr_icon = "mdi:calendar-import"

    def __init__(self, coordinator: OriginEnergyCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.agreement_id}_import_date"
        self._attr_device_info = _device_info(coordinator)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None:
            try:
                self.coordinator.import_day = date.fromisoformat(last.state)
            except ValueError:
                pass  # "unknown"/"unavailable": keep the default

    @property
    def available(self) -> bool:
        return self.coordinator.manual_mode

    @property
    def native_value(self) -> date:
        return self.coordinator.import_day

    async def async_set_value(self, value: date) -> None:
        self.coordinator.import_day = value
        self.async_write_ha_state()
