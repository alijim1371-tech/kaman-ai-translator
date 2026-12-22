import ssl

def secure_ssl_context():
    return ssl.create_default_context()

def normalize_tunnel(value=None):
    if not isinstance(value, dict):
        value = {}
    return {
        "mode": value.get("mode", "direct"),
        "psiphon": False,
        "region": "",
        "local_tunnel": False,
    }
