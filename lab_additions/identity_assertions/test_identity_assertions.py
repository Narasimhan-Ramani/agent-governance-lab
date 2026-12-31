from datetime import datetime, timedelta, timezone

import pytest

from identity_assertions.fake_idp import FakeIdentityProvider
from identity_assertions.governed_actions import GovernedStore, Refused

T0 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)


@pytest.fixture
def setup():
    idp = FakeIdentityProvider(secret=b"lab-secret")
    store = GovernedStore(idp=idp, resolver_grants={"carol"})
    store.propose("p1", 10, idp.issue("alice", "proposer", now=T0), now=T0)
    store.approve("p1", idp.issue("bob", "approver", now=T0), now=T0)
    return idp, store


def test_bare_string_name_is_refused(setup):
    idp, store = setup
    with pytest.raises(Refused, match="not a signed assertion"):
        store.resolve("e1", "p1", "carol", now=T0)


def test_forged_assertion_from_another_issuer_is_refused(setup):
    _, store = setup
    forger = FakeIdentityProvider(secret=b"attacker-secret")
    with pytest.raises(Refused, match="signature does not verify"):
        store.resolve("e1", "p1", forger.issue("carol", "resolver", now=T0), now=T0)


def test_tampered_principal_is_refused(setup):
    idp, store = setup
    token = idp.issue("mallory", "resolver", now=T0)
    body, sig = token.split(".")
    other_body = idp.issue("carol", "resolver", now=T0).split(".")[0]
    with pytest.raises(Refused, match="signature does not verify"):
        store.resolve("e1", "p1", f"{other_body}.{sig}", now=T0)


def test_expired_assertion_is_refused(setup):
    idp, store = setup
    token = idp.issue("carol", "resolver", ttl=timedelta(minutes=5), now=T0)
    with pytest.raises(Refused, match="expired"):
        store.resolve("e1", "p1", token, now=T0 + timedelta(minutes=6))


def test_valid_assertion_for_wrong_role_is_refused(setup):
    idp, store = setup
    with pytest.raises(Refused, match="not 'resolver'"):
        store.resolve("e1", "p1", idp.issue("carol", "approver", now=T0), now=T0)


def test_replayed_assertion_is_refused(setup):
    idp, store = setup
    token = idp.issue("carol", "resolver", now=T0)
    assert store.resolve("e1", "p1", token, now=T0) == "carol"
    with pytest.raises(Refused, match="already used"):
        store.resolve("e2", "p1", token, now=T0)


def test_proposer_cannot_approve_own_change_even_with_valid_tokens():
    idp = FakeIdentityProvider(secret=b"s")
    store = GovernedStore(idp=idp)
    store.propose("p1", 10, idp.issue("alice", "proposer", now=T0), now=T0)
    with pytest.raises(Refused, match="approver is the proposer"):
        store.approve("p1", idp.issue("alice", "approver", now=T0), now=T0)


def test_approver_with_resolver_grant_still_cannot_resolve(setup):
    idp, store = setup
    store.resolver_grants.add("bob")
    with pytest.raises(Refused, match="made or approved"):
        store.resolve("e1", "p1", idp.issue("bob", "resolver", now=T0), now=T0)


def test_verified_independent_resolver_succeeds_and_is_audited(setup):
    idp, store = setup
    assert store.resolve("e1", "p1", idp.issue("carol", "resolver", now=T0), now=T0) == "carol"
    assert ("resolved", "carol", "e1") in store.audit


def test_every_refusal_is_audited_with_reason(setup):
    idp, store = setup
    with pytest.raises(Refused):
        store.resolve("e1", "p1", "carol", now=T0)
    assert store.audit[-1] == ("refused", "resolver", "not a signed assertion")
