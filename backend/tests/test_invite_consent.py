"""Inviting a registered user must not make them a member (#222).

An owner or admin could add any registered account to their org by email: the
membership was written at once, without the user being asked, and the response
differed from the one for an unknown address, so it also told the caller
whether an email had an account.
"""

import uuid

import pytest
from fastapi.testclient import TestClient

from auth import create_access_token
from models import OrganizationInvite, OrganizationMembership, unix_now
from tests.conftest import _seed_user


def _email(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:8]}@example.com"


def _org_id(db, user):
    return db.query(OrganizationMembership).filter_by(user_id=user.id, role="owner").one().org_id


def _as(user):
    return {"Authorization": f"Bearer {create_access_token(user.id, user.platform_role)}"}


@pytest.fixture
def setup(auth_client, _engine, db_session):
    owner = _seed_user(_engine, _email("owner"), "testpassword123", "Owner")
    invitee = _seed_user(_engine, _email("invitee"), "testpassword123", "Invitee")
    auth_client.headers.update(_as(owner))
    return auth_client, _org_id(db_session, owner), invitee


def _invite(client, org_id, email, role="viewer"):
    return client.post(f"/v1/orgs/{org_id}/members/invite", json={"email": email, "role": role})


def _member(db, org_id, user):
    db.expire_all()
    return db.query(OrganizationMembership).filter_by(org_id=org_id, user_id=user.id).first()


def test_registered_user_is_not_a_member_until_they_accept(setup, db_session):
    client, org_id, invitee = setup

    token = _invite(client, org_id, invitee.email, "admin").json()["token"]
    assert _member(db_session, org_id, invitee) is None

    pending = client.get("/v1/me/invites", headers=_as(invitee)).json()["data"]
    assert [i["token"] for i in pending] == [token]

    assert client.post(f"/v1/orgs/join/{token}", headers=_as(invitee)).status_code == 200
    assert _member(db_session, org_id, invitee).role == "admin"


def test_response_does_not_reveal_whether_the_address_has_an_account(setup):
    client, org_id, invitee = setup

    registered = _invite(client, org_id, invitee.email)
    unknown = _invite(client, org_id, _email("nobody"))

    assert registered.status_code == unknown.status_code == 200
    assert registered.json().keys() == unknown.json().keys()
    assert registered.json()["status"] == unknown.json()["status"] == "invite_sent"


def test_invitee_can_decline(setup, db_session):
    client, org_id, invitee = setup
    token = _invite(client, org_id, invitee.email).json()["token"]

    assert client.post(f"/v1/orgs/join/{token}/decline", headers=_as(invitee)).status_code == 200

    assert _member(db_session, org_id, invitee) is None
    assert client.get("/v1/me/invites", headers=_as(invitee)).json()["data"] == []
    assert client.post(f"/v1/orgs/join/{token}", headers=_as(invitee)).status_code == 404
    # The admin may ask again.
    assert _invite(client, org_id, invitee.email).status_code == 200


def test_only_the_invitee_can_decline(setup, db_session):
    client, org_id, invitee = setup
    token = _invite(client, org_id, _email("someone")).json()["token"]

    assert client.post(f"/v1/orgs/join/{token}/decline", headers=_as(invitee)).status_code == 403
    assert db_session.query(OrganizationInvite).filter_by(token=token).count() == 1


def test_expired_invite_to_a_registered_user_cannot_be_accepted(setup, db_session):
    client, org_id, invitee = setup
    token = _invite(client, org_id, invitee.email).json()["token"]
    db_session.query(OrganizationInvite).filter_by(token=token).update({"expires_at": unix_now() - 1})
    db_session.commit()

    assert client.post(f"/v1/orgs/join/{token}", headers=_as(invitee)).status_code == 410
    assert _member(db_session, org_id, invitee) is None


def test_second_invite_while_one_is_pending_is_rejected(setup):
    client, org_id, invitee = setup

    assert _invite(client, org_id, invitee.email).status_code == 200
    assert _invite(client, org_id, invitee.email).status_code == 409
