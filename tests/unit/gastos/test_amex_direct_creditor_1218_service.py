"""Disable new 1218 handoffs without removing the reviewer company scope."""

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from devnous.gastos.services import amex_direct_creditor_1218_service as service


@pytest.mark.parametrize("configured", [None, "{", '{"accept_new": false}'])
def test_unconfigured_company_policy_does_not_expose_actions(monkeypatch, configured):
    if configured is None:
        monkeypatch.delenv(service.POLICY_ENV, raising=False)
    else:
        monkeypatch.setenv(service.POLICY_ENV, configured)
    actor = uuid4()
    assert not service.can_send(actor, None)
    assert not service.can_review(actor)


def test_disabling_send_does_not_disable_1218_review(monkeypatch):
    sports, reviewer = uuid4(), uuid4()
    context = SimpleNamespace(receiver_rfc="BBB010101BBB")
    config = {
        "sports_actor_ids": [str(sports)],
        "p1218_actor_ids": [str(reviewer)],
        "sports_rfc": context.receiver_rfc,
        "p1218_rfc": "CCC010101CCC",
        "sports_receivable_account_id": str(uuid4()),
        "p1218_payable_account_id": str(uuid4()),
        "accept_new": False,
    }
    monkeypatch.setenv(service.POLICY_ENV, json.dumps(config))
    assert not service.can_send(sports, context)
    assert service.can_review(reviewer)

    config["accept_new"] = "false"
    monkeypatch.setenv(service.POLICY_ENV, json.dumps(config))
    assert not service.can_send(sports, context)
    assert not service.can_review(reviewer)
