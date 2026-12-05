"""The embed host's token and a visitor's session (FLOTTA-288, `flotta.auth`)."""

from __future__ import annotations

import pytest

from flotta.auth import (
    EMBED_SESSION_TTL_S,
    SCOPE_EMBED_TICKET,
    SCOPE_FLEET_READ,
    AuthError,
    is_embed_host,
    mint,
    mint_embed_session,
    mint_ticket,
    verify,
    verify_embed_session,
    verify_ticket,
)

KEY = "test-signing-key-not-a-real-one"
NOW = 1_800_000_000
CLAIMS = {
    "box_id": "b-1",
    "conversation_id": "ec-000000000000000000000001",
    "visitor_id": "visitor-0123456789ab",
    "origin": "https://shop.example",
    "org": "agency-x",
    "client": "acme",
}


def test_embed_ticket_is_held_alone_and_names_no_tenant():
    token = verify(mint(subject="embed-host", scopes={SCOPE_EMBED_TICKET}, key=KEY), key=KEY)
    assert is_embed_host(token) and token.org is None and token.client is None
    with pytest.raises(AuthError, match="held alone"):
        mint(subject="h", scopes={SCOPE_EMBED_TICKET, SCOPE_FLEET_READ}, key=KEY)
    for claims in ({"org": "agency-x"}, {"client": "acme"}, {"box": "b-1"}):
        with pytest.raises(AuthError, match="names no org"):
            mint(subject="h", scopes={SCOPE_EMBED_TICKET}, key=KEY, **claims)


def test_a_session_carries_what_it_was_minted_for():
    session = mint_embed_session(**CLAIMS, key=KEY, now=NOW)
    assert session.startswith("flotta_embed_")
    found = verify_embed_session(session, key=KEY, now=NOW + 60)
    assert (found.box, found.conversation, found.visitor, found.origin) == (
        "b-1",
        CLAIMS["conversation_id"],
        CLAIMS["visitor_id"],
        CLAIMS["origin"],
    )
    assert (found.org, found.client, found.expires_at) == ("agency-x", "acme", NOW + 900)


def test_a_session_lasts_fifteen_minutes_at_most():
    session = mint_embed_session(**CLAIMS, key=KEY, now=NOW)
    with pytest.raises(AuthError, match="expired"):
        verify_embed_session(session, key=KEY, now=NOW + EMBED_SESSION_TTL_S)
    with pytest.raises(AuthError):
        mint_embed_session(**CLAIMS, key=KEY, now=NOW, ttl_s=EMBED_SESSION_TTL_S + 1)
    with pytest.raises(AuthError):
        mint_embed_session(**{**CLAIMS, "origin": " "}, key=KEY, now=NOW)


def test_a_session_is_never_a_token_or_a_ticket_nor_either_a_session():
    session = mint_embed_session(**CLAIMS, key=KEY, now=NOW)
    with pytest.raises(AuthError, match="not a token"):
        verify(session, key=KEY, now=NOW)
    with pytest.raises(AuthError):
        verify_ticket(session, key=KEY, now=NOW)
    token = mint(subject="h", scopes={SCOPE_EMBED_TICKET}, key=KEY, now=NOW)
    ticket = mint_ticket(subject="u", box_id="b-1", org="agency-x", client="acme", key=KEY, now=NOW)
    for other in (token, ticket, "flotta_embed_" + token.removeprefix("flotta_")):
        with pytest.raises(AuthError):
            verify_embed_session(other, key=KEY, now=NOW)


def test_a_tampered_session_is_refused():
    session = mint_embed_session(**CLAIMS, key=KEY, now=NOW)
    other = mint_embed_session(**{**CLAIMS, "box_id": "b-2"}, key=KEY, now=NOW)
    forged = session.split(".")[0] + "." + other.split(".")[1]
    with pytest.raises(AuthError, match="signature"):
        verify_embed_session(forged, key=KEY, now=NOW)
    with pytest.raises(AuthError, match="signature"):
        verify_embed_session(session, key="another-key", now=NOW)
