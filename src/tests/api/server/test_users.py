import json
import logging

from dstack._internal.core.models.users import UsersInfoList
from dstack._internal.utils.common import get_or_error
from dstack.api.server._users import UsersAPIClient
from tests.api.server.common import RequestRecorder

USER_PAYLOAD = {
    "id": "11111111-1111-4111-8111-111111111111",
    "username": "user",
    "created_at": "2023-01-02T03:04:00Z",
    "global_role": "user",
    "email": None,
    "active": True,
    "permissions": {"can_create_projects": True},
    "ssh_public_key": None,
}


class TestUsersAPIClientList:
    def test_omits_unset_fields_and_parses_info_list(self):
        recorder = RequestRecorder({"total_count": 1, "users": [USER_PAYLOAD]})
        client = UsersAPIClient(_request=recorder, _logger=logging.getLogger("test"))

        result = client.list(return_total_count=True)

        assert json.loads(get_or_error(recorder.last_body)) == {"return_total_count": True}
        assert isinstance(result, UsersInfoList)
        assert result.users[0].username == "user"

    def test_parses_list_response(self):
        recorder = RequestRecorder([USER_PAYLOAD])
        client = UsersAPIClient(_request=recorder, _logger=logging.getLogger("test"))
        result = client.list()

        assert isinstance(result, list)
        assert result[0].username == "user"
