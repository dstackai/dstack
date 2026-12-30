import re
from pathlib import Path

from dstack._internal.server.schemas.runner import _SUBMIT_BODY_INCLUDE

_RUNNER_SCHEMAS_PATH = Path(__file__).parents[5] / "runner/internal/runner/schemas/schemas.go"


class TestSubmitBodyInclude:
    # Reads the runner's Go source: the runner's schema and the include set are maintained
    # separately, and a job spec field missing from the include set never reaches the runner,
    # which then silently goes without it.
    def test_includes_every_job_spec_field_the_runner_reads(self):
        source = _RUNNER_SCHEMAS_PATH.read_text()
        struct = re.search(r"^type JobSpec struct \{\n(.*?)^\}", source, re.MULTILINE | re.DOTALL)
        assert struct is not None
        runner_fields = set(re.findall(r'json:"(\w+)', struct.group(1)))
        assert "commands" in runner_fields

        assert runner_fields - _SUBMIT_BODY_INCLUDE["job_spec"] == set()
