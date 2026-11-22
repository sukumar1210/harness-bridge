from __future__ import annotations

import json
import logging
import os
import stat
import time
from pathlib import Path

from harness_bridge.core.exceptions import BridgeLinkAuthenticationError
from harness_bridge.core.types import StoredCredentials

logger = logging.getLogger("harness-bridge.credentials")

DEFAULT_CREDENTIALS_PATH = Path.home() / ".harness-bridge" / "credentials.json"


def get_credentials_path() -> Path:
    """Return the resolved path to credentials.json."""
    custom_path = os.environ.get("HARNESS_BRIDGE_CREDENTIALS_FILE")
    if custom_path:
        return Path(custom_path).expanduser().resolve()
    return DEFAULT_CREDENTIALS_PATH


def load_link_credentials() -> StoredCredentials:
    """Load Bridge-Link authentication credentials.

    Checks:
    1. `HARNESS_BRIDGE_LINK_TOKEN` environment variable (headless/CI override).
    2. `~/.harness-bridge/credentials.json` with strict POSIX 0600 permission checks.

    Raises:
        BridgeLinkAuthenticationError: If credentials are missing, invalid, or expired.
    """
    env_token = os.environ.get("HARNESS_BRIDGE_LINK_TOKEN")
    if env_token:
        account_id = os.environ.get("HARNESS_BRIDGE_ACCOUNT_ID", "headless_account")
        tenant_id = os.environ.get("HARNESS_BRIDGE_TENANT_ID", "default_tenant")
        return StoredCredentials(
            access_token=env_token.strip(),
            account_id=account_id,
            tenant_id=tenant_id,
            expires_at=time.time() + 86400 * 365,
            device_name=os.uname().nodename if hasattr(os, "uname") else "headless",
        )

    cred_file = get_credentials_path()
    if not cred_file.exists():
        raise BridgeLinkAuthenticationError(
            f"Bridge-Link credentials not found at {cred_file}. "
            "Please authenticate via 'harness-bridge setup --mode bridge-link' or set HARNESS_BRIDGE_LINK_TOKEN."
        )

    # Check and enforce 0600 permissions on POSIX
    if os.name == "posix":
        file_mode = cred_file.stat().st_mode & 0o777
        if file_mode != 0o600:
            logger.warning(
                "Credentials file has insecure permissions (%s). Enforcing 0600.",
                oct(file_mode),
            )
            try:
                os.chmod(cred_file, stat.S_IRUSR | stat.S_IWUSR)
            except Exception as e:
                logger.error("Failed to tighten credentials permissions: %s", e)

    try:
        data = json.loads(cred_file.read_text(encoding="utf-8"))
        creds = StoredCredentials(**data)
    except Exception as e:
        raise BridgeLinkAuthenticationError(f"Failed to parse credentials file: {e}") from e

    if creds.expires_at <= time.time():
        raise BridgeLinkAuthenticationError(
            "Bridge-Link access token has expired. "
            "Please re-authenticate via 'harness-bridge setup --mode bridge-link'."
        )

    return creds


def save_link_credentials(
    access_token: str,
    account_id: str,
    tenant_id: str,
    expires_at: float,
    device_name: str | None = None,
    path: Path | None = None,
) -> Path:
    """Save credentials to disk with strict 0600 permissions."""
    target_path = path or get_credentials_path()
    target_path.parent.mkdir(parents=True, exist_ok=True)

    payload = StoredCredentials(
        access_token=access_token,
        account_id=account_id,
        tenant_id=tenant_id,
        expires_at=expires_at,
        device_name=device_name,
    ).model_dump()

    # Write file atomically or directly with 0600
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    mode = stat.S_IRUSR | stat.S_IWUSR  # 0600
    fd = os.open(target_path, flags, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)

    if os.name == "posix":
        os.chmod(target_path, 0o600)

    return target_path
