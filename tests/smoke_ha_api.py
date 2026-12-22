"""Import the integration under a real Home Assistant and check the HA API it uses.

For HA versions the pytest plugin does not support yet (CI runs it there):
    python tests/smoke_ha_api.py
Not collected by pytest (no test_ prefix). Fails on any "deprecated" warning
about the integration, or when the temperature members don't match this HA.
"""

import logging
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
records: list[logging.LogRecord] = []


class _Keep(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        records.append(record)


logging.basicConfig(level=logging.WARNING)
logging.getLogger().addHandler(_Keep())

from homeassistant.components.climate import ClimateEntity  # noqa: E402
from homeassistant.components.water_heater import WaterHeaterEntity  # noqa: E402
from homeassistant.const import __version__ as ha_version  # noqa: E402

from custom_components.myheat import (  # noqa: E402,F401
    binary_sensor,
    climate,
    config_flow,
    curves,
    diagnostics,
    inputs,
    issues,
    select,
    sensor,
    water_heater,
    writes,
)


def main() -> int:
    ok = True
    print("HA", ha_version)
    for module, base, cls in (
        (climate, ClimateEntity, climate.MhEnvClimate),
        (water_heater, WaterHeaterEntity, water_heater.MhEnvWaterHeater),
    ):
        native = hasattr(base, "native_target_temperature")
        entity = object.__new__(cls)
        entity._set_temperatures(20.5, 22.0)
        if native:
            got = (entity.native_current_temperature, entity.native_target_temperature,
                   entity.native_temperature_unit)
        else:
            got = (entity.current_temperature, entity.target_temperature,
                   entity.temperature_unit)
        good = module._NATIVE is native and got == (20.5, 22.0, "°C")
        ok = ok and good
        print(f"{cls.__name__}: native={module._NATIVE} (HA: {native}) -> {got}",
              "OK" if good else "FAIL")

    deprecated = [r.getMessage() for r in records if "deprecated" in r.getMessage().lower()]
    for message in deprecated:
        print("DEPRECATED:", message)
    ok = ok and not deprecated
    print("RESULT:", "OK" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
