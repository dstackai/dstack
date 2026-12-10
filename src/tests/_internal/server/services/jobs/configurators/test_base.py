from typing import Type
from unittest.mock import patch

import pytest

from dstack._internal.core.errors import (
    DockerRegistryError,
    JobConfigurationError,
    ServerClientError,
    TransientDockerRegistryError,
    TransientJobConfigurationError,
)
from dstack._internal.core.models.volumes import InstanceMountPoint, MountPoint, VolumeMountPoint
from dstack._internal.server.services.jobs.configurators.base import (
    _get_image_config_and_cpu_architectures,
    interpolate_job_volumes,
)


class TestGetImageConfigAndCpuArchitectures:
    @pytest.mark.parametrize(
        ("registry_error", "expected_error"),
        [
            (TransientDockerRegistryError("503 Server Error"), TransientJobConfigurationError),
            (DockerRegistryError("403 Client Error"), JobConfigurationError),
        ],
        ids=["transient", "permanent"],
    )
    def test_raises_job_configuration_error(
        self,
        registry_error: DockerRegistryError,
        expected_error: Type[JobConfigurationError],
    ):
        with (
            patch(
                "dstack._internal.server.services.jobs.configurators.base"
                ".get_image_config_and_cpu_architectures",
                side_effect=registry_error,
            ),
            pytest.raises(expected_error) as exc_info,
        ):
            _get_image_config_and_cpu_architectures("registry.example.com/image:tag", None)
        assert type(exc_info.value) is expected_error
        assert exc_info.value.msg == (
            "Error pulling configuration for image 'registry.example.com/image:tag'"
            f" from the docker registry: {registry_error}"
        )


class TestInterpolateJobVolumes:
    @pytest.mark.parametrize(
        ["run_volumes", "job_num", "job_volumes"],
        [
            pytest.param(
                [VolumeMountPoint(name="volume", path="/volume")],
                0,
                [VolumeMountPoint(name=["volume"], path="/volume")],
                id="no_interpolation",
            ),
            pytest.param(
                [InstanceMountPoint(instance_path="/volume", path="/volume")],
                0,
                [InstanceMountPoint(instance_path="/volume", path="/volume")],
                id="instance_mount",
            ),
            pytest.param(
                [
                    VolumeMountPoint(
                        name="job${{dstack.job_num}}-rank${{dstack.node_rank}}", path="/volume"
                    )
                ],
                2,
                [VolumeMountPoint(name=["job2-rank2"], path="/volume")],
                id="job_num_and_node_rank",
            ),
        ],
    )
    def test_interpolates_volumes(
        self,
        run_volumes: list[MountPoint],
        job_num: int,
        job_volumes: list[MountPoint],
    ):
        assert interpolate_job_volumes(run_volumes, job_num) == job_volumes

    @pytest.mark.parametrize(
        ["run_volumes", "job_num"],
        [
            pytest.param(
                [VolumeMountPoint(name="${{}", path="/volume")],
                0,
                id="invalid_syntax",
            ),
            pytest.param(
                [VolumeMountPoint(name="${{ unknown.namespace }}", path="/volume")],
                0,
                id="unknown_namespace",
            ),
            pytest.param(
                [VolumeMountPoint(name="${{ dstack.var }}", path="/volume")],
                0,
                id="unknown_var",
            ),
        ],
    )
    def test_raises_server_client_error(
        self,
        run_volumes: list[MountPoint],
        job_num: int,
    ):
        with pytest.raises(ServerClientError):
            assert interpolate_job_volumes(run_volumes, job_num)
