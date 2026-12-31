import pytest

from event_ordering.consumer import OrderConsumer, OrderEvent

C = OrderEvent("o1", 1, "Created")
P = OrderEvent("o1", 2, "Paid")
S = OrderEvent("o1", 3, "Shipped")


def test_in_order_events_apply():
    c = OrderConsumer()
    for e in (C, P, S):
        c.receive(e)
    assert c.status["o1"] == "Shipped"


def test_shipped_before_created_is_parked_not_applied():
    c = OrderConsumer()
    assert c.receive(S) == []
    assert "o1" not in c.status
    assert c.stuck() == {"o1": [3]}


def test_parked_events_drain_once_the_gap_fills():
    c = OrderConsumer()
    c.receive(S)
    c.receive(P)
    applied = c.receive(C)
    assert [e.version for e in applied] == [1, 2, 3]
    assert c.status["o1"] == "Shipped" and c.stuck() == {}


def test_redelivered_event_is_ignored():
    c = OrderConsumer()
    c.receive(C)
    assert c.receive(C) == []
    assert ("duplicate_ignored", "o1", 1) in c.log


def test_orders_are_independent():
    c = OrderConsumer()
    c.receive(OrderEvent("o2", 1, "Created"))
    c.receive(S)
    assert c.status == {"o2": "Created"}


def test_a_wrong_status_with_the_right_version_is_rejected():
    c = OrderConsumer()
    c.receive(C)
    with pytest.raises(ValueError, match="illegal transition"):
        c.receive(OrderEvent("o1", 2, "Shipped"))
