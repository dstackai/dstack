from datetime import datetime, timezone

from dstack._internal.core.backends.crusoe.compute import _select_image
from dstack._internal.core.backends.crusoe.resources import CrusoeImage


def _image(name: str, day: int, tags: list[str]) -> CrusoeImage:
    return CrusoeImage(
        name=name, tags=tags, created_at=datetime(2026, 10, day, tzinfo=timezone.utc)
    )


class TestSelectImage:
    def test_selects_newest_image_built_for_instance_type(self):
        images = [
            _image("ubuntu24.04-nvidia-b.b200.1.1", 26, ["latest"]),
            _image("ubuntu24.04-nvidia-b.b200.2.0", 27, ["latest"]),
            _image("ubuntu24.04-nvidia-b.b200.2.1", 28, ["2026-10-28"]),
            _image("ubuntu22.04-nvidia-b.b200.0.1", 29, ["latest"]),
            _image("ubuntu24.04-base-image-generic", 30, ["latest"]),
        ]
        image = _select_image(images)
        assert image is not None
        assert image.name == "ubuntu24.04-nvidia-b.b200.2.0"

    def test_does_not_fall_back_to_image_without_gpu_drivers(self):
        assert _select_image([_image("ubuntu24.04-base-image-generic", 30, ["latest"])]) is None
