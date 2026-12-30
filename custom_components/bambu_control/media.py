"""Signed addresses of saved pictures and videos. bambu_lab serves the files itself."""

from __future__ import annotations

from datetime import timedelta
import time

from homeassistant.components.http.auth import async_sign_path
from homeassistant.core import HomeAssistant, callback

LIFE = timedelta(hours=24)


class SignedMedia:
    """Signs each address once and keeps it for half its life, so that browsers can keep the picture.

    Whoever has a signed address can open that one file until it expires: first check who asks.
    """

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._known: dict[str, tuple[str, float]] = {}  # the signed address, and since when

    @callback
    def sign(self, path: str) -> str:
        """Sign an address of `PrinterLink.media_path`."""
        now = time.time()
        signed, since = self._known.get(path, ("", 0.0))
        if now - since < LIFE.total_seconds() / 2:
            return signed
        self._known = {key: item for key, item in self._known.items() if now - item[1] < LIFE.total_seconds()}
        # The path comes back unquoted, and a # in a name would end the address there.
        query = async_sign_path(self.hass, path, LIFE, use_content_user=True).rpartition("?")[2]
        signed = f"{path}?{query}"
        self._known[path] = signed, now
        return signed
