"""`FlyBackend` — Fly Machines, the first substrate that can keep a disk.

Drives `flyctl` as a subprocess rather than the Machines HTTP API. That is a
deliberate M1 choice, not laziness:

- `flyctl` already handles auth, org resolution, retries and the several
  machine states the API exposes raw. Reimplementing that against the HTTP API
  is real work whose only payoff is removing a binary dependency.
- The M2 proof already drove `flyctl` and found its edges (the `still active`
  precondition, `suspend` needing a settle, `ssh console -C` mangling
  heredocs). Those lessons are encoded here rather than rediscovered.
- The seam that matters is `Backend`, not the transport. Swapping to the HTTP
  API later changes this file and nothing above it — which is the entire point
  of the protocol.

The cost is honest: `flyctl` must be on PATH, and its JSON shapes are not a
stable contract. Both are checked loudly rather than assumed.

## Listing machines over HTTP (FLOTTA-182)

**Reads moved; writes did not.** `_machines`, the one listing behind
`inspect`, `state`, `image_of`, `existing_endpoint` and every settle-and-wait
loop, asks the Machines API (`GET /v1/apps/{app}/machines`) whenever the
environment holds the token `flyctl` itself would use (`$FLY_API_TOKEN` or
`$FLY_ACCESS_TOKEN`), which on the control plane it always does. Measured on
2026-11-10: 177 ms against 681 ms for `flyctl machines list`, and no
subprocess, which cost 70-90 ms of CPU each on a control plane with half a
CPU. Every verb that changes a machine still goes through `flyctl`, where the
lessons above live.

The JSON is the same: `flyctl machines list --json` re-encodes the API's own
machine objects. Compared field by field on a live agent, the API returns
everything `flyctl` did, with the same values, plus `incomplete_config` and
an id per event, which nothing here reads.

Without a token in the environment (a laptop logged in with `fly auth
login`), and whenever a `runner` is injected (every test), listing stays on
`flyctl` exactly as before.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from flotta.backend import (
    BackendError,
    BoxHandle,
    BoxSpec,
    ExecResult,
    MachineInfo,
    NotSupported,
    SizeRefused,
)
from flotta.fly import IMAGE_ENV, FlyConfig

SCHEME = "fly"

#: States flyctl will act on. Anything else is a transition we must wait out —
#: acting during one earns `failed_precondition: machine still active`, which
#: the M2 benchmark hit repeatedly before it learned to settle.
STABLE_STATES = frozenset({"started", "stopped", "suspended"})

#: The most memory Fly lets one CPU of each kind address, in MB. A shared CPU
#: takes at most 2 GB, so 4 GB needs two of them (`shared-cpu-2x`); asking a
#: `shared-cpu-1x` for more is refused by Fly with the machine unchanged.
_MAX_MB_PER_CPU = {"shared": 2048, "performance": 8192}
#: And the least: a performance CPU comes with 2 GB of its own, so a
#: `performance-1x` cannot go down to 1 GB. Fly refuses it, so this does first.
_MIN_MB_PER_CPU = {"shared": 256, "performance": 2048}

DEFAULT_SETTLE_TIMEOUT_S = 90
DEFAULT_WAIT_TIMEOUT_S = 120

MACHINES_API_ROOT = "https://api.machines.dev"
#: The variables `flyctl` reads its token from, in the order it reads them.
TOKEN_ENVS = ("FLY_ACCESS_TOKEN", "FLY_API_TOKEN")
#: A listing is small, and a settle loop asks again in half a second.
MACHINES_API_TIMEOUT_S = 15.0


def authorization_for(token: str) -> str:
    """The `Authorization` header Fly expects for `token`, as `flyctl` builds it.

    An org or deploy token (`fly tokens create`) is a macaroon, sent under its
    own scheme, `FlyV1`; a personal access token is a bearer token.
    """
    token = token.strip()
    if token.startswith("FlyV1 "):
        return token
    if token.startswith(("fm1", "fm2")):
        return f"FlyV1 {token}"
    return f"Bearer {token}"


_CLIENT: Any = None
_CLIENT_LOCK = threading.Lock()


def _httpx_get(url: str, *, headers: dict[str, str], timeout: float) -> tuple[int, Any]:
    """One GET on a client kept for the process, so Fly's TLS is paid once."""
    global _CLIENT
    with _CLIENT_LOCK:
        if _CLIENT is None:
            import httpx

            _CLIENT = httpx.Client()
        client = _CLIENT
    response = client.get(url, headers=headers, timeout=timeout)
    try:
        return response.status_code, response.json()
    except ValueError:
        return response.status_code, None


class MachinesApi:
    """The one read this backend makes over HTTP: an app's machines."""

    def __init__(
        self,
        token: str,
        *,
        get: Callable[..., tuple[int, Any]] = _httpx_get,
        root: str = MACHINES_API_ROOT,
    ) -> None:
        self._authorization = authorization_for(token)
        self._get = get
        self._root = root.rstrip("/")

    def __repr__(self) -> str:
        return f"MachinesApi(root={self._root!r})"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> MachinesApi | None:
        """An API client if the environment holds a Fly token, else None."""
        env = os.environ if env is None else env
        for name in TOKEN_ENVS:
            token = (env.get(name) or "").strip()
            if token:
                return cls(token)
        return None

    def machines(self, app: str) -> list[dict]:
        """The app's machines, or `BackendError` saying why they could not be listed.

        The error names what Fly said and never what was sent: the token is
        in a header, and no header is ever quoted.
        """
        url = f"{self._root}/v1/apps/{quote(app, safe='')}/machines"
        try:
            status, body = self._get(
                url,
                headers={"Authorization": self._authorization},
                timeout=MACHINES_API_TIMEOUT_S,
            )
        except Exception as exc:  # noqa: BLE001 - any transport failure is "could not ask"
            raise BackendError(
                f"could not list machines for {app}: could not reach Fly ({type(exc).__name__})"
            ) from None
        if status != 200:
            said = body.get("error") if isinstance(body, dict) else None
            reason = f": {str(said)[:200]}" if said else ""
            raise BackendError(f"could not list machines for {app}: Fly answered {status}{reason}")
        if not isinstance(body, list):
            raise _ShapeChanged(
                "Fly's machine listing was not a list; its shape may have changed: "
                f"{json.dumps(body)[:120] if body is not None else 'not JSON'}"
            )
        return body


class _ShapeChanged(BackendError):
    """A listing that answered, in a shape this backend cannot read.

    Raised even by a lenient listing, as `flyctl` output that is not JSON
    always was: an answer we cannot parse is not "no machines".
    """


#: `FlyBackend(machines_api=...)` left out: build one from the environment,
#: unless a `runner` is injected (a test), which keeps listing on it.
_FROM_ENV: Any = object()


def endpoint_for(app: str, machine_id: str) -> str:
    """Encode a Fly machine as a stored endpoint."""
    return f"{SCHEME}://{app}/{machine_id}"


def parse_endpoint(endpoint: str) -> tuple[str, str]:
    """(app, machine_id) from a `fly://app/machine` endpoint."""
    if not endpoint.startswith(f"{SCHEME}://"):
        raise BackendError(f"not a fly endpoint: {endpoint!r}")
    rest = endpoint[len(SCHEME) + 3 :]
    app, _, machine_id = rest.partition("/")
    if not app or not machine_id:
        raise BackendError(f"malformed fly endpoint: {endpoint!r}")
    return app, machine_id


#: `status` on the events in `machines list`, which Fly keeps a few of.
_DOWN_EVENT_STATUSES = frozenset({"stopped", "suspended", "destroyed"})
_UP_EVENT_STATUSES = frozenset({"started"})


def cpus_for(memory_mb: int, cpu_kind: str | None = "shared") -> int:
    """How many CPUs of `cpu_kind` a Fly machine needs to hold `memory_mb`.

    The fewest that can: memory is what an agent is sized by (FLOTTA-157), and
    CPUs are billed, so a 2 GB agent stays on one shared CPU. An unknown kind
    is read as shared, the stricter of the two, so the answer is never one
    Fly refuses.
    """
    per_cpu = _MAX_MB_PER_CPU.get(cpu_kind or "shared", _MAX_MB_PER_CPU["shared"])
    return max(1, -(-memory_mb // per_cpu))


def _kind_of(vm_size: str) -> str:
    """The CPU kind a Fly preset names: `performance-2x` is performance."""
    return "performance" if vm_size.startswith("performance") else "shared"


def _preset_cpus(vm_size: str) -> int:
    """The CPUs a Fly preset names: `shared-cpu-2x` is 2, anything unreadable 1."""
    count = vm_size.rpartition("-")[2].removesuffix("x")
    return int(count) if count.isdigit() and int(count) > 0 else 1


def guest_cpus(memory_mb: int, cpu_kind: str | None, vm_size: str) -> int:
    """The CPUs a machine of `cpu_kind` on preset `vm_size` gets for `memory_mb`.

    The more of what the fleet's preset gives and what the memory needs: a
    `shared-cpu-2x` fleet keeps the two CPUs its operator chose at 1 or 2 GB,
    and a `shared-cpu-1x` one gains a second only for 4 GB — and gives it back
    on the way down. The same rule for `create` and `resize`, so an agent's
    CPUs never depend on which of them sized it last.

    `SizeRefused` when that many CPUs cannot hold so little memory.
    """
    kind = cpu_kind or _kind_of(vm_size)
    cpus = max(_preset_cpus(vm_size), cpus_for(memory_mb, kind))
    least = _MIN_MB_PER_CPU.get(kind, _MIN_MB_PER_CPU["shared"]) * cpus
    if memory_mb < least:
        raise SizeRefused(
            f"a Fly {kind} machine with {cpus} CPU(s) needs at least {least} MB; "
            f"{memory_mb} MB is too little"
        )
    return cpus


def _last_event_at(machine: dict, statuses: frozenset[str]) -> str | None:
    """When Fly last says this happened, or None. Defensive like the rest of `inspect`."""
    stamps = [
        event["timestamp"]
        for event in machine.get("events") or []
        if isinstance(event, dict)
        and event.get("status") in statuses
        and isinstance(event.get("timestamp"), int | float)
    ]
    if not stamps:
        return None
    return datetime.fromtimestamp(max(stamps) / 1000, UTC).isoformat()


class FlyBackend:
    """Fly Machines. Implements every verb, including `suspend`."""

    scheme = SCHEME

    def __init__(
        self,
        config: FlyConfig | None = None,
        *,
        runner: object | None = None,
        machines_api: MachinesApi | None = _FROM_ENV,
    ) -> None:
        self.config = config or FlyConfig.from_env()
        # Injected in tests so the whole suite stays hermetic and $0 — the same
        # discipline the Modal path has used since M3.
        self._run = runner or _run_flyctl
        # A test that fakes `flyctl` lists through its fake, never over HTTP.
        if machines_api is _FROM_ENV:
            machines_api = None if runner is not None else MachinesApi.from_env()
        self._api = machines_api

    # -- lifecycle ---------------------------------------------------------

    def create(self, spec: BoxSpec) -> BoxHandle:
        """Provision app + volume + machine. May return before it is running.

        Idempotent over an existing machine: if the app already has one, that
        one is adopted rather than a second being created. M1 is a
        one-box-per-app fleet (see `destroy`), so a second machine here would
        be a mistake, not a feature.

        Returns a handle rather than a *running* box on purpose. On Fly the
        machine starts almost immediately; on a Firecracker pool `create` means
        "a microVM is booting on a server I rent", which can take a while.
        Callers that need it running must say so — `provision.create_box` does
        exactly that, and writes `running` only once the substrate agrees.

        **Does not build the image.** Building is a fleet operation — you build
        once and create many boxes from the result — so `spec.image` names an
        existing image and `just fly-build` owns producing one. When it is
        None, the app's current release image is used, which is what makes
        `create` work straight after a deploy.
        """
        app = self.config.app_for(spec.name)
        region = spec.region or self.config.resolved_region()

        # Adopt first: a machine that already exists is the box.
        existing = self._machines(app) if self._app_exists(app) else []
        if existing:
            machine_id = existing[0]["id"]
            guest = (existing[0].get("config") or {}).get("guest") or {}
            memory = guest.get("memory_mb")
            return BoxHandle(
                id=machine_id,
                endpoint=endpoint_for(app, machine_id),
                adopted=True,
                # What it already has, not what the spec asked for: adopting
                # changes nothing about the machine, so a size that differs is
                # for a resize to apply.
                memory_mb=memory if isinstance(memory, int) else None,
            )

        # THEN decide whether a boot is even possible, BEFORE creating anything
        # billable. An earlier version created the app and a 1GB volume and only
        # then discovered it had no image to run, leaving an orphan app with a
        # volume quietly costing $0.15/month — found in the Fly dashboard, not
        # by any test. Provisioning is not atomic and cannot be made so across
        # three API calls, so the order has to put the cheap refusal first.
        # `$FLOTTA_FLY_IMAGE` before the app's own release history, because
        # with one app per agent the app is new and *has* no history — and the
        # only thing that would give it one is a deploy, which would also make
        # the machine this is trying to create.
        image = (
            spec.image
            or self.config.image
            or (self.current_image(app) if self._app_exists(app) else None)
        )
        if not image:
            raise BackendError(
                f"no image to boot a box from: app {app!r} has no completed release, "
                f"${IMAGE_ENV} is not set, and BoxSpec.image was not given. Build one "
                f"with `just fly-up`, then point ${IMAGE_ENV} at it. Nothing was created."
            )

        if not self._app_exists(app):
            self._flyctl("apps", "create", app, "--org", self.config.org, app=None)
        # Secrets BEFORE the machine, and this ordering is the whole reason
        # they travel in the spec. A Fly machine takes the app's secrets when
        # it is *created*; setting them afterwards means a box that boots once
        # without its identity, and `create_box` would report a running box
        # that cannot authenticate to anything.
        #
        # No `--stage`. Without machines there is nothing to deploy, so the
        # command returns rather than waiting — the deadlock that made
        # `door-secrets` need `--stage` needs an existing machine to happen.
        #
        # Piped, never argv: a secret in argv is a secret in `ps`.
        #
        # Note the adopt branch above returns before reaching this. Re-issuing
        # an identity onto a machine that already exists is rotation, not
        # creation, and it needs `--stage` and a restart — `just box-identity`.
        if spec.secrets:
            self._flyctl(
                "secrets",
                "import",
                app=app,
                stdin="".join(f"{k}={v}\n" for k, v in spec.secrets.items()),
            )

        if not self._volume_exists(app, self.config.volume_name):
            self._flyctl(
                "volumes",
                "create",
                self.config.volume_name,
                "--size",
                # Spec first, then the fleet's configured size — the same
                # precedence as `region` and `image` above. Before this the
                # spec's default won unconditionally and the config was read by
                # nothing but the `fly-whoami` banner.
                str(spec.volume_gb or self.config.volume_gb),
                "--region",
                region,
                "-y",
                app=app,
            )

        # The spec's size, else the fleet's (`$FLOTTA_FLY_VM_MEMORY_MB`, else
        # `DEFAULT_MEMORY_MB`): the same precedence as the volume's.
        memory = spec.memory_mb or self.config.vm_memory_mb
        args = [
            "machine",
            "run",
            image,
            "--name",
            spec.name,
            "--region",
            region,
            # Tag it the way `fly deploy` tags its own machines. Without this,
            # `machine run` produces a box that Fly Launch does not recognise
            # as belonging to the app, so a later `fly deploy` decides the app
            # "doesn't have any Fly Launch machines" and creates a SECOND one —
            # with a second volume, since Fly volume names are a *group*, not a
            # unique key. Observed live: two machines, two 1GB volumes, and the
            # memory on the one `fly deploy` was no longer managing.
            "--metadata",
            "fly_platform_version=v2",
            "--volume",
            f"{self.config.volume_name}:{spec.mount_path}",
            "--vm-size",
            self.config.vm_size,
            "--vm-memory",
            str(memory),
        ]
        # Only when it differs from the preset's: `guest_cpus` is never fewer,
        # so a `shared-cpu-2x` fleet keeps the two CPUs its operator chose.
        cpus = guest_cpus(memory, None, self.config.vm_size)
        if cpus != _preset_cpus(self.config.vm_size):
            args += ["--vm-cpus", str(cpus)]
        for key, value in {"HERMES_HOME": self.config.hermes_home, **spec.env}.items():
            args += ["--env", f"{key}={value}"]

        self._flyctl(*args, app=app)

        machines = self._machines(app)
        if not machines:
            raise BackendError(f"`machine run` reported success but app {app!r} has no machine")
        machine_id = machines[0]["id"]
        return BoxHandle(id=machine_id, endpoint=endpoint_for(app, machine_id), memory_mb=memory)

    def apply_secrets(self, box_id: str, secrets: dict[str, str]) -> None:
        """Rotation: secrets onto a machine that already exists.

        No `--stage`, deliberately, and the opposite reasoning to
        `door-secrets`. Staging writes the values and leaves them undeployed;
        a machine takes secrets at create or update time, so a staged write
        onto an existing machine changes nothing until something else updates
        it. Without the flag, flyctl performs that update itself — which is
        what `just box-identity` has always done, and what makes a rotation
        take effect rather than merely being recorded.

        The cost is a restart. That is inherent, not incidental: the entrypoint
        reads its environment once, at boot.
        """
        if not secrets:
            return
        app, _ = self._addr(box_id)
        self._flyctl(
            "secrets",
            "import",
            app=app,
            stdin="".join(f"{k}={v}\n" for k, v in secrets.items()),
        )

    def remove_secrets(self, box_id: str, names: list[str]) -> None:
        """`flyctl secrets unset`: deployed, like `apply_secrets`, for the same reason."""
        if not names:
            return
        app, _ = self._addr(box_id)
        self._flyctl("secrets", "unset", *names, app=app)

    def apply_env(self, box_id: str, env: dict[str, str]) -> None:
        """`flyctl machine update --env`, which keeps everything it does not name.

        The same verb `reimage` uses, for the same reasons: the volume, the
        image and every other key survive, and `--skip-start` keeps an asleep
        agent asleep rather than billing it awake.
        """
        if not env:
            return
        app, machine_id = self._addr(box_id)
        args = ["machine", "update", machine_id, "--yes"]
        for key, value in env.items():
            args += ["--env", f"{key}={value}"]
        if self._state(app, machine_id) != "started":
            args.append("--skip-start")
        self._flyctl(*args, app=app)

    def reimage(self, box_id: str, image: str) -> None:
        """`flyctl machine update --image`, which keeps the volume mount.

        Update rather than destroy-and-create: the machine's configuration is
        preserved except for what is named, so the volume, its mount path, the
        VM size and the environment all survive. That is the whole point — the
        volume is the agent.

        **Leaves the box running or not, as it found it.** `machine update`
        recreates the machine and *starts it by default* — flyctl's own
        `--skip-start` is documented as "Updates machine without starting it",
        which is only a flag worth having because of what happens without it.

        That default is a money bug on this fleet, not a nicety: most agents are
        asleep most of the time (the cost argument working), so upgrading one
        would silently wake it while its row still said `stopped`. The reconcile
        loop corrects a row claiming `running` about a machine that is not — it
        does not look for the reverse — so the machine would bill until somebody
        noticed.

        Deciding here rather than taking a flag from the caller, because
        "re-image without changing whether it is running" is the portable
        promise: a Firecracker pool swapping a rootfs under a stopped VM should
        not boot it either.

        `--yes` because flyctl asks for confirmation otherwise and CI, the
        control plane and a background thread have no one to ask.
        `--skip-health-checks` is deliberately *not* passed: a box that will not
        come up on the new image should fail the upgrade loudly rather than be
        left broken and reported as done.
        """
        app, machine_id = self._addr(box_id)
        args = ["machine", "update", machine_id, "--image", image, "--yes"]
        if self._state(app, machine_id) != "started":
            args.append("--skip-start")
        self._flyctl(*args, app=app)

    def check_resize(self, box_id: str, memory_mb: int) -> None:
        """`SizeRefused` if this machine cannot have `memory_mb`; one listing."""
        app, machine_id = self._addr(box_id)
        guest_cpus(memory_mb, self._guest(app, machine_id)[1], self.config.vm_size)

    def resize(
        self,
        box_id: str,
        memory_mb: int,
        *,
        env: dict[str, str] | None = None,
        at_least: bool = False,
    ) -> int | None:
        """`flyctl machine update --vm-memory --vm-cpus`, which keeps the volume.

        The CPUs are `guest_cpus`, of the kind the machine already has: memory
        is the size an agent is given, and a shared machine asked for 4 GB
        needs a second CPU or Fly refuses it. Both flags every time, so a
        machine going back down from 4 GB gives up the CPU it no longer needs
        — and never below what the fleet's preset gives, which `create` keeps
        too. A size the machine cannot have is refused before `flyctl` runs.

        `--skip-start` when the machine is not `started`, for `reimage`'s
        reason: an asleep agent stays asleep and unbilled. `--yes` because
        nobody is there to confirm.

        `env` rides the same `machine update` as `--env`, which keeps every
        key it does not name (`apply_env`): one restart, not two.

        `at_least` reads the machine's own `guest.memory_mb` from the same
        listing and leaves a bigger machine its memory and CPUs. With nothing
        to resize and no `env`, nothing is run.
        """
        app, machine_id = self._addr(box_id)
        state, kind, has = self._guest_of(app, machine_id)
        if at_least and has is not None and has >= memory_mb:
            if env:
                self.apply_env(box_id, env)
            return has
        cpus = guest_cpus(memory_mb, kind, self.config.vm_size)
        args = [
            "machine",
            "update",
            machine_id,
            "--vm-memory",
            str(memory_mb),
            "--vm-cpus",
            str(cpus),
            "--yes",
        ]
        for key, value in (env or {}).items():
            args += ["--env", f"{key}={value}"]
        if state != "started":
            args.append("--skip-start")
        self._flyctl(*args, app=app)
        return memory_mb

    def _guest(self, app: str, machine_id: str) -> tuple[str, str | None]:
        """The machine's state and CPU kind, from one lenient listing."""
        state, kind, _ = self._guest_of(app, machine_id)
        return state, kind

    def _guest_of(self, app: str, machine_id: str) -> tuple[str, str | None, int | None]:
        """`_guest`, and the memory the machine has (None when it does not say)."""
        machine = next((m for m in self._machines(app) if m.get("id") == machine_id), None)
        guest = ((machine or {}).get("config") or {}).get("guest") or {}
        kind = guest.get("cpu_kind")
        memory = guest.get("memory_mb")
        return (
            (machine or {}).get("state") or "gone",
            kind if isinstance(kind, str) else None,
            memory if isinstance(memory, int) and not isinstance(memory, bool) else None,
        )

    def snapshot_volume(self, box_id: str) -> str:
        """Snapshot the box's volume now; the snapshot's id (FLOTTA-319).

        Taken before an upgrade changes anything, so memory can be put back if
        a new Hermes changes the agent's data in a way the old one cannot read.
        Fly keeps a volume's snapshots for its retention period (5 days by
        default); restoring is `flyctl volumes create --snapshot-id`, by hand.
        """
        import json as _json

        app, _ = self._addr(box_id)
        info = self.inspect(box_id)
        if not info.volume_id:
            raise BackendError(f"{box_id} has no volume to snapshot")
        done = self._flyctl("volumes", "snapshots", "create", info.volume_id, "--json", app=app)
        out = (getattr(done, "stdout", "") or "").strip()
        try:
            found = _json.loads(out) if out else {}
        except ValueError:
            found = {}
        if isinstance(found, dict):
            snapshot = found.get("id") or found.get("ID") or (found.get("snapshot") or {}).get("id")
            if snapshot:
                return str(snapshot)
        # Fly took it and printed no id: the volume and the moment find it.
        return f"{info.volume_id}@{datetime.now(UTC).isoformat(timespec='seconds')}"

    def image_of(self, box_id: str) -> str | None:
        """What image this machine is actually running, or None.

        Best-effort and read-only. Distinct from `current_image`, which reads
        the *app's release history* — with one app per agent that answers "what
        was last deployed here", not "what is this machine running", and after
        a `machine update` those two disagree.

        **`config.image` first**, because it is the only field that carries the
        *fully-qualified* reference — `registry.fly.io/joaoh82-flotta-eng-a:tag`
        — which is the form `$FLOTTA_FLY_IMAGE` and `--image` are written in.
        `image_ref.repository` is the bare name, and an earlier version of this
        preferred it: the comparison in `upgrade_box` then never matched, so
        every "already on this image" upgrade ran `machine update` anyway and
        restarted the agent. That is precisely the uptime the short-circuit
        exists to protect, lost to a string that looked close enough.

        The `image_ref` path is the fallback and now composes the whole thing,
        registry included. Parsed defensively across shapes for the same reason
        `current_image` reads `ImageRef` or `imageRef`: one external tool's
        JSON, where a moved key should cost a blank rather than an exception on
        the upgrade path.
        """
        app, machine_id = self._addr(box_id)
        for machine in self._machines(app):
            if machine.get("id") == machine_id:
                return self._image_from(machine)
        return None

    @staticmethod
    def _image_from(machine: dict) -> str | None:
        """The parsing half of `image_of`, shared with `inspect`.

        Extracted rather than duplicated because the preference order is the
        bug: a second copy that reached for `image_ref.repository` first would
        make one caller compare bare names and the other fully-qualified ones,
        which is the exact mismatch that made every upgrade restart the agent.
        """
        config = machine.get("config") or {}
        direct = config.get("image") or machine.get("image")
        if direct:
            return str(direct)
        ref = machine.get("image_ref") or {}
        if not isinstance(ref, dict) or not ref.get("repository"):
            return None
        name = "/".join(p for p in (ref.get("registry"), ref.get("repository")) if p)
        if ref.get("tag"):
            return f"{name}:{ref['tag']}"
        if ref.get("digest"):
            return f"{name}@{ref['digest']}"
        return name

    def inspect(self, box_id: str) -> MachineInfo:
        """One `machines list`, parsed into the protocol's shape.

        Defensive to the same degree as `image_of`, and for the same reason:
        this is `flyctl`'s JSON, not ours. A key that moves should blank one
        line of a panel, never raise — the caller is a person who clicked
        "Info", and half an answer beats a traceback.

        A machine that is not there answers `state="gone"` rather than raising,
        which is the honest reading of "the row names a machine and the
        substrate has never heard of it" — and exactly what the app should be
        able to display.

        **A listing that fails is not a machine that is gone**, and this is the
        one place the distinction is worth a raise. `gone` renders as "nothing
        is running, and nothing is billing"; saying that because `flyctl` is
        logged out would invite someone to destroy and recreate a live agent.
        So `inspect` lists strictly and lets the failure surface as
        `unavailable` — "we could not ask" — which is a different sentence.
        """
        app, machine_id = self._addr(box_id)
        # Strict: `gone` must mean "the listing worked and this id was not in
        # it", never "the listing failed". See `_machines`.
        for machine in self._machines(app, strict=True):
            if machine.get("id") != machine_id:
                continue
            config = machine.get("config") or {}
            guest = config.get("guest") or {}
            mounts = config.get("mounts") or []
            mount = mounts[0] if mounts and isinstance(mounts[0], dict) else {}
            env = config.get("env") or {}
            raw_workdir = env.get("FLOTTA_WORKDIR") if isinstance(env, dict) else None
            workdir = (
                raw_workdir.strip()
                if isinstance(raw_workdir, str) and raw_workdir.strip()
                else None
            )
            return MachineInfo(
                state=str(machine.get("state") or "unknown"),
                machine_id=machine_id,
                app=app,
                # The same preference `image_of` documents: `config.image` is
                # the only fully-qualified form.
                image=self._image_from(machine),
                hermes_ref=_hermes_ref(machine),
                region=machine.get("region"),
                cpu_kind=guest.get("cpu_kind"),
                cpus=guest.get("cpus"),
                memory_mb=guest.get("memory_mb"),
                volume_id=mount.get("volume"),
                volume_gb=mount.get("size_gb"),
                volume_path=mount.get("path"),
                last_down_at=_last_event_at(machine, _DOWN_EVENT_STATUSES),
                last_up_at=_last_event_at(machine, _UP_EVENT_STATUSES),
                private_ip=machine.get("private_ip"),
                created_at=machine.get("created_at"),
                updated_at=machine.get("updated_at"),
                host_status=machine.get("host_status"),
                workdir=workdir,
                control_url=_env_str(env, "FLOTTA_CONTROL_URL"),
                env_box_id=_env_str(env, "FLOTTA_BOX_ID"),
                git_author_name=_env_str(env, "FLOTTA_GIT_AUTHOR_NAME"),
                git_author_email=_env_str(env, "FLOTTA_GIT_AUTHOR_EMAIL"),
            )
        return MachineInfo(state="gone", machine_id=machine_id, app=app)

    def existing_endpoint(self, box_name: str | None = None) -> str | None:
        """The endpoint `create` would adopt for this name, without creating it.

        Lets `provision.create_box` notice that a machine is already spoken for
        before it mints a second row against it. Read-only by construction — it
        lists machines and nothing else.

        **Takes the name** because with per-box apps the answer depends on it:
        asking about the fleet's one app would have reported `eng-a`'s machine
        as occupying the place `eng-b` was about to be created, and refused
        every agent after the first.
        """
        app = self.config.app_for(box_name) if box_name else self.config.app
        machines = self._machines(app)
        if not machines:
            return None
        return endpoint_for(app, machines[0]["id"])

    def leftover(self, box_name: str) -> bool:
        """Whether anything of this box is still on Fly (FLOTTA-30). Never guesses.

        The question that decides whether a name may be given to a new agent:
        `create` adopts whatever it finds under the name, so a machine or a
        volume left behind would become the next agent's, memory included.

        With one app per agent the app is the box, and its existing at all is
        the answer: a volume without a machine still bills and still holds the
        agent's memory. Without a prefix the fleet shares one app, which always
        exists, so its machines are the answer there.

        **Raises `BackendError` when Fly can't be asked**, unlike `_app_exists`
        and the lenient listing, which read a failed `flyctl` as "nothing here".
        Here that reading would free a name whose machine is still billing.
        """
        app = self.config.app_for(box_name)
        if not self._app_listed(app):
            # No app, nothing of it: a shared app is gone once a destroy took
            # it, or before the first create ever made it.
            return False
        if app == self.config.app:
            return bool(self._machines(app, strict=True))
        return True

    def _app_listed(self, app: str) -> bool:
        """Whether Fly lists `app`. Strict, unlike `_app_exists`: a `flyctl`
        that could not answer raises `BackendError` instead of saying no."""
        result = self._flyctl("apps", "list", "--json", app=None, check=False)
        if result.returncode != 0:
            why = _reason(result.stderr) or f"flyctl exited {result.returncode}"
            raise BackendError(f"could not list Fly apps: {why}")
        try:
            apps = json.loads(result.stdout or "[]")
        except json.JSONDecodeError as exc:
            raise BackendError(
                f"flyctl apps list did not return JSON: {(result.stdout or '')[:120]!r}"
            ) from exc
        if not isinstance(apps, list):
            raise BackendError("flyctl apps list did not return a list")
        return any(isinstance(a, dict) and a.get("Name") == app for a in apps)

    def remove_leftover(self, box_name: str) -> None:
        """Destroy whatever is left of this box on Fly, by name (FLOTTA-30).

        For a provision that failed before its row learned an endpoint, which
        is the usual case: `destroy` needs one, and there is none to give it.
        With one app per agent the app is the box, so it goes, volume and all.
        A shared app is the whole fleet's and is never destroyed for one
        agent: that refuses, and someone removes the machine by hand.
        """
        app = self.config.app_for(box_name)
        if not self.leftover(box_name):
            return
        if app == self.config.app:
            raise BackendError(
                f"{app} is the fleet's shared app; remove this agent's machine from it by hand"
            )
        self._flyctl("apps", "destroy", app, "-y", app=None)

    def current_image(self, app: str) -> str | None:
        """The image this app last released, if any.

        Read from `flyctl releases`, not `flyctl image show`. The latter
        derives the image *from a running machine* and returns bare `null` once
        there are none — which is exactly the moment `create` needs it, since
        that is when there is a box to create. An image belongs to the app's
        release history, not to any particular machine.
        """
        result = self._flyctl("releases", "--json", app=app, check=False)
        if result.returncode != 0:
            return None
        try:
            releases = json.loads(result.stdout or "[]")
        except json.JSONDecodeError:
            return None
        if not isinstance(releases, list):
            return None
        # Newest first, and skip anything that never completed — booting a box
        # from a half-finished release is a worse failure than refusing.
        for release in releases:
            if not isinstance(release, dict):
                continue
            # Explicitly complete, not merely "not obviously incomplete". The
            # earlier `if status and status != "complete"` let a release with a
            # blank Status through, which is exactly the half-written one you
            # do not want to boot a box from.
            status = str(release.get("Status") or release.get("status") or "").lower()
            if status != "complete":
                continue
            ref = release.get("ImageRef") or release.get("imageRef")
            if ref:
                return str(ref)
        return None

    def release_images(self, app: str) -> list[str]:
        """Every complete release's image, newest first (FLOTTA-320).

        The same rule as `current_image`: only a release marked complete. An
        update looks for the image built at one commit and one Hermes among
        them, which is not always the newest.
        """
        result = self._flyctl("releases", "--json", app=app, check=False)
        if result.returncode != 0:
            return []
        try:
            releases = json.loads(result.stdout or "[]")
        except json.JSONDecodeError:
            return []
        found: list[str] = []
        for release in releases if isinstance(releases, list) else []:
            if not isinstance(release, dict):
                continue
            status = str(release.get("Status") or release.get("status") or "").lower()
            ref = release.get("ImageRef") or release.get("imageRef")
            if status == "complete" and ref and str(ref) not in found:
                found.append(str(ref))
        return found

    def start(self, box_id: str) -> None:
        app, mid = self._addr(box_id)
        self._settle(app, mid)
        if self._state(app, mid) == "started":
            return
        self._flyctl("machines", "start", mid, app=app)
        self._wait_for(app, mid, "started")

    def suspend(self, box_id: str) -> None:
        """Snapshot memory and release CPU.

        Fly refuses this on some machine configurations. That refusal is a real
        error, not a reason to quietly cold-stop: the caller asked to keep the
        working state, and `pause()` only downgrades on `NotSupported`.
        """
        app, mid = self._addr(box_id)
        self._settle(app, mid)
        if self._state(app, mid) == "suspended":
            return
        self._flyctl("machines", "suspend", mid, app=app)
        self._wait_for(app, mid, "suspended")

    def stop(self, box_id: str) -> None:
        app, mid = self._addr(box_id)
        self._settle(app, mid)
        if self._state(app, mid) == "stopped":
            return
        self._flyctl("machines", "stop", mid, app=app)
        self._wait_for(app, mid, "stopped")

    def destroy(self, box_id: str) -> None:
        """Destroy the app, its machine and its volume. Idempotent.

        Destroying the *app* rather than just the machine, because a machine
        without its volume is a box that has forgotten everything while still
        costing $0.15/GB/month — the worst of both. Destroy means destroy.

        **This is fleet-wide within the app.** M1 is deliberately one box per
        app — `create` adopts `machines[0]` rather than adding a second — so
        app and box are the same thing here. A multi-box app would need this to
        destroy the machine and detach its volume instead, and `create` would
        need to stop adopting. Both change together or not at all.
        """
        app, mid = self._addr(box_id)
        if not self._app_exists(app):
            return
        self._flyctl("apps", "destroy", app, "-y", app=None)

    # -- observation -------------------------------------------------------

    def state(self, box_id: str) -> str:
        """The machine's state, or `gone` when a listing that worked lacks it.

        **A listing that failed raises `BackendError`; it never says `gone`**
        (FLOTTA-179). The reconcile sweep reads `gone` as "destroyed outside
        Flotta" and writes `torn_down`, which is terminal: a lenient listing
        here once turned one failed `flyctl machines list` into a live staging
        agent nobody could reach, whose schedules then stopped firing. Both
        callers already treat `BackendError` as "the substrate could not
        answer" (`_correct_running`, `_observed_state`). The lifecycle helpers
        below keep the lenient `_state`: they act, and a guard after them fails
        safely.
        """
        app, mid = self._addr(box_id)
        return self._state(app, mid, strict=True)

    def endpoint(self, box_id: str) -> str:
        app, mid = self._addr(box_id)
        return endpoint_for(app, mid)

    def exec(self, box_id: str, command: str, *, timeout_s: int = 300) -> ExecResult:
        """Run a shell command on the box, through the Machines API.

        **Not ssh.** `flyctl ssh console` needs a WireGuard tunnel and an org
        SSH certificate, which it sets up per invocation. That is slow from a
        laptop and does not work at all from the deployed control plane: the
        first caller to try it — FLOTTA-58's instruction write — spent 90
        seconds on Railway and came back 500. `machine exec` is an HTTP call to
        the same API every other verb here uses, and the same probe returns in
        under half a second.

        **The process exit status is not the command's.** `flyctl machine exec`
        exits `0` after running a command that failed, and prints `Exit code: 3`
        on stdout instead. Reading `returncode` would call every failure a
        success — the fail-open shape that has been written into this codebase
        three times now. So this asks for `--json` and reads `exit_code` out of
        it, and a reply that cannot be parsed is reported as a failure rather
        than assumed to be fine.

        Two properties inherited from the old ssh path, still true:

        - `-C` does not run a shell, so the command is wrapped in `/bin/sh -c`
          and callers get the semantics the signature promises.
        - Anything substantial should still be **base64-transported** by the
          caller rather than embedded literally: this is a JSON round trip
          through a shell, and a person's prose is full of both.
        """
        app, machine_id = self._addr(box_id)
        self.start(box_id)
        result = self._flyctl(
            "machine",
            "exec",
            machine_id,
            "--json",
            f"/bin/sh -c {shlex.quote(command)}",
            app=app,
            timeout=timeout_s,
            check=False,
        )
        if result.returncode != 0:
            # flyctl itself failed — no machine, no credentials, a timeout.
            # Distinct from the command failing, and reported as a refusal
            # rather than as an exit status the command never produced.
            raise BackendError(
                f"machine exec failed on {app}: {_reason(result.stderr) or 'no detail'}"
            )
        try:
            answer = json.loads(result.stdout or "")
        except (json.JSONDecodeError, TypeError) as exc:
            raise BackendError(
                f"machine exec on {app} answered something that is not JSON: "
                f"{(result.stdout or '')[:200]!r}"
            ) from exc
        # **An absent `exit_code` is zero, not a failure.** flyctl omits every
        # empty field: a command that succeeds silently answers `{}`, and one
        # that writes a file answers `{}` too because the write produces no
        # stdout. The first version defaulted to 1 on the reasoning that
        # "absent is not zero", which is the right instinct against the wrong
        # API — it turned every successful write into a refusal, measured live
        # against `eng-r` (the file was on the volume; the caller was told it
        # had failed). A failure does carry the field: `exit 3` answers
        # `{"exit_code": 3}`.
        #
        # This is not the fail-open shape it resembles. flyctl exiting non-zero
        # and a body that will not parse are both refusals above, so reaching
        # here means flyctl ran the command and reported on it.
        return ExecResult(
            exit_code=int(answer.get("exit_code", 0)),
            stdout=str(answer.get("stdout") or ""),
            stderr=str(answer.get("stderr") or ""),
        )

    # -- internals ---------------------------------------------------------

    def _addr(self, box_id: str) -> tuple[str, str]:
        """Accept either a stored endpoint or a bare machine id."""
        if box_id.startswith(f"{SCHEME}://"):
            return parse_endpoint(box_id)
        return self.config.app, box_id

    def _flyctl(
        self,
        *args: str,
        app: str | None,
        timeout: int = 300,
        check: bool = True,
        stdin: str | None = None,
    ) -> subprocess.CompletedProcess:
        cmd = ["flyctl", *args]
        if app:
            cmd += ["--app", app]
        return self._run(cmd, timeout=timeout, check=check, stdin=stdin)  # type: ignore[operator]

    def _machines(self, app: str, *, strict: bool = False) -> list[dict]:
        """The app's machines. Empty when the listing fails, unless `strict`.

        The lenient default is deliberate and load-bearing for the callers that
        ask "is there a machine here" as part of doing something — they treat a
        failed listing as "assume not" and go on to a guard that fails safely.

        `strict` exists because **an empty list and a failed listing mean
        opposite things to a reader**. `inspect` reports "the machine is not
        there, nothing is billing", and a logged-out `flyctl` would turn that
        into a confident lie: the machine is up, and the panel says it is safe
        to destroy and recreate the agent. Whoever needs to tell those apart
        must ask for it, at the call site, where the difference is visible.

        Over the Machines API when there is a token for it (FLOTTA-182), with
        the same two answers: a failed listing raises only when `strict`, and
        a listing that is not a list raises either way.
        """
        if self._api is not None:
            try:
                return self._api.machines(app)
            except _ShapeChanged:
                raise
            except BackendError:
                if strict:
                    raise
                return []
        result = self._flyctl("machines", "list", "--json", app=app, check=False)
        if result.returncode != 0:
            if strict:
                raise BackendError(
                    f"could not list machines for {app}: "
                    f"{_reason(result.stderr) or f'flyctl exited {result.returncode}'}"
                )
            return []
        try:
            return json.loads(result.stdout or "[]")
        except json.JSONDecodeError as exc:
            raise BackendError(
                "flyctl machines list did not return JSON; its output shape may have "
                f"changed: {(result.stdout or '')[:120]!r}"
            ) from exc

    def _state(self, app: str, machine_id: str, *, strict: bool = False) -> str:
        """`gone` if the listing lacks the machine. With `strict`, a listing
        that failed raises instead (see `state`); without it, it reads as empty."""
        for machine in self._machines(app, strict=strict):
            if machine.get("id") == machine_id:
                return machine.get("state") or "unknown"
        return "gone"

    def _app_exists(self, app: str) -> bool:
        result = self._flyctl("apps", "list", "--json", app=None, check=False)
        if result.returncode != 0:
            return False
        try:
            apps = json.loads(result.stdout or "[]")
        except json.JSONDecodeError:
            return False
        # Exact match, never a substring: `flotta-box` would otherwise match an
        # existing `flotta-box-2` and the create would be skipped. The field is
        # `Name` here and `name` for volumes — flyctl is not consistent.
        return any(a.get("Name") == app for a in apps)

    def _volume_exists(self, app: str, name: str) -> bool:
        result = self._flyctl("volumes", "list", "--json", app=app, check=False)
        if result.returncode != 0:
            return False
        try:
            volumes = json.loads(result.stdout or "[]")
        except json.JSONDecodeError:
            return False
        return any(v.get("name") == name for v in volumes)

    def _settle(self, app: str, machine_id: str, timeout_s: int = DEFAULT_SETTLE_TIMEOUT_S) -> None:
        """Wait until flyctl will accept a lifecycle command.

        Acting mid-transition returns `failed_precondition: machine still
        active`. The M2 benchmark hit it repeatedly; waiting for a stable state
        first is cheaper and clearer than retrying on a string match.
        """
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self._state(app, machine_id) in STABLE_STATES:
                return
            time.sleep(0.5)
        # Raising, not returning. Falling through would hand the next flyctl
        # call the exact `failed_precondition: machine still active` this
        # method exists to prevent — and the error would name the wrong verb.
        raise BackendError(
            f"machine {machine_id} did not settle within {timeout_s}s "
            f"(still {self._state(app, machine_id)!r})"
        )

    def _wait_for(
        self, app: str, machine_id: str, want: str, timeout_s: int = DEFAULT_WAIT_TIMEOUT_S
    ) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self._state(app, machine_id) == want:
                return
            time.sleep(0.4)
        raise BackendError(
            f"machine {machine_id} never reached {want!r} "
            f"(stuck at {self._state(app, machine_id)!r})"
        )


def _run_flyctl(
    cmd: list[str], *, timeout: int, check: bool, stdin: str | None = None
) -> subprocess.CompletedProcess:
    if shutil.which("flyctl") is None:
        raise BackendError(
            "flyctl is not on PATH. Install it (`brew install flyctl`) and "
            "`fly auth login`; see `just fly-whoami`."
        )
    try:
        result = subprocess.run(
            cmd, input=stdin, capture_output=True, text=True, timeout=timeout, check=False
        )
    except subprocess.TimeoutExpired as exc:
        # Must surface as BackendError: that is the only exception `create_box`
        # and `stop_box` catch, and anything else escapes past their cleanup —
        # leaving a row in `provisioning` with a real machine attached to it.
        raise BackendError(f"{_shown(cmd)} timed out after {timeout}s") from exc
    if check and result.returncode != 0:
        stderr = (result.stderr or "").strip()
        # Fly refuses suspend on some configurations. Surfacing that as
        # NotSupported lets `pause()` fall back, while any other failure stays
        # an error the caller must see.
        if "suspend" in cmd and _looks_unsupported(stderr):
            raise NotSupported(f"this machine cannot be suspended: {stderr[:200]}")
        raise BackendError(f"{_shown(cmd)} failed ({result.returncode}): {stderr[:300]}")
    return result


def _shown(cmd: list[str]) -> str:
    """`cmd` as an error may quote it: the command, not what it carried.

    An error becomes a stored event (a failed provision's `reason`), and an
    event is read by whoever may read the agent, a client viewer included
    (FLOTTA-84). `machine run` carries the agent's environment, its standing
    instructions among them (`--env FLOTTA_INSTRUCTIONS=…`), and `machine exec`
    carries a shell command, which for an instruction write is those
    instructions in base64. So every `--env` keeps its name and loses its
    value, and a shell command is not shown at all. What failed, and Fly's own
    reason, are still there.
    """
    shown: list[str] = []
    for previous, arg in zip(["", *cmd], cmd, strict=False):
        if previous == "--env" and "=" in arg:
            shown.append(arg.split("=", 1)[0] + "=…")
        elif arg.startswith("/bin/sh -c "):
            shown.append("/bin/sh -c …")
        else:
            shown.append(arg)
    return " ".join(shown)


#: The image label carrying the Hermes the box runs. Written by `fly/Dockerfile`
#: from its `HERMES_REF` build arg — see the comment there for why a label and
#: not an `ENV`.
HERMES_REF_LABEL = "dev.flotta.hermes-ref"


def _env_str(env: object, key: str) -> str | None:
    """One key of a machine's `config.env`, or None when absent or blank."""
    value = env.get(key) if isinstance(env, dict) else None
    return value.strip() if isinstance(value, str) and value.strip() else None


def _hermes_ref(machine: dict) -> str | None:
    """The Hermes an image was built with, or `None` if it does not say.

    Labels live under `image_ref` even though the image *string* is read from
    `config.image` — Fly reports the parsed reference and the raw one in
    different places, and only the parsed one carries labels.

    `None` means "this image predates the label", not "no Hermes". An image
    built before `fly/Dockerfile` grew that line carries no clue about its
    contents, and every agent in the fleet is one until it is upgraded.
    """
    ref = machine.get("image_ref")
    if not isinstance(ref, dict):
        return None
    labels = ref.get("labels")
    if not isinstance(labels, dict):
        return None
    value = labels.get(HERMES_REF_LABEL)
    return str(value).strip() or None if value else None


def _reason(stderr: str | None) -> str:
    """The line of `flyctl` stderr worth showing a person.

    Not the first 200 characters. A failed listing routinely opens with
    `Warning: Metrics send issue: … status 401`, which is noise about
    telemetry, and truncating from the top hands the panel the warning while
    cutting the sentence that says *authentication failed*. flyctl puts the
    real thing on a line beginning `Error:`, so prefer that and fall back to
    the last line that says anything.
    """
    lines = [line.strip() for line in (stderr or "").splitlines() if line.strip()]
    if not lines:
        return ""
    errors = [line for line in lines if line.startswith("Error:")]
    return (errors[-1] if errors else lines[-1])[:200]


def _looks_unsupported(stderr: str) -> bool:
    lowered = stderr.lower()
    return any(
        marker in lowered
        for marker in ("not supported", "unsupported", "cannot be suspended", "not available")
    )
