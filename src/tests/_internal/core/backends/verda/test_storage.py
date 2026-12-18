from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from dstack._internal.core.backends.base.compute import generate_provider_ref
from dstack._internal.core.backends.verda.api_client import VerdaVolume, VerdaVolumeClient
from dstack._internal.core.backends.verda.compute import VerdaCompute, VerdaInstanceBackendData
from dstack._internal.core.backends.verda.models import VerdaConfig
from dstack._internal.core.backends.verda.profile_options import VerdaProfileOptions
from dstack._internal.core.errors import ComputeError
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.profiles import Profile
from dstack._internal.core.models.volumes import VerdaVolumeConfiguration
from dstack._internal.server.models import BackendModel, FleetModel, InstanceModel, ProjectModel
from dstack._internal.server.services.requirements.combine import combine_fleet_and_run_profiles
from dstack._internal.server.services.runs.plan import _filter_verda_instances
from dstack._internal.server.testing.common import (
    get_fleet_spec,
    get_job_provisioning_data,
    get_run_spec,
    get_volume,
)

from .test_compute import _instance_config, _instance_offer

DONOR = str(uuid4())
CLONE = str(uuid4())
FINGERPRINT = "SHA256:" + "a" * 43


@pytest.fixture
def compute():
    config = VerdaConfig.model_validate(
        {
            "type": "verda",
            "creds": {"client_id": "test", "client_secret": "test"},
            "boot_volumes": {
                "gpu-cache": {
                    "volume_id": DONOR,
                    "region": "FIN-01",
                    "ssh_fingerprint": FINGERPRINT,
                }
            },
            "shared_filesystem": {"enabled": True},
        }
    )
    with patch("dstack._internal.core.backends.verda.compute.VerdaClient"):
        return VerdaCompute(config, BackendType.VERDA)


def _disk(**kwargs):
    data = dict(
        id=DONOR,
        name="donor",
        location="FIN-01",
        status="detached",
        size=100,
        type="NVMe",
        is_os_volume=True,
        instances=[],
    )
    return VerdaVolume.model_validate({**data, **kwargs})


class TestBootVolume:
    @pytest.mark.parametrize("response", [{"id": CLONE}, [CLONE]])
    def test_clone_response(self, response):
        client = MagicMock()
        client._http_client.put.return_value.json.return_value = response
        assert VerdaVolumeClient(client).clone(DONOR, "clone") == CLONE

    def test_protect_donor(self, compute):
        compute.storage.http.put.return_value.json.return_value = [DONOR]
        with pytest.raises(ComputeError):
            compute.storage.clone(DONOR, "copy")
        compute.client.volumes.delete.assert_not_called()

    def test_boot_and_orphan_cleanup(self, compute):
        config = _instance_config(["project-key"])
        config.provider_ref = generate_provider_ref()
        offer = _instance_offer()
        offer.instance.resources.disk.size_mib = 102400
        offer.backend_data = {"boot_volume": "gpu-cache", "donor_id": DONOR}
        compute.storage = MagicMock()
        compute.storage.get.return_value = _disk()
        compute.storage.clone.return_value = CLONE
        compute.storage.wait.side_effect = lambda *_: _disk(
            id=CLONE, name=compute.storage.clone.call_args.args[1]
        )
        compute.client.instances.create.return_value.id = "vm"
        compute.client.instances.create.return_value.location = "FIN-01"
        with patch(
            "dstack._internal.core.backends.verda.boot_volume.get_public_key_fingerprint",
            return_value=FINGERPRINT,
        ):
            result = compute.create_instance(offer, config, None)
        assert VerdaInstanceBackendData.load(result.backend_data).clone_id == CLONE
        args = compute.client.instances.create.call_args.kwargs
        assert args["image"] == CLONE
        assert args["os_volume"] is None
        compute.terminate_instance(result.instance_id, result.region, result.backend_data)
        assert compute.client.instances.action.call_args.kwargs["volume_ids"] == [CLONE]
        compute.client.ssh_keys.create.assert_not_called()
        compute.client.startup_scripts.create.assert_not_called()
        clone = _disk(id=CLONE, name=args["hostname"] + "-boot")
        compute.storage.list.return_value = [_disk(), clone]
        compute.client.instances.get.return_value = []
        (group,) = compute.list_resource_groups().resource_groups
        assert group.provider_ref == config.provider_ref
        compute.storage.get.return_value = clone
        compute.delete_resource_group(group)
        compute.client.volumes.delete.assert_called_once_with(CLONE, is_permanent=True)

    @pytest.mark.parametrize(
        "region,size,keys", [("FIN-02", 100, []), ("FIN-01", 200, []), ("FIN-01", 100, [])]
    )
    def test_incompatible_donor(self, compute, region, size, keys):
        compute.storage = MagicMock()
        compute.storage.get.return_value = _disk()
        with pytest.raises(ComputeError):
            compute.clone_boot_volume("gpu-cache", "vm", region, size, keys)
        compute.storage.clone.assert_not_called()


class TestSharedFilesystem:
    def test_managed_filesystem(self, compute):
        config = VerdaVolumeConfiguration.model_validate({"region": "FIN-01", "size": "500GB"})
        volume = get_volume(configuration=config)
        http = compute.storage.http
        http.post.return_value.text = CLONE
        disk = _disk(id=CLONE, type="NVMe_Shared", size=500, is_os_volume=False, status="created")
        info = compute.create_volume(volume)
        volume.volume_id = info.volume_id

        assert info.volume_id == CLONE
        assert info.size_gb == 500
        http.get.assert_not_called()
        assert http.post.call_args.args == ("/volumes",)
        assert http.post.call_args.kwargs["json"]["size"] == 500

        http.get.return_value.json.return_value = disk.model_dump()
        compute.delete_volume(volume)
        compute.client.volumes.delete.assert_called_once_with(CLONE, is_permanent=True)

    def test_first_export(self, compute):
        config = VerdaVolumeConfiguration(region="FIN-01", volume_id=CLONE)
        volume = get_volume(configuration=config, external=True, volume_id=CLONE)
        data = get_job_provisioning_data(backend=BackendType.VERDA, region="FIN-01")
        disk = _disk(id=CLONE, type="NVMe_Shared", is_os_volume=False, status="created")
        exported = disk.model_copy(
            update={
                "status": "exported",
                "instances": [data.instance_id],
                "pseudo_path": "/models-123",
            }
        )
        compute.storage = MagicMock()
        compute.storage.get.return_value = disk
        compute.storage.wait.return_value = exported

        assert compute.register_volume(volume).volume_id == CLONE
        attachment = compute.attach_volume(volume, data)
        assert attachment.nfs_source == "nfs.fin-01.datacrunch.io:/models-123"
        compute.storage.set_access.assert_called_once_with(CLONE, data.instance_id, True)

    def test_first_export_failure_revokes_access(self, compute):
        config = VerdaVolumeConfiguration(region="FIN-01", volume_id=CLONE)
        volume = get_volume(configuration=config, external=True, volume_id=CLONE)
        data = get_job_provisioning_data(backend=BackendType.VERDA, region="FIN-01")
        compute.storage = MagicMock()
        compute.storage.get.return_value = _disk(
            id=CLONE, type="NVMe_Shared", is_os_volume=False, status="created"
        )
        compute.storage.wait.side_effect = ComputeError("Export timed out")

        with pytest.raises(ComputeError, match="Export timed out"):
            compute.attach_volume(volume, data)

        assert [args.args for args in compute.storage.set_access.call_args_list] == [
            (CLONE, data.instance_id, True),
            (CLONE, data.instance_id, False),
        ]

    def test_addressed_access(self, compute):
        volume = get_volume(
            configuration=VerdaVolumeConfiguration(region="FIN-01", volume_id=CLONE),
            external=True,
            volume_id=CLONE,
        )
        data = get_job_provisioning_data(backend=BackendType.VERDA, region="FIN-01")
        disk = _disk(
            id=CLONE,
            type="NVMe_Shared",
            is_os_volume=False,
            pseudo_path="volume-abcd",
            instances=["other"],
        )
        attached = disk.model_copy(update={"instances": ["other", data.instance_id]})
        compute.storage = MagicMock()
        compute.storage.get.side_effect = [disk, disk, attached, disk]
        compute.storage.wait.return_value = attached
        assert compute.register_volume(volume).volume_id == CLONE
        assert (
            compute.attach_volume(volume, data).nfs_source
            == "nfs.fin-01.datacrunch.io:volume-abcd"
        )
        compute.storage.set_access.assert_called_once_with(CLONE, data.instance_id, True)
        compute.detach_volume(volume, data)
        compute.storage.set_access.assert_called_with(CLONE, data.instance_id, False)
        assert compute.is_volume_detached(volume, data)
        compute.delete_volume(volume)
        compute.client.volumes.delete.assert_not_called()

    def test_no_os_disk(self, compute):
        compute.storage = MagicMock()
        compute.storage.get.return_value = _disk()
        with pytest.raises(ComputeError):
            compute.register_volume(
                get_volume(
                    configuration=VerdaVolumeConfiguration(region="FIN-01", volume_id=DONOR)
                )
            )


class TestStorageOptions:
    def test_vm_selection(self, compute):
        backend = BackendModel(type=BackendType.VERDA, config=compute.config.model_dump_json())
        profile = Profile(
            backend_options=[
                VerdaProfileOptions(boot_volume="gpu-cache", allowed_shared_filesystems=["models"])
            ]
        )
        fleet = FleetModel(
            project=ProjectModel(backends=[backend]),
            spec=get_fleet_spec(profile=profile).model_dump_json(),
        )
        run = get_run_spec("repo")
        data = get_job_provisioning_data(backend=BackendType.VERDA, region="FIN-01")
        standard = InstanceModel(job_provisioning_data=data.model_dump_json())
        data.backend_data = VerdaInstanceBackendData(
            boot_volume="gpu-cache", donor_id=DONOR, clone_id=CLONE
        ).model_dump_json()
        prepared = InstanceModel(job_provisioning_data=data.model_dump_json())
        machines = [standard, prepared]
        assert _filter_verda_instances(None, machines, run, None, project=fleet.project) == [
            standard
        ]
        assert _filter_verda_instances(fleet, machines, run, None, project=fleet.project) == [
            prepared
        ]
        blocked = get_volume(
            name="other", configuration=VerdaVolumeConfiguration(region="FIN-01", volume_id=CLONE)
        )
        assert not _filter_verda_instances(
            fleet, machines, run, [[blocked]], project=fleet.project
        )
        assert _filter_verda_instances(
            None, machines, run, [[blocked]], project=fleet.project
        ) == [standard]
        run.merged_profile = profile
        assert _filter_verda_instances(None, machines, run, None, project=fleet.project) == [
            prepared
        ]
        backend.config = backend.config.replace(DONOR, str(uuid4()))
        assert not _filter_verda_instances(fleet, machines, run, None, project=fleet.project)

    def test_fleet_inheritance(self):
        fleet = Profile(
            backend_options=[
                VerdaProfileOptions(boot_volume="gpu-cache", allowed_shared_filesystems=["models"])
            ]
        )
        assert (
            combine_fleet_and_run_profiles(
                fleet, Profile(backend_options=[VerdaProfileOptions(boot_volume="other")])
            )
            is None
        )
        merged = combine_fleet_and_run_profiles(
            fleet,
            Profile(
                backend_options=[
                    VerdaProfileOptions(allowed_shared_filesystems=["models", "private"])
                ]
            ),
        )
        assert merged and merged.backend_options == fleet.backend_options
