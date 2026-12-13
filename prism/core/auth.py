"""Virtual-key authentication.

Tenants are loaded from the database into memory at startup and looked up by
the SHA-256 hash of the presented key, so authentication costs one dict
lookup and plain keys never sit in the database. ``reload()`` refreshes the
snapshot (used after seeding; a key-management API would call it too).
"""

from __future__ import annotations

from prism.errors import AuthenticationFailed
from prism.models import Tenant, hash_key
from prism.storage.repositories import TenantRepository


class KeyStore:
    def __init__(self, repository: TenantRepository):
        self._repository = repository
        self._by_hash: dict[str, Tenant] = {}

    async def reload(self) -> None:
        self._by_hash = {t.key_hash: t for t in await self._repository.list_all()}

    def all(self) -> list[Tenant]:
        return list(self._by_hash.values())

    def find(self, virtual_key: str) -> Tenant | None:
        return self._by_hash.get(hash_key(virtual_key))

    def authenticate(self, authorization_header: str | None) -> Tenant:
        if not authorization_header or not authorization_header.lower().startswith("bearer "):
            raise AuthenticationFailed("Missing API key. Send 'Authorization: Bearer <virtual-key>'.")
        tenant = self.find(authorization_header[7:].strip())
        if tenant is None:
            raise AuthenticationFailed("Invalid API key.")
        if not tenant.is_active:
            raise AuthenticationFailed("This API key is disabled.")
        return tenant
