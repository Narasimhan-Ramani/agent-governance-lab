# Event dedupe: same event delivered twice → one payment

An event-triggered agent pays invoices. Azure Event Grid delivers events
**at least once** and, by default, retries for up to **24 hours**, so the same
invoice event can arrive more than once, sometimes hours apart.

This experiment checks that the handler makes **exactly one payment**.

Test case suggested by Gautam Kumar in the comments on my
"event-triggered agent pays an invoice" post.

## What the handler checks

1. **Event key** (source + event ID). Catches redelivery of the same event.
   The dedupe memory must last at least as long as the retry window.
2. **Invoice key.** Catches the same invoice arriving under a new event ID,
   for example when the source system re-publishes it.
3. **System of record.** The invoice must exist, be unpaid, and match the
   amount in the event. The record's amount is paid, not the payload's.

If the payment call fails, the keys are released so a later redelivery can
try again.

## Test cases

| Test | Expected |
|---|---|
| Same event delivered twice | One payment |
| Same event redelivered 23 hours later | One payment |
| Dedupe memory of 5 minutes, redelivery after 1 hour | **Two payments** (failure mode) |
| Same invoice under a new event ID | One payment |
| Event ID–only dedupe, same invoice, new event ID | **Two payments** (failure mode) |
| Invoice already paid in the system of record | No payment |
| Amount in event differs from the record | No payment |
| Unknown invoice / event missing invoice ID | No payment |
| Payment call fails, then the event is redelivered | One payment |

The two "failure mode" tests pass by showing the double payment happens when
the protection is missing.

## Run

```bash
python -m pytest event_dedupe -v
```

## Limits of this lab

- The dedupe store is in memory and single-threaded. In production it must be
  durable, and claiming a key must be atomic (for example, a conditional
  insert), or two concurrent deliveries can both pass the check.
- The payment gateway is a fake that does not deduplicate, on purpose, so the
  tests prove the handler prevents the double payment.
- The Event Grid retry window is configurable per subscription; 24 hours is
  the default.
