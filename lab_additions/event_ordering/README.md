[Agent Governance Lab](../../README.md) / [Lab additions](../README.md) / event_ordering

# Event ordering

**Question:** A queue keeps the order messages arrived in. What happens when two producers publish events for one order and Shipped arrives before Created?

Credit: Bhhavin Pandya and Shivam Pant.

## Scenario

Message sessions preserve the order the broker received messages in, which is not always the order things happened. If Created and Shipped come from two producer instances, the session can deliver Shipped first, faithfully.

Each event here carries a per-order version. The consumer applies only the next version, parks anything early and ignores anything it has already applied.

## What is in this folder

| File | Purpose |
|---|---|
| [`consumer.py`](consumer.py) | `OrderEvent` and `OrderConsumer`: `receive()` applies, parks or ignores an event and drains parked events once the gap fills. `stuck()` lists orders with events still waiting. |
| [`test_event_ordering.py`](test_event_ordering.py) | The 6 tests. |

## Test cases (6)

1. In-order events apply.
2. Shipped before Created is parked, not applied.
3. Parked events drain in order once the gap fills.
4. A redelivered event is ignored.
5. Orders are independent of each other.
6. A wrong status with the right version is rejected as an illegal transition.

## Run

```bash
python -m pytest lab_additions/event_ordering -v
```

Every test in the repository is listed in [TESTS.md](../../TESTS.md).

## Limits

- In memory, with no real broker and no Azure Service Bus.
- Versions are assumed to be assigned by the producer. If a version never arrives, the order stays stuck: `stuck()` reports it, but there is no timeout or dead-letter handling.

---

Back to [Lab additions](../README.md) | [Repository README](../../README.md) | [Test catalogue](../../TESTS.md)
