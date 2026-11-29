import hotkey_agent


def test_version() -> None:
    assert hotkey_agent.__version__.count(".") == 2
