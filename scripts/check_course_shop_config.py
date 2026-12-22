"""Compare resolved Compose inputs before an authorized shop start. Never emit values."""

import json
import subprocess

SHARED = {
    "BOT_TOKEN",
    "BOT_USERNAME",
    "DATABASE_URL",
    "MINI_APP_URL",
    "PAID_COURSE_ENABLED",
    "COURSE_SALES_PAUSED",
    "COURSE_SHOP_ORIGIN",
    "COURSE_PILOT_IDS",
    "COURSE_SELLER",
    "COURSE_OFFER_URL",
    "COURSE_PRIVACY_URL",
    "ROBOKASSA_MERCHANT_LOGIN",
    "ROBOKASSA_PASSWORD_1",
    "ROBOKASSA_PASSWORD_2",
}
DEFAULTS = {"PAID_COURSE_ENABLED": "false", "COURSE_SALES_PAUSED": "false"}


def mismatches(config):
    services = config["services"]
    shop = services["shop"]["environment"]
    if not isinstance(shop, dict) or set(shop) != SHARED:
        raise ValueError("unexpected shop environment")
    if not all(isinstance(value, str) for value in shop.values()):
        raise ValueError("unresolved shop setting")
    conflicts = set()
    for service in ("app", "web"):
        env = services[service]["environment"]
        if not isinstance(env, dict):
            raise TypeError("unresolved environment")
        # Settings are case-insensitive, whereas Compose interpolation is case-sensitive.
        conflicts.update(key.upper() for key in env if key.upper() in SHARED and key not in SHARED)
        for key in SHARED:
            if env.get(key, DEFAULTS.get(key, "")) != shop[key]:
                conflicts.add(key)
    return sorted(conflicts)


def main() -> int:
    try:
        # Keep the effective configuration and diagnostics in memory. An invalid
        # .env or Compose override may put sensitive values in either stream.
        result = subprocess.run(
            ["docker", "compose", "--profile", "shop", "config", "--format", "json"],
            capture_output=True,
            check=True,
            timeout=15,
        )
        conflicts = mismatches(json.loads(result.stdout))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, RecursionError):
        print("UNVERIFIED")
        return 1
    if conflicts:
        print("MISMATCH", *conflicts)
        return 1
    print("MATCH")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
