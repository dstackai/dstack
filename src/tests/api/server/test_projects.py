import json
import logging

from dstack._internal.utils.common import get_or_error
from dstack.api.server._projects import ProjectsAPIClient
from tests.api.server.common import RequestRecorder

PROJECT_PAYLOAD = {
    "project_id": "1b0e1b45-2f8c-4ab6-8010-a0d1a3e44e0e",
    "project_name": "p",
    "owner": {
        "id": "2b0e1b45-2f8c-4ab6-8010-a0d1a3e44e0e",
        "username": "u",
        "created_at": "2023-01-02T03:04:00Z",
        "global_role": "user",
        "email": None,
        "active": True,
        "permissions": {"can_create_projects": True},
        "ssh_public_key": None,
    },
    "created_at": "2023-01-02T03:04:00Z",
    "backends": [],
    "members": [],
    "is_public": False,
}


class TestProjectsAPIClientList:
    def test_projects_list_omits_unset_fields_and_parses_info_list(self):
        request = RequestRecorder(payload={"total_count": 1, "projects": [PROJECT_PAYLOAD]})
        client = ProjectsAPIClient(_request=request, _logger=logging.getLogger("test"))

        result = client.list(return_total_count=True)

        assert json.loads(get_or_error(request.last_body)) == {
            "include_not_joined": True,
            "return_total_count": True,
        }
        assert result.total_count == 1
        assert result.projects[0].project_name == "p"

    def test_projects_list_parses_list_response(self):
        request = RequestRecorder(payload=[PROJECT_PAYLOAD])
        client = ProjectsAPIClient(_request=request, _logger=logging.getLogger("test"))
        result = client.list()
        assert isinstance(result, list)
        assert result[0].project_name == PROJECT_PAYLOAD["project_name"]
