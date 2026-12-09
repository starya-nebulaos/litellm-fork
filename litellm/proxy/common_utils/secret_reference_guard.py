"""
Guard against secret references (``os.environ/<VAR>``, ``oidc/<provider>/...``)
in values that come from the DB.

``get_secret()`` turns these references into process-environment values,
secret-manager values or OIDC tokens. That is only safe for server-side
configuration (config.yaml) written by the operator. A model row in the DB is
written through ``/model/new`` / ``/model/update`` (or ``/credentials``) and can
be controlled by a tenant, so resolving references there lets a caller point
``api_key: os.environ/LITELLM_MASTER_KEY`` at an ``api_base`` they own and
exfiltrate the proxy's secrets.

Default: references from the DB/API are never resolved. Operators who really
need the legacy behaviour can opt in with ``LITELLM_ALLOW_DB_SECRET_REFS=true``.
"""

import os
from collections.abc import Mapping, Sequence
from typing import Final

ALLOW_DB_SECRET_REFS_ENV: Final = "LITELLM_ALLOW_DB_SECRET_REFS"

# Prefixes that ``litellm.secret_managers.main.get_secret`` (and the provider
# helpers that call it, e.g. Azure ``azure_ad_token: oidc/...``) treat as a
# reference to a server-side secret instead of a literal value.
SECRET_REFERENCE_PREFIXES: Final[tuple[str, ...]] = ("os.environ/", "oidc/")


def db_secret_refs_allowed() -> bool:
    """Explicit operator opt-in to resolve secret references stored in the DB."""
    return os.getenv(ALLOW_DB_SECRET_REFS_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def is_secret_reference(value: object) -> bool:
    return isinstance(value, str) and value.strip().lower().startswith(SECRET_REFERENCE_PREFIXES)


def find_secret_reference_paths(value: object, path: str = "") -> list[str]:
    """Return the field paths (never the values) holding a secret reference."""
    found: list[str] = []
    stack: list[tuple[str, object]] = [(path, value)]
    seen: set[int] = set()
    while stack:
        current_path, current = stack.pop()
        if is_secret_reference(current):
            found.append(current_path or "<root>")
            continue
        if isinstance(current, (str, bytes)) or id(current) in seen:
            continue
        if isinstance(current, Mapping):
            seen.add(id(current))
            for k, v in current.items():
                stack.append((f"{current_path}.{k}" if current_path else str(k), v))
        elif isinstance(current, Sequence):
            seen.add(id(current))
            for i, v in enumerate(current):
                stack.append((f"{current_path}[{i}]", v))
    return sorted(found)
