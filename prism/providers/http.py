"""Single import point for the async HTTP client library.

Prism depends on ``httpx`` (see requirements.txt). Some build environments
ship ``httpx2``, an API-compatible fork, instead; importing through this module
lets the rest of the code base say ``from prism.providers.http import httpx``
and stay unaware of which one is installed.
"""

try:  # pragma: no cover - depends on the environment
    import httpx
except ImportError:  # pragma: no cover
    import httpx2 as httpx  # type: ignore[no-redef]

__all__ = ["httpx"]
