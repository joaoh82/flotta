"""Signing up, the operator's approval, invites and the team (M12.4).

The guard comes first: **a pending org cannot create an agent through any
route.** The store's half is `test_pending_orgs.py`; this is the API's, which
must refuse before the occupancy probe, because on Fly that is a `flyctl`
call and a sign-up should cost nothing at all.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from flotta.auth import SCOPE_FLEET_READ, SCOPE_ORG_ADMIN, mint
from flotta.control.app import INVITE_LIMIT_PER_PENDING_ORG
from flotta.control.test_sign_in import KEY, Outbox, _app
from flotta.store import INVITE_TTL_S, FleetStore, InvalidAccountError, secret_hash


@pytest.fixture
def fleet(tmp_path):
    path = tmp_path / "fleet.db"
    with FleetStore(path) as store:
        store.create_org("agency-x", "Agency X")
        store.create_client("agency-x", "acme", "Acme")
        ana = store.create_user("ana@example.com", name="Ana")
        store.add_membership(ana.id, "agency-x", "owner")
        bo = store.create_user("bo@example.com")
        store.add_membership(bo.id, "agency-x", "member")
    return path


@pytest.fixture
def outbox():
    return Outbox()


@pytest.fixture
def api(fleet, outbox):
    with TestClient(_app(fleet, mailer=outbox)) as client:
        yield client


def _built(fleet, *, mailer=None, background=False, signing_key=KEY):
    """`_app`, and the 202 path: a pending org must be refused on both."""
    from flotta.control.app import create_app
    from flotta.control.test_app import _uncatalogued, _unchecked

    return create_app(
        store_factory=lambda: FleetStore(fleet),
        run_loop=False,
        background=background,
        signing_key=signing_key,
        reachable=_unchecked,
        known_model=_uncatalogued,
        mailer=mailer,
    )


def _operator(*scopes):
    token = mint(subject="josh", scopes=set(scopes) or {SCOPE_ORG_ADMIN}, key=KEY)
    return {"Authorization": f"Bearer {token}"}


def _redeem(api, outbox, **body):
    response = api.post("/api/auth/redeem", json={"secret": outbox.secret(), **body})
    assert response.status_code == 200, response.text
    return response.json()


def _session(body):
    return {"Authorization": f"Session {body['session']}"}


def _signed_in(api, outbox, email):
    assert api.post("/api/auth/link", json={"email": email}).status_code == 202
    return _session(_redeem(api, outbox))


def _sign_up(api, outbox, email="pat@example.com", org="studio-pat", org_name="Studio Pat"):
    sent = api.post("/api/auth/sign-up", json={"email": email, "org": org, "org_name": org_name})
    assert sent.status_code == 202, sent.text
    return _redeem(api, outbox)


# -- the guard ------------------------------------------------------------------


@pytest.fixture
def no_substrate(monkeypatch):
    """Fails the test if creating an agent gets as far as Fly."""
    import flotta.control.app as app_module
    import flotta.provision as provision

    def probe(*_a, **_k):
        raise AssertionError("a pending org's agent was probed for")

    def backend(*_a, **_k):
        raise AssertionError("a pending org's agent reached a substrate")

    monkeypatch.setattr(app_module, "_peek_for", probe)
    monkeypatch.setattr(provision, "_peek_endpoint", probe)
    monkeypatch.setattr(provision, "_backend_for", backend)


@pytest.mark.parametrize("background", [True, False], ids=["202-path", "synchronous"])
def test_a_pending_org_cannot_create_an_agent(fleet, outbox, no_substrate, background):
    with TestClient(_built(fleet, mailer=outbox, background=background)) as api:
        pat = _session(_sign_up(api, outbox))
        # A pending org may set itself up: clients, and the team below.
        made = api.post(
            "/api/orgs/studio-pat/clients", json={"id": "acme", "name": "Acme"}, headers=pat
        )
        assert made.status_code == 201, made.text

        refused = api.post("/api/boxes", json={"name": "support", "client": "acme"}, headers=pat)

    assert refused.status_code == 403, refused.text
    assert "approves" in refused.json()["detail"]
    with FleetStore(fleet) as store:
        assert store.list_boxes_in("studio-pat", None) == []


@pytest.mark.parametrize("background", [True, False], ids=["202-path", "synchronous"])
def test_not_even_the_operator_creates_in_a_pending_org(fleet, no_substrate, background):
    """Keyless, where the operator reaches every org: approving comes first."""
    with FleetStore(fleet) as store:
        store.create_org("studio-pat", "Studio Pat", status="pending")
        store.create_client("studio-pat", "acme", "Acme")
    app = _built(fleet, background=background, signing_key=None)
    with TestClient(app) as api:
        refused = api.post(
            "/api/boxes", json={"name": "support", "org": "studio-pat", "client": "acme"}
        )
    assert refused.status_code == 403, refused.text


def test_once_approved_creating_gets_past_the_guard(api, fleet, outbox, monkeypatch):
    """To the occupancy probe, which this fakes as taken: the 409 is proof the
    request got past the org check, without a machine in the test."""
    import flotta.control.app as app_module
    import flotta.provision as provision

    pat = _session(_sign_up(api, outbox))
    api.post("/api/orgs/studio-pat/clients", json={"id": "acme", "name": "Acme"}, headers=pat)
    assert api.post("/api/orgs/studio-pat/approve", headers=_operator()).status_code == 200

    monkeypatch.setattr(app_module, "_peek_for", lambda impl, name: "fly://taken/m1")
    monkeypatch.setattr(provision, "_peek_endpoint", lambda impl, name: "fly://taken/m1")
    monkeypatch.setattr(provision, "_backend_for", lambda scheme: object())
    with FleetStore(fleet) as store:
        box = store.create_box("eng-a")
        store.update_box_status(box.id, "running", endpoint="fly://taken/m1")

    response = api.post("/api/boxes", json={"name": "support", "client": "acme"}, headers=pat)
    assert response.status_code == 409, response.text


# -- signing up ------------------------------------------------------------------


def test_signing_up_makes_a_pending_org_with_its_owner(api, fleet, outbox):
    body = _sign_up(api, outbox)

    assert (body["purpose"], body["org"]) == ("sign_up", "studio-pat")
    me = api.get("/api/me", headers=_session(body)).json()
    assert (me["org"], me["org_status"]) == ("studio-pat", "pending")
    assert me["memberships"] == [
        {"org": "studio-pat", "org_name": "Studio Pat", "client": None, "role": "owner"}
    ]
    assert me["operator"] is False
    with FleetStore(fleet) as store:
        assert store.get_org("studio-pat").name == "Studio Pat"


def test_nothing_is_created_until_the_link_is_followed(api, fleet, outbox):
    """Asking proves nothing about the address, so it may not make an org."""
    api.post(
        "/api/auth/sign-up",
        json={"email": "pat@example.com", "org": "studio-pat", "org_name": "Studio Pat"},
    )
    with FleetStore(fleet) as store:
        assert store.get_org("studio-pat") is None
        assert store.get_user_by_email("pat@example.com") is None
    assert len(outbox) == 1


def test_the_sign_up_email_carries_nothing_the_stranger_wrote(api, outbox):
    """Anyone may sign up any address: an org name in the email would be a way
    to send our mail, with their words in it, to whoever they like."""
    api.post(
        "/api/auth/sign-up",
        json={"email": "pat@example.com", "org": "spam", "org_name": "Win a prize at evil.example"},
    )
    (message,) = outbox
    assert "evil" not in f"{message.subject} {message.text} {message.html}"


def test_signing_up_an_address_that_has_an_org_signs_it_in_instead(api, fleet, outbox):
    """The same 202 either way, so it does not say who has an account; the
    inbox gets something it can use."""
    sent = api.post(
        "/api/auth/sign-up",
        json={"email": "ana@example.com", "org": "second", "org_name": "Second"},
    )
    assert sent.status_code == 202
    body = _redeem(api, outbox)

    assert (body["purpose"], body["org"]) == ("sign_in", "agency-x")
    with FleetStore(fleet) as store:
        assert store.get_org("second") is None


def test_a_disabled_account_gets_nothing(api, fleet, outbox):
    with FleetStore(fleet) as store:
        store.disable_user(store.get_user_by_email("bo@example.com").id)
    sent = api.post(
        "/api/auth/sign-up", json={"email": "bo@example.com", "org": "bo", "org_name": "Bo"}
    )
    assert sent.status_code == 202
    assert outbox == []


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"email": "not-an-address", "org": "ok", "org_name": "Ok"}, 422),
        ({"email": "pat@example.com", "org": "Not A Label", "org_name": "Ok"}, 422),
        ({"email": "pat@example.com", "org": "ok", "org_name": ""}, 422),
        ({"email": "pat@example.com", "org": "agency-x", "org_name": "Taken"}, 409),
    ],
    ids=["address", "org-id", "org-name", "taken"],
)
def test_a_sign_up_that_could_not_work_is_refused_before_any_email(api, outbox, body, status):
    assert api.post("/api/auth/sign-up", json=body).status_code == status
    assert outbox == []


def test_an_org_taken_since_the_email_is_a_409_that_creates_nothing(api, fleet, outbox):
    api.post(
        "/api/auth/sign-up",
        json={"email": "pat@example.com", "org": "studio-pat", "org_name": "Studio Pat"},
    )
    with FleetStore(fleet) as store:
        store.create_org("studio-pat", "Someone Else")

    response = api.post("/api/auth/redeem", json={"secret": outbox.secret()})
    assert response.status_code == 409
    with FleetStore(fleet) as store:
        assert store.get_user_by_email("pat@example.com") is None
        assert store.get_org("studio-pat").name == "Someone Else"


def test_signing_up_shares_the_sign_in_limit(api):
    """One budget per address for every email that signs it in."""
    from flotta.control.app import LINK_LIMIT_PER_ADDRESS

    for _ in range(LINK_LIMIT_PER_ADDRESS):
        api.post("/api/auth/link", json={"email": "pat@example.com"})
    refused = api.post(
        "/api/auth/sign-up", json={"email": "pat@example.com", "org": "p", "org_name": "P"}
    )
    assert refused.status_code == 429


# -- the operator decides ----------------------------------------------------------


def test_the_operator_lists_what_is_waiting_and_decides(api, outbox):
    _sign_up(api, outbox)
    waiting = api.get(
        "/api/orgs", params={"status": "pending"}, headers=_operator(SCOPE_FLEET_READ)
    ).json()
    assert [o["id"] for o in waiting["orgs"]] == ["studio-pat"]

    approved = api.post("/api/orgs/studio-pat/approve", headers=_operator())
    assert approved.json()["org"]["status"] == "active"
    assert api.post("/api/orgs/studio-pat/decline", headers=_operator()).status_code == 409
    assert api.post("/api/orgs/nobody/approve", headers=_operator()).status_code == 404


def test_an_org_cannot_approve_itself(api, outbox):
    pat = _session(_sign_up(api, outbox))
    assert api.post("/api/orgs/studio-pat/approve", headers=pat).status_code == 403
    ana = _signed_in(api, outbox, "ana@example.com")
    assert api.post("/api/orgs/studio-pat/approve", headers=ana).status_code == 403


def test_a_declined_org_still_signs_in_and_creates_nothing(api, fleet, outbox):
    """Its people keep their sign-in, to be told; signing up again would only
    queue the same org for the same answer."""
    _sign_up(api, outbox)
    api.post("/api/orgs/studio-pat/decline", headers=_operator())

    pat = _signed_in(api, outbox, "pat@example.com")
    assert api.get("/api/me", headers=pat).json()["org_status"] == "declined"
    invited = api.post(
        "/api/orgs/studio-pat/invites",
        json={"email": "x@example.com", "role": "member"},
        headers=pat,
    )
    assert invited.status_code == 403


# -- invites ---------------------------------------------------------------------


def _invite(api, headers, org="agency-x", **body):
    return api.post(f"/api/orgs/{org}/invites", json=body, headers=headers)


def test_an_invite_joins_the_org_and_signs_in_there(api, fleet, outbox):
    ana = _signed_in(api, outbox, "ana@example.com")
    sent = _invite(api, ana, email="cy@example.com", role="member")
    assert sent.status_code == 202, sent.text

    body = _redeem(api, outbox)
    assert (body["purpose"], body["org"]) == ("invite", "agency-x")
    me = api.get("/api/me", headers=_session(body)).json()
    assert me["memberships"] == [
        {"org": "agency-x", "org_name": "Agency X", "client": None, "role": "member"}
    ]


def test_an_invite_adds_to_an_account_that_exists(api, fleet, outbox):
    pat_body = _sign_up(api, outbox)
    ana = _signed_in(api, outbox, "ana@example.com")
    _invite(api, ana, email="pat@example.com", role="client_viewer", client="acme")

    _redeem(api, outbox)
    with FleetStore(fleet) as store:
        roles = {m.org: (m.role, m.client) for m in store.memberships_for(pat_body["user"]["id"])}
    assert roles == {"studio-pat": ("owner", None), "agency-x": ("client_viewer", "acme")}


def test_an_invite_lasts_a_week(api, fleet, outbox):
    ana = _signed_in(api, outbox, "ana@example.com")
    _invite(api, ana, email="cy@example.com", role="member")
    with FleetStore(fleet) as store:
        row = store._conn.execute(
            "SELECT created_at, expires_at FROM login_links WHERE token_hash = ?",
            (secret_hash(outbox.secret()),),
        ).fetchone()
    lifetime = datetime.fromisoformat(row["expires_at"]) - datetime.fromisoformat(row["created_at"])
    assert lifetime.total_seconds() == INVITE_TTL_S


def test_the_invite_names_the_org_safely(api, fleet, outbox):
    with FleetStore(fleet) as store:
        store.create_org("tags", "<b>Tags</b>")
        tom = store.create_user("tom@example.com")
        store.add_membership(tom.id, "tags", "owner")
    tom = _signed_in(api, outbox, "tom@example.com")
    _invite(api, tom, org="tags", email="cy@example.com", role="member")
    assert "<b>" not in outbox[-1].html


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"email": "cy@example.com", "role": "admiral"}, 422),
        ({"email": "cy@example.com", "role": "client_viewer"}, 422),
        ({"email": "cy@example.com", "role": "client_user"}, 422),
        ({"email": "cy@example.com", "role": "client_viewer", "client": "nope"}, 404),
        ({"email": "bo@example.com", "role": "member"}, 409),
        ({"email": "nope", "role": "member"}, 422),
    ],
    ids=[
        "role",
        "viewer-without-client",
        "user-without-client",
        "no-client",
        "already-in",
        "address",
    ],
)
def test_an_invite_that_could_not_stand_is_refused_before_it_is_sent(api, outbox, body, status):
    ana = _signed_in(api, outbox, "ana@example.com")
    sent = len(outbox)
    assert _invite(api, ana, **body).status_code == status
    assert len(outbox) == sent


def test_only_an_orgs_admins_invite_to_it(api, outbox):
    bo = _signed_in(api, outbox, "bo@example.com")
    assert _invite(api, bo, email="cy@example.com", role="member").status_code == 403
    pat = _session(_sign_up(api, outbox))
    assert _invite(api, pat, email="cy@example.com", role="member").status_code == 404


def test_a_pending_org_invites_a_few_at_a_time(api, outbox):
    pat = _session(_sign_up(api, outbox))
    answers = [
        _invite(api, pat, org="studio-pat", email=f"t{i}@example.com", role="member").status_code
        for i in range(INVITE_LIMIT_PER_PENDING_ORG + 1)
    ]
    assert answers == [202] * INVITE_LIMIT_PER_PENDING_ORG + [429]


def test_an_invite_from_before_a_decline_opens_nothing(api, outbox):
    pat = _session(_sign_up(api, outbox))
    _invite(api, pat, org="studio-pat", email="cy@example.com", role="member")
    api.post("/api/orgs/studio-pat/decline", headers=_operator())

    assert api.post("/api/auth/redeem", json={"secret": outbox.secret()}).status_code == 401


def test_an_invite_that_could_not_be_sent_says_so(fleet):
    def broken(_message):
        raise RuntimeError("Resend answered 500")

    with TestClient(_app(fleet, mailer=broken)) as api, FleetStore(fleet) as store:
        ana = store.get_user_by_email("ana@example.com")
        secret = store.create_session(ana.id, "agency-x")
        sent = _invite(
            api, {"Authorization": f"Session {secret}"}, email="c@x.example", role="member"
        )
    assert sent.status_code == 502


def test_with_no_way_to_send_an_invite_the_inviter_is_told(fleet):
    """A keyed control plane with no Resend key: conftest clears the env."""
    with TestClient(_built(fleet)) as api, FleetStore(fleet) as store:
        secret = store.create_session(store.get_user_by_email("ana@example.com").id, "agency-x")
        sent = _invite(
            api, {"Authorization": f"Session {secret}"}, email="c@x.example", role="member"
        )
    assert sent.status_code == 503


# -- the team --------------------------------------------------------------------


def test_an_owner_sees_the_team(api, outbox):
    ana = _signed_in(api, outbox, "ana@example.com")
    members = api.get("/api/orgs/agency-x/members", headers=ana).json()["members"]
    assert [(m["user"]["email"], m["role"]) for m in members] == [
        ("ana@example.com", "owner"),
        ("bo@example.com", "member"),
    ]


def test_removing_someone_ends_their_sessions_there_and_nowhere_else(api, fleet, outbox):
    bo_here = _signed_in(api, outbox, "bo@example.com")
    with FleetStore(fleet) as store:
        bo = store.get_user_by_email("bo@example.com")
        store.create_org("agency-y", "Agency Y")
        store.add_membership(bo.id, "agency-y", "member")
        bo_there = {"Authorization": f"Session {store.create_session(bo.id, 'agency-y')}"}

    ana = _signed_in(api, outbox, "ana@example.com")
    removed = api.delete(f"/api/orgs/agency-x/members/{bo.id}", headers=ana)

    assert removed.status_code == 200, removed.text
    assert api.get("/api/me", headers=bo_here).status_code == 401
    assert api.get("/api/me", headers=bo_there).status_code == 200
    with FleetStore(fleet) as store:
        assert [s.org for s in store.sessions_for(bo.id)] == ["agency-y"]


def test_a_spare_invite_does_not_undo_a_removal(api, fleet, outbox):
    """Two invites sent before either is opened: one joins, the removal must
    take the other with it, or it is a way back in for a week."""
    ana = _signed_in(api, outbox, "ana@example.com")
    assert _invite(api, ana, email="cy@example.com", role="owner").status_code == 202
    assert _invite(api, ana, email="cy@example.com", role="owner").status_code == 202
    spare = outbox.secret(-2)
    cy = _redeem(api, outbox)

    removed = api.delete(f"/api/orgs/agency-x/members/{cy['user']['id']}", headers=ana)
    assert removed.status_code == 200, removed.text
    assert api.get("/api/me", headers=_session(cy)).status_code == 401

    assert api.post("/api/auth/redeem", json={"secret": spare}).status_code == 401
    with FleetStore(fleet) as store:
        assert store.memberships_for(cy["user"]["id"]) == []


def test_a_removal_leaves_invites_to_other_orgs(api, fleet, outbox):
    with FleetStore(fleet) as store:
        store.create_org("agency-y", "Agency Y")
        yan = store.create_user("yan@example.com")
        store.add_membership(yan.id, "agency-y", "owner")
        bo_id = store.get_user_by_email("bo@example.com").id
    yan = _signed_in(api, outbox, "yan@example.com")
    _invite(api, yan, org="agency-y", email="bo@example.com", role="member")
    elsewhere = outbox.secret()

    ana = _signed_in(api, outbox, "ana@example.com")
    assert api.delete(f"/api/orgs/agency-x/members/{bo_id}", headers=ana).status_code == 200

    body = _redeem(api, outbox, secret=elsewhere)
    assert (body["purpose"], body["org"]) == ("invite", "agency-y")


def test_an_org_keeps_its_last_owner(api, fleet, outbox):
    ana = _signed_in(api, outbox, "ana@example.com")
    ana_id = api.get("/api/me", headers=ana).json()["user"]["id"]
    assert api.delete(f"/api/orgs/agency-x/members/{ana_id}", headers=ana).status_code == 409


def test_an_owner_changes_someones_role_and_it_holds_at_once(api, fleet, outbox):
    """No sign-out: Bo's open session is the new role from its next request."""
    bo = _signed_in(api, outbox, "bo@example.com")
    with FleetStore(fleet) as store:
        bo_id = store.get_user_by_email("bo@example.com").id
    ana = _signed_in(api, outbox, "ana@example.com")

    changed = api.patch(
        f"/api/orgs/agency-x/members/{bo_id}",
        json={"role": "client_viewer", "client": "acme"},
        headers=ana,
    )

    assert changed.status_code == 200, changed.text
    assert changed.json()["changed"] == {
        "user": bo_id,
        "org": "agency-x",
        "role": "client_viewer",
        "client": "acme",
    }
    me = api.get("/api/me", headers=bo).json()
    assert (me["client"], me["scopes"]) == ("acme", ["fleet:read", "portal:read"])
    members = api.get("/api/orgs/agency-x/members", headers=ana).json()["members"]
    assert [(m["role"], m["client"]) for m in members] == [
        ("owner", None),
        ("client_viewer", "acme"),
    ]

    promoted = api.patch(f"/api/orgs/agency-x/members/{bo_id}", json={"role": "owner"}, headers=ana)
    assert promoted.json()["changed"]["client"] is None
    assert "org:admin" in api.get("/api/me", headers=bo).json()["scopes"]


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"role": "client_user"}, 422),
        ({"role": "owner", "client": "acme"}, 422),
        ({"role": "admin"}, 422),
        ({}, 422),
        ({"role": "client_user", "client": "nope"}, 404),
    ],
)
def test_a_role_change_that_could_not_be_a_membership_is_refused(api, fleet, outbox, body, status):
    with FleetStore(fleet) as store:
        bo_id = store.get_user_by_email("bo@example.com").id
    ana = _signed_in(api, outbox, "ana@example.com")
    assert api.patch(f"/api/orgs/agency-x/members/{bo_id}", json=body, headers=ana).status_code == (
        status
    )
    with FleetStore(fleet) as store:
        assert store.membership(bo_id, "agency-x").role == "member"


def test_the_last_owner_is_not_demoted(api, fleet, outbox):
    ana = _signed_in(api, outbox, "ana@example.com")
    ana_id = api.get("/api/me", headers=ana).json()["user"]["id"]
    demoted = api.patch(
        f"/api/orgs/agency-x/members/{ana_id}", json={"role": "member"}, headers=ana
    )
    assert demoted.status_code == 409
    assert (
        api.patch(
            "/api/orgs/agency-x/members/u-nobody", json={"role": "member"}, headers=ana
        ).status_code
        == 404
    )


def test_only_an_orgs_admins_change_its_team(api, fleet, outbox):
    with FleetStore(fleet) as store:
        ana_id = store.get_user_by_email("ana@example.com").id
    bo = _signed_in(api, outbox, "bo@example.com")
    assert api.delete(f"/api/orgs/agency-x/members/{ana_id}", headers=bo).status_code == 403
    member = {"role": "member"}
    assert api.patch(
        f"/api/orgs/agency-x/members/{ana_id}", json=member, headers=bo
    ).status_code == (403)
    pat = _session(_sign_up(api, outbox))
    assert api.get("/api/orgs/agency-x/members", headers=pat).status_code == 404
    assert api.delete(f"/api/orgs/agency-x/members/{ana_id}", headers=pat).status_code == 404
    assert api.patch(
        f"/api/orgs/agency-x/members/{ana_id}", json=member, headers=pat
    ).status_code == (404)


# -- telling the agency (FLOTTA-143) ------------------------------------------
#
# Until FLOTTA-143 an approved agency found out only by its banner changing, on
# a page it might not open for days, and a declined one never did.


def test_approving_tells_the_owners(api, outbox):
    _sign_up(api, outbox)
    approved = api.post("/api/orgs/studio-pat/approve", headers=_operator())
    assert approved.status_code == 200, approved.text
    assert approved.json()["told"] == 1
    told = outbox[-1]
    assert (told.to, told.kind) == ("pat@example.com", "approval email")
    assert "Studio Pat" in told.subject
    # The web app's home: no secret rides in it.
    assert "#" not in told.link


def test_declining_tells_the_owners_why_when_the_operator_says(api, outbox):
    _sign_up(api, outbox)
    declined = api.post(
        "/api/orgs/studio-pat/decline",
        json={"reason": "We take <agencies> in the EU only for now."},
        headers=_operator(),
    )
    assert declined.status_code == 200, declined.text
    told = outbox[-1]
    assert (told.to, told.kind) == ("pat@example.com", "decline email")
    assert "We take <agencies> in the EU only for now." in told.text
    assert "&lt;agencies&gt;" in told.html


def test_declining_without_a_reason_still_tells_them(api, outbox):
    _sign_up(api, outbox)
    assert api.post("/api/orgs/studio-pat/decline", headers=_operator()).status_code == 200
    assert outbox[-1].kind == "decline email"
    assert "Why:" not in outbox[-1].text


def test_a_reason_too_long_is_refused_before_anything_is_decided(api, fleet, outbox):
    _sign_up(api, outbox)
    refused = api.post(
        "/api/orgs/studio-pat/decline", json={"reason": "x" * 501}, headers=_operator()
    )
    assert refused.status_code == 422
    with FleetStore(fleet) as store:
        assert store.get_org("studio-pat").status == "pending"


def test_an_answer_that_cannot_be_sent_still_stands(fleet, outbox):
    """The send is after the response: a failed one is logged, and the answer stands."""

    def mailer(message):
        if message.kind in ("approval email", "decline email"):
            raise RuntimeError("Resend answered 500")
        outbox(message)

    with TestClient(_app(fleet, mailer=mailer)) as api:
        _sign_up(api, outbox)
        approved = api.post("/api/orgs/studio-pat/approve", headers=_operator())
    assert approved.status_code == 200, approved.text
    assert approved.json()["told"] == 1
    assert approved.json()["org"]["status"] == "active"
    assert all(m.kind != "approval email" for m in outbox)


def _another_owner(fleet, email, *, disabled=False):
    with FleetStore(fleet) as store:
        user = store.create_user(email)
        store.add_membership(user.id, "studio-pat", "owner")
        if disabled:
            store.disable_user(user.id)


def test_every_owner_is_told_and_a_disabled_one_is_not(api, fleet, outbox):
    _sign_up(api, outbox)
    _another_owner(fleet, "quinn@example.com")
    _another_owner(fleet, "gone@example.com", disabled=True)
    declined = api.post(
        "/api/orgs/studio-pat/decline", json={"reason": "EU only"}, headers=_operator()
    )
    assert declined.status_code == 200, declined.text
    assert declined.json()["told"] == 2
    told = sorted(m.to for m in outbox if m.kind == "decline email")
    assert told == ["pat@example.com", "quinn@example.com"]


def test_the_reason_is_kept_on_the_org(api, fleet, outbox):
    """A message that never arrived is not the only copy of the operator's words."""
    _sign_up(api, outbox)
    api.post("/api/orgs/studio-pat/decline", json={"reason": "EU only"}, headers=_operator())
    with FleetStore(fleet) as store:
        assert store.get_org("studio-pat").decline_reason == "EU only"
    listed = api.get("/api/orgs?status=declined", headers=_operator(SCOPE_FLEET_READ)).json()
    assert [o["decline_reason"] for o in listed["orgs"]] == ["EU only"]


def test_printed_messages_are_not_counted_as_told(fleet, outbox):
    """`print_mailer` logs a message; nobody was emailed, so `told` is null."""
    from flotta.mail import print_mailer

    with TestClient(_app(fleet, mailer=outbox)) as api:
        _sign_up(api, outbox)
    with TestClient(_app(fleet, mailer=print_mailer)) as api:
        approved = api.post("/api/orgs/studio-pat/approve", headers=_operator())
    assert approved.status_code == 200, approved.text
    assert approved.json()["told"] is None


def test_a_reply_is_invited_only_when_it_has_somewhere_to_go(api, fleet, outbox, monkeypatch):
    _sign_up(api, outbox)
    api.post("/api/orgs/studio-pat/decline", headers=_operator())
    assert "reply" not in outbox[-1].text and outbox[-1].reply_to is None

    _sign_up(api, outbox, email="lee@example.com", org="studio-lee", org_name="Studio Lee")
    monkeypatch.setenv("FLOTTA_MAIL_REPLY_TO", "hello@flotta.dev")
    with TestClient(_app(fleet, mailer=outbox)) as again:
        again.post("/api/orgs/studio-lee/decline", headers=_operator())
    assert outbox[-1].reply_to == "hello@flotta.dev"
    assert "reply to this email" in outbox[-1].text


# -- invites not yet opened: listing, resending, taking back (FLOTTA-144) -------
#
# The guards come first: a resent or revoked link stops working, another org's
# owner meets a 404, and the list never carries anything a link could be found by.


def _invited(api, outbox, owner, email="cy@example.com", role="client_user", client="acme"):
    sent = _invite(api, owner, email=email, role=role, client=client)
    assert sent.status_code == 202, sent.text
    return outbox.secret()


def _list(api, headers, org="agency-x"):
    return api.get(f"/api/orgs/{org}/invites", headers=headers)


# -- the guards ------------------------------------------------------------------


def test_a_resent_invite_replaces_the_old_link(api, outbox):
    ana = _signed_in(api, outbox, "ana@example.com")
    first = _invited(api, outbox, ana)
    resent = api.post(
        "/api/orgs/agency-x/invites/resend", json={"email": "cy@example.com"}, headers=ana
    )
    assert resent.status_code == 202, resent.text
    assert resent.json() == {
        "invited": "cy@example.com",
        "org": "agency-x",
        "role": "client_user",
        "client": "acme",
    }
    second = outbox.secret()
    assert second != first

    assert api.post("/api/auth/redeem", json={"secret": first}).status_code == 401
    joined = api.post("/api/auth/redeem", json={"secret": second})
    assert joined.status_code == 200, joined.text
    me = api.get("/api/me", headers=_session(joined.json())).json()
    assert me["memberships"] == [
        {"org": "agency-x", "org_name": "Agency X", "client": "acme", "role": "client_user"}
    ]


def test_a_revoked_invite_stops_working(api, outbox):
    ana = _signed_in(api, outbox, "ana@example.com")
    secret = _invited(api, outbox, ana)
    revoked = api.post(
        "/api/orgs/agency-x/invites/revoke", json={"email": "cy@example.com"}, headers=ana
    )
    assert revoked.status_code == 200, revoked.text
    assert api.post("/api/auth/redeem", json={"secret": secret}).status_code == 401
    assert _list(api, ana).json()["invites"] == []


def test_another_orgs_owner_cannot_see_or_touch_them(api, fleet, outbox):
    ana = _signed_in(api, outbox, "ana@example.com")
    secret = _invited(api, outbox, ana)
    pat = _session(_sign_up(api, outbox))
    assert _list(api, pat).status_code == 404
    for action in ("resend", "revoke"):
        refused = api.post(
            f"/api/orgs/agency-x/invites/{action}", json={"email": "cy@example.com"}, headers=pat
        )
        assert refused.status_code == 404, action
    assert api.post("/api/auth/redeem", json={"secret": secret}).status_code == 200


def test_only_an_owner_lists_them(api, outbox):
    bo = _signed_in(api, outbox, "bo@example.com")
    assert _list(api, bo).status_code == 403


def test_the_list_carries_nothing_a_link_could_be_found_by(api, fleet, outbox):
    ana = _signed_in(api, outbox, "ana@example.com")
    secret = _invited(api, outbox, ana)
    with FleetStore(fleet) as store:
        hashes = [
            r["token_hash"]
            for r in store._conn.execute("SELECT token_hash FROM login_links").fetchall()
        ]
    text = _list(api, ana).text
    assert secret not in text
    assert not any(h in text for h in hashes)


# -- the list ----------------------------------------------------------------------


def test_lists_open_invites_once_per_address_newest_first(api, outbox):
    ana = _signed_in(api, outbox, "ana@example.com")
    _invited(api, outbox, ana, email="cy@example.com", role="client_viewer")
    _invited(api, outbox, ana, email="cy@example.com", role="client_user")
    _invited(api, outbox, ana, email="di@example.com", role="member", client=None)
    invites = _list(api, ana).json()["invites"]
    assert [(i["email"], i["role"], i["client"]) for i in invites] == [
        ("di@example.com", "member", None),
        ("cy@example.com", "client_user", "acme"),
    ]
    assert set(invites[0]) == {"email", "role", "client", "created_at", "expires_at", "expired"}
    assert invites[0]["expired"] is False


def test_an_opened_invite_leaves_the_list(api, outbox):
    ana = _signed_in(api, outbox, "ana@example.com")
    secret = _invited(api, outbox, ana)
    assert api.post("/api/auth/redeem", json={"secret": secret}).status_code == 200
    assert _list(api, ana).json()["invites"] == []


def test_an_expired_invite_is_listed_as_expired_and_can_be_resent(fleet):
    """The list and resend agree on what is open: an expired invite is both."""
    with FleetStore(fleet) as store:
        long_ago = datetime.now(UTC) - timedelta(days=30)
        store.create_login_link(
            "cy@example.com",
            purpose="invite",
            org_id="agency-x",
            client_id="acme",
            role="client_user",
            now=long_ago,
        )
        [listed] = store.open_invites("agency-x")
        assert (listed.email, listed.expired) == ("cy@example.com", True)
        secret, invite = store.reissue_invite("agency-x", "cy@example.com")
        assert (invite.role, invite.client) == ("client_user", "acme")
        [listed] = store.open_invites("agency-x")
        assert (listed.email, listed.expired) == ("cy@example.com", False)
        assert store.redeem_login_link(secret) is not None


# -- what is refused ----------------------------------------------------------------


def test_nothing_to_resend_or_revoke_is_a_404(api, outbox):
    ana = _signed_in(api, outbox, "ana@example.com")
    for action in ("resend", "revoke"):
        missing = api.post(
            f"/api/orgs/agency-x/invites/{action}",
            json={"email": "nobody@example.com"},
            headers=ana,
        )
        assert missing.status_code == 404, action


def test_someone_who_joined_cannot_be_sent_an_invite_again(api, outbox):
    """Refused as inviting a member is: 409, not a fresh link to an existing member."""
    ana = _signed_in(api, outbox, "ana@example.com")
    secret = _invited(api, outbox, ana)
    assert api.post("/api/auth/redeem", json={"secret": secret}).status_code == 200
    again = api.post(
        "/api/orgs/agency-x/invites/resend", json={"email": "cy@example.com"}, headers=ana
    )
    assert again.status_code == 409


def test_joining_through_one_invite_closes_the_others(api, fleet, outbox):
    """Two links to one address (the store allows it): one joins, nothing stays open."""
    ana = _signed_in(api, outbox, "ana@example.com")
    with FleetStore(fleet) as store:
        invite = {"purpose": "invite", "org_id": "agency-x", "client_id": "acme"}
        spare = store.create_login_link("cy@example.com", role="client_viewer", **invite)
        used = store.create_login_link("cy@example.com", role="client_user", **invite)
    assert api.post("/api/auth/redeem", json={"secret": used}).status_code == 200

    assert _list(api, ana).json()["invites"] == []
    resent = api.post(
        "/api/orgs/agency-x/invites/resend", json={"email": "cy@example.com"}, headers=ana
    )
    assert resent.status_code == 409
    assert api.post("/api/auth/redeem", json={"secret": spare}).status_code == 401


def test_a_second_invite_withdraws_the_first(api, outbox):
    """Correcting a too-broad invite by sending another must not leave the broad one live."""
    ana = _signed_in(api, outbox, "ana@example.com")
    broad = _invited(api, outbox, ana, role="owner", client=None)
    narrow = _invited(api, outbox, ana, role="client_viewer")

    assert [i["role"] for i in _list(api, ana).json()["invites"]] == ["client_viewer"]
    assert api.post("/api/auth/redeem", json={"secret": broad}).status_code == 401
    assert api.post("/api/auth/redeem", json={"secret": narrow}).status_code == 200


def test_a_revoke_between_opening_and_joining_stops_the_join(api, fleet, outbox):
    """`_join` redeems, then accepts: a revoke in between must win, and say it did."""
    ana = _signed_in(api, outbox, "ana@example.com")
    secret = _invited(api, outbox, ana)
    with FleetStore(fleet) as store:
        opened = store.redeem_login_link(secret)
    revoked = api.post(
        "/api/orgs/agency-x/invites/revoke", json={"email": "cy@example.com"}, headers=ana
    )
    assert revoked.status_code == 200, revoked.text
    with FleetStore(fleet) as store:
        with pytest.raises(InvalidAccountError):
            store.accept_invite(opened)
        assert store.get_user_by_email("cy@example.com") is None


def test_nothing_to_take_back_from_someone_who_joined(api, outbox):
    ana = _signed_in(api, outbox, "ana@example.com")
    secret = _invited(api, outbox, ana)
    assert api.post("/api/auth/redeem", json={"secret": secret}).status_code == 200
    revoked = api.post(
        "/api/orgs/agency-x/invites/revoke", json={"email": "cy@example.com"}, headers=ana
    )
    assert revoked.status_code == 404


def test_a_resend_that_could_not_be_sent_leaves_the_old_link_working(fleet, outbox):
    """The old link goes only once the new one has: a 502 changes nothing."""
    failing = {"on": False}

    def mailer(message):
        if failing["on"]:
            raise RuntimeError("Resend answered 500")
        outbox(message)

    with TestClient(_app(fleet, mailer=mailer)) as api:
        ana = _signed_in(api, outbox, "ana@example.com")
        old = _invited(api, outbox, ana)
        failing["on"] = True
        resent = api.post(
            "/api/orgs/agency-x/invites/resend", json={"email": "cy@example.com"}, headers=ana
        )
        assert resent.status_code == 502
        with FleetStore(fleet) as store:
            unused = store._conn.execute(
                "SELECT COUNT(*) AS n FROM login_links WHERE email = 'cy@example.com' "
                "AND used_at IS NULL"
            ).fetchone()["n"]
        assert unused == 1, "the undelivered link is dropped"
        assert api.post("/api/auth/redeem", json={"secret": old}).status_code == 200


def test_a_resend_with_nothing_to_resend_spends_nothing(api, outbox):
    """A mistyped address is a 404, and the pending org's three invites are all still there."""
    pat = _session(_sign_up(api, outbox))
    for _ in range(INVITE_LIMIT_PER_PENDING_ORG):
        missing = api.post(
            "/api/orgs/studio-pat/invites/resend", json={"email": "typo@example.com"}, headers=pat
        )
        assert missing.status_code == 404
    for n in range(INVITE_LIMIT_PER_PENDING_ORG):
        sent = _invite(api, pat, org="studio-pat", email=f"p{n}@example.com", role="member")
        assert sent.status_code == 202, sent.text


def test_resending_counts_against_the_same_limits_as_inviting(api, fleet, outbox):
    """A pending org may send three: resending cannot be a way round that."""
    pat = _session(_sign_up(api, outbox))
    api.post("/api/orgs/studio-pat/clients", json={"id": "acme", "name": "Acme"}, headers=pat)
    assert (
        _invite(api, pat, org="studio-pat", email="a@example.com", role="member").status_code == 202
    )
    for _ in range(2):
        assert (
            api.post(
                "/api/orgs/studio-pat/invites/resend", json={"email": "a@example.com"}, headers=pat
            ).status_code
            == 202
        )
    over = api.post(
        "/api/orgs/studio-pat/invites/resend", json={"email": "a@example.com"}, headers=pat
    )
    assert over.status_code == 429


def test_the_operator_may_list_any_orgs(api, outbox):
    ana = _signed_in(api, outbox, "ana@example.com")
    _invited(api, outbox, ana)
    assert [i["email"] for i in _list(api, _operator()).json()["invites"]] == ["cy@example.com"]
