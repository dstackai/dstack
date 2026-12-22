import time
from collections.abc import Callable
from uuid import UUID

from pydantic import BaseModel
from verda import VerdaClient

from dstack._internal.core.errors import ComputeError


class AttachedInstance(BaseModel):
    id: str


class VerdaVolume(BaseModel):
    id: str
    name: str
    location: str
    status: str
    size: int
    type: str
    is_os_volume: bool
    pseudo_path: str | None = None
    instances: list[AttachedInstance | str]
    instance_id: str | None = None

    def attached_to(self, instance_id: str) -> bool:
        return self.instance_id == instance_id or any(
            (item if isinstance(item, str) else item.id) == instance_id for item in self.instances
        )


class VerdaVolumeClient:
    def __init__(self, client: VerdaClient):
        # The SDK's clone assumes a list response and detach lacks instance_id.
        self.http = client._http_client

    def get(self, volume_id: str) -> VerdaVolume:
        response = self.http.get(f"/volumes/{UUID(volume_id)}")
        disk = VerdaVolume.model_validate(response.json())
        if UUID(disk.id) != UUID(volume_id):
            raise ComputeError("Unexpected Verda volume ID")
        return disk

    def list(self) -> list[VerdaVolume]:
        return [VerdaVolume.model_validate(v) for v in self.http.get("/volumes").json()]

    def create_shared_filesystem(self, name: str, size: int, region: str) -> str:
        response = self.http.post(
            "/volumes",
            json={"type": "NVMe_Shared", "name": name, "size": size, "location_code": region},
        )
        return str(UUID(response.text.strip()))

    def clone(self, donor_id: str, name: str) -> str:
        data = self.http.put(
            "/volumes", json={"action": "clone", "id": donor_id, "name": name}
        ).json()

        if isinstance(data, dict):
            value = data.get("id")
        elif isinstance(data, list) and len(data) == 1:
            value = data[0]
        else:
            raise ComputeError("Unexpected Verda clone response")

        clone_id = UUID(str(value))
        if clone_id == UUID(donor_id):
            raise ComputeError("Verda returned the donor as its own clone")
        return str(clone_id)

    def set_access(self, volume_id: str, instance_id: str, enabled: bool) -> None:
        self.http.put(
            "/volumes",
            json={
                "id": volume_id,
                "instance_id": instance_id,
                "action": "attach" if enabled else "detach",
            },
        )

    def wait(self, volume_id: str, ready: Callable[[VerdaVolume], bool]) -> VerdaVolume:
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            disk = self.get(volume_id)
            if ready(disk):
                return disk
            if disk.status in {"deleted", "deleting", "canceled"}:
                break
            time.sleep(2)

        raise ComputeError(f"Verda volume {volume_id} did not become ready")
