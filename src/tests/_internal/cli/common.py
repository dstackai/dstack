import os
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import IO, Any, List, Optional, cast
from unittest.mock import patch
from uuid import uuid4

from rich.console import Console
from rich.theme import Theme

from dstack._internal.cli.main import main
from dstack._internal.cli.models.preset_agent import (
    PresetAgentSuccess,
    PresetSessionFinalize,
    PresetSessionRun,
    PresetSessionState,
    PresetSessionWorkspace,
    PresetTrialBenchmark,
    PresetTrialResult,
)
from dstack._internal.cli.models.presets import (
    PresetSessionEntry,
    PresetTrialsSummary,
    VerifiedPreset,
)
from dstack._internal.cli.services.presets.agents.base import PresetAgentSpec
from dstack._internal.cli.services.presets.store import PresetStore
from dstack._internal.compat import IS_WINDOWS
from dstack._internal.core.models.common import validate_extra_ignore
from dstack._internal.core.models.configurations import (
    DEFAULT_REPLICA_GROUP_NAME,
    PresetConfiguration,
    ServiceConfiguration,
)
from dstack._internal.core.models.instances import Disk, Gpu, Resources
from dstack._internal.core.models.presets import (
    AnyPresetConstraints,
    PresetBenchmark,
    PresetResult,
    PresetVerificationReplicaGroup,
)
from dstack._internal.core.models.resources import ResourcesSpec
from dstack._internal.core.models.runs import JobStatus, Run, RunStatus, ServiceSpec
from dstack.api import Client


def plain_console(file: IO[str], *, width: int = 250) -> Console:
    """A plain-text console for asserting on CLI table output."""
    return Console(
        file=file,
        width=width,
        color_system=None,
        theme=Theme({"secondary": "grey58"}),
    )


def run_dstack_cli(
    cli_args: List[str],
    home_dir: Optional[Path] = None,
    repo_dir: Optional[Path] = None,
) -> int:
    exit_code = 0
    cwd = os.getcwd()
    prev_home_dir = os.environ.get("HOME")
    prev_userprofile = os.environ.get("USERPROFILE")
    if repo_dir is not None:
        os.chdir(repo_dir)
    if home_dir is not None:
        os.environ["HOME"] = str(home_dir)
        if IS_WINDOWS:
            os.environ["USERPROFILE"] = str(home_dir)
    with patch("sys.argv", ["dstack"] + cli_args):
        try:
            main()
        except SystemExit as e:
            # Same as the process exit status: no code is success, a non-int code is an error
            if e.code is None:
                exit_code = 0
            elif isinstance(e.code, int):
                exit_code = e.code
            else:
                exit_code = 1
        finally:
            if home_dir is not None:
                if prev_home_dir is None:
                    os.environ.pop("HOME", None)
                else:
                    os.environ["HOME"] = prev_home_dir
                if IS_WINDOWS:
                    if prev_userprofile is None:
                        os.environ.pop("USERPROFILE", None)
                    else:
                        os.environ["USERPROFILE"] = prev_userprofile
            if repo_dir is not None:
                os.chdir(cwd)
    return exit_code


# The trial workload from the SGLang session in dstackai/dstack#4198: a synthetic
# shared-prefix benchmark run with a tool that does not call its generated data
# `random`. It used to match neither of the two workload models the schema offered.
SHARED_PREFIX_WORKLOAD = {
    "api": "completions",
    "dataset": "generated-shared-prefix",
    "num_requests": 16,
    "input_tokens": 131072,
    "output_tokens": 512,
    "concurrency": 4,
    "shared_prefix_tokens": 130048,
}


def get_preset_benchmark() -> PresetBenchmark:
    benchmark = PresetBenchmark.model_validate(
        {
            "tool": "vllm bench serve",
            "tool_version": "0.11.0",
            "command": "vllm bench serve --base-url $SERVICE_URL",
            "workload": {
                "api": "chat_completions",
                "num_requests": 16,
                "input_tokens": 1024,
                "output_tokens": 128,
                "concurrency": 1,
            },
            "metrics": {
                "successful_requests": 16,
                "failed_requests": 0,
                "duration_seconds": 48.64,
                "total_input_tokens": 16384,
                "total_output_tokens": 2048,
                "output_tok_per_s": 42.1,
                "per_user_tok_per_s": 42.1,
                "ttft_ms": {"mean": 110.9, "p50": 108.2, "p99": 121.6},
                "tpot_ms": {"mean": 7.5, "p50": 7.4, "p99": 8.1},
            },
        }
    )
    return benchmark


def get_preset(
    *,
    preset_id: str = "8f3a12c4",
    context_length: int = 32768,
) -> VerifiedPreset:
    resources = ResourcesSpec.model_validate(
        {
            "cpu": "16",
            "memory": "64GB",
            "disk": "200GB",
            "gpu": {"name": "A6000", "memory": "48GB", "count": 1},
        }
    )
    return VerifiedPreset(
        configuration=PresetConfiguration.model_validate(
            {
                "type": "preset",
                "base": "Qwen/Qwen3.5-27B",
                "trials": 3,
                "concurrency": 1,
                "input_tokens": 1024,
                "output_tokens": 128,
            }
        ),
        base="Qwen/Qwen3.5-27B",
        id=preset_id,
        repo="community/Qwen3.5-27B-GPTQ-Int4",
        created_at=datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc),
        service=ServiceConfiguration.model_validate(
            {
                "image": "vllm/vllm-openai:v0.11.0",
                "commands": ["vllm serve community/Qwen3.5-27B-GPTQ-Int4"],
                "port": 8000,
                "model": "Qwen/Qwen3.5-27B",
                "resources": {"gpu": "nvidia:40GB..48GB:1"},
                "env": ["HF_TOKEN"],
            }
        ),
        best_trial=1,
        result=[
            PresetResult(
                concurrency=1,
                context_length=context_length,
                benchmark=get_preset_benchmark(),
            )
        ],
        verified_on=[
            PresetVerificationReplicaGroup(name=DEFAULT_REPLICA_GROUP_NAME, replicas=[resources])
        ],
    )


def get_running_service_run() -> Run:
    service = ServiceConfiguration.model_validate(
        {
            "name": "qwen-build-2",
            "image": "vllm/vllm-openai:v0.11.0",
            "commands": [
                "vllm serve community/Qwen3.5-27B-GPTQ-Int4 --served-model-name Qwen/Qwen3.5-27B"
            ],
            "port": 8000,
            "model": "Qwen/Qwen3.5-27B",
            "gateway": "benchmark-gateway",
            "fleets": ["gpu-fleet"],
            "backends": ["verda"],
            "spot_policy": "auto",
            "max_price": 0.5,
            "env": {"LICENSE": "license-secret", "TOKENIZERS_PARALLELISM": "false"},
            "resources": {"gpu": "40GB..48GB:1"},
        }
    )
    resources = Resources(
        cpus=16,
        memory_mib=64 * 1024,
        gpus=[Gpu(name="A6000", memory_mib=48 * 1024)],
        spot=False,
        disk=Disk(size_mib=200 * 1024),
    )
    job = SimpleNamespace(
        job_spec=SimpleNamespace(job_num=0, replica_num=0, replica_group="0"),
        job_submissions=[
            SimpleNamespace(
                deployment_num=0,
                status=JobStatus.RUNNING,
                job_provisioning_data=SimpleNamespace(
                    instance_type=SimpleNamespace(resources=resources)
                ),
                job_runtime_data=None,
            )
        ],
    )
    return Run.model_construct(
        id=uuid4(),
        project_name="main",
        status=RunStatus.RUNNING,
        run_spec=SimpleNamespace(run_name="qwen-build-2", configuration=service),
        jobs=[job],
        service=ServiceSpec(url="/proxy/services/main/qwen-build-2/"),
        deployment_num=0,
    )


def get_session_state(**overrides: Any) -> PresetSessionState:
    fields: dict[str, Any] = {
        "id": "ab12cd34",
        "name": None,
        "model": "Qwen/Qwen3.5-27B",
        "trials_num": None,
        "previous": [],
        "created_at": datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc),
        "status": "running",
        "owner": None,
        "run": None,
    }
    fields.update(overrides)
    return PresetSessionState(**fields)


def get_agent_spec(**overrides: Any) -> PresetAgentSpec:
    fields: dict[str, Any] = {
        "executable": "claude",
        "api_key": "anthropic-secret",
        "model": "claude-test",
        "effort": None,
    }
    fields.update(overrides)
    return PresetAgentSpec(**fields)


def get_session_run(**overrides: Any) -> PresetSessionRun:
    fields: dict[str, Any] = {
        "workspace": PresetSessionWorkspace(path="/tmp/preset-ws", alias="/tmp/preset-ws"),
        "finalize": PresetSessionFinalize(project="main", keep_service=False),
        "agent_provider": "claude",
        "agent_model": None,
        "session_process": None,
        "session_id": None,
    }
    fields.update(overrides)
    return PresetSessionRun(**fields)


def get_preset_constraints(**overrides: Any) -> AnyPresetConstraints:
    """`constraints.json` as a session records it: synthetic by default, a
    dataset one when `dataset` is given."""
    fields: dict[str, Any] = {
        "run_name_prefix": "qwen-ab12cd34",
        "model": {"base": "Qwen/Qwen3.5-27B"},
        "min_context_length": 8192,
        "max_ttft": 5000,
        "trials_num": 3,
        "concurrency": [1],
        "baseline": True,
        "fleets": ["gpu-fleet"],
        "env": [],
    }
    if "dataset" not in overrides:
        fields.update({"input_tokens": 1024, "output_tokens": 1024, "shared_prefix_tokens": 0})
    fields.update(overrides)
    return validate_extra_ignore(AnyPresetConstraints, fields)


def get_trial_result(
    *,
    tok_s: float = 42.0,
    tpot_ms: Optional[float] = None,
    ttft_ms: Optional[float] = None,
    concurrency: int = 1,
    context_length: Optional[int] = None,
    failed: bool = False,
) -> PresetTrialResult:
    """One `result` entry of a `trial.json`, with a benchmark that measured
    `tok_s` over one second, so it must be a whole number of tokens. `tpot_ms`
    sets the mean and `ttft_ms` the p50, the statistics the listing shows."""
    benchmark = get_preset_benchmark().model_dump()
    benchmark["workload"]["concurrency"] = concurrency
    benchmark["metrics"].update({"duration_seconds": 1.0, "total_output_tokens": tok_s})
    if tpot_ms is not None:
        benchmark["metrics"]["tpot_ms"]["mean"] = tpot_ms
    if ttft_ms is not None:
        benchmark["metrics"]["ttft_ms"]["p50"] = ttft_ms
    return PresetTrialResult(
        concurrency=concurrency,
        context_length=context_length,
        benchmark=PresetTrialBenchmark.model_validate(benchmark),
        failed=failed,
    )


def get_trials_summary(count: int = 0, **overrides: Any) -> PresetTrialsSummary:
    """`count` trials that produced no benchmark, unless `series` and `failed`
    say otherwise."""
    fields: dict[str, Any] = {"count": count, "series": [None] * count, "failed": [False] * count}
    fields.update(overrides)
    return PresetTrialsSummary(**fields)


def get_session_entry(**overrides: Any) -> PresetSessionEntry:
    """A session as `dstack preset list` reads it. `model`, `trials_num` and
    `created_at` go to the stored state; the rest are entry fields."""
    state_overrides = {
        key: overrides.pop(key)
        for key in ("model", "trials_num", "created_at")
        if key in overrides
    }
    fields: dict[str, Any] = {
        "id": "ab12cd34",
        "name": None,
        "status": "running",
        "trials": get_trials_summary(),
        "verification": None,
        "constraints": None,
    }
    fields.update(overrides)
    state = get_session_state(id=fields["id"], status=fields["status"], **state_overrides)
    return PresetSessionEntry(state=state, **fields)


def get_successful_preset_report(run: Run) -> PresetAgentSuccess:
    return PresetAgentSuccess.model_validate(
        {
            "success": True,
            "run_id": run.id,
            "run_name": run.run_spec.run_name,
            "service_yaml": "type: service",
            "trial": 1,
            "base": "Qwen/Qwen3.5-27B",
            "model": "community/Qwen3.5-27B-GPTQ-Int4",
            "result": [
                {
                    "concurrency": 1,
                    "context_length": 32768,
                    "benchmark": get_preset_benchmark(),
                }
            ],
        }
    )


def get_verified_preset(store: PresetStore, preset_id: str) -> VerifiedPreset:
    preset = store.get(preset_id)
    assert isinstance(preset, VerifiedPreset)
    return preset


def get_fake_api(**attrs: Any) -> Client:
    # Only the attributes that the code under test reads
    return cast(Client, SimpleNamespace(**attrs))
