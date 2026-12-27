from gpuhunt.providers.vultr import API_URL

from dstack._internal.core.backends.vultr.compute import VultrCompute
from dstack._internal.core.backends.vultr.models import VultrConfig, VultrCreds


class TestGetAllOffersWithAvailability:
    def test_uses_backend_credentials_for_gpu_availability(self, http_mock, monkeypatch):
        monkeypatch.setenv("VULTR_API_KEY", "environment-key")
        http_mock.get(f"{API_URL}/plans-metal?per_page=500", json={"plans_metal": []})
        http_mock.get(
            f"{API_URL}/plans?type=all&per_page=500",
            json={
                "plans": [
                    {
                        "id": "vc2-2c-4gb",
                        "type": "vc2",
                        "vcpu_count": 2,
                        "ram": 4096,
                        "disk": 80,
                        "hourly_cost": 0.027,
                        "locations": ["blr", "fra"],
                    },
                    {
                        "id": "vcg-a40-24c-120g-48vram",
                        "type": "vdm",
                        "vcpu_count": 24,
                        "ram": 122880,
                        "disk": 1400,
                        "hourly_cost": 1.712,
                        "deploy_ondemand": True,
                        "locations": [],
                    },
                ],
            },
        )
        http_mock.get(
            f"{API_URL}/regions/blr/availability?type=vdm",
            json={
                "available_plans": ["vcg-a40-24c-120g-48vram"],
                "available_vpc_only_plans": [],
            },
        )
        compute = VultrCompute(
            VultrConfig(creds=VultrCreds(api_key="backend-key"), regions=["blr"])
        )

        offers = compute.get_all_offers_with_availability(unallocated_resources=False)
        [availability_request] = [
            r for r in http_mock.request_history if r.url.path.endswith("/availability")
        ]
        assert availability_request.headers["Authorization"] == "Bearer backend-key"

        assert {offer.instance.name for offer in offers} == {
            "vc2-2c-4gb",
            "vcg-a40-24c-120g-48vram",
        }
        assert all(offer.region == "blr" for offer in offers)
