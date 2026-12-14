"""Scoped, expiring tokens — the authentication M5 owes the fleet.

Until now nothing in Flotta was authenticated. The control plane's answer was
to refuse a non-loopback bind, which is honest but is a *refusal to ship*, not
a security model. This is what replaces it.

## The design, and why this one

§M5 says to steal exe.dev's signed-JSON-token design "wholesale": permissions
carried **in** the token, revoke by removing the signing key. That is the whole
idea, and it buys two things worth more than they look:

- **No session table.** Verifying a token is a hash and a clock read, so the
  control plane can check one without touching the store. Every request already
  opens a store connection; making auth a *second* read would put the database
  on the path of rejecting an unauthenticated request, which is exactly where
  you least want it.
- **Revocation is a key rotation.** Coarse, and deliberately so at this size:
  a revocation list is state that has to be replicated to every verifier, and
  there is exactly one verifier today. Rotating `$FLOTTA_SIGNING_KEY` kills
  every token at once, which is the operation you actually want when something
  leaks.

The cost is honest and worth stating: **an issued token cannot be individually
revoked before it expires.** Mint short ones.

## Format

    flotta_<base64url(payload)>.<base64url(hmac-sha256)>

The prefix exists so a leaked token is greppable — in a log, a paste, a repo
scan — and so a human can tell what they are looking at. The payload is plain
JSON, deliberately readable: a token whose permissions you cannot inspect is a
token nobody audits.

Signed with HMAC-SHA256 rather than a public-key scheme because there is one
issuer and one verifier, and they are the same process. Asymmetric signing buys
"verify without the power to mint", which matters when those are different
parties — an M10 concern, not a today concern.

## Scopes are flat, and the dangerous ones are their own

Nine, no wildcards, no hierarchy:

    fleet:read     list and inspect boxes, read their events
    fleet:write    create boxes
    box:destroy    tear a box down
    box:chat       talk to the agent on a box — and wake it to do so
    git:credential mint a git credential for a repository a box is granted
    box:peer       ask the control plane to relay a message to a granted agent
    fleet:route    resolve and wake any org's box — the front door's, and only it
    org:admin      add clients to one org, and mint its people's tokens
    auth:relay     vouch for the browser behind a sign-in request — the web app's

`fleet:route` exists because the door is the one caller that must find a box
*before* it knows whose it is: it resolves the hostname, then checks the
caller's token against the answer (`admits`). Every other route is scoped to
the token's tenant (M11.6a), so the door's own token needs a power no tenant
has — and a narrow one, which reaches `address` and `wake` and nothing else,
and only on a token of the default org's (the operator's).

`auth:relay` is the web app's server's, for the same reason `fleet:route` is
the door's. Asking for a sign-in link is limited per caller, and the web app
is one caller for every browser it serves; with this scope it names the
browser (`X-Flotta-Caller-IP`), and the limit applies to that instead. Like
`fleet:route` it is honoured only on the operator's token, and no role holds
it, so no agency can mint it for itself.

`org:admin` is an agency's, over its own org (M11.7): it adds the agency's
clients and mints tokens for the agency's people, so the operator hands over
one token and is not needed for the second. It is the whole org's, so a token
confined to one client may not hold it — `mint` refuses the pair — and it
grants nothing over boxes; what a person may do to agents is `fleet:*` and
`box:*`, as for anyone. People get scopes through a **role** (`ROLES`), mapped
at mint time so the door and the hot path still read a flat list.

`box:peer` is deliberately not `box:chat`. When it was chosen, a box holding
`box:chat` could reach *every* agent, because the front door checked the scope
and not the subject. The door now checks both (`admits`, M11), so a box's
`box:chat` would reach only itself — but the scope a box carries is still one
that cannot address a box directly at all: `box:peer` buys the right to ask
the control plane to carry a message, which it does only after checking the
grant, counting the hops and writing both sides' events.

`box:destroy` is separated from `fleet:write` on purpose. It is the verb that
deletes an agent's entire memory, it is the reason the control plane refused to
bind publicly at all, and a dashboard that only needs to *show* a fleet should
not carry it. A hierarchy would have made `fleet:write` imply it, which is the
mistake this shape exists to prevent.

`box:chat` is separate from `fleet:read` for the same reason in the other
direction: fleet state is *names and statuses*, a conversation is everything
the agent has ever been told. A token that lists your fleet should not read
your conversations.

**Waking is folded into `box:chat` rather than given its own scope.** A box is
asleep most of the time — that is the cost argument — so anything permitted to
talk to one must be permitted to wake it, or the permission means nothing. A
separate `box:wake` would be a scope nobody could sensibly withhold.

`git:credential` is separate from `box:chat` for the opposite reason: talking
to an agent and being able to push to its repositories are different powers,
and the token a *person* holds to chat should not also be a key to their code.
The box holds this one; a human normally does not.

## A chat ticket is not a token (M12.5)

A browser opens the conversation's WebSocket to the door itself, and a browser
cannot set `Authorization` on one. So the web app's server asks the control
plane for a **ticket** (`mint_ticket`): `box:chat` on one box, for two minutes,
held in the page's memory for one connection. The door takes it only in
`Sec-WebSocket-Protocol`, only from an allowed `Origin` (`flotta.door.app`).

It is signed under its own name (`_TICKET_DOMAIN`), so **`verify` refuses
every ticket and `verify_ticket` refuses every token.** A ticket therefore
cannot call the fleet API or open the door's `Authorization` path, where no
`Origin` is checked; and a long-lived token
cannot be passed off as a ticket. A verifier built before tickets existed
refuses them too, on the signature, rather than reading one as a token that
reaches every box in its tenant.

A ticket opens a conversation, and no more, unless it says `"access": "full"`
(FLOTTA-123). Only the control plane says so, and only for a caller who can
change the agent anyway. See `flotta.door.conversation`.

## What a ticket may do with the agent's screen (FLOTTA-209)

An agent with a screen has a desktop a person can watch and take over
(`docs/AGENT_SCREEN.md` in the parent repo). Taking over is its own power, not a
side effect of chatting: **whatever a person signs in to on that screen, the
agency's agent keeps afterwards.** So a ticket carries a screen grant, one of
`SCREEN_GRANTS`, in a `"screen"` claim: `watch` or `control`, and absent for
`none`. `screen_grant` decides it when the ticket is minted; the door enforces
it. A ticket that says nothing, which is every ticket minted before this, may
do nothing with a screen.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import shlex
import time
from dataclasses import dataclass
from typing import Any

SIGNING_KEY_ENV = "FLOTTA_SIGNING_KEY"
TOKEN_PREFIX = "flotta_"

#: Every scope that exists. A token naming anything else is refused at mint
#: time rather than silently carrying a permission nothing checks.
SCOPE_FLEET_READ = "fleet:read"
SCOPE_FLEET_WRITE = "fleet:write"
SCOPE_BOX_DESTROY = "box:destroy"
SCOPE_BOX_CHAT = "box:chat"
SCOPE_GIT_CREDENTIAL = "git:credential"
SCOPE_BOX_PEER = "box:peer"
SCOPE_FLEET_ROUTE = "fleet:route"
SCOPE_ORG_ADMIN = "org:admin"
SCOPE_AUTH_RELAY = "auth:relay"
SCOPE_MODEL_CALL = "model:call"
#: An agent calling an MCP server through the gateway (FLOTTA-125). Its own
#: scope rather than `model:call`, because this token is written into the
#: agent's `config.yaml`: one that leaks from there reaches the servers granted
#: to that agent, and spends nothing on models.
SCOPE_MCP_CALL = "mcp:call"
#: Starting a run on one agent and reading its runs, and nothing else: what an
#: API key carries (M14.5). No role holds it and `mint` refuses it, so a request
#: that has it was made with a key, confined to that key's one agent.
SCOPE_RUN_CREATE = "run:create"
#: Governing orgs on the hosted product's behalf (FLOTTA-183, M15.1): reading
#: and setting an org's plan limits, suspending and resuming it when its
#: payment fails and is settled (FLOTTA-184), and approving it once its first
#: invoice is paid, always with a starting cap, which it lifts at the first
#: renewal (FLOTTA-185); and nothing else. Held by the web app's
#: billing server, never by a person and never beside another scope (`mint`),
#: so a leaked one can change what an agency may create and cannot read, reach
#: or change a single agent. Not the operator either, though its token is the
#: default org's and unconfined: see `is_governor`.
SCOPE_ORG_GOVERN = "org:govern"
#: A client's view of the work done for it (M16.1, D29): its own client's runs,
#: its usage when the agency shows it, and the approvals the agency lets it
#: answer. Held by a client viewer and nothing else, and only with a client
#: (`mint`). Never the agency's words: a run's prompt and input are withheld.
SCOPE_PORTAL_READ = "portal:read"
#: Sending clients' monthly reports on the hosted product's behalf (M16.8):
#: listing the reports due and who they go to, reading a report's numbers and
#: an agency's branding, and recording a send and the owners' notice; nothing
#: else. Held by the web app's report schedule, never by a person, never
#: beside another scope and never for one org (`mint`), like `org:govern`. A
#: leaked one can read every agency's report numbers and send each report once,
#: to the people its owners named; it reads no agent, run, conversation or
#: setting, and changes nothing about any. Not the operator: see `is_report_sender`.
SCOPE_REPORT_SEND = "report:send"
#: Minting visitor sessions for embedded agents on the hosted product's behalf
#: (FLOTTA-288): the embed host's credential, sent to the embed service's
#: public routes with the key, site and visitor a browser named, and nothing
#: else. Held by the embed host, never by a person, never beside another scope
#: and never for one org (`mint`), like `report:send`. The control plane
#: refuses it on every route (`control.app`'s `require`); a leaked one can open
#: visitor sessions on embeds that are already public, under their caps.
SCOPE_EMBED_TICKET = "embed:ticket"
SCOPES: frozenset[str] = frozenset(
    {
        SCOPE_FLEET_READ,
        SCOPE_FLEET_WRITE,
        SCOPE_BOX_DESTROY,
        SCOPE_BOX_CHAT,
        SCOPE_GIT_CREDENTIAL,
        SCOPE_BOX_PEER,
        SCOPE_FLEET_ROUTE,
        SCOPE_ORG_ADMIN,
        SCOPE_AUTH_RELAY,
        SCOPE_MODEL_CALL,
        SCOPE_MCP_CALL,
        SCOPE_RUN_CREATE,
        SCOPE_ORG_GOVERN,
        SCOPE_PORTAL_READ,
        SCOPE_REPORT_SEND,
        SCOPE_EMBED_TICKET,
    }
)

#: What a person may do, by role (M11.7). Mapped to scopes at mint time, so a
#: token is still a flat list and nothing on the hot path knows roles exist.
#: No box scopes (`git:credential`, `box:peer`, `model:call`, `mcp:call`), no `fleet:route`,
#: no `auth:relay`, no `run:create` and no `org:govern`: those are
#: held by machines, never handed to a person.
ROLES: dict[str, frozenset[str]] = {
    "owner": frozenset(
        {SCOPE_FLEET_READ, SCOPE_FLEET_WRITE, SCOPE_BOX_CHAT, SCOPE_BOX_DESTROY, SCOPE_ORG_ADMIN}
    ),
    "member": frozenset({SCOPE_FLEET_READ, SCOPE_FLEET_WRITE, SCOPE_BOX_CHAT, SCOPE_BOX_DESTROY}),
    # A client's own view of its agents and the work they did: one client,
    # read-only but for answering the approvals the agency lets it (D29).
    "client_viewer": frozenset({SCOPE_FLEET_READ, SCOPE_PORTAL_READ}),
    # Someone at a client who uses its agents: one client, talks to them, and
    # creates, changes and destroys nothing.
    "client_user": frozenset({SCOPE_FLEET_READ, SCOPE_BOX_CHAT}),
}


def scopes_for_role(role: str, *, client: str | None = None) -> frozenset[str]:
    """The scopes `role` is, or a refusal naming what is wrong.

    An owner is the whole org's, so it takes no client; a client viewer or a
    client user is one client's, so it must name one. A member may be either.
    """
    if role not in ROLES:
        raise AuthError(f"unknown role {role!r}. Known: {', '.join(ROLES)}")
    if role == "owner" and client is not None:
        raise AuthError("an owner is the whole org's; mint a member to confine one to a client")
    if role == "client_viewer" and client is None:
        raise AuthError("a client viewer sees one client's agents; name the client")
    if role == "client_user" and client is None:
        raise AuthError("a client user talks to one client's agents; name the client")
    return ROLES[role]


#: What a ticket may do with its agent's screen, narrowest first. `none` is
#: also what a ticket that says nothing means. See `screen_grant`.
SCREEN_NONE = "none"
SCREEN_WATCH = "watch"
SCREEN_CONTROL = "control"
SCREEN_GRANTS: tuple[str, ...] = (SCREEN_NONE, SCREEN_WATCH, SCREEN_CONTROL)

#: A chat ticket's lifetime. It only has to last from the web app's server
#: minting it to the browser opening the socket; the conversation outlives it.
TICKET_TTL_S = 120
#: The longest ticket `mint_ticket` will make. "Minutes", never a session.
TICKET_MAX_TTL_S = 600
#: Greppable like a token, and distinct, so a leaked one says what it is.
TICKET_PREFIX = "flotta_ticket_"
#: Signed into every ticket, and into no token: see "A chat ticket is not a token".
_TICKET_DOMAIN = "flotta-chat-ticket:"
#: The subprotocol a browser offers beside its ticket, and the only one the
#: door answers with. Here because the control plane and the door both name it.
CHAT_PROTOCOL = "flotta.chat.v1"
#: The same, for the agent's screen (`/api/display/ws`, FLOTTA-210): offered
#: beside the same ticket, by a ticket with a screen grant.
SCREEN_PROTOCOL = "flotta.screen.v1"
#: The subprotocol that carries a ticket: this, then the ticket.
TICKET_PROTOCOL_PREFIX = "flotta.ticket."

#: A default that is short because revocation is coarse. Long-lived tokens are
#: an explicit `--expires` away.
DEFAULT_TTL_S = 30 * 24 * 3600

#: Subjects starting with this name a **box**, and are held by that box.
#:
#: Scopes answer "what may this token do"; they cannot answer "to which box",
#: because the box is in the request path rather than the token. That gap did
#: not matter while every token was held by a person. It matters now: a
#: `git:credential` token lives on a machine whose agent has root, so a token
#: leaked from one box could mint credentials for every *other* box's
#: repositories — and per-box grants would mean nothing.
#:
#: The rule is deliberately one-directional. A box subject may act on its own
#: box and no other; any other subject (an operator, a script) is unrestricted,
#: because a human minting `git:credential` for debugging should not have to
#: impersonate a box to use it.
BOX_SUBJECT_PREFIX = "box:"

#: The tenant a token belongs to when it names none (M11).
#:
#: Every token minted before tenancy carries no `org` claim, and every box that
#: existed before tenancy belongs to the default org and its default client. So
#: an absent claim means **the default org — never "any org"**. That is what
#: keeps the single-operator path working unchanged and, at the same time,
#: makes a second org safe by construction: a token nobody tagged can reach
#: only the boxes nobody tagged.
DEFAULT_ORG = "default"
DEFAULT_CLIENT = "default"


def peek_subject(token: str) -> str | None:
    """The subject a token *claims*, without verifying anything.

    Deliberately unverified, and safe only for the one use it exists for:
    letting a holder address the box it is a token for. The box has no signing
    key — it could not verify if it wanted to — and the control plane verifies
    on arrival, so a token that lied here would be refused there rather than
    granted something.

    It exists because a box that reads its own id from *somewhere else* can
    disagree with its own token. That happened: adopting a machine rotated its
    secret but not its environment, leaving `FLOTTA_BOX_ID` naming the previous
    box while the token named the current one — so every credential request
    addressed one box holding a token for another, and was refused by the very
    check that makes box tokens safe. One source cannot drift from itself.
    """
    try:
        payload = json.loads(_unb64(token.removeprefix(TOKEN_PREFIX).split(".", 1)[0]))
        return subject_box(str(payload.get("sub", "")))
    except Exception:
        return None


def box_subject(box_id: str) -> str:
    """The subject to mint a box's own token under."""
    return f"{BOX_SUBJECT_PREFIX}{box_id}"


def subject_box(subject: str) -> str | None:
    """The box a subject names, or None if it does not name one."""
    if not subject.startswith(BOX_SUBJECT_PREFIX):
        return None
    return subject[len(BOX_SUBJECT_PREFIX) :].strip() or None


#: Subjects starting with this name a **person who signed in** (M12.2).
#:
#: Only a session produces one. A token minted for a person names whoever the
#: minter typed, so `mint` refuses this prefix on every path (the org token
#: route, a local `flotta token mint`): a pasted token that claimed to be
#: `user:u-1` would otherwise read as that person to anything that ever trusts
#: the subject. `person_token` builds a session's token without minting one.
USER_SUBJECT_PREFIX = "user:"


def user_subject(user_id: str) -> str:
    """The subject a signed-in person's requests carry."""
    return f"{USER_SUBJECT_PREFIX}{user_id}"


#: An API key (M14.5): what a client's own systems hold to start an agent's
#: runs. Greppable, and distinct from a token's `flotta_<payload>.<sig>` and a
#: ticket's `flotta_ticket_`, so a leaked one says what it is and none is
#: mistaken for another. Random, not signed: the store keeps its hash
#: (`store.secret_hash`), so revoking it is deleting a row's use, at once.
API_KEY_PREFIX = "flotta_key_"

#: Subjects starting with this name an **API key** (M14.5). Only a key's lookup
#: makes one (`key_token`); `mint` refuses the prefix, as it does `user:`.
KEY_SUBJECT_PREFIX = "key:"


def generate_api_key() -> str:
    """A new API key. 256 random bits, like a session's secret."""
    return API_KEY_PREFIX + secrets.token_urlsafe(32)


def is_api_key(credential: str) -> bool:
    return credential.startswith(API_KEY_PREFIX)


class AuthError(Exception):
    """A token is missing, malformed, expired, or not signed by this key."""


class NoSigningKey(AuthError):
    """No signing key is configured, so nothing can be minted or verified."""


@dataclass(frozen=True, slots=True)
class Token:
    """A verified token's claims."""

    subject: str
    scopes: frozenset[str]
    issued_at: int
    expires_at: int
    #: The org this token acts within. `None` is the default org.
    org: str | None = None
    #: The one client this token is confined to, or `None` for every client in
    #: its org. A box's token and a client viewer's carry one; an agency
    #: member's does not.
    client: str | None = None
    #: The one box this token may address, or `None`. Only a chat ticket
    #: carries one.
    box: str | None = None
    #: A chat ticket whose holder may send the agent anything. Absent means a
    #: conversation and no more, so a ticket that says nothing is the narrow one.
    full_access: bool = False
    #: A conversation-only ticket whose holder may also answer the agent's
    #: approvals, because the agency allows it for this agent (FLOTTA-124).
    answers_approvals: bool = False
    #: What a ticket's holder may do with the agent's screen: one of
    #: `SCREEN_GRANTS` (FLOTTA-209). Only a ticket says anything else.
    screen: str = SCREEN_NONE
    #: The embed turn a `model:call` token was minted for, by the embed service
    #: (FLOTTA-289): the gateway puts the call on that turn, never on a run.
    turn: str | None = None

    def allows(self, scope: str) -> bool:
        return scope in self.scopes


def is_governor(token: Token) -> bool:
    """Whether `token` is the hosted product's billing credential (`org:govern`).

    Such a token is the default org's and confined to no client, which is
    exactly what the operator's looks like; anything that asks "is this the
    operator?" must ask this first, or a credential that may set an agency's
    limits would read as one that may do anything to the fleet.
    """
    return SCOPE_ORG_GOVERN in token.scopes


def is_report_sender(token: Token) -> bool:
    """Whether `token` is the hosted product's report schedule (`report:send`).

    Like `is_governor`: the default org's and unconfined, so it looks like the
    operator's, and must be asked about first.
    """
    return SCOPE_REPORT_SEND in token.scopes


def is_embed_host(token: Token) -> bool:
    """Whether `token` is the hosted product's embed host (`embed:ticket`).

    Like `is_governor`: the default org's and unconfined, so it looks like the
    operator's, and must be asked about first.
    """
    return SCOPE_EMBED_TICKET in token.scopes


def screen_grant(token: Token | None, *, has_screen: bool, client_control: bool) -> str:
    """What `token`'s holder may do with an agent's screen, for its ticket (FLOTTA-209).

    - **No screen:** `none`, whoever asks.
    - **The agency** (anyone who can change the agent, `fleet:write`, and the
      keyless operator): `control`.
    - **A client's people** (`is_client_person`): `watch`, and `control` only
      when the agency allows it for this agent (`client_control`). A client
      viewer holds no `box:chat` and gets no ticket at all.
    - **Anything else that may chat** (a box's own token, an operator's
      `box:chat`-only one): `watch`. Driving is granted, never assumed.

    `token` must already be admitted to the agent (`admits`): this says what,
    not to whom.
    """
    if not has_screen:
        return SCREEN_NONE
    if token is None or token.allows(SCOPE_FLEET_WRITE):
        return SCREEN_CONTROL
    if is_client_person(token) and client_control:
        return SCREEN_CONTROL
    return SCREEN_WATCH


def is_client_person(token: Token) -> bool:
    """Whether a token talks to agents and can't change them: a client user's.

    It gets a conversation through a ticket and nothing else. The door's header
    and query path reach all of Hermes, including over plain HTTP, with no frame
    it could read. A relay's token and an operator's `box:chat` token hold no
    `fleet:read`, so they aren't this.
    """
    return (
        token.allows(SCOPE_BOX_CHAT)
        and token.allows(SCOPE_FLEET_READ)
        and not token.allows(SCOPE_FLEET_WRITE)
    )


def admits(
    token: Token,
    *,
    box_id: str,
    org: str,
    client: str,
    box_name: str | None = None,
) -> str | None:
    """Why `token` may not address this box, or `None` if it may.

    Scopes say what a token may do; this says **to whom**. The front door
    checked only the first, so any token carrying `box:chat` reached every
    box's hostname — tolerable with one operator, and the whole of the
    tenancy problem once there are two.

    Three rules, all of which must hold:

    - a `box:` subject addresses its own box and no other — it lives on a
      machine whose agent has root — and a chat ticket the one box it names;
    - the token's org is the box's org, an absent claim meaning the default
      org (see `DEFAULT_ORG`);
    - a token confined to a client reaches only that client's boxes.

    Returns the reason rather than raising so each caller can choose how much
    to say. The door says nothing: telling a stranger "that box exists, but
    not for you" would turn the hostname into a directory of other people's
    agents.
    """
    claimed = subject_box(token.subject)
    if claimed is not None and claimed not in {box_id, box_name}:
        return f"token for box {claimed!r} cannot address another box"
    if token.box is not None and token.box != box_id:
        return f"ticket for box {token.box!r} cannot address another box"
    return admits_tenant(token, org=org, client=client)


def admits_tenant(token: Token, *, org: str, client: str) -> str | None:
    """Why `token` may not act in `org`'s `client`, or `None` if it may.

    The tenant half of `admits`, for callers that know whose a box would be
    before there is a box: the door reads it off the hostname (M11.5) and
    refuses without asking the control plane anything, and creation checks it
    before a row exists.
    """
    if (token.org or DEFAULT_ORG) != org:
        return f"token for org {token.org or DEFAULT_ORG!r} cannot address a box in another org"
    if token.client is not None and token.client != client:
        return f"token for client {token.client!r} cannot address another client's box"
    return None


def person_token(
    *,
    user_id: str,
    org: str,
    role: str,
    client: str | None,
    issued_at: int,
    expires_at: int,
) -> Token:
    """The token a membership would mint, for a session that holds no token.

    A session is turned into **exactly** these claims, so every scope check and
    every tenant check written for tokens applies to a signed-in person
    unchanged. Built with `scopes_for_role`, the function `mint`'s callers use,
    and with the default org written as no org claim, which is how a minted
    token spells it. `control/test_sessions.py` holds the two equal, role by
    role, against a token minted through the API.
    """
    return Token(
        subject=user_subject(user_id),
        scopes=scopes_for_role(role, client=client),
        issued_at=issued_at,
        expires_at=expires_at,
        org=None if org == DEFAULT_ORG else org,
        client=client,
    )


def key_token(
    *,
    key_id: str,
    org: str,
    client: str,
    box_id: str,
    issued_at: int,
    expires_at: int,
) -> Token:
    """The token an API key is, for one request: one agent, `run:create` only.

    Built, never minted, as `person_token` is for a session. The box claim
    confines it the way a chat ticket is confined (`admits`), so every route
    that finds a box through `_scoped_box` already refuses another; and it
    holds no other scope, so no route that asks for one admits it at all. Not
    `box:chat`: a key starts runs, and opens no conversation.
    """
    return Token(
        subject=f"{KEY_SUBJECT_PREFIX}{key_id}",
        scopes=frozenset({SCOPE_RUN_CREATE}),
        issued_at=issued_at,
        expires_at=expires_at,
        org=None if org == DEFAULT_ORG else org,
        client=client,
        box=box_id,
    )


def generate_signing_key() -> str:
    """A fresh signing key. 256 bits, which is the HMAC's own block size."""
    return secrets.token_urlsafe(32)


def resolve_signing_key(env: dict[str, str] | None = None) -> str | None:
    env = os.environ if env is None else env
    return (env.get(SIGNING_KEY_ENV) or "").strip() or None


def _require_key(
    key: str | None,
    env: dict[str, str] | None = None,
    dotenv_path: str | None = None,
) -> str:
    """Resolve the signing key, or raise with advice that fits the situation.

    `dotenv_path` is a parameter rather than a constant so a test can say which
    file it means. Reading the real `.env` unconditionally would make this
    behave differently on a developer's machine than in CI — the exact bug the
    `conftest` hermeticity fixture exists to prevent, reintroduced one layer
    down where that fixture cannot see it.
    """
    resolved = key if key is not None else resolve_signing_key(env)
    if resolved:
        return resolved

    # If a key exists in `.env` but is not in the environment, say *that*.
    # The previous message said "generate one" unconditionally, and generating
    # a new key invalidates every token already deployed — so the advice could
    # break a working fleet while appearing to fix a missing one. Never suggest
    # minting a key over the top of one that exists.
    from flotta import dotenv

    # The file actually read: under `just staging` it is `.env.staging`, and
    # telling that shell to source `.env` would hand it production's key.
    path = str(dotenv_path or dotenv.dotenv_path())
    if dotenv.read_dotenv_value(SIGNING_KEY_ENV, path):
        raise NoSigningKey(
            f"${SIGNING_KEY_ENV} is in {path} but not in this process's "
            f"environment. Run the command through `just`, or export it with "
            f'`eval "$(uv run python -m flotta.dotenv exports {shlex.quote(path)})"`.\n'
            f"Do NOT generate a new key — it would invalidate every token "
            f"already issued from this one."
        )
    raise NoSigningKey(
        f"no signing key: set ${SIGNING_KEY_ENV}. Generate one with "
        f"`flotta token key` and put it in {path} — the same value must be "
        f"set wherever the control plane runs, or tokens minted here will "
        f"not verify there."
    )


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    # Padding is stripped when encoding, so it has to be restored here rather
    # than left to the caller to remember.
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(payload: str, key: str) -> str:
    return _b64(hmac.new(key.encode(), payload.encode(), hashlib.sha256).digest())


#: So a webhook's secret is never the signature of anything else under the same key.
WEBHOOK_SECRET_DOMAIN = "flotta-webhook-secret:"


def webhook_secret(signing_key: str | None, org: str, nonce: str) -> str:
    """The secret an org's webhook is signed with (FLOTTA-93).

    Derived, so the database holds no secret a reader could use, only the nonce that
    changes when the webhook is set again. A keyless control plane is on loopback.
    """
    return _sign(f"{WEBHOOK_SECRET_DOMAIN}{org}:{nonce}", signing_key or "")


#: So a trigger's secret is never an org's webhook secret, or anything else.
TRIGGER_SECRET_DOMAIN = "flotta-trigger-secret:"


def trigger_secret(signing_key: str | None, trigger_id: str, nonce: str) -> str:
    """The secret a webhook trigger is called with (M14.4, `flotta.hooks`).

    Derived like `webhook_secret`, so the store holds the nonce and no secret.
    A new nonce is a new secret, and the old one stops working at once.
    """
    return _sign(f"{TRIGGER_SECRET_DOMAIN}{trigger_id}:{nonce}", signing_key or "")


#: Prefixed to a box id before it is signed, so a box's password is never the
#: signature some other use of the fleet's password would produce.
BOX_PASSWORD_DOMAIN = "flotta-box-password:"


def box_password(fleet_password: str, box_id: str) -> str:
    """The password that opens one box's `hermes serve`, and no other (FLOTTA-96).

    Every box used to hold the fleet's own password, which the door logs in
    with — and Fly's private network reaches every box in the org, so any
    agent could log in to any other, an agency's included, around the door
    where tenancy is checked. Now a box holds this, and the door, holding the
    fleet's, derives it per box: one secret to keep, and none on a machine
    that opens a machine but its own.

    Keyed on the id, not the name: a name is released when its box is torn
    down and can be taken again, and the next agent to take it must not
    inherit a password that someone saw.
    """
    return _sign(BOX_PASSWORD_DOMAIN + box_id, fleet_password)


def mint(
    *,
    subject: str,
    scopes: set[str] | frozenset[str] | list[str],
    ttl_s: int = DEFAULT_TTL_S,
    key: str | None = None,
    env: dict[str, str] | None = None,
    now: int | None = None,
    org: str | None = None,
    client: str | None = None,
    box: str | None = None,
    turn: str | None = None,
) -> str:
    """Issue a token. Refuses an unknown scope rather than carrying it.

    `box` confines it to one box, as a chat ticket is (`admits`): a run's
    delivery (`flotta.runner`) is good for its own agent and no other.

    An unknown scope is almost always a typo, and a typo'd scope is worse than
    a missing one: `fleet:reed` grants nothing while *looking* like it grants
    something, so the failure shows up as a confusing 403 rather than as the
    mint error it actually is.
    """
    signing_key = _require_key(key, env)
    if subject.startswith(USER_SUBJECT_PREFIX):
        raise AuthError(f"{subject!r} names a person who signs in; they get a session, not a token")
    if subject.startswith(KEY_SUBJECT_PREFIX):
        raise AuthError(f"{subject!r} names an API key; make one with `flotta key add`")
    wanted = frozenset(scopes)
    if SCOPE_RUN_CREATE in wanted:
        raise AuthError(
            f"{SCOPE_RUN_CREATE} is an API key's, confined to one agent; "
            "make one with `flotta key add`"
        )
    if not wanted:
        raise AuthError("a token with no scopes can do nothing; name at least one")
    unknown = sorted(wanted - SCOPES)
    if unknown:
        raise AuthError(
            f"unknown scope(s): {', '.join(unknown)}. Known: {', '.join(sorted(SCOPES))}"
        )
    if ttl_s <= 0:
        raise AuthError("ttl must be positive; a token that is already expired is not useful")
    for claim, value in (("org", org), ("client", client), ("box", box)):
        if value is not None and not value.strip():
            raise AuthError(f"an empty {claim} names nothing; omit it for the default")
    if SCOPE_ORG_ADMIN in wanted and client is not None:
        raise AuthError(
            f"{SCOPE_ORG_ADMIN} is the whole org's; a token confined to one client cannot hold it"
        )
    if SCOPE_PORTAL_READ in wanted and client is None:
        raise AuthError(f"{SCOPE_PORTAL_READ} is one client's view of its work; name the client")
    if SCOPE_REPORT_SEND in wanted:
        if wanted != {SCOPE_REPORT_SEND}:
            raise AuthError(
                f"{SCOPE_REPORT_SEND} is held alone: a token that sends reports does nothing else"
            )
        elsewhere = org is not None and org.strip() != DEFAULT_ORG
        if client is not None or box is not None or elsewhere:
            raise AuthError(
                f"{SCOPE_REPORT_SEND} sends every org's reports, for the hosted product; "
                "it names no org, client or box"
            )
    if SCOPE_EMBED_TICKET in wanted:
        if wanted != {SCOPE_EMBED_TICKET}:
            raise AuthError(
                f"{SCOPE_EMBED_TICKET} is held alone: a token that opens visitor sessions "
                "does nothing else"
            )
        elsewhere = org is not None and org.strip() != DEFAULT_ORG
        if client is not None or box is not None or elsewhere:
            raise AuthError(
                f"{SCOPE_EMBED_TICKET} opens sessions on every org's embeds, for the hosted "
                "product; it names no org, client or box"
            )
    if SCOPE_ORG_GOVERN in wanted:
        if wanted != {SCOPE_ORG_GOVERN}:
            raise AuthError(
                f"{SCOPE_ORG_GOVERN} is held alone: a token that governs orgs does nothing else"
            )
        elsewhere = org is not None and org.strip() != DEFAULT_ORG
        if client is not None or box is not None or elsewhere:
            raise AuthError(
                f"{SCOPE_ORG_GOVERN} governs every org, for the fleet; "
                "it names no org, client or box"
            )

    if turn is not None:
        # The embed claim (FLOTTA-289): a turn is a visitor's, on one agent's
        # embed, and only a model call is ever part of it.
        if wanted != {SCOPE_MODEL_CALL} or subject_box(subject) is None:
            raise AuthError(
                f"an embed turn is named only on a {SCOPE_MODEL_CALL} token an agent holds"
            )
        if not _TURN.fullmatch(turn):
            raise AuthError("an embed turn id is et- and 24 hex digits")

    issued = int(time.time()) if now is None else now
    claims: dict[str, Any] = {
        "v": 1,
        "sub": subject,
        "scopes": sorted(wanted),
        "iat": issued,
        "exp": issued + ttl_s,
    }
    # Written only when set, so a token minted without tenancy is byte-for-byte
    # the token it always was.
    if org is not None:
        claims["org"] = org.strip()
    if client is not None:
        claims["client"] = client.strip()
    if box is not None:
        claims["box"] = box.strip()
    if turn is not None:
        claims["turn"] = turn
    payload = _encode(claims)
    return f"{TOKEN_PREFIX}{payload}.{_sign(payload, signing_key)}"


def mint_ticket(
    *,
    subject: str,
    box_id: str,
    org: str,
    client: str,
    ttl_s: int = TICKET_TTL_S,
    key: str | None = None,
    env: dict[str, str] | None = None,
    now: int | None = None,
    full_access: bool = False,
    answers_approvals: bool = False,
    screen: str = SCREEN_NONE,
) -> str:
    """A chat ticket: `box:chat` on `box_id` alone, for minutes (M12.5).

    `org` and `client` are the box's own, so the door's tenant checks hold for
    it exactly as for a token. `subject` is whoever asked, for the door's log;
    it grants nothing, which is why a person's `user:` subject is allowed here
    when `mint` refuses it.

    `screen` is what it may do with the agent's screen (`screen_grant`); `none`
    is written as no claim at all, the same as a ticket from before screens.
    """
    signing_key = _require_key(key, env)
    if not 0 < ttl_s <= TICKET_MAX_TTL_S:
        raise AuthError(f"a ticket lasts minutes: 1 to {TICKET_MAX_TTL_S} seconds")
    if screen not in SCREEN_GRANTS:
        raise AuthError(f"unknown screen grant {screen!r}. Known: {', '.join(SCREEN_GRANTS)}")
    for claim, value in (("box", box_id), ("org", org), ("client", client)):
        if not value or not value.strip():
            raise AuthError(f"a ticket names its box's {claim}")
    issued = int(time.time()) if now is None else now
    payload = _encode(
        {
            "v": 1,
            "sub": subject,
            "scopes": [SCOPE_BOX_CHAT],
            "box": box_id.strip(),
            "org": org.strip(),
            "client": client.strip(),
            "iat": issued,
            "exp": issued + ttl_s,
            **({"access": "full"} if full_access else {}),
            **({"approvals": "answer"} if answers_approvals else {}),
            **({"screen": screen} if screen != SCREEN_NONE else {}),
        }
    )
    return f"{TICKET_PREFIX}{payload}.{_sign(_TICKET_DOMAIN + payload, signing_key)}"


def verify_ticket(
    ticket: str,
    *,
    key: str | None = None,
    env: dict[str, str] | None = None,
    now: int | None = None,
) -> Token:
    """A chat ticket's claims, or `AuthError`. Refuses every token.

    What comes back always names one box, and holds `box:chat` and nothing
    else, whatever the payload says: a ticket is never more than that. Its
    `screen` is `none` unless the ticket names a known grant, so one from
    before screens reaches none.
    """
    signing_key = _require_key(key, env)
    if not ticket or not ticket.startswith(TICKET_PREFIX):
        raise AuthError("not a chat ticket")
    claims = _open(ticket[len(TICKET_PREFIX) :], signing_key, now=now, domain=_TICKET_DOMAIN)
    box = claims.get("box")
    if not isinstance(box, str) or not box.strip():
        raise AuthError("malformed ticket: it names no box")
    token = _token_from(claims)
    if not token.allows(SCOPE_BOX_CHAT):
        raise AuthError("malformed ticket: it does not open a conversation")
    return Token(
        subject=token.subject,
        scopes=frozenset({SCOPE_BOX_CHAT}),
        issued_at=token.issued_at,
        expires_at=token.expires_at,
        org=token.org,
        client=token.client,
        box=box,
        full_access=claims.get("access") == "full",
        answers_approvals=claims.get("approvals") == "answer",
        screen=_screen_claim(claims.get("screen")),
    )


#: A link to one artifact on the preview origin (FLOTTA-316): long enough to look
#: at a page, short enough that a copied address is soon worth nothing.
PREVIEW_LINK_TTL_S = 15 * 60
#: Distinct like a ticket's, so an access log can be told to hide it
#: (`flotta.server_logs`): it is part of a path, where a query value is not.
PREVIEW_LINK_PREFIX = "flotta_preview_"
#: Signed into every preview link and into nothing else.
_PREVIEW_LINK_DOMAIN = "flotta-preview-link:"


def mint_preview_link(
    artifact_id: str,
    *,
    ttl_s: int = PREVIEW_LINK_TTL_S,
    key: str | None = None,
    env: dict[str, str] | None = None,
    now: int | None = None,
) -> tuple[str, int]:
    """What opens `artifact_id` on the preview origin, and when it stops.

    Minted for someone the control plane has just checked may see it. It names
    the artifact and nothing about them: it is in an address, and agent-made
    pages can read their own address.
    """
    signing_key = _require_key(key, env)
    expires = (int(time.time()) if now is None else now) + ttl_s
    payload = _encode({"v": 1, "art": artifact_id, "exp": expires})
    signature = _sign(_PREVIEW_LINK_DOMAIN + payload, signing_key)
    return f"{PREVIEW_LINK_PREFIX}{payload}.{signature}", expires


def verify_preview_link(
    link: str,
    *,
    key: str | None = None,
    env: dict[str, str] | None = None,
    now: int | None = None,
) -> str:
    """The artifact a preview link opens, or `AuthError`. Refuses everything else signed."""
    signing_key = _require_key(key, env)
    if not link or not link.startswith(PREVIEW_LINK_PREFIX):
        raise AuthError("not a preview link")
    claims = _open(
        link[len(PREVIEW_LINK_PREFIX) :], signing_key, now=now, domain=_PREVIEW_LINK_DOMAIN
    )
    artifact = claims.get("art")
    if not isinstance(artifact, str) or not artifact:
        raise AuthError("malformed preview link: it names no artifact")
    return artifact


#: A visitor's session with one embedded agent (FLOTTA-288): long enough for a
#: conversation's pauses, short enough that turning an embed off, rotating
#: its key or suspending its org ends every open session within this.
EMBED_SESSION_TTL_S = 15 * 60
#: An embed turn's id (`FleetStore.enqueue_embed_turn`), as a token names it.
_TURN = re.compile(r"et-[0-9a-f]{24}")
#: Greppable like a ticket, and distinct. Starts with `TOKEN_PREFIX`, so
#: `verify` names it rather than reading it as a malformed token.
EMBED_SESSION_PREFIX = "flotta_embed_"
#: Signed into every embed session and into nothing else, so a session never
#: verifies as a token or a ticket, nor either as a session.
_EMBED_SESSION_DOMAIN = "flotta-embed-session:"


@dataclass(frozen=True, slots=True)
class EmbedSession:
    """A verified embed session: which agent, conversation, visitor and site.

    It grants one thing, talking in that conversation through the embed
    service, and carries no scopes: nothing that reads a `Token` can be
    handed one by mistake.
    """

    box: str
    conversation: str
    visitor: str
    origin: str
    org: str
    client: str
    issued_at: int
    expires_at: int
    #: The embed key the session was opened with (FLOTTA-289): a turn is
    #: refused once it is revoked. `None` in a session minted before that.
    embed_key: str | None = None


def mint_embed_session(
    *,
    box_id: str,
    conversation_id: str,
    visitor_id: str,
    origin: str,
    org: str,
    client: str,
    ttl_s: int = EMBED_SESSION_TTL_S,
    key: str | None = None,
    env: dict[str, str] | None = None,
    now: int | None = None,
    embed_key: str | None = None,
) -> str:
    """A visitor's session, bound to one box, conversation, visitor and site.

    Signed as a chat ticket is, under its own domain. Never longer than
    `EMBED_SESSION_TTL_S`: revoking a session is waiting for it to end.
    """
    signing_key = _require_key(key, env)
    if not 0 < ttl_s <= EMBED_SESSION_TTL_S:
        raise AuthError(f"an embed session lasts 1 to {EMBED_SESSION_TTL_S} seconds")
    claims = {
        "box": box_id,
        "conversation": conversation_id,
        "visitor": visitor_id,
        "origin": origin,
        "org": org,
        "client": client,
    }
    for claim, value in claims.items():
        if not value or not value.strip():
            raise AuthError(f"an embed session names its {claim}")
    if embed_key is not None:
        if not embed_key.strip():
            raise AuthError("an embed session's key names a key")
        claims["embed_key"] = embed_key
    issued = int(time.time()) if now is None else now
    payload = _encode({"v": 1, **claims, "iat": issued, "exp": issued + ttl_s})
    return f"{EMBED_SESSION_PREFIX}{payload}.{_sign(_EMBED_SESSION_DOMAIN + payload, signing_key)}"


def verify_embed_session(
    session: str,
    *,
    key: str | None = None,
    env: dict[str, str] | None = None,
    now: int | None = None,
) -> EmbedSession:
    """An embed session's claims, or `AuthError`. Refuses every token and ticket."""
    signing_key = _require_key(key, env)
    if not session or not session.startswith(EMBED_SESSION_PREFIX):
        raise AuthError("not an embed session")
    claims = _open(
        session[len(EMBED_SESSION_PREFIX) :], signing_key, now=now, domain=_EMBED_SESSION_DOMAIN
    )
    found: dict[str, str] = {}
    for claim in ("box", "conversation", "visitor", "origin", "org", "client"):
        value = claims.get(claim)
        if not isinstance(value, str) or not value.strip():
            raise AuthError(f"malformed embed session: it names no {claim}")
        found[claim] = value
    embed_key = claims.get("embed_key")
    if embed_key is not None and (not isinstance(embed_key, str) or not embed_key.strip()):
        raise AuthError("malformed embed session: its key names nothing")
    return EmbedSession(
        **found,
        issued_at=int(claims.get("iat") or 0),
        expires_at=int(claims["exp"]),
        embed_key=embed_key,
    )


def _screen_claim(value: Any) -> str:
    """A ticket's screen grant: one of `SCREEN_GRANTS`, and `none` for anything else."""
    return value if isinstance(value, str) and value in SCREEN_GRANTS else SCREEN_NONE


def _encode(claims: dict[str, Any]) -> str:
    return _b64(json.dumps(claims, separators=(",", ":"), sort_keys=True).encode())


def verify(
    token: str,
    *,
    key: str | None = None,
    env: dict[str, str] | None = None,
    now: int | None = None,
) -> Token:
    """Check a token's signature and expiry; return its claims.

    Signature **before** expiry, and both before the payload is trusted for
    anything: an attacker who can edit the payload can also edit `exp`, so
    checking the clock first would be checking a number they chose.
    """
    signing_key = _require_key(key, env)
    if token and token.startswith(TICKET_PREFIX):
        raise AuthError(
            "a chat ticket opens one conversation through the door, from a browser; "
            "it is not a token"
        )
    if token and is_api_key(token):
        raise AuthError(
            "an API key starts an agent's runs through the fleet API; it is not a token"
        )
    if token and token.startswith(EMBED_SESSION_PREFIX):
        raise AuthError(
            "an embed session is one visitor's conversation with one embedded agent; "
            "it is not a token"
        )
    if token and token.startswith(PREVIEW_LINK_PREFIX):
        raise AuthError("a preview link opens one artifact; it is not a token")
    if not token or not token.startswith(TOKEN_PREFIX):
        raise AuthError("not a Flotta token")
    return _token_from(_open(token[len(TOKEN_PREFIX) :], signing_key, now=now))


def _open(body: str, signing_key: str, *, now: int | None, domain: str = "") -> dict[str, Any]:
    """The claims of a signed `<payload>.<signature>`, checked and unexpired.

    `domain` is what was signed ahead of the payload: nothing for a token,
    `_TICKET_DOMAIN` for a ticket, so neither verifies as the other.
    """
    payload, _, signature = body.partition(".")
    if not payload or not signature:
        raise AuthError("malformed token: expected <payload>.<signature>")

    # compare_digest, not `==`: a plain comparison leaks how many leading bytes
    # matched through timing, which is enough to forge a signature byte by byte.
    if not hmac.compare_digest(_sign(domain + payload, signing_key), signature):
        raise AuthError("bad signature: this token was not signed by the current key")

    try:
        claims: Any = json.loads(_unb64(payload))
    except Exception as exc:
        raise AuthError(f"malformed token payload: {exc}") from exc
    if not isinstance(claims, dict):
        raise AuthError("malformed token payload: not an object")

    expires = claims.get("exp")
    if not isinstance(expires, int):
        raise AuthError("malformed token: no expiry")
    current = int(time.time()) if now is None else now
    if current >= expires:
        raise AuthError("token expired")
    return claims


def _token_from(claims: dict[str, Any]) -> Token:
    raw_scopes = claims.get("scopes")
    if not isinstance(raw_scopes, list):
        raise AuthError("malformed token: no scopes")

    # A tenancy claim that is present but not a name is refused, not ignored.
    # Ignoring it would read the token as the default org's — failing *open*
    # into the one tenant every legacy token can already reach. Presence is the
    # key, not the value: an explicit `"org": null` is a claim that is not a
    # name, and reading it as absent would hand out exactly that default.
    tenancy: dict[str, str | None] = {}
    for claim in ("org", "client", "box"):
        if claim not in claims:
            tenancy[claim] = None
            continue
        value = claims[claim]
        if not isinstance(value, str) or not value.strip():
            raise AuthError(f"malformed token: {claim} is not a name")
        tenancy[claim] = value

    return Token(
        subject=str(claims.get("sub") or "unknown"),
        # Intersected with what this build knows: a token minted by a newer
        # Flotta naming a scope this one has never heard of must not be treated
        # as granting it.
        scopes=frozenset(str(s) for s in raw_scopes) & SCOPES,
        issued_at=int(claims.get("iat") or 0),
        expires_at=claims["exp"],
        org=tenancy["org"],
        client=tenancy["client"],
        box=tenancy["box"],
        turn=_turn_claim(claims),
    )


def _turn_claim(claims: dict[str, Any]) -> str | None:
    """A token's embed turn. One that is present and malformed is refused, as
    a tenancy claim is: read as absent, it would put the call on a run."""
    if "turn" not in claims:
        return None
    value = claims["turn"]
    if not isinstance(value, str) or not _TURN.fullmatch(value):
        raise AuthError("malformed token: turn is not an embed turn")
    return value
