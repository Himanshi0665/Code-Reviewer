from pricing import apply_discount


def test_apply_discount():
    assert apply_discount(100.0, 10) == 90.0


def test_apply_zero_discount():
    assert apply_discount(50.0, 0) == 50.0
