"""Sensors for umeter.nl."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import UnitOfEnergy, UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .client import UmeterSnapshot
from .const import CONFIGURATION_URL, DOMAIN, MANUFACTURER
from .coordinator import UmeterCoordinator


@dataclass(frozen=True, kw_only=True)
class UmeterSensorEntityDescription(SensorEntityDescription):
    """Describes an umeter.nl sensor and how to read its value."""

    value_fn: Callable[[UmeterSnapshot], float | None]
    exists_fn: Callable[[UmeterSnapshot], bool] = lambda snapshot: True


def _has_return(snapshot: UmeterSnapshot) -> bool:
    """Return sensors exist whenever the meter reports the counters.

    Note ``is not None`` rather than truthiness: a meter that has returned 0.0 kWh
    so far does report production, and ``bool(0.0)`` would hide its entities
    forever because registration only happens at setup.
    """
    return snapshot.electricity_return_total is not None


def _has_gas_meter(snapshot: UmeterSnapshot) -> bool:
    """Gas capability comes from the address, not from a poll's success.

    Gating on ``gas_total`` meant a single transient gas failure during the first
    refresh left the entity unregistered until the integration was reloaded.
    ``has_gas`` is a property of the metering point, so the entity is registered and
    simply reports unavailable until readings arrive.
    """
    return snapshot.address.has_gas


def _has_tariff(value_fn: Callable[[UmeterSnapshot], float | None]) -> Callable[
    [UmeterSnapshot], bool
]:
    return lambda snapshot: value_fn(snapshot) is not None


# All electricity/gas counters are *cumulative meter readings* in kWh / m3,
# derived from the absolute reading at the start of the requested window plus
# the sum of the per-period deltas. They only ever increase, so they are
# ``total_increasing`` and accepted by the Energy dashboard as long-term
# statistics. Tariffs are momentary prices and are deliberately not totals.
SENSOR_DESCRIPTIONS: tuple[UmeterSensorEntityDescription, ...] = (
    UmeterSensorEntityDescription(
        key="electricity_consumption",
        translation_key="electricity_consumption",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=3,
        icon="mdi:transmission-tower-import",
        value_fn=lambda snapshot: snapshot.electricity_consumption_total,
    ),
    UmeterSensorEntityDescription(
        key="electricity_consumption_peak",
        translation_key="electricity_consumption_peak",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=3,
        icon="mdi:weather-sunny",
        value_fn=lambda snapshot: snapshot.electricity_consumption_peak,
    ),
    UmeterSensorEntityDescription(
        key="electricity_consumption_off_peak",
        translation_key="electricity_consumption_off_peak",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=3,
        icon="mdi:weather-night",
        value_fn=lambda snapshot: snapshot.electricity_consumption_off_peak,
    ),
    UmeterSensorEntityDescription(
        key="electricity_return",
        translation_key="electricity_return",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=3,
        icon="mdi:solar-power",
        value_fn=lambda snapshot: snapshot.electricity_return_total,
        exists_fn=_has_return,
    ),
    UmeterSensorEntityDescription(
        key="electricity_return_peak",
        translation_key="electricity_return_peak",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=3,
        icon="mdi:solar-power-variant",
        value_fn=lambda snapshot: snapshot.electricity_return_peak,
        exists_fn=_has_return,
    ),
    UmeterSensorEntityDescription(
        key="electricity_return_off_peak",
        translation_key="electricity_return_off_peak",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=3,
        icon="mdi:solar-power-variant-outline",
        value_fn=lambda snapshot: snapshot.electricity_return_off_peak,
        exists_fn=_has_return,
    ),
    UmeterSensorEntityDescription(
        key="gas_consumption",
        translation_key="gas_consumption",
        device_class=SensorDeviceClass.GAS,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfVolume.CUBIC_METERS,
        suggested_display_precision=3,
        icon="mdi:fire",
        value_fn=lambda snapshot: snapshot.gas_total,
        exists_fn=_has_gas_meter,
    ),
    UmeterSensorEntityDescription(
        key="tariff_peak",
        translation_key="tariff_peak",
        native_unit_of_measurement="EUR/kWh",
        suggested_display_precision=5,
        icon="mdi:cash",
        value_fn=lambda snapshot: snapshot.address.price_peak,
        exists_fn=_has_tariff(lambda snapshot: snapshot.address.price_peak),
    ),
    UmeterSensorEntityDescription(
        key="tariff_off_peak",
        translation_key="tariff_off_peak",
        native_unit_of_measurement="EUR/kWh",
        suggested_display_precision=5,
        icon="mdi:cash",
        value_fn=lambda snapshot: snapshot.address.price_off_peak,
        exists_fn=_has_tariff(lambda snapshot: snapshot.address.price_off_peak),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the umeter.nl sensors."""
    coordinator: UmeterCoordinator = entry.runtime_data
    snapshot = coordinator.data
    async_add_entities(
        UmeterSensor(coordinator, description)
        for description in SENSOR_DESCRIPTIONS
        if snapshot is None or description.exists_fn(snapshot)
    )


class UmeterSensor(CoordinatorEntity[UmeterCoordinator], SensorEntity):
    """A sensor that reads one value from the coordinator snapshot."""

    entity_description: UmeterSensorEntityDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: UmeterCoordinator,
        description: UmeterSensorEntityDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        address = coordinator.address
        account = coordinator.config_entry.unique_id or address.account_id
        self._attr_unique_id = f"{account}_{address.ean}_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, address.ean)},
            name=address.label,
            manufacturer=MANUFACTURER,
            model="P1 slimme meter (umeter.nl)",
            configuration_url=CONFIGURATION_URL,
        )

    @property
    def native_value(self) -> float | None:
        """Return the current value."""
        if self.coordinator.data is None:
            return None
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, str] | None:
        """Expose when the underlying reading was last refreshed."""
        snapshot = self.coordinator.data
        if snapshot is None:
            return None
        attributes: dict[str, str] = {}
        if snapshot.begin_date:
            attributes["meter_reading_date"] = snapshot.begin_date
        if snapshot.period_end:
            attributes["last_period_end"] = dt_util.as_local(
                snapshot.period_end
            ).isoformat()
        if snapshot.gas_source:
            attributes["gas_source"] = snapshot.gas_source
        return attributes or None
