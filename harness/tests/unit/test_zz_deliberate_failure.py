def test_deliberate_failure() -> None:
    raise AssertionError("PBH-39: tried once on a branch to see CI fail")
