import enum
import uuid
from datetime import datetime, timezone
from typing import Callable, Generic, List, Optional, TypeVar, Union

from pydantic import ConfigDict
from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.sql import false
from sqlalchemy_utils import UUIDType

from dstack._internal.core.errors import DstackError
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.backends.orphans import OrphanCleanupMode, OwnerType
from dstack._internal.core.models.common import CoreModel
from dstack._internal.core.models.compute_groups import ComputeGroupStatus
from dstack._internal.core.models.events import EventTargetType
from dstack._internal.core.models.fleets import FleetStatus
from dstack._internal.core.models.gateways import GatewayReplicaStatus, GatewayStatus
from dstack._internal.core.models.health import HealthStatus
from dstack._internal.core.models.instances import InstanceStatus, InstanceTerminationReason
from dstack._internal.core.models.profiles import (
    DEFAULT_FLEET_TERMINATION_IDLE_TIME,
    TerminationPolicy,
)
from dstack._internal.core.models.repos.base import RepoType
from dstack._internal.core.models.runs import (
    JobStatus,
    JobTerminationReason,
    RunStatus,
    RunTerminationReason,
)
from dstack._internal.core.models.users import GlobalRole, ProjectRole
from dstack._internal.core.models.volumes import VolumeStatus
from dstack._internal.server import settings
from dstack._internal.utils.common import get_current_datetime
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)
# Default options (save-update, merge) + delete-orphan + delete (required by delete-orphan)
# delete-orphan allows to automatically delete entities removed from the relationship
CASCADE_DEFAULT_WITH_DELETE_ORPHAN = "save-update, merge, delete-orphan, delete"


class NaiveDateTime(TypeDecorator):
    """
    A custom type decorator that ensures datetime objects are offset-naive when stored in the database
    and offset-aware with UTC timezone when loaded from the database.
    This is because we use datetimes in UTC everywhere, and
    some databases (e.g. Postgres) throw an error if the timezone is set.
    """

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is not None and value.tzinfo is not None:
            return value.replace(tzinfo=None)
        return value

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return value.replace(tzinfo=timezone.utc)


class DecryptedString(CoreModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    """
    A type for representing plaintext strings encrypted with `EncryptedString`.
    Besides the string, stores information if the decryption was successful.
    This is useful so that application code can have custom handling of failed decrypts (e.g. ignoring).
    """

    plaintext: Optional[str] = None
    """
    `plaintext` should not be read directly to avoid ignoring errors accidentally.
    Unpack with `get_plaintext_or_error()`.
    """
    decrypted: bool = True
    exc: Optional[Exception] = None

    def get_plaintext_or_error(self) -> str:
        if self.decrypted and self.plaintext is not None:
            return self.plaintext
        exc = DstackError("Failed to access plaintext")
        if self.exc is not None:
            raise exc from self.exc
        raise exc


class EncryptedString(TypeDecorator):
    """
    A custom type decorator that encrypts and decrypts strings for storing in the db.
    """

    impl = String
    cache_ok = True

    _encrypt_func: Callable[[str], str]
    _decrypt_func: Callable[[str], str]

    @classmethod
    def set_encrypt_decrypt(
        cls,
        encrypt_func: Callable[[str], str],
        decrypt_func: Callable[[str], str],
    ):
        cls._encrypt_func = encrypt_func
        cls._decrypt_func = decrypt_func

    def process_bind_param(
        self, value: Optional[Union[DecryptedString, str]], dialect
    ) -> Optional[str]:
        if value is None:
            return None
        if isinstance(value, str):
            # Passing string allows binding an encrypted value directly
            # e.g. for comparisons
            return value
        return EncryptedString._encrypt_func(value.get_plaintext_or_error())

    def process_result_value(self, value: Optional[str], dialect) -> Optional[DecryptedString]:
        if value is None:
            return value
        try:
            plaintext = EncryptedString._decrypt_func(value)
            return DecryptedString(plaintext=plaintext, decrypted=True)
        except Exception as e:
            logger.debug("Failed to decrypt encrypted string: %s", repr(e))
            return DecryptedString(plaintext=None, decrypted=False, exc=e)


E = TypeVar("E", bound=enum.Enum)


class EnumAsString(TypeDecorator, Generic[E]):
    """
    A custom type decorator that stores enums as strings in the DB.
    """

    impl = String
    cache_ok = True

    def __init__(
        self,
        enum_class: type[E],
        *args,
        fallback_deserializer: Optional[Callable[[str], E]] = None,
        **kwargs,
    ):
        """
        Args:
            enum_class: The enum class to be stored.
            fallback_deserializer: An optional function used when the string
                from the DB does not match any enum member name. If not
                provided, an exception will be raised in such cases.
        """
        self.enum_class = enum_class
        self.fallback_deserializer = fallback_deserializer
        super().__init__(*args, **kwargs)

    def process_bind_param(self, value: Optional[E], dialect) -> Optional[str]:
        if value is None:
            return None
        return value.name

    def process_result_value(self, value: Optional[str], dialect) -> Optional[E]:
        if value is None:
            return None
        if value not in self.enum_class.__members__ and self.fallback_deserializer is not None:
            return self.fallback_deserializer(value)
        return self.enum_class[value]


constraint_naming_convention = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class BaseModel(DeclarativeBase):
    metadata = MetaData(naming_convention=constraint_naming_convention)


class PipelineModelMixin:
    lock_expires_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime)
    lock_token: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType(binary=False))
    lock_owner: Mapped[Optional[str]] = mapped_column(String(100))


class UserModel(BaseModel):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    name: Mapped[str] = mapped_column(String(50), unique=True)
    created_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)
    token: Mapped[DecryptedString] = mapped_column(EncryptedString(200), unique=True)
    token_hash: Mapped[str] = mapped_column(String(2000), unique=True)
    """`token_hash` is used for fast token lookup when the stored token is encrypted."""
    global_role: Mapped[GlobalRole] = mapped_column(EnumAsString(GlobalRole, 100))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    """`active` controls whether the user can access the API."""
    deleted: Mapped[bool] = mapped_column(Boolean, server_default=false())
    original_name: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    """`original_name` stores the deleted user's original name while `name` is changed to a unique
    generated value.
    """

    # TODO: make these keys required in a future version.
    ssh_private_key: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    """`ssh_private_key` can be `null` for users created before 0.19.33.
    Keys for those users are being gradually generated on `/get_my_user` calls.
    """
    ssh_public_key: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    """`ssh_public_key` can be `null` for users created before 0.19.33.
    Keys for those users are being gradually generated on `/get_my_user` calls.
    """

    email: Mapped[Optional[str]] = mapped_column(String(200), nullable=True, index=True)

    projects_quota: Mapped[int] = mapped_column(
        Integer, default=settings.USER_PROJECT_DEFAULT_QUOTA
    )


class ProjectModel(BaseModel):
    __tablename__ = "projects"

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    name: Mapped[str] = mapped_column(String(50), unique=True)
    created_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)
    is_public: Mapped[bool] = mapped_column(Boolean, default=False)
    templates_repo: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    original_name: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    """`original_name` stores the deleted project's original name while `name` is changed to a unique
    generated value.
    """

    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    owner: Mapped[UserModel] = relationship()
    members: Mapped[List["MemberModel"]] = relationship(
        back_populates="project", order_by="MemberModel.member_num"
    )

    ssh_private_key: Mapped[str] = mapped_column(Text)
    ssh_public_key: Mapped[str] = mapped_column(Text)

    backends: Mapped[List["BackendModel"]] = relationship(back_populates="project")

    default_gateway_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("gateways.id", use_alter=True, ondelete="SET NULL"), nullable=True
    )
    """
    **NOTE**: default_gateway_id may point to a previously imported gateway that the project is no
    longer authorized to use. Check access before using the gateway.
    """

    # TODO: drop `default_pool_id` after the release without pools.
    default_pool_id: Mapped[Optional[UUIDType]] = mapped_column(
        ForeignKey("pools.id", use_alter=True, ondelete="SET NULL"),
        nullable=True,
        deferred=True,  # Not loaded so it can be deleted in the next releases
    )
    """`default_pool_id` exists because multi-replica deployments can break when upgrading from an
    old version that uses pools to the version that drops pools from the database.
    """
    default_pool: Mapped[Optional["PoolModel"]] = relationship(foreign_keys=[default_pool_id])


class MemberModel(BaseModel):
    __tablename__ = "members"

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    project: Mapped["ProjectModel"] = relationship()
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    user: Mapped[UserModel] = relationship(lazy="joined")
    project_role: Mapped[ProjectRole] = mapped_column(EnumAsString(ProjectRole, 100))
    member_num: Mapped[Optional[int]] = mapped_column(Integer)
    """`member_num` defines member ordering."""


class BackendModel(BaseModel):
    __tablename__ = "backends"

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    project: Mapped["ProjectModel"] = relationship()
    type: Mapped[BackendType] = mapped_column(EnumAsString(BackendType, 100))

    config: Mapped[str] = mapped_column(String(20000))
    auth: Mapped[DecryptedString] = mapped_column(EncryptedString(20000))
    source_config: Mapped[Optional[str]] = mapped_column(String(20000), nullable=True)
    """`source_config` stores the original non-sensitive backend config from user input
    before configurators materialize defaults or generated values.
    """
    source_auth: Mapped[Optional[DecryptedString]] = mapped_column(
        EncryptedString(20000), nullable=True
    )
    """`source_auth` stores the original sensitive backend config from user input
    before configurators materialize defaults or generated values.
    """

    gateways: Mapped[List["GatewayModel"]] = relationship(back_populates="backend")


class RepoModel(BaseModel):
    __tablename__ = "repos"
    __table_args__ = (UniqueConstraint("project_id", "name", name="uq_repos_project_id_name"),)

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    project: Mapped["ProjectModel"] = relationship()
    name: Mapped[str] = mapped_column(String(100))
    """`name` stores `repo_id`."""
    type: Mapped[RepoType] = mapped_column(EnumAsString(RepoType, 100))

    info: Mapped[str] = mapped_column(Text)

    creds: Mapped[Optional[str]] = mapped_column(String(5000))
    """
    `creds` is deprecated. Newly initialized repos should use per-user `RepoCredsModel` instead.
    As of 0.18.25 there is no plan to remove this field; it is used as a fallback when
    `RepoCredsModel` associated with the user is not found.
    """


class RepoCredsModel(BaseModel):
    __tablename__ = "repo_creds"
    __table_args__ = (
        UniqueConstraint("repo_id", "user_id", name="uq_repo_creds_repo_id_user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    repo_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("repos.id", ondelete="CASCADE"))
    repo: Mapped["RepoModel"] = relationship()
    user_id: Mapped["UserModel"] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    user: Mapped["UserModel"] = relationship()

    creds: Mapped[DecryptedString] = mapped_column(EncryptedString(10000))


class CodeModel(BaseModel):
    __tablename__ = "codes"
    __table_args__ = (UniqueConstraint("repo_id", "blob_hash", name="uq_codes_repo_id_blob_hash"),)

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    repo_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("repos.id", ondelete="CASCADE"))
    repo: Mapped["RepoModel"] = relationship()
    blob_hash: Mapped[str] = mapped_column(String(4000))
    blob: Mapped[Optional[bytes]] = mapped_column(LargeBinary)
    """`blob` is stored on S3 when it is `None`."""


class FileArchiveModel(BaseModel):
    __tablename__ = "file_archives"
    __table_args__ = (
        UniqueConstraint("user_id", "blob_hash", name="uq_file_archives_user_id_blob_hash"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped["UserModel"] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    user: Mapped["UserModel"] = relationship()
    blob_hash: Mapped[str] = mapped_column(Text)
    blob: Mapped[Optional[bytes]] = mapped_column(LargeBinary)
    """`blob` is stored on S3 when it is `None`."""


class RunModel(PipelineModelMixin, BaseModel):
    __tablename__ = "runs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)

    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    project: Mapped["ProjectModel"] = relationship()

    user_id: Mapped["UserModel"] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    user: Mapped["UserModel"] = relationship()

    repo_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("repos.id", ondelete="CASCADE"))
    repo: Mapped["RepoModel"] = relationship()

    fleet_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("fleets.id"), index=True)
    """`fleet_id` keeps runs attached to fleets so the fleets cannot be deleted while they are used.
    A fleet can have no busy instances but still be used by a run, for example a service with
    zero replicas.
    """
    fleet: Mapped[Optional["FleetModel"]] = relationship(back_populates="runs")

    run_name: Mapped[str] = mapped_column(String(100))
    submitted_at: Mapped[datetime] = mapped_column(NaiveDateTime)
    last_processed_at: Mapped[datetime] = mapped_column(NaiveDateTime)
    skip_min_processing_interval: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false()
    )
    next_triggered_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime)
    status: Mapped[RunStatus] = mapped_column(EnumAsString(RunStatus, 100), index=True)
    """`status` must be changed only via `switch_run_status()`."""
    termination_reason: Mapped[Optional[RunTerminationReason]] = mapped_column(
        EnumAsString(RunTerminationReason, 100)
    )
    resubmission_attempt: Mapped[int] = mapped_column(Integer, default=0)
    """`resubmission_attempt` counts consecutive transitions to pending without provisioning.
    It can be used to choose a retry delay based on the attempt number.
    """
    run_spec: Mapped[str] = mapped_column(Text)
    service_spec: Mapped[Optional[str]] = mapped_column(Text)
    priority: Mapped[int] = mapped_column(Integer, default=0)
    deployment_num: Mapped[int] = mapped_column(Integer)
    desired_replica_count: Mapped[int] = mapped_column(Integer)
    desired_replica_counts: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    jobs: Mapped[List["JobModel"]] = relationship(
        back_populates="run", lazy="selectin", order_by="[JobModel.replica_num, JobModel.job_num]"
    )

    gateway_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("gateways.id", ondelete="SET NULL")
    )
    gateway: Mapped[Optional["GatewayModel"]] = relationship()

    service_router_worker_sync: Mapped[Optional["ServiceRouterWorkerSyncModel"]] = relationship(
        back_populates="run", uselist=False
    )
    service_registrations: Mapped[List["ServiceRegistrationModel"]] = relationship(
        back_populates="run"
    )

    __table_args__ = (
        Index("ix_submitted_at_id", submitted_at.desc(), id),
        Index("ix_runs_project_id_submitted_at_id", project_id, submitted_at.desc(), id),
        Index(
            "ix_runs_pipeline_fetch_q",
            last_processed_at.asc(),
            postgresql_where=status.not_in(RunStatus.finished_statuses()),
            sqlite_where=status.not_in(RunStatus.finished_statuses()),
        ),
    )


class ServiceRouterWorkerSyncModel(PipelineModelMixin, BaseModel):
    """
    Row processed by ServiceRouterWorkerSyncPipeline: sync router /workers with worker replicas.
    At most one per run that uses replica-group routers.
    """

    __tablename__ = "service_router_worker_sync"

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("runs.id", ondelete="CASCADE"), unique=True, index=True
    )
    run: Mapped["RunModel"] = relationship(back_populates="service_router_worker_sync")
    deleted: Mapped[bool] = mapped_column(Boolean, server_default=false())
    created_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)
    last_processed_at: Mapped[datetime] = mapped_column(
        NaiveDateTime, default=get_current_datetime
    )

    __table_args__ = (
        Index(
            "ix_service_router_worker_sync_pipeline_fetch_q",
            last_processed_at.asc(),
            postgresql_where=deleted == false(),
            sqlite_where=deleted == false(),
        ),
    )


class JobModel(PipelineModelMixin, BaseModel):
    __tablename__ = "jobs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )

    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    project: Mapped["ProjectModel"] = relationship()

    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"))
    run: Mapped["RunModel"] = relationship()

    fleet_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("fleets.id"), index=True)
    """`fleet_id` keeps jobs attached to fleets because we may choose an optimal fleet for a master
    job but not yet create an instance for it.
    """
    fleet: Mapped[Optional["FleetModel"]] = relationship(back_populates="jobs")

    run_name: Mapped[str] = mapped_column(String(100))
    job_num: Mapped[int] = mapped_column(Integer)
    job_name: Mapped[str] = mapped_column(String(100))
    submission_num: Mapped[int] = mapped_column(Integer)
    submitted_at: Mapped[datetime] = mapped_column(NaiveDateTime)
    running_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime)
    """`running_at` stores when the job entered the `RUNNING` status, that is, when the workload
    started, excluding provisioning and pulling. It is the reference point for server-side
    `max_duration` enforcement. `None` for jobs that never started running and for jobs that were
    already running before the server was upgraded.
    """
    last_processed_at: Mapped[datetime] = mapped_column(NaiveDateTime)
    skip_min_processing_interval: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false()
    )
    status: Mapped[JobStatus] = mapped_column(EnumAsString(JobStatus, 100), index=True)
    """`status` must be changed only via `switch_job_status()`."""
    termination_reason: Mapped[Optional[JobTerminationReason]] = mapped_column(
        EnumAsString(JobTerminationReason, 100)
    )
    termination_reason_message: Mapped[Optional[str]] = mapped_column(Text)
    disconnected_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime)
    """`disconnected_at` stores the first time connectivity issues were seen with the instance.
    It resets every time connectivity is restored.
    """
    exit_status: Mapped[Optional[int]] = mapped_column(Integer)
    job_spec_data: Mapped[str] = mapped_column(Text)
    job_provisioning_data: Mapped[Optional[str]] = mapped_column(Text)
    runner_timestamp: Mapped[Optional[int]] = mapped_column(BigInteger)
    inactivity_secs: Mapped[Optional[int]] = mapped_column(Integer)
    """`inactivity_secs` uses `0` for active jobs and `None` when inactivity is not applicable."""
    graceful_termination_attempts: Mapped[Optional[int]] = mapped_column(Integer)
    """`graceful_termination_attempts` is used for terminating jobs.
    * `None` means graceful termination is not needed
    * `0` means it is needed but not attempted,
    * `>= 1` means at least one graceful stop attempt was sent.
    """
    remove_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime)
    """`remove_at` is when the job's container is killed, whether or not the runner has handed
    over its last logs. `None` until the job starts terminating, and only set for jobs that are
    given time to finish -- the rest are stopped on their first terminating pass.
    """
    unregister_deadline: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime)
    """`unregister_deadline` is when a terminating service replica stops waiting to be
    unregistered from gateway replicas and is terminated anyway. `None` until the replica is
    found still registered on a terminating pass.
    """
    volumes_detached_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime)
    instance_assigned: Mapped[bool] = mapped_column(Boolean, default=False)
    """`instance_assigned` shows whether instance assignment has already been attempted.
    If `instance_assigned` is `True` and `instance` is `None`, no instance was assigned.
    """
    instance_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("instances.id", ondelete="CASCADE"), index=True
    )
    instance: Mapped[Optional["InstanceModel"]] = relationship(back_populates="jobs")
    used_instance_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType(binary=False))
    replica_num: Mapped[int] = mapped_column(Integer)
    deployment_num: Mapped[int] = mapped_column(Integer)
    job_runtime_data: Mapped[Optional[str]] = mapped_column(Text)
    probes: Mapped[list["ProbeModel"]] = relationship(
        back_populates="job", order_by="ProbeModel.probe_num"
    )
    ready: Mapped[bool] = mapped_column(Boolean, server_default=false())
    """Whether the replica is ready to receive service requests based on probe statuses.
    Always `False` for non-service runs.
    """
    registered: Mapped[bool] = mapped_column(Boolean, server_default=false())
    """Whether the replica should be registered to receive service requests from dstack-proxy.
    Registration on the gateway can happen with a delay after this field is flipped to `True`.
    Always `False` for non-service runs or jobs that shouldn't be registered
    (e.g., non-router replicas for services with routers).
    """
    waiting_master_job: Mapped[Optional[bool]] = mapped_column(Boolean)
    """`waiting_master_job` is `True` for non-master jobs that have to wait for master processing before
    they can be processed. This allows updating all replica jobs even when only master is locked,
    for example to provision instances for all jobs when processing master. If not set, all jobs
    should be processed only one-by-one.
    """
    image_pull_progress: Mapped[Optional[str]] = mapped_column(Text)

    service_replica_registrations: Mapped[List["ServiceReplicaRegistrationModel"]] = relationship(
        back_populates="job"
    )

    __table_args__ = (
        Index(
            "ix_jobs_pipeline_fetch_q",
            last_processed_at.asc(),
            postgresql_where=status.not_in(JobStatus.finished_statuses()),
            sqlite_where=status.not_in(JobStatus.finished_statuses()),
        ),
        # Serves lookups by `run_id` and finding the latest submissions of each job.
        Index(
            "ix_jobs_run_id_replica_num_job_num_submission_num",
            run_id,
            replica_num,
            job_num,
            submission_num,
        ),
    )


class GatewayModel(PipelineModelMixin, BaseModel):
    __tablename__ = "gateways"

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    name: Mapped[str] = mapped_column(String(100))
    region: Mapped[str] = mapped_column(String(100))
    wildcard_domain: Mapped[Optional[str]] = mapped_column(String(100))
    configuration: Mapped[Optional[str]] = mapped_column(Text)
    """`configuration` is Optional for compatibility with pre-0.18.2 gateways.
    Use `get_gateway_configuration` to construct `configuration` for old gateways.
    """
    created_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)
    status: Mapped[GatewayStatus] = mapped_column(EnumAsString(GatewayStatus, 100))
    status_message: Mapped[Optional[str]] = mapped_column(Text)
    desired_replica_count: Mapped[Optional[int]] = mapped_column(Integer)
    """Only `None` for pre-0.21.0 gateways that were never scaled"""
    replica_scale_attempt: Mapped[int] = mapped_column(Integer, server_default="0")
    last_replica_scale_attempt_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime)
    last_update_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime)
    """Latest in-place update timestamp"""
    last_processed_at: Mapped[datetime] = mapped_column(NaiveDateTime)
    to_be_deleted: Mapped[bool] = mapped_column(Boolean, server_default=false())
    forbid_new_services: Mapped[bool] = mapped_column(Boolean, server_default=false())
    """
    `forbid_new_services` is useful when migrating off the gateway or doing maintenance.
    For now, it can only be set by server admins via an SQL query.
    """

    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    project: Mapped["ProjectModel"] = relationship(foreign_keys=[project_id])
    backend_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("backends.id", ondelete="CASCADE"))
    backend: Mapped["BackendModel"] = relationship()

    hostname: Mapped[Optional[str]] = mapped_column(String(255))
    """Hostname of the gateway's load balancer (e.g. ALB domain name for AWS ACM gateways).
    Unset when there is no load balancer.
    """
    backend_data: Mapped[Optional[str]] = mapped_column(Text)
    """Backend-specific load balancer resource data in JSON.
    """

    gateway_replica_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        "gateway_compute_id",
        ForeignKey("gateway_computes.id", ondelete="CASCADE"),
    )
    gateway_replica: Mapped[Optional["GatewayReplicaModel"]] = relationship(
        foreign_keys=[gateway_replica_id],
        back_populates="legacy_gateway",
    )
    """
    Relationship with the gateway replica for pre-0.20.25 gateways.
    Use `get_gateway_replica_models()` for version-agnostic gateway replica retrieval.
    """
    gateway_replicas: Mapped[List["GatewayReplicaModel"]] = relationship(
        back_populates="gateway",
        foreign_keys="GatewayReplicaModel.gateway_id",
    )
    """
    Relationship with gateway replicas.
    Pre-0.20.25 gateways can have an extra replica referenced by `GatewayModel.gateway_replica`.
    Use `get_gateway_replica_models()` for version-agnostic gateway replica retrieval.
    """

    runs: Mapped[List["RunModel"]] = relationship(back_populates="gateway")

    __table_args__ = (UniqueConstraint("project_id", "name", name="uq_gateways_project_id_name"),)

    # TODO: Add pipeline index ("ix_gateways_pipeline_fetch_q") if gateways become soft-deleted.


class GatewayReplicaModel(PipelineModelMixin, BaseModel):
    # "gateway compute" is a legacy term superseded by "gateway replica"
    __tablename__ = "gateway_computes"

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    name: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)
    last_processed_at: Mapped[datetime] = mapped_column(NaiveDateTime)
    skip_min_processing_interval: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false()
    )
    status: Mapped[GatewayReplicaStatus] = mapped_column(EnumAsString(GatewayReplicaStatus, 100))
    status_message: Mapped[Optional[str]] = mapped_column(Text)
    scale_in: Mapped[bool] = mapped_column(Boolean, server_default=false())
    """Indicates that replica termination is requested due to the gateway scaling in"""
    replica_num: Mapped[int] = mapped_column(Integer, server_default="0")
    instance_id: Mapped[Optional[str]] = mapped_column(String(100))
    ip_address: Mapped[Optional[str]] = mapped_column(String(100))
    """Gateway replica IP address or domain name (e.g., k8s can use domain names).
    **TODO**: rename.
    """
    hostname_deprecated_readonly: Mapped[Optional[str]] = mapped_column("hostname", String(100))
    """Replaced by GatewayModel.hostname since 0.21.0"""
    configuration: Mapped[Optional[str]] = mapped_column(Text)
    """`configuration` is optional for compatibility with pre-0.18.2 gateways.
    Use `get_gateway_replica_configuration` to construct `configuration` for old gateways.
    """
    backend_data: Mapped[Optional[str]] = mapped_column(Text)
    region: Mapped[Optional[str]] = mapped_column(String(100))

    gateway_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey(
            "gateways.id",
            ondelete="SET NULL",
            use_alter=True,
        )
    )
    gateway: Mapped[Optional["GatewayModel"]] = relationship(
        back_populates="gateway_replicas",
        foreign_keys=[gateway_id],
    )
    """
    Gateway. Can be None for pre-0.20.25 gateways, which use GatewayModel.gateway_replica_id to
    establish the relationship.
    """
    legacy_gateway: Mapped[Optional["GatewayModel"]] = relationship(
        back_populates="gateway_replica",
        foreign_keys="GatewayModel.gateway_replica_id",
        viewonly=True,
    )
    """
    Gateway for pre-0.20.25 gateways, where GatewayModel.gateway_replica_id points to this replica.
    Use `gateway or legacy_gateway` to get the gateway regardless of version.
    """

    backend_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("backends.id", ondelete="CASCADE"))
    backend: Mapped["BackendModel"] = relationship()

    ssh_private_key: Mapped[str] = mapped_column(Text)
    """`ssh_private_key` is the key used to authorize the server with the gateway."""
    ssh_public_key: Mapped[str] = mapped_column(Text)

    active: Mapped[bool] = mapped_column(Boolean, default=True)
    """`active` means the server should maintain a connection to the gateway."""
    deleted: Mapped[bool] = mapped_column(Boolean, server_default=false())
    app_updated_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)

    service_registrations: Mapped[List["ServiceRegistrationModel"]] = relationship(
        back_populates="gateway_replica"
    )
    service_replica_registrations: Mapped[List["ServiceReplicaRegistrationModel"]] = relationship(
        back_populates="gateway_replica"
    )

    __table_args__ = (
        Index(
            "ix_gateway_computes_pipeline_fetch_q",
            last_processed_at.asc(),
            postgresql_where=deleted == false(),
            sqlite_where=deleted == false(),
        ),
    )


class ServiceRegistrationModel(BaseModel):
    """Many-to-many association between services and gateway replicas"""

    __tablename__ = "service_registrations"

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("runs.id", ondelete="CASCADE"), index=True
    )
    run: Mapped["RunModel"] = relationship(back_populates="service_registrations")
    gateway_replica_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("gateway_computes.id", ondelete="CASCADE"), index=True
    )
    gateway_replica: Mapped["GatewayReplicaModel"] = relationship(
        back_populates="service_registrations"
    )
    is_registered: Mapped[bool] = mapped_column(Boolean, default=False)
    """Whether the service is successfully registered on this gateway replica"""
    register_attempt: Mapped[int] = mapped_column(Integer, default=0)
    register_status_message: Mapped[Optional[str]] = mapped_column(Text)
    unregister_attempt: Mapped[int] = mapped_column(Integer, default=0)
    unregister_status_message: Mapped[Optional[str]] = mapped_column(Text)

    __table_args__ = (
        UniqueConstraint(
            "run_id",
            "gateway_replica_id",
            name="uq_service_registrations_run_id_gateway_replica_id",
        ),
    )


class ServiceReplicaRegistrationModel(BaseModel):
    """Many-to-many association between service replicas and gateway replicas"""

    __tablename__ = "service_replica_registrations"

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("jobs.id", ondelete="CASCADE"), index=True
    )
    job: Mapped["JobModel"] = relationship(back_populates="service_replica_registrations")
    gateway_replica_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("gateway_computes.id", ondelete="CASCADE"), index=True
    )
    gateway_replica: Mapped["GatewayReplicaModel"] = relationship(
        back_populates="service_replica_registrations"
    )
    is_registered: Mapped[bool] = mapped_column(Boolean, default=False)
    """Whether the service replica is successfully registered on this gateway replica"""
    register_attempt: Mapped[int] = mapped_column(Integer, default=0)
    register_status_message: Mapped[Optional[str]] = mapped_column(Text)
    unregister_attempt: Mapped[int] = mapped_column(Integer, default=0)
    unregister_status_message: Mapped[Optional[str]] = mapped_column(Text)

    __table_args__ = (
        UniqueConstraint(
            "job_id",
            "gateway_replica_id",
            name="uq_service_replica_registrations_job_id_gateway_replica_id",
        ),
    )


# TODO: Drop after the release without pools
class PoolModel(BaseModel):
    __tablename__ = "pools"

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    name: Mapped[str] = mapped_column(String(50))
    created_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    deleted_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime)

    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    project: Mapped["ProjectModel"] = relationship(foreign_keys=[project_id])

    instances: Mapped[List["InstanceModel"]] = relationship(back_populates="pool", lazy="selectin")


class FleetModel(PipelineModelMixin, BaseModel):
    __tablename__ = "fleets"

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    name: Mapped[str] = mapped_column(String(100))

    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    project: Mapped["ProjectModel"] = relationship(foreign_keys=[project_id])

    created_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)
    last_processed_at: Mapped[datetime] = mapped_column(
        NaiveDateTime, default=get_current_datetime
    )
    skip_min_processing_interval: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false()
    )
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    deleted_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime)

    status: Mapped[FleetStatus] = mapped_column(EnumAsString(FleetStatus, 100), index=True)
    """`status` must be changed only via `switch_fleet_status()`."""
    status_message: Mapped[Optional[str]] = mapped_column(Text)

    spec: Mapped[str] = mapped_column(Text)

    runs: Mapped[List["RunModel"]] = relationship(back_populates="fleet")
    jobs: Mapped[List["JobModel"]] = relationship(back_populates="fleet")
    instances: Mapped[List["InstanceModel"]] = relationship(
        back_populates="fleet",
        foreign_keys="InstanceModel.fleet_id",
    )

    current_master_instance_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType(binary=False), index=True
    )

    consolidation_attempt: Mapped[int] = mapped_column(Integer, server_default="0")
    """`consolidation_attempt` counts how many times in a row the fleet needed consolidation.
    It allows increasing delays between attempts.
    """
    last_consolidated_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime)

    __table_args__ = (
        Index(
            "ix_fleets_pipeline_fetch_q",
            last_processed_at.asc(),
            postgresql_where=deleted == false(),
            sqlite_where=deleted == false(),
        ),
    )


class InstanceModel(PipelineModelMixin, BaseModel):
    __tablename__ = "instances"

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    name: Mapped[str] = mapped_column(String(50))

    instance_num: Mapped[int] = mapped_column(Integer, default=0)

    created_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)
    last_processed_at: Mapped[datetime] = mapped_column(
        NaiveDateTime, default=get_current_datetime
    )
    skip_min_processing_interval: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false()
    )
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    deleted_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime)

    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    project: Mapped["ProjectModel"] = relationship(foreign_keys=[project_id])

    # TODO: drop `pool_id` after the release without pools.
    pool_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("pools.id"),
        deferred=True,  # Not loaded so it can be deleted in the next releases
    )
    pool: Mapped[Optional["PoolModel"]] = relationship(back_populates="instances")

    fleet_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("fleets.id"), index=True)
    fleet: Mapped[Optional["FleetModel"]] = relationship(
        back_populates="instances",
        foreign_keys=[fleet_id],
    )
    """`fleet` can be `None` only for legacy instances created before fleets."""

    compute_group_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("compute_groups.id"), index=True
    )
    compute_group: Mapped[Optional["ComputeGroupModel"]] = relationship(back_populates="instances")

    status: Mapped[InstanceStatus] = mapped_column(EnumAsString(InstanceStatus, 100), index=True)
    """`status` must be changed only via `switch_instance_status()`."""
    unreachable: Mapped[bool] = mapped_column(Boolean)

    started_at: Mapped[Optional[datetime]] = mapped_column(
        NaiveDateTime, default=get_current_datetime
    )
    """`started_at` is used only for VM instances."""
    finished_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime)

    # TODO: introduce a field that stores all resolved instance profile parameters, similar to `job_spec`.
    profile: Mapped[Optional[str]] = mapped_column(Text)
    """`profile` stores raw profile data. Profile parameters are currently parsed every time they are
    accessed, for example through `profile.retry`.
    """
    requirements: Mapped[Optional[str]] = mapped_column(Text)
    instance_configuration: Mapped[Optional[str]] = mapped_column(Text)

    termination_policy: Mapped[Optional[TerminationPolicy]] = mapped_column(String(100))
    # TODO: consider not assigning `DEFAULT_FLEET_TERMINATION_IDLE_TIME` here and making this optional.
    termination_idle_time: Mapped[int] = mapped_column(
        Integer, default=DEFAULT_FLEET_TERMINATION_IDLE_TIME
    )
    """`termination_idle_time` stores the idle timeout used for termination decisions."""

    last_retry_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime, deferred=True)
    """`last_retry_at` is deprecated."""

    termination_deadline: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime)
    """`termination_deadline` is used for instance termination handling."""
    termination_reason: Mapped[Optional[InstanceTerminationReason]] = mapped_column(
        EnumAsString(
            InstanceTerminationReason,
            4000,
            fallback_deserializer=InstanceTerminationReason.from_legacy_str,
        )
    )
    """`termination_reason` may need legacy deserialization because dstack versions prior to 0.20.1 represented instance termination
    reasons as raw strings. Such strings may still be stored in the database, so this uses a
    wide column and a fallback deserializer to convert them to relevant enum members.
    """
    termination_reason_message: Mapped[Optional[str]] = mapped_column(String(4000))
    health_status: Mapped[Optional[str]] = mapped_column(String(4000), deferred=True)
    """`health_status` is deprecated since 0.19.22 and is no longer used."""
    health: Mapped[HealthStatus] = mapped_column(
        EnumAsString(HealthStatus, 100), default=HealthStatus.HEALTHY
    )
    first_termination_retry_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime)
    last_termination_retry_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime)

    backend: Mapped[Optional[BackendType]] = mapped_column(EnumAsString(BackendType, 100))
    backend_data: Mapped[Optional[str]] = mapped_column(Text)

    offer: Mapped[Optional[str]] = mapped_column(Text)
    """`offer` is not set for cloud fleets that have not started provisioning."""
    region: Mapped[Optional[str]] = mapped_column(String(2000))
    price: Mapped[Optional[float]] = mapped_column(Float)

    job_provisioning_data: Mapped[Optional[str]] = mapped_column(Text)

    provisioning_job_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType(binary=False), default=None
    )
    """When set, records the job that triggered this instance's creation.
    A PENDING instance with this field set is a placeholder managed by
    `JobSubmittedPipeline` and is not touched by `InstancePipeline`.
    """
    remote_connection_info: Mapped[Optional[str]] = mapped_column(Text)

    total_blocks: Mapped[Optional[int]] = mapped_column(Integer)
    """`total_blocks` uses `NULL` to mean `auto` during provisioning; once ready it is not `NULL`."""
    busy_blocks: Mapped[int] = mapped_column(Integer, default=0)

    jobs: Mapped[list["JobModel"]] = relationship(back_populates="instance")
    last_job_processed_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime)

    volume_attachments: Mapped[List["VolumeAttachmentModel"]] = relationship(
        back_populates="instance",
        cascade=CASCADE_DEFAULT_WITH_DELETE_ORPHAN,
    )

    provider_ref: Mapped[Optional[str]] = mapped_column(String(12), unique=True, index=True)
    """Set on provider resources for orphans matching. Recorded in `ProviderRefModel`.
    Placeholder instances get it on creation and keep it when promoted, so `run_job()`
    resources carry it too. `None` for older instances and compute group instances."""

    __table_args__ = (
        Index(
            "ix_instances_pipeline_fetch_q",
            last_processed_at.asc(),
            postgresql_where=deleted == false(),
            sqlite_where=deleted == false(),
        ),
    )


class InstanceHealthCheckModel(BaseModel):
    __tablename__ = "instance_health_checks"

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )

    instance_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("instances.id"))
    instance: Mapped["InstanceModel"] = relationship()

    collected_at: Mapped[datetime] = mapped_column(NaiveDateTime)
    status: Mapped[HealthStatus] = mapped_column(EnumAsString(HealthStatus, 100))
    response: Mapped[str] = mapped_column(Text)

    __table_args__ = (
        Index(
            "ix_instance_health_checks_instance_id_collected_at",
            instance_id,
            collected_at,
        ),
    )


class VolumeModel(PipelineModelMixin, BaseModel):
    __tablename__ = "volumes"

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    name: Mapped[str] = mapped_column(String(100))

    user_id: Mapped["UserModel"] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    user: Mapped["UserModel"] = relationship()

    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    project: Mapped["ProjectModel"] = relationship(foreign_keys=[project_id])

    created_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)
    last_processed_at: Mapped[datetime] = mapped_column(
        NaiveDateTime, default=get_current_datetime
    )
    last_job_processed_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime)
    """`last_job_processed_at` records the last time the volume was used by a job.
    Updated when a job terminates and used to delete volumes on `auto_cleanup_duration`.
    """
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    deleted_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime)
    to_be_deleted: Mapped[bool] = mapped_column(Boolean, server_default=false())

    status: Mapped[VolumeStatus] = mapped_column(EnumAsString(VolumeStatus, 100), index=True)
    """`status` must be changed only via `switch_volume_status()`."""
    status_message: Mapped[Optional[str]] = mapped_column(Text)

    configuration: Mapped[str] = mapped_column(Text)
    volume_provisioning_data: Mapped[Optional[str]] = mapped_column(Text)
    auto_cleanup_enabled: Mapped[Optional[bool]] = mapped_column(Boolean)
    """`auto_cleanup_enabled` is set for all new models, but old models may not have it."""

    attachments: Mapped[List["VolumeAttachmentModel"]] = relationship(back_populates="volume")

    volume_attachment_data: Mapped[Optional[str]] = mapped_column(Text)
    """`volume_attachment_data` is deprecated in favor of `VolumeAttachmentModel.attachment_data`."""

    __table_args__ = (
        Index(
            "ix_volumes_pipeline_fetch_q",
            last_processed_at.asc(),
            postgresql_where=deleted == false(),
            sqlite_where=deleted == false(),
        ),
    )


class VolumeAttachmentModel(BaseModel):
    __tablename__ = "volumes_attachments"

    volume_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("volumes.id"), primary_key=True)
    volume: Mapped[VolumeModel] = relationship(back_populates="attachments")
    instance_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("instances.id"), primary_key=True)
    instance: Mapped[InstanceModel] = relationship(back_populates="volume_attachments")
    attachment_data: Mapped[Optional[str]] = mapped_column(Text)


class PlacementGroupModel(PipelineModelMixin, BaseModel):
    __tablename__ = "placement_groups"

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    name: Mapped[str] = mapped_column(String(100))

    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    project: Mapped["ProjectModel"] = relationship(foreign_keys=[project_id])

    fleet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("fleets.id"))
    fleet: Mapped["FleetModel"] = relationship(foreign_keys=[fleet_id])
    # TODO: rename `fleet_deleted` to `to_be_deleted`.
    fleet_deleted: Mapped[bool] = mapped_column(Boolean, default=False)

    created_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)
    last_processed_at: Mapped[datetime] = mapped_column(
        NaiveDateTime, default=get_current_datetime
    )
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    deleted_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime)

    configuration: Mapped[str] = mapped_column(Text)
    provisioning_data: Mapped[Optional[str]] = mapped_column(Text)

    __table_args__ = (
        Index(
            "ix_placement_groups_pipeline_fetch_q",
            last_processed_at.asc(),
            postgresql_where=deleted == false(),
            sqlite_where=deleted == false(),
        ),
    )


class ComputeGroupModel(PipelineModelMixin, BaseModel):
    __tablename__ = "compute_groups"

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )

    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    project: Mapped["ProjectModel"] = relationship(foreign_keys=[project_id])

    fleet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("fleets.id"))
    fleet: Mapped["FleetModel"] = relationship(foreign_keys=[fleet_id])

    created_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)
    status: Mapped[ComputeGroupStatus] = mapped_column(EnumAsString(ComputeGroupStatus, 100))
    last_processed_at: Mapped[datetime] = mapped_column(
        NaiveDateTime, default=get_current_datetime
    )
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    deleted_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime)

    provisioning_data: Mapped[str] = mapped_column(Text)

    first_termination_retry_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime)
    last_termination_retry_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime)

    instances: Mapped[List["InstanceModel"]] = relationship(back_populates="compute_group")

    __table_args__ = (
        Index(
            "ix_compute_groups_pipeline_fetch_q",
            last_processed_at.asc(),
            postgresql_where=status.not_in(ComputeGroupStatus.finished_statuses()),
            sqlite_where=status.not_in(ComputeGroupStatus.finished_statuses()),
        ),
    )


class JobMetricsPoint(BaseModel):
    __tablename__ = "job_metrics_points"

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )

    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("jobs.id"), index=True)
    job: Mapped["JobModel"] = relationship()

    timestamp_micro: Mapped[int] = mapped_column(BigInteger)
    cpu_usage_micro: Mapped[int] = mapped_column(BigInteger)
    memory_usage_bytes: Mapped[int] = mapped_column(BigInteger)
    memory_working_set_bytes: Mapped[int] = mapped_column(BigInteger)

    gpus_memory_usage_bytes: Mapped[str] = mapped_column(Text)
    """`gpus_memory_usage_bytes` stores a JSON-encoded list of metric values with length `len(gpus)`."""
    gpus_util_percent: Mapped[str] = mapped_column(Text)
    """`gpus_util_percent` stores a JSON-encoded list of metric values with length `len(gpus)`."""


class JobPrometheusMetrics(BaseModel):
    __tablename__ = "job_prometheus_metrics"

    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("jobs.id"), primary_key=True)
    job: Mapped["JobModel"] = relationship()

    collected_at: Mapped[datetime] = mapped_column(NaiveDateTime)
    text: Mapped[str] = mapped_column(Text)
    """`text` stores the raw Prometheus text response."""


class ProbeModel(BaseModel):
    __tablename__ = "probes"
    __table_args__ = (UniqueConstraint("job_id", "probe_num", name="uq_probes_job_id_probe_num"),)

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    name: Mapped[str] = mapped_column(String(100))

    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("jobs.id"), primary_key=True)
    job: Mapped["JobModel"] = relationship(back_populates="probes")

    probe_num: Mapped[int] = mapped_column(Integer)
    """`probe_num` is the index in `JobSpec.probes`."""
    due: Mapped[datetime] = mapped_column(NaiveDateTime)
    success_streak: Mapped[int] = mapped_column(BigInteger)
    active: Mapped[bool] = mapped_column(Boolean)


class SecretModel(BaseModel):
    __tablename__ = "secrets"
    __table_args__ = (UniqueConstraint("project_id", "name", name="uq_secrets_project_id_name"),)

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )

    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    project: Mapped["ProjectModel"] = relationship()

    created_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)
    updated_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)

    name: Mapped[str] = mapped_column(String(200))
    value: Mapped[DecryptedString] = mapped_column(EncryptedString())


class EventModel(BaseModel):
    __tablename__ = "events"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType(binary=False), primary_key=True)
    message: Mapped[str] = mapped_column(Text)
    recorded_at: Mapped[datetime] = mapped_column(NaiveDateTime, index=True)

    actor_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    actor_user: Mapped[Optional["UserModel"]] = relationship()

    targets: Mapped[List["EventTargetModel"]] = relationship(back_populates="event")


class EventTargetModel(BaseModel):
    __tablename__ = "event_targets"

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )

    event_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("events.id", ondelete="CASCADE"), index=True
    )
    event: Mapped["EventModel"] = relationship()

    entity_project_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=True, index=True
    )
    entity_project: Mapped[Optional["ProjectModel"]] = relationship()

    entity_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("runs.id", ondelete="CASCADE"), nullable=True, index=True
    )
    entity_run: Mapped[Optional["RunModel"]] = relationship()

    entity_fleet_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("fleets.id", ondelete="CASCADE"), nullable=True, index=True
    )
    entity_fleet: Mapped[Optional["FleetModel"]] = relationship()

    entity_gateway_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType(binary=False), nullable=True, index=True
    )
    """Not a foreign key, to preserve events after gateway hard-deletion."""

    entity_type: Mapped[EventTargetType] = mapped_column(
        EnumAsString(EventTargetType, 100), index=True
    )
    entity_id: Mapped[uuid.UUID] = mapped_column(UUIDType(binary=False), index=True)
    entity_name: Mapped[str] = mapped_column(String(200))


class ExportModel(BaseModel):
    __tablename__ = "exports"
    __table_args__ = (UniqueConstraint("project_id", "name", name="uq_exports_project_id_name"),)

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    name: Mapped[str] = mapped_column(String(100))
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    project: Mapped["ProjectModel"] = relationship()
    is_global: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    created_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)
    imports: Mapped[List["ImportModel"]] = relationship(
        back_populates="export",
        cascade=CASCADE_DEFAULT_WITH_DELETE_ORPHAN,
    )
    exported_fleets: Mapped[List["ExportedFleetModel"]] = relationship(
        back_populates="export",
        cascade=CASCADE_DEFAULT_WITH_DELETE_ORPHAN,
    )
    exported_gateways: Mapped[List["ExportedGatewayModel"]] = relationship(
        back_populates="export",
        cascade=CASCADE_DEFAULT_WITH_DELETE_ORPHAN,
    )
    exported_models: Mapped[List["ExportedModelModel"]] = relationship(
        back_populates="export",
        cascade=CASCADE_DEFAULT_WITH_DELETE_ORPHAN,
    )


class ImportModel(BaseModel):
    __tablename__ = "imports"
    __table_args__ = (
        UniqueConstraint(
            "project_id",
            "export_id",
            name="uq_imports_project_id_export_id",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    project: Mapped["ProjectModel"] = relationship()
    export_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("exports.id", ondelete="CASCADE"), index=True
    )
    export: Mapped["ExportModel"] = relationship()
    created_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)


class ExportedFleetModel(BaseModel):
    __tablename__ = "exported_fleets"
    __table_args__ = (
        UniqueConstraint("export_id", "fleet_id", name="uq_exported_fleets_export_id_fleet_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    export_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("exports.id", ondelete="CASCADE"), index=True
    )
    export: Mapped["ExportModel"] = relationship()
    fleet_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("fleets.id", ondelete="CASCADE"), index=True
    )
    fleet: Mapped["FleetModel"] = relationship()


class ExportedGatewayModel(BaseModel):
    __tablename__ = "exported_gateways"
    __table_args__ = (
        UniqueConstraint(
            "export_id", "gateway_id", name="uq_exported_gateways_export_id_gateway_id"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    export_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("exports.id", ondelete="CASCADE"), index=True
    )
    export: Mapped["ExportModel"] = relationship()
    gateway_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("gateways.id", ondelete="CASCADE"), index=True
    )
    gateway: Mapped["GatewayModel"] = relationship()


class ExportedModelModel(BaseModel):
    __tablename__ = "exported_models"
    __table_args__ = (
        UniqueConstraint("export_id", "name", name="uq_exported_models_export_id_name"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    export_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("exports.id", ondelete="CASCADE"), index=True
    )
    export: Mapped["ExportModel"] = relationship()
    name: Mapped[str] = mapped_column(Text)
    """`name` is the name of the model in the export's project. The export holds the model
    by its name and not by the service that declares it, so the model stays exported
    when the service is stopped and applied again or replaced by another service.
    """


class UserPublicKeyModel(BaseModel):
    __tablename__ = "user_public_keys"
    __table_args__ = (
        UniqueConstraint("user_id", "fingerprint", name="uq_user_public_keys_user_id_fingerprint"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    created_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    user: Mapped["UserModel"] = relationship()
    name: Mapped[str] = mapped_column(String(100))
    type: Mapped[str] = mapped_column(String(100))
    """`type` is a key type identifier used by OpenSSH, e.g., `ssh-rsa`, `ecdsa-sha2-nistp521`."""
    fingerprint: Mapped[str] = mapped_column(String(100))
    """`fingerprint` stores a key digest in the format used by OpenSSH: `SHA256:<base64>`."""
    key: Mapped[str] = mapped_column(Text)
    """`key` stores a public key in the OpenSSH disk (ASCII-armored) format."""


class OrphanCleanupModel(PipelineModelMixin, BaseModel):
    __tablename__ = "orphan_cleanups"

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    backend_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("backends.id", ondelete="CASCADE"), unique=True
    )
    backend: Mapped["BackendModel"] = relationship()
    created_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)
    last_processed_at: Mapped[datetime] = mapped_column(
        NaiveDateTime, default=get_current_datetime
    )
    cleanup_attempt: Mapped[int] = mapped_column(Integer, server_default="0")
    """Consecutive failed cleanups. Determines the retry delay."""
    clean_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime)
    """Start of the last clean cleanup minus a margin for timing inaccuracies.
    Later instance or job activity makes the backend eligible for cleanup."""
    clean_mode: Mapped[Optional[OrphanCleanupMode]] = mapped_column(
        EnumAsString(OrphanCleanupMode, 100)
    )
    """Mode `clean_at` was reached in. The backend is eligible for cleanup again if the current mode differs."""

    __table_args__ = (Index("ix_orphan_cleanups_pipeline_fetch_q", last_processed_at.asc()),)


class ProviderRefModel(BaseModel):
    """
    A `provider_ref` issued by the server, committed with its owner record before any provider
    call that uses it. Rows are not deleted together with owners, so that resources of deleted
    owners (e.g. placeholder instances of failed `run_job()` calls) are still matched as orphans.
    Resources with a `provider_ref` that has no row are not owned by the project.
    """

    # TODO: Delete rows of deleted or terminated owners after a retention period.
    # A row is added per fleet instance and per placeholder instance, i.e. per job submission
    # that provisions new capacity, including no-capacity retries.

    __tablename__ = "provider_refs"

    provider_ref: Mapped[str] = mapped_column(String(12), primary_key=True)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    owner_type: Mapped[OwnerType] = mapped_column(EnumAsString(OwnerType, 100))
    owner_id: Mapped[uuid.UUID] = mapped_column(UUIDType(binary=False))
    """Not a foreign key, since owners may be deleted. Kept to report orphans of deleted owners
    in the owner's events."""
    owner_name: Mapped[str] = mapped_column(String(50))
    created_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)

    __table_args__ = (Index("ix_provider_refs_project_id_created_at", project_id, created_at),)


class EndpointSlotModel(BaseModel):
    __tablename__ = "endpoint_slots"

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    project: Mapped["ProjectModel"] = relationship()
    gateway_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("gateways.id", ondelete="SET NULL"), nullable=True
    )
    hostname: Mapped[str] = mapped_column(String(255), unique=True)
    pool: Mapped[str] = mapped_column(String(100), default="default")
    state: Mapped[str] = mapped_column(String(32), default="available")
    generation: Mapped[int] = mapped_column(Integer, default=0)
    route_revision: Mapped[int] = mapped_column(Integer, default=0)
    auth_epoch: Mapped[int] = mapped_column(Integer, default=0)
    owner_session_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType(binary=False), nullable=True
    )
    owner_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType(binary=False), nullable=True
    )
    owner_job_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType(binary=False), nullable=True
    )
    replica_group: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    replica_index: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    desired_target: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    desired_action: Mapped[str] = mapped_column(String(32), default="remove")
    drain_deadline_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime, nullable=True)
    quarantine_until: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime, nullable=True)
    reserved_until: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime, nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)
    updated_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)

    __table_args__ = (
        Index("ix_endpoint_slots_project_state", project_id, state),
        Index("ix_endpoint_slots_pool_state", pool, state),
        Index("ix_endpoint_slots_owner_run", owner_run_id),
    )


class EndpointBindingModel(BaseModel):
    __tablename__ = "endpoint_bindings"

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    endpoint_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("endpoint_slots.id", ondelete="CASCADE")
    )
    generation: Mapped[int] = mapped_column(Integer)
    session_id: Mapped[uuid.UUID] = mapped_column(UUIDType(binary=False))
    run_id: Mapped[uuid.UUID] = mapped_column(UUIDType(binary=False))
    job_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType(binary=False), nullable=True)
    replica_group: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    replica_index: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    bound_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)
    released_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime, nullable=True)
    release_reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    __table_args__ = (Index("ix_endpoint_bindings_endpoint_gen", endpoint_id, generation),)


class EndpointRouteAckModel(BaseModel):
    __tablename__ = "endpoint_route_acks"

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    endpoint_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("endpoint_slots.id", ondelete="CASCADE")
    )
    gateway_replica_id: Mapped[uuid.UUID] = mapped_column(UUIDType(binary=False))
    gateway_boot_id: Mapped[uuid.UUID] = mapped_column(UUIDType(binary=False))
    generation: Mapped[int] = mapped_column(Integer)
    route_revision: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(32))
    route_hash: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    active_connections: Mapped[int] = mapped_column(Integer, default=0)
    acked_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)

    __table_args__ = (
        Index(
            "ix_endpoint_route_acks_lookup",
            endpoint_id,
            generation,
            route_revision,
            gateway_replica_id,
        ),
    )


class EndpointIdempotencyModel(BaseModel):
    __tablename__ = "endpoint_idempotency"

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    idempotency_key: Mapped[str] = mapped_column(String(255))
    request_hash: Mapped[str] = mapped_column(String(128))
    response_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)
    expires_at: Mapped[datetime] = mapped_column(NaiveDateTime)

    __table_args__ = (
        UniqueConstraint("project_id", "idempotency_key", name="uq_endpoint_idempotency"),
    )


# --- Direct-Origin Endpoint Controller (exact DNS + host Caddy) ---


class DirectOriginMachineModel(BaseModel):
    __tablename__ = "direct_origin_machines"

    machine_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    provider: Mapped[str] = mapped_column(String(64))
    public_ipv4: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    public_ipv6: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    ingress_type: Mapped[str] = mapped_column(String(32), default="caddy")
    direct_origin_capable: Mapped[bool] = mapped_column(Boolean, default=False)
    capabilities_json: Mapped[str] = mapped_column(Text, default="{}")
    agent_token_hash: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    last_agent_heartbeat: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)
    updated_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)


class DirectEndpointModel(BaseModel):
    __tablename__ = "direct_endpoints"

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    hostname: Mapped[str] = mapped_column(String(255), unique=True)
    state: Mapped[str] = mapped_column(String(32), default="available")
    generation: Mapped[int] = mapped_column(Integer, default=0)
    route_revision: Mapped[int] = mapped_column(Integer, default=0)
    deployment_session_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType(binary=False), nullable=True
    )
    owner_kind: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    owner_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType(binary=False), nullable=True
    )
    owner_job_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType(binary=False), nullable=True
    )
    owner_replica_num: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    owner_child_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    machine_id: Mapped[Optional[str]] = mapped_column(
        ForeignKey("direct_origin_machines.machine_id", ondelete="SET NULL"), nullable=True
    )
    origin_ip: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    private_http_target: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    auth_policy: Mapped[str] = mapped_column(String(32), default="application")
    readiness_path: Mapped[str] = mapped_column(String(255), default="/healthz")
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    quarantine_until: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)
    assigned_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime, nullable=True)
    released_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)

    __table_args__ = (
        Index("ix_direct_endpoints_project_state", project_id, state),
        Index("ix_direct_endpoints_owner_run", owner_run_id),
        Index("ix_direct_endpoints_machine", machine_id),
    )


class DirectEndpointDnsModel(BaseModel):
    __tablename__ = "direct_endpoint_dns"

    endpoint_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("direct_endpoints.id", ondelete="CASCADE"), primary_key=True
    )
    cloudflare_zone_id: Mapped[str] = mapped_column(String(64))
    cloudflare_record_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    record_type: Mapped[str] = mapped_column(String(8), default="A")
    desired_origin_ip: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    observed_origin_ip: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    desired_generation: Mapped[int] = mapped_column(Integer, default=0)
    sync_status: Mapped[str] = mapped_column(String(32), default="pending")
    last_synced_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime, nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class DirectEndpointHostRouteModel(BaseModel):
    __tablename__ = "direct_endpoint_host_routes"

    endpoint_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("direct_endpoints.id", ondelete="CASCADE"), primary_key=True
    )
    machine_id: Mapped[str] = mapped_column(String(255))
    hostname: Mapped[str] = mapped_column(String(255))
    private_target: Mapped[str] = mapped_column(String(512))
    generation: Mapped[int] = mapped_column(Integer)
    route_revision: Mapped[int] = mapped_column(Integer)
    desired_state: Mapped[str] = mapped_column(String(32), default="upsert")
    observed_state: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    agent_boot_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    acknowledged_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime, nullable=True)


class DirectEndpointHealthCurrentModel(BaseModel):
    __tablename__ = "direct_endpoint_health_current"

    endpoint_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("direct_endpoints.id", ondelete="CASCADE"), primary_key=True
    )
    check_type: Mapped[str] = mapped_column(String(64), primary_key=True)
    status: Mapped[str] = mapped_column(String(32), default="unknown")
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    last_http_status: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    last_latency_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    last_checked_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime, nullable=True)
    last_healthy_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime, nullable=True)


class DirectEndpointHealthHistoryModel(BaseModel):
    __tablename__ = "direct_endpoint_health_history"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    endpoint_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("direct_endpoints.id", ondelete="CASCADE")
    )
    generation: Mapped[int] = mapped_column(Integer)
    checked_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)
    check_type: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(32))
    http_status: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    latency_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    error_code: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    __table_args__ = (
        Index("ix_direct_endpoint_health_history_ep_time", endpoint_id, checked_at),
    )


class DirectEndpointOperationModel(BaseModel):
    __tablename__ = "direct_endpoint_operations"

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    endpoint_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("direct_endpoints.id", ondelete="SET NULL"), nullable=True
    )
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    stage: Mapped[str] = mapped_column(String(64))
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)
    updated_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)


class DirectEndpointIdempotencyModel(BaseModel):
    __tablename__ = "direct_endpoint_idempotency"

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    idempotency_key: Mapped[str] = mapped_column(String(255))
    request_hash: Mapped[str] = mapped_column(String(128))
    response_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)
    expires_at: Mapped[datetime] = mapped_column(NaiveDateTime)

    __table_args__ = (
        UniqueConstraint(
            "project_id", "idempotency_key", name="uq_direct_endpoint_idempotency"
        ),
    )


class DirectEndpointAuditEventModel(BaseModel):
    __tablename__ = "direct_endpoint_audit_events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    endpoint_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType(binary=False), nullable=True
    )
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    event_type: Mapped[str] = mapped_column(String(64))
    message: Mapped[str] = mapped_column(Text)
    details_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)

    __table_args__ = (Index("ix_direct_endpoint_audit_project_time", project_id, created_at),)


class DirectEndpointBindingHistoryModel(BaseModel):
    __tablename__ = "direct_endpoint_binding_history"

    id: Mapped[uuid.UUID] = mapped_column(
        UUIDType(binary=False), primary_key=True, default=uuid.uuid4
    )
    endpoint_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("direct_endpoints.id", ondelete="CASCADE")
    )
    generation: Mapped[int] = mapped_column(Integer)
    route_revision: Mapped[int] = mapped_column(Integer)
    machine_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    private_http_target: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    owner_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType(binary=False), nullable=True
    )
    owner_job_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType(binary=False), nullable=True
    )
    bound_at: Mapped[datetime] = mapped_column(NaiveDateTime, default=get_current_datetime)
    released_at: Mapped[Optional[datetime]] = mapped_column(NaiveDateTime, nullable=True)
    release_reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
