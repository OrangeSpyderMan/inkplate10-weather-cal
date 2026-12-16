import re


INSTANCE_ID_PATTERN = re.compile(r"^[a-z0-9]{6}$")
LEGACY_CLIENT_IDS = {
    "diagnostics": "inkplate-diagnostics-server",
    "weather": "inkplate-weather-server",
}


def mqtt_client_id(role, instance_id=None):
    if role not in LEGACY_CLIENT_IDS:
        raise ValueError(f"unknown MQTT client role: {role}")
    if instance_id is None or str(instance_id).strip() == "":
        return LEGACY_CLIENT_IDS[role]

    value = str(instance_id).strip()
    if not INSTANCE_ID_PATTERN.fullmatch(value):
        raise ValueError(
            "MQTT instance ID must contain six lowercase base-36 characters"
        )
    prefix = "inkplate-diag" if role == "diagnostics" else "inkplate-weather"
    return f"{prefix}.{value}"


def configure_transport(client, role):
    """Use separate credentials for the snapshot publisher and device listener."""
    import os
    prefix = f"MQTT_{role.upper()}_"
    username = os.environ.get(prefix + "USERNAME")
    if username:
        client.username_pw_set(username, os.environ.get(prefix + "PASSWORD"))
    if os.environ.get(prefix + "TLS", "").lower() in ("1", "true", "yes"):
        client.tls_set()
