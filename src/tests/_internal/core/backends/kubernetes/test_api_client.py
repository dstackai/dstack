from typing import Optional
from unittest.mock import Mock, patch

import pytest
from kubernetes import client
from kubernetes.client.configuration import Configuration
from kubernetes.client.exceptions import ApiException

from dstack._internal.core.backends.kubernetes.api_client import ApiClient


class TestApiClient:
    def test_applies_request_timeout_to_api_calls(self):
        request = self._list_namespaces(request_timeout=7, call_request_timeout=None)
        assert request.call_args.kwargs["_request_timeout"] == 7

    def test_keeps_request_timeout_passed_to_api_call(self):
        request = self._list_namespaces(request_timeout=7, call_request_timeout=3)
        assert request.call_args.kwargs["_request_timeout"] == 3

    def _list_namespaces(self, request_timeout: int, call_request_timeout: Optional[int]) -> Mock:
        api_client = ApiClient(
            configuration=Configuration(host="https://k8s.example.com"),
            request_timeout=request_timeout,
        )
        with patch(
            "kubernetes.client.rest.RESTClientObject.request",
            side_effect=ApiException(status=500),
        ) as request:
            with pytest.raises(ApiException):
                client.CoreV1Api(api_client).list_namespace(_request_timeout=call_request_timeout)
        return request
