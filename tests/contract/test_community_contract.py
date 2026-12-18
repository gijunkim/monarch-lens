from __future__ import annotations

import inspect
from importlib.metadata import version

from monarchmoney import MonarchMoney  # type: ignore[import-untyped]
from monarchmoney.monarchmoney import REQUIRED_COOKIES  # type: ignore[import-untyped]


def test_pinned_community_client_read_contract() -> None:
    assert version("monarchmoneycommunity") == "1.7.1"
    assert tuple(REQUIRED_COOKIES) == ("session_id", "csrftoken")

    account_source = inspect.getsource(MonarchMoney.get_accounts)
    for selected_field in {
        "accounts",
        "currentBalance",
        "displayBalance",
        "includeInNetWorth",
        "institution",
    }:
        assert selected_field in account_source

    transaction_signature = inspect.signature(MonarchMoney.get_transactions)
    for parameter in {
        "limit",
        "offset",
        "start_date",
        "end_date",
        "transaction_visibility",
    }:
        assert parameter in transaction_signature.parameters

    transaction_source = inspect.getsource(MonarchMoney.get_transactions)
    for selected_field in {
        "allTransactions",
        "totalCount",
        "plaidName",
        "reviewStatus",
        "needsReview",
        "isSplitTransaction",
        "hideFromReports",
        "tags",
    }:
        assert selected_field in transaction_source
    assert '"all_transactions"' in transaction_source
