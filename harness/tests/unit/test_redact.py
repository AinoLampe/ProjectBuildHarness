"""No credential reaches the page (PBH-28)."""

from harness.redact import redact


def test_values_of_credential_variables_and_known_shapes_are_removed() -> None:
    environ = {"MY_API_KEY": "value-of-the-key", "SHORT_TOKEN": "a", "HOME": "/home/someone"}

    shown = redact(
        "failed with value-of-the-key in /home/someone: sk-ant-abcdefgh123, "
        "Authorization: Bearer abc.def.ghijk, https://user:pass@host/x "
        "https://ghp_abcdef@host/y",
        environ,
    )

    assert shown == (
        "failed with [removed] in /home/someone: [removed], "
        "Authorization: Bearer [removed], https://[removed]@host/x "
        "https://[removed]@host/y"
    )
