from typing import Optional

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.consts import DSTACK_RUNNER_SSH_PORT
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.common import NetworkMode
from dstack._internal.core.models.instances import SSHConnectionParams, SSHKey
from dstack._internal.core.models.runs import (
    JobRuntimeData,
)
from dstack._internal.server import settings
from dstack._internal.server.models import ProjectModel, RunModel
from dstack._internal.server.services.instances import get_instance_ssh_private_keys
from dstack._internal.server.services.ssh_connections.spec import Forward
from dstack._internal.server.services.ssh_targets.containers import (
    JobOwner,
    get_container_ssh_credentials,
    get_job_connection_spec,
)
from dstack._internal.server.services.ssh_targets.instances import get_instance_connection_spec
from dstack._internal.server.testing.common import (
    create_instance,
    create_job,
    create_project,
    create_repo,
    create_run,
    create_user,
    get_job_provisioning_data,
    get_job_runtime_data,
    get_remote_connection_info,
)
from dstack._internal.utils.path import FileContent

INSTANCE_PROJECT_KEY = "instance-project-key"
RUN_PROJECT_KEY = "run-project-key"


@pytest_asyncio.fixture
async def instance_project(session: AsyncSession) -> ProjectModel:
    owner = await create_user(session=session, name="instance-project-owner")
    return await create_project(
        session=session,
        name="instance-project",
        owner=owner,
        ssh_private_key=INSTANCE_PROJECT_KEY,
    )


@pytest_asyncio.fixture
async def run(session: AsyncSession) -> RunModel:
    run_project_owner = await create_user(session=session, name="run-project-owner")
    run_project = await create_project(
        session=session, name="run-project", ssh_private_key=RUN_PROJECT_KEY
    )
    repo = await create_repo(session=session, project_id=run_project.id)
    run = await create_run(session=session, project=run_project, user=run_project_owner, repo=repo)
    # Triggers session magic, attaches ProjectModel to JobModel somehow
    assert run.project is not None
    return run


@pytest.mark.asyncio
@pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
@pytest.mark.usefixtures("test_db", "image_config_mock")
class TestGetContainerSSHCredentials:
    @pytest.mark.parametrize(
        ["jrd", "expected_port"],
        [
            pytest.param(None, DSTACK_RUNNER_SSH_PORT, id="no-jrd"),
            pytest.param(
                get_job_runtime_data(network_mode=NetworkMode.HOST, ports={}),
                DSTACK_RUNNER_SSH_PORT,
                id="host",
            ),
            pytest.param(
                get_job_runtime_data(
                    network_mode=NetworkMode.HOST, ports={DSTACK_RUNNER_SSH_PORT: 32772}
                ),
                32772,
                id="bridge",
            ),
        ],
    )
    async def test_vm_based_backend(
        self,
        session: AsyncSession,
        instance_project: ProjectModel,
        run: RunModel,
        jrd: Optional[JobRuntimeData],
        expected_port: int,
    ):
        instance = await create_instance(
            session=session, project=instance_project, backend=BackendType.AWS
        )
        jpd = get_job_provisioning_data(
            backend=BackendType.AWS,
            dockerized=True,
            hostname="80.80.80.80",
            username="ubuntu",
            ssh_port=22,
            ssh_proxy=None,
        )
        job = await create_job(
            session=session,
            run=run,
            instance=instance,
            job_provisioning_data=jpd,
            job_runtime_data=jrd,
        )

        hosts = get_container_ssh_credentials(job)

        assert hosts == [
            (
                SSHConnectionParams(
                    hostname="80.80.80.80",
                    username="ubuntu",
                    port=22,
                ),
                FileContent(INSTANCE_PROJECT_KEY),
            ),
            (
                SSHConnectionParams(
                    hostname="localhost",
                    username="root",
                    port=expected_port,
                ),
                FileContent(RUN_PROJECT_KEY),
            ),
        ]

    async def test_container_based_backend(
        self,
        session: AsyncSession,
        instance_project: ProjectModel,
        run: RunModel,
    ):
        instance = await create_instance(
            session=session, project=instance_project, backend=BackendType.RUNPOD
        )
        jpd = get_job_provisioning_data(
            backend=BackendType.RUNPOD,
            dockerized=False,
            hostname="100.100.100.100",
            username="root",
            ssh_port=32768,
            ssh_proxy=None,
        )
        job = await create_job(
            session=session,
            run=run,
            instance=instance,
            job_provisioning_data=jpd,
        )

        hosts = get_container_ssh_credentials(job)

        assert hosts == [
            (
                SSHConnectionParams(
                    hostname="100.100.100.100",
                    username="root",
                    port=32768,
                ),
                FileContent(RUN_PROJECT_KEY),
            ),
        ]

    async def test_container_based_backend_with_proxy(
        self,
        session: AsyncSession,
        instance_project: ProjectModel,
        run: RunModel,
    ):
        instance = await create_instance(
            session=session, project=instance_project, backend=BackendType.KUBERNETES
        )
        jpd = get_job_provisioning_data(
            backend=BackendType.KUBERNETES,
            dockerized=False,
            hostname="10.105.30.22",
            username="root",
            ssh_port=DSTACK_RUNNER_SSH_PORT,
            ssh_proxy=SSHConnectionParams(
                hostname="120.120.120.120",
                username="root",
                port=30022,
            ),
        )
        job = await create_job(
            session=session,
            run=run,
            instance=instance,
            job_provisioning_data=jpd,
        )

        hosts = get_container_ssh_credentials(job)

        assert hosts == [
            (
                SSHConnectionParams(
                    hostname="120.120.120.120",
                    username="root",
                    port=30022,
                ),
                FileContent(RUN_PROJECT_KEY),
            ),
            (
                SSHConnectionParams(
                    hostname="10.105.30.22",
                    username="root",
                    port=DSTACK_RUNNER_SSH_PORT,
                ),
                FileContent(RUN_PROJECT_KEY),
            ),
        ]

    async def test_ssh_instance_with_head_proxy(
        self,
        session: AsyncSession,
        instance_project: ProjectModel,
        run: RunModel,
    ):
        rci = get_remote_connection_info(
            host="192.168.100.50",
            port=22222,
            ssh_user="ubuntu",
            # User-provided key is only used for instance provisioning, then we always use
            # the project key, which is added during provisioning
            ssh_keys=[SSHKey(public="public", private="instance-key")],
            ssh_proxy=SSHConnectionParams(
                hostname="140.140.140.140",
                username="bastion",
                port=22,
            ),
            ssh_proxy_keys=[SSHKey(public="public", private="head-key")],
        )
        instance = await create_instance(
            session=session,
            project=instance_project,
            backend=BackendType.REMOTE,
            remote_connection_info=rci,
        )
        jpd = get_job_provisioning_data(
            backend=BackendType.REMOTE,
            dockerized=True,
            hostname="192.168.100.50",
            username="ubuntu",
            ssh_port=22222,
            # Set to `remote_connection_info.ssh_proxy` on provisioning
            ssh_proxy=SSHConnectionParams(
                hostname="140.140.140.140",
                username="bastion",
                port=22,
            ),
        )
        job = await create_job(
            session=session,
            run=run,
            instance=instance,
            job_provisioning_data=jpd,
            # jrd is tested in vm-based backend tests
            job_runtime_data=None,
        )

        hosts = get_container_ssh_credentials(job)

        assert hosts == [
            (
                SSHConnectionParams(
                    hostname="140.140.140.140",
                    username="bastion",
                    port=22,
                ),
                FileContent("head-key"),
            ),
            (
                SSHConnectionParams(
                    hostname="192.168.100.50",
                    username="ubuntu",
                    port=22222,
                ),
                FileContent(INSTANCE_PROJECT_KEY),
            ),
            (
                SSHConnectionParams(
                    hostname="localhost",
                    username="root",
                    port=DSTACK_RUNNER_SSH_PORT,
                ),
                FileContent(RUN_PROJECT_KEY),
            ),
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
@pytest.mark.usefixtures("test_db", "image_config_mock")
class TestGetJobConnectionSpec:
    @pytest.mark.parametrize(
        ["jrd", "expected_port"],
        [
            pytest.param(None, DSTACK_RUNNER_SSH_PORT, id="no-jrd"),
            pytest.param(
                get_job_runtime_data(
                    network_mode=NetworkMode.HOST, ports={DSTACK_RUNNER_SSH_PORT: 32772}
                ),
                32772,
                id="bridge",
            ),
        ],
    )
    async def test_vm_based_backend_goes_through_instance_connection(
        self,
        session: AsyncSession,
        instance_project: ProjectModel,
        run: RunModel,
        jrd: Optional[JobRuntimeData],
        expected_port: int,
    ):
        instance = await create_instance(
            session=session, project=instance_project, backend=BackendType.AWS
        )
        jpd = get_job_provisioning_data(
            backend=BackendType.AWS,
            dockerized=True,
            hostname="80.80.80.80",
            username="ubuntu",
            ssh_port=22,
            ssh_proxy=None,
        )
        job = await create_job(
            session=session,
            run=run,
            instance=instance,
            job_provisioning_data=jpd,
            job_runtime_data=jrd,
        )

        spec = get_job_connection_spec(job, ports=[8000])

        assert spec.target == SSHConnectionParams(
            hostname="localhost", username="root", port=expected_port
        )
        assert spec.identity == FileContent(RUN_PROJECT_KEY)
        assert spec.forwards == (Forward(host="localhost", port=8000),)
        assert spec.owner == JobOwner(job.id)
        assert spec.reusable
        assert spec.hops == ()
        assert spec.via is not None
        # The same connection as runner calls use
        assert (
            spec.via.key
            == get_instance_connection_spec(get_instance_ssh_private_keys(instance), jpd, jrd).key
        )
        assert spec.via.identity == FileContent(INSTANCE_PROJECT_KEY)

    async def test_container_based_backend_with_proxy(
        self,
        session: AsyncSession,
        instance_project: ProjectModel,
        run: RunModel,
    ):
        instance = await create_instance(
            session=session, project=instance_project, backend=BackendType.KUBERNETES
        )
        proxy = SSHConnectionParams(hostname="120.120.120.120", username="root", port=30022)
        jpd = get_job_provisioning_data(
            backend=BackendType.KUBERNETES,
            dockerized=False,
            hostname="10.105.30.22",
            username="root",
            ssh_port=DSTACK_RUNNER_SSH_PORT,
            ssh_proxy=proxy,
        )
        job = await create_job(
            session=session,
            run=run,
            instance=instance,
            job_provisioning_data=jpd,
        )

        spec = get_job_connection_spec(job, ports=[8000])

        assert spec.via is None
        assert spec.target == SSHConnectionParams(
            hostname="10.105.30.22", username="root", port=DSTACK_RUNNER_SSH_PORT
        )
        assert spec.identity == FileContent(RUN_PROJECT_KEY)
        assert [(hop.params, hop.identity) for hop in spec.hops] == [
            (proxy, FileContent(RUN_PROJECT_KEY))
        ]
        assert spec.owner == JobOwner(job.id)
        assert spec.reusable

    async def test_ssh_instance_with_head_proxy(
        self,
        session: AsyncSession,
        instance_project: ProjectModel,
        run: RunModel,
    ):
        head = SSHConnectionParams(hostname="140.140.140.140", username="bastion", port=22)
        rci = get_remote_connection_info(
            host="192.168.100.50",
            port=22222,
            ssh_user="ubuntu",
            ssh_keys=[SSHKey(public="public", private="instance-key")],
            ssh_proxy=head,
            ssh_proxy_keys=[SSHKey(public="public", private="head-key")],
        )
        instance = await create_instance(
            session=session,
            project=instance_project,
            backend=BackendType.REMOTE,
            remote_connection_info=rci,
        )
        jpd = get_job_provisioning_data(
            backend=BackendType.REMOTE,
            dockerized=True,
            hostname="192.168.100.50",
            username="ubuntu",
            ssh_port=22222,
            ssh_proxy=head,
        )
        job = await create_job(
            session=session,
            run=run,
            instance=instance,
            job_provisioning_data=jpd,
        )

        spec = get_job_connection_spec(job, ports=[8000])

        assert spec.via is not None
        assert spec.via.target == SSHConnectionParams(
            hostname="192.168.100.50", username="ubuntu", port=22222
        )
        assert spec.via.identity == FileContent(INSTANCE_PROJECT_KEY)
        assert [(hop.params, hop.identity) for hop in spec.via.hops] == [
            (head, FileContent("head-key"))
        ]

    async def test_not_reusable_if_pool_disabled(
        self,
        session: AsyncSession,
        instance_project: ProjectModel,
        run: RunModel,
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.setattr(settings, "SERVER_SSH_POOL_ENABLED", False)
        instance = await create_instance(
            session=session, project=instance_project, backend=BackendType.AWS
        )
        job = await create_job(
            session=session,
            run=run,
            instance=instance,
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
        )

        spec = get_job_connection_spec(job, ports=[8000])

        assert not spec.reusable
        assert spec.via is not None
        assert not spec.via.reusable
