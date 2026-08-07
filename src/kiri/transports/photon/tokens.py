import base64
import os
import time

from kiri import http


class Tokens:
    # Issues and renews the LightAuth bearer for a project's iMessage line over
    # the Spectrum REST API. The gRPC channel authenticates with `bearer()`.
    def __init__(self, project_id, project_secret):
        self._id = project_id
        self._basic = base64.b64encode(f"{project_id}:{project_secret}".encode()).decode()
        self._data = None
        self._deadline = 0.0

    async def _ensure(self):
        if self._data is not None and time.monotonic() < self._deadline:
            return self._data
        resp = await http.request(
            "POST",
            f"https://spectrum.photon.codes/projects/{self._id}/imessage/tokens",
            headers={"Authorization": f"Basic {self._basic}"},
        )
        resp.raise_for_status()
        self._data = resp.json()["data"]
        # Re-issue a minute before the server-stated expiry so a long-lived stream
        # never sends on a token the gateway has already dropped.
        self._deadline = time.monotonic() + self._data["expiresIn"] - 60
        return self._data

    async def address(self):
        data = await self._ensure()
        if data["type"] == "shared":
            # The env override matches the TS SDK's variable of the same name.
            return os.environ.get("SPECTRUM_IMESSAGE_ADDRESS") or "imessage.spectrum.photon.codes:443"
        instances = list(data["auth"])
        if len(instances) != 1:
            raise RuntimeError(
                f"photon: project has {len(instances)} dedicated lines; kiri talks over "
                "one -- dedicated multi-line routing is not wired"
            )
        return f"{instances[0]}.imsg.photon.codes:443"

    async def bearer(self):
        data = await self._ensure()
        if data["type"] == "shared":
            return data["token"]
        return next(iter(data["auth"].values()))
