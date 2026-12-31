from datetime import datetime, timedelta, timezone

import pytest

from approval_binding.binding import PaymentService, Refused

T0 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
ARGS = {"invoice": "101", "amount": "500.00", "currency": "EUR", "payee_iban": "DE00TEST1"}


@pytest.fixture
def svc():
    s = PaymentService()
    s.approve("a1", ARGS, "bob", now=T0)
    return s


def test_exact_arguments_pay(svc):
    svc.pay("a1", dict(ARGS), now=T0)
    assert svc.paid == [ARGS]


def test_same_invoice_different_amount_is_refused(svc):
    with pytest.raises(Refused, match="differ"):
        svc.pay("a1", {**ARGS, "amount": "5000.00"}, now=T0)
    assert svc.paid == []


def test_same_invoice_different_payee_is_refused(svc):
    with pytest.raises(Refused, match="differ"):
        svc.pay("a1", {**ARGS, "payee_iban": "DE00OTHER"}, now=T0)


def test_argument_order_does_not_matter(svc):
    svc.pay("a1", dict(reversed(list(ARGS.items()))), now=T0)
    assert len(svc.paid) == 1


def test_approval_cannot_be_used_twice(svc):
    svc.pay("a1", dict(ARGS), now=T0)
    with pytest.raises(Refused, match="already used"):
        svc.pay("a1", dict(ARGS), now=T0)


def test_expired_approval_is_refused(svc):
    with pytest.raises(Refused, match="expired"):
        svc.pay("a1", dict(ARGS), now=T0 + timedelta(hours=2))
