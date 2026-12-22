"""Constants for MyHeat."""

from homeassistant.const import CONF_API_KEY  # noqa: F401
from homeassistant.const import CONF_DEVICE_ID  # noqa: F401
from homeassistant.const import CONF_NAME  # noqa: F401
from homeassistant.const import CONF_USERNAME  # noqa: F401
from homeassistant.const import Platform

# Base component constants
NAME = "MyHeat.net"
DOMAIN = "myheat"
DOMAIN_DATA = f"{DOMAIN}_data"
VERSION = "10.10"

ATTRIBUTION = "https://myheat.net"
MANUFACTURER = "https://myheat.net"

ISSUE_URL = "https://github.com/Kabzbz/hass-myheat-local/issues"


# Local API config keys
CONF_LOCAL_ENABLED = "local_enabled"
CONF_LOCAL_ONLY = "local_only"
CONF_LOCAL_HOST = "local_host"
CONF_LOCAL_LOGIN = "local_login"
CONF_LOCAL_PASSWORD = "local_password"
CONF_LOCAL_PROTOCOL = "local_protocol"
CONF_LOCAL_POLL_INTERVAL = "local_poll_interval"
CONF_LOCAL_TIMEOUT = "local_timeout"
CONF_BURNER_POLL_INTERVAL = "burner_poll_interval"
CONF_CLOUD_TIMEOUT = "cloud_timeout"
CONF_GAS_RATE = "gas_rate"  # m³/h while the burner runs; 0 = no gas estimate
# Boiler gas flow at 0 % and 100 % modulation, m³/h (from the boiler passport).
# When both are set, gas is counted from the modulation; 0 = not set.
CONF_GAS_RATE_MIN = "gas_rate_min"
CONF_GAS_RATE_MAX = "gas_rate_max"
# Wanted room temperature, °C, for the curve advice; 0 = the room thermostat's goal
CONF_ROOM_TARGET = "room_target"

# Stable per-device key used as basis for entity unique_id (survives entry re-create).
# For cloud entries it equals str(device_id); for local-only entries — f"local_{serial}".
CONF_DEVICE_KEY = "device_key"

DEFAULT_LOCAL_HOST = "192.168.1.50"
DEFAULT_LOCAL_LOGIN = "myheat"
DEFAULT_LOCAL_PASSWORD = "myheat"
DEFAULT_LOCAL_PROTOCOL = "http"
DEFAULT_LOCAL_POLL_INTERVAL = 30   # seconds; controller is slow, don't go below 15
DEFAULT_CLOUD_POLL_INTERVAL = 30   # seconds
# The cloud usually answers fast but sometimes hangs for 10+ s; giving up too
# early flips the source to local, which has no modulation or weather.
DEFAULT_CLOUD_TIMEOUT = 20         # seconds per request
DEFAULT_LOCAL_TIMEOUT = 30         # seconds per request
DEFAULT_BURNER_POLL_INTERVAL = 15  # seconds; fast local burner tracking

# The controller often misses a request. Only this many misses in a row make
# a local poll fail (HA logs an error, entities turn unavailable); shorter
# streaks keep the last data and log at debug.
MISSES_BEFORE_ERROR = 3

LOCAL_PROTOCOLS = ["http", "https"]

SOURCE_CLOUD = "cloud"
SOURCE_LOCAL = "local"
SOURCE_OFFLINE = "offline"

# Device classes
BINARY_SENSOR_DEVICE_CLASS = "connectivity"

# Platforms
BINARY_SENSOR = "binary_sensor"
SENSOR = "sensor"
SWITCH = "switch"

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.CLIMATE,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.WATER_HEATER,
]

# Defaults
DEFAULT_NAME = DOMAIN


STARTUP_MESSAGE = f"""
-------------------------------------------------------------------
{NAME}
Version: {VERSION}
This is a custom integration!
If you have any issues with this you need to open an issue here:
{ISSUE_URL}
-------------------------------------------------------------------
"""
