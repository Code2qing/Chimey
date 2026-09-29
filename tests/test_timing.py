from src.utils.timing import format_duration


def test_format_duration():
    assert format_duration(-1.0) == "0.0ms"
    assert format_duration(0.0) == "0.0ms"
    assert format_duration(0.003) == "3.0ms"
    assert format_duration(0.0456) == "45.6ms"
    assert format_duration(0.5) == "500.0ms"
    assert format_duration(0.999) == "999.0ms"
    assert format_duration(1.0) == "1.00s"
    assert format_duration(1.234) == "1.23s"
    assert format_duration(15.678) == "15.68s"
