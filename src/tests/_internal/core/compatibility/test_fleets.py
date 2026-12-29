import uuid
from datetime import datetime, timezone

from dstack._internal.core.backends.vastai.profile_options import VastAIProfileOptions
from dstack._internal.core.compatibility.fleets import (
    get_apply_plan_excludes,
    get_fleet_spec_excludes,
)
from dstack._internal.core.models.fleets import ApplyFleetPlanInput, Fleet, FleetSpec, FleetStatus
from dstack._internal.core.models.instances import Instance, InstanceStatus
from dstack._internal.core.models.profiles import Profile
from dstack._internal.server.schemas.fleets import ApplyFleetPlanRequest
from dstack._internal.server.testing.common import get_fleet_configuration, get_fleet_spec


def _fleet_spec(min_inet_down=None) -> FleetSpec:
    conf = get_fleet_configuration()
    conf.backend_options = [VastAIProfileOptions(min_score=100, min_inet_down=min_inet_down)]
    profile = Profile(backend_options=[VastAIProfileOptions(min_inet_down=min_inet_down)])
    return get_fleet_spec(conf=conf, profile=profile)


class TestGetFleetSpecExcludes:
    def test_omits_unset_vastai_min_inet_down(self):
        spec = _fleet_spec()

        body = spec.model_dump(exclude=get_fleet_spec_excludes(spec))

        assert body["configuration"]["backend_options"] == [
            {"type": "vastai", "offer_order": None, "min_reliability": None, "min_score": 100}
        ]
        assert "min_inet_down" not in body["profile"]["backend_options"][0]

    def test_keeps_set_vastai_min_inet_down(self):
        spec = _fleet_spec(min_inet_down=8000)

        body = spec.model_dump(exclude=get_fleet_spec_excludes(spec))

        assert body["configuration"]["backend_options"][0]["min_inet_down"] == 8000
        assert body["profile"]["backend_options"][0]["min_inet_down"] == 8000


class TestGetApplyPlanExcludes:
    def test_omits_instance_fields_unknown_to_older_servers(self):
        created = datetime(2026, 12, 29, tzinfo=timezone.utc)
        fleet = Fleet(
            id=uuid.uuid4(),
            name="fleet",
            project_name="main",
            spec=_fleet_spec(),
            created_at=created,
            status=FleetStatus.ACTIVE,
            instances=[
                Instance(
                    id=uuid.uuid4(),
                    project_name="main",
                    name="fleet-0",
                    instance_num=0,
                    status=InstanceStatus.IDLE,
                    created=created,
                )
            ],
        )
        plan_input = ApplyFleetPlanInput(spec=fleet.spec, current_resource=fleet)

        body = ApplyFleetPlanRequest(plan=plan_input, force=False).model_dump(
            exclude=get_apply_plan_excludes(plan_input)
        )

        instance = body["plan"]["current_resource"]["instances"][0]
        assert instance["name"] == "fleet-0"
        assert not {"drain", "users"} & instance.keys()
