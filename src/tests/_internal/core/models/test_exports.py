import pytest
from pydantic import ValidationError

from dstack._internal.core.models.exports import (
    MAX_EXPORTED_MODEL_PRICE,
    ExportedModelPolicy,
    ExportedModelPrices,
)


class TestExportedModelPolicy:
    @pytest.mark.parametrize("price", [0, MAX_EXPORTED_MODEL_PRICE])
    def test_accepts_prices_at_bounds(self, price: int):
        policy = ExportedModelPolicy.model_validate(
            {"prices": {"input": price, "cached_input": price, "output": price}}
        )

        assert policy.prices == ExportedModelPrices(input=price, cached_input=price, output=price)

    @pytest.mark.parametrize("price", [-1, MAX_EXPORTED_MODEL_PRICE + 1])
    def test_rejects_price_out_of_bounds(self, price: int):
        # The three prices have one type, so one of them shows the bounds of all.
        prices = {"input": price, "cached_input": 300, "output": 4500}

        with pytest.raises(ValidationError):
            ExportedModelPolicy.model_validate({"prices": prices})

    def test_accepts_quota_of_one_and_rejects_lower(self):
        # The four quotas have one type, so one of them shows the bound of all.
        policy = ExportedModelPolicy.model_validate({"quotas": {"requests_per_minute": 1}})

        assert policy.quotas.requests_per_minute == 1
        with pytest.raises(ValidationError):
            ExportedModelPolicy.model_validate({"quotas": {"requests_per_minute": 0}})
