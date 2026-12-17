"""The reconcile loop — the watcher, moved off the laptop (M4.5).

§M4 has two halves. M4 moved the *store* to a server; this moves the *watcher*.
Until now a task's verdict was owned by whichever local process happened to be
holding `--wait`, which is why the README's central caveat was "always pass
`--wait` — or the row strands". One task was found stranded at 138 hours.

`provision.reconcile()` already does the work and is already correct. What it
lacked was somewhere to run that is not someone's terminal.

## Why a stalled loop must be loud

§8.3 names the footgun this loop invites:

    Do not enable Railway's serverless/sleep on `flotta-api`. The reconcile
    loop is continuous background work; sleeping it is exactly the v0.1 bug
    (nothing collecting outcomes) reintroduced at the platform layer.

That is worth more than a line in a README, because the failure is **silent**:
a slept loop looks identical to a loop with nothing to do. Both report zero
reconciled tasks and a healthy process. You find out days later, from a task
stranded at `running`, which is exactly the incident that motivated
`reconcile` in the first place.

So the loop records when it last *completed a sweep*, and `/health` reports it.
A sweep timestamp that stops advancing is visible in a way "the process is up"
never is — and `LoopState.is_stale` turns it into a boolean the health endpoint
can fail on, rather than a number a human has to notice.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

_log = logging.getLogger("flotta.control.loop")

#: How often to sweep. Reconciliation is cheap when there is nothing to do —
#: one store read for overdue tasks — and a task only becomes reconcilable
#: after its own timeout plus a grace period, so polling faster buys nothing.
DEFAULT_INTERVAL_S = 60.0

#: A sweep older than this means the loop is not running, whatever the process
#: says. Deliberately a multiple of the interval rather than equal to it: one
#: slow sweep is not an outage, and a health check that flaps is a health check
#: people learn to ignore.
DEFAULT_STALE_AFTER_S = DEFAULT_INTERVAL_S * 3

#: Consecutive failures before the loop is called unhealthy. More than one, so
#: a single bad minute from a backend does not flap the health check; small
#: enough that a persistently broken loop is caught in minutes rather than
#: discovered from a stranded task.
DEFAULT_FAILURE_THRESHOLD = 3


@dataclass
class LoopState:
    """What the loop has actually been doing, for `/health` to report.

    Separate from the loop itself so the health endpoint can read it without
    reaching into a running task, and so tests can assert on it without
    starting one.
    """

    interval_s: float = DEFAULT_INTERVAL_S
    stale_after_s: float = DEFAULT_STALE_AFTER_S
    failure_threshold: int = DEFAULT_FAILURE_THRESHOLD
    started_at: float | None = None
    #: When a sweep last *finished*. Not when one started — a sweep that hangs
    #: halfway is precisely the case this has to catch, and a start timestamp
    #: would keep advancing right through it.
    last_sweep_at: float | None = None
    sweeps: int = 0
    reconciled: int = 0
    #: Boxes suspended for being idle. Reported by `/health` because "is
    #: anything actually going to sleep?" is the question behind the whole
    #: cost argument, and it was unanswerable before.
    slept: int = 0
    #: The last sweep's error, if it failed. Kept rather than only logged: a
    #: loop that raises every time still has a recent `last_sweep_at` if the
    #: timestamp were written unconditionally, so the error is the other half
    #: of the truth.
    last_error: str | None = None
    #: How many sweeps have failed in a row. A loop that runs on schedule and
    #: fails every time is *not* doing its job, but it keeps `last_sweep_at`
    #: fresh — so staleness alone reports it healthy. Observed for real: the
    #: first live run had every sweep failing on a threading bug and `/health`
    #: said "ok".
    consecutive_failures: int = 0
    _clock: Callable[[], float] = field(default=time.monotonic, repr=False)

    def is_stale(self, now: float | None = None) -> bool:
        """True when the loop has not completed a sweep recently enough.

        A loop that has never swept is stale from `started_at`, not exempt:
        "it has not run yet" and "it stopped running" are the same problem for
        anyone relying on it, and a process that never gets to its first sweep
        is the most likely way this fails at deploy time.
        """
        now = self._clock() if now is None else now
        reference = self.last_sweep_at if self.last_sweep_at is not None else self.started_at
        if reference is None:
            return True  # not started at all
        return (now - reference) > self.stale_after_s

    def is_failing(self) -> bool:
        """True when the loop is running but not succeeding.

        Distinct from stale: stale means "it stopped", failing means "it keeps
        trying and keeps not working". Both mean nobody is collecting verdicts,
        which is the only thing that matters to a caller.
        """
        return self.consecutive_failures >= self.failure_threshold

    def snapshot(self, now: float | None = None) -> dict[str, Any]:
        now = self._clock() if now is None else now
        age = None if self.last_sweep_at is None else round(now - self.last_sweep_at, 1)
        return {
            "running": self.started_at is not None,
            "interval_s": self.interval_s,
            "sweeps": self.sweeps,
            "reconciled": self.reconciled,
            "slept": self.slept,
            "seconds_since_last_sweep": age,
            "stale": self.is_stale(now),
            "failing": self.is_failing(),
            "consecutive_failures": self.consecutive_failures,
            "last_error": self.last_error,
        }


def _interval_from(store: Any, current: float) -> float:
    """The sweep cadence a person set, or the one already in use.

    Every failure path returns `current`: an unreadable store, a value that is
    not a number, a nonsensical one. This runs on every sweep, and a loop that
    stopped reconciling because somebody typed "sixty" into a settings field
    would be a far worse bug than the setting being ignored.

    Floored rather than trusted. A zero or negative interval is a busy loop
    against a database and a substrate — which is a bill, not an error message.
    """
    try:
        from flotta.settings import layered

        raw = (layered(store).get("FLOTTA_RECONCILE_INTERVAL_S") or "").strip()
        if not raw:
            return current
        value = float(raw)
        # `inf` and `nan` parse and are not caught by the floor below: `inf`
        # makes the next `await sleep(...)` never return — and clearing the
        # field afterwards cannot wake a sleep that never ends, so the fleet
        # would stop reconciling until somebody restarted the process — while
        # `nan` compares false against everything and silently becomes 1.0.
        #
        # `validate` refuses to store either, so this is for a value that was
        # already there: a guard that only lives at the write path cannot help
        # a fleet that is already stuck.
        if not math.isfinite(value):
            return current
        return max(1.0, value)
    except Exception:  # noqa: BLE001 - see above
        return current


async def run_reconcile_loop(
    state: LoopState,
    *,
    store_factory: Callable[[], Any],
    reconcile: Callable[..., list[dict[str, Any]]] | None = None,
    sleeper: Callable[..., list[dict[str, Any]]] | None = None,
    box_sweeper: Callable[..., list[dict[str, Any]]] | None = None,
    budget_enforcer: Callable[..., list[dict[str, Any]]] | None = None,
    suspension_enforcer: Callable[..., list[dict[str, Any]]] | None = None,
    machine_meter: Callable[..., list[dict[str, Any]]] | None = None,
    purger: Callable[..., list[dict[str, Any]]] | None = None,
    upgrader: Callable[..., list[dict[str, Any]]] | None = None,
    sleep: Callable[[float], Any] = asyncio.sleep,
    max_sweeps: int | None = None,
) -> None:
    """Sweep for stranded tasks until cancelled.

    A fresh store connection per sweep, deliberately. The loop outlives any
    individual connection — a Postgres server restart, a dropped socket — and a
    loop that dies with its connection is a loop that silently stops being the
    thing that owns verdicts.

    Never raises out of a sweep. A reconcile that fails once (the backend is
    down, a rate is misconfigured) must not end the loop: the next sweep is
    sixty seconds away and the alternative is a control plane that stops
    reconciling forever because Fly had a bad minute. The error is recorded so
    `/health` can show it, rather than being swallowed.
    """
    if reconcile is None:
        from flotta.provision import reconcile as reconcile  # noqa: PLW0127
    if sleeper is None:
        from flotta.provision import sleep_idle_boxes

        sleeper = sleep_idle_boxes
    if box_sweeper is None:
        from flotta.provision import reconcile_boxes

        box_sweeper = reconcile_boxes
    if budget_enforcer is None:
        from flotta.provision import enforce_budgets

        budget_enforcer = enforce_budgets
    if suspension_enforcer is None:
        from flotta.provision import sleep_suspended_orgs

        suspension_enforcer = sleep_suspended_orgs
    if machine_meter is None:
        from flotta.metering import meter_machines

        machine_meter = meter_machines
    if purger is None:
        from flotta.provision import purge_closed_orgs

        purger = purge_closed_orgs
    if upgrader is None:
        from flotta.releases import auto_update, fleet_hermes_ref, note_unseen
        from flotta.upgrades import advance

        def upgrader(store: Any) -> list[dict[str, Any]]:
            outcomes = advance(store, store_factory=store_factory)
            # Automatic updates (FLOTTA-320) queue requests the next sweep
            # applies; the fleet's Hermes is read for `/health`, which the
            # deploy's image build asks; and a few agents' images are looked
            # at, so the update card counts every agent.
            try:
                fleet_hermes_ref(store)
                note_unseen(store)
                auto_update(store, store_factory=store_factory)
            except Exception as exc:  # noqa: BLE001
                _log.warning("automatic updates failed: %s: %s", type(exc).__name__, exc)
            return outcomes

    state.started_at = state._clock()
    _log.info("reconcile loop started, interval=%.0fs", state.interval_s)

    while max_sweeps is None or state.sweeps < max_sweeps:

        def sweep() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
            # The store is opened *inside* the worker thread, not handed to it.
            # SQLite connections are bound to their creating thread, so opening
            # on the event loop and reconciling in `to_thread` fails every
            # sweep with "SQLite objects created in a thread can only be used
            # in that same thread" — found by running the service, not by any
            # test, because the tests inject a fake store.
            store = store_factory()
            try:
                # Re-read the cadence each sweep, so changing it in the app
                # takes effect on the next tick rather than at the next
                # deploy. Read here because this is where a store is open —
                # and a wrong or unreadable value must never end the loop, so
                # it falls back to what we are already using.
                state.interval_s = _interval_from(store, state.interval_s)
                stranded = reconcile(store)
                # Separate call, same sweep. Reconciling resolves rows that
                # lie; sleeping spends money and can interrupt an agent
                # mid-thought — different blast radius, so a failure in one
                # must not skip the other, and each is readable on its own.
                slept: list[dict[str, Any]] = []
                if sleeper is not None:
                    try:
                        slept = sleeper(store)
                    except Exception as exc:
                        # Not fatal to the sweep. A fleet that stops
                        # reconciling because a suspend failed is worse than
                        # one paying for an extra half hour.
                        _log.warning("idle sweep failed: %s: %s", type(exc).__name__, exc)

                # Boxes, not tasks. Closes provisions nobody finished — which
                # otherwise leave a machine no verb can reach — and corrects
                # rows claiming `running` about a machine that is not.
                if box_sweeper is not None:
                    try:
                        corrected = box_sweeper(store)
                        if corrected:
                            _log.info("corrected %d box row(s)", len(corrected))
                    except Exception as exc:
                        _log.warning("box sweep failed: %s: %s", type(exc).__name__, exc)

                # Machine time, before budgets so they read it. A failure here loses
                # nothing: the hours wait for the next sweep.
                try:
                    metered = machine_meter(store)
                    if metered:
                        _log.info("metered machine time for %d box(es)", len(metered))
                except Exception as exc:
                    _log.warning("machine metering failed: %s: %s", type(exc).__name__, exc)

                # Budgets, last: it can stop a machine, and the sweeps above
                # shouldn't depend on it. The gateway refuses whether or not this runs.
                try:
                    acted = budget_enforcer(store)
                    if acted:
                        _log.info("acted on budgets for %d box(es)", len(acted))
                except Exception as exc:
                    _log.warning("budget sweep failed: %s: %s", type(exc).__name__, exc)

                # Suspended orgs (FLOTTA-184): their agents to sleep now. The suspend
                # route does this once on the spot; this catches anything woken since.
                try:
                    acted = suspension_enforcer(store)
                    if acted:
                        _log.info("slept %d box(es) of suspended orgs", len(acted))
                except Exception as exc:
                    _log.warning("suspension sweep failed: %s: %s", type(exc).__name__, exc)

                # Founding Studio prices end 12 months after the first paid
                # invoice. The owner is told once, from 14 days before.
                try:
                    from flotta.founding import send_price_notices

                    noted = send_price_notices(store)
                    if noted:
                        _log.info("told %d founding org(s) their price is ending", len(noted))
                except Exception as exc:
                    _log.warning("founding price notices failed: %s: %s", type(exc).__name__, exc)

                # Upgrades (FLOTTA-319): requests applied only to an agent that
                # is asleep, one machine change at a time, each on its own
                # thread so a slow one does not hold the sweep. After idle sleep,
                # so an agent put to sleep this sweep is updated in the same one.
                try:
                    started = [o for o in upgrader(store) if o.get("started")]
                    if started:
                        _log.info("upgrades started: %s", started)
                except Exception as exc:
                    _log.warning("upgrade sweep failed: %s: %s", type(exc).__name__, exc)

                # Deletions (FLOTTA-224): expired sessions and links, a closed
                # org's agents if their teardown failed, and a closed org's rows
                # once its retention period is over. Last, and on its own: a
                # failure here deletes nothing, and the next sweep tries again.
                try:
                    purged = purger(store)
                    if purged:
                        _log.info("purge sweep: %s", purged)
                except Exception as exc:
                    _log.warning("purge sweep failed: %s: %s", type(exc).__name__, exc)
                return stranded, slept
            finally:
                store.close()

        try:
            outcomes, slept = await asyncio.to_thread(sweep)
            if outcomes:
                _log.info("reconciled %d stranded task(s)", len(outcomes))
            for entry in slept:
                if entry.get("slept"):
                    _log.info(
                        "suspended %s after %.0fs idle", entry["box_id"], entry.get("idle_s", 0)
                    )
            state.slept += sum(1 for entry in slept if entry.get("slept"))
            state.reconciled += len(outcomes)
            state.last_error = None
            state.consecutive_failures = 0
        except asyncio.CancelledError:
            _log.info("reconcile loop cancelled after %d sweep(s)", state.sweeps)
            raise
        except Exception as exc:
            # Recorded, not raised. See the docstring.
            state.last_error = f"{type(exc).__name__}: {exc}"
            state.consecutive_failures += 1
            _log.warning(
                "reconcile sweep failed (%d in a row): %s",
                state.consecutive_failures,
                state.last_error,
            )

        # Stamped after the work, so a sweep that hangs does not keep the
        # timestamp fresh — which is the whole point of measuring completion.
        state.last_sweep_at = state._clock()
        state.sweeps += 1

        if max_sweeps is not None and state.sweeps >= max_sweeps:
            return
        await sleep(state.interval_s)
