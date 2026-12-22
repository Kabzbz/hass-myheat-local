import pytest

# habluetooth 10 dropped recover_adapter, while the Home Assistant test package
# still patches it for every test and does not pin the library.
try:
    import habluetooth.util as _bt_util
except ImportError:
    pass
else:
    if not hasattr(_bt_util, "recover_adapter"):
        _bt_util.recover_adapter = None


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield
