import time
from dataclasses import replace

import pytest

from tournament_management.execution.backend import ExecutionError
from tournament_management.execution.backends.local import LocalExecution
from tournament_management.shared.messages import (
    AttemptOutcome,
    AttemptSpec,
    MatchSpec,
    OutcomeKind,
)


def attempt():
    return AttemptSpec(
        attempt_id="a1", generation=1,
        match=MatchSpec(
            tournament_id="t1", match_id="m1", competitor_ids=("a", "b"),
            artifact_hashes=("a" * 64, "b" * 64), initial_piles=(1, 2),
            first_player=0, seed=42,
        ),
        turn_timeout_ms=100, match_timeout_ms=1000,
        memory_limit_bytes=1_000_000, output_limit_bytes=65536,
    )


def outcome(spec, kind=OutcomeKind.COMPLETED, winner="a"):
    return AttemptOutcome(
        match_id=spec.match.match_id, attempt_id=spec.attempt_id,
        generation=spec.generation, worker_id="local", kind=kind,
        winner_id=winner, reason="test",
    )


def test_backend_retains_notification_and_rejects_conflicting_submission():
    spec = attempt()
    with LocalExecution(lambda current, cancel: outcome(current)) as backend:
        backend.submit(spec)
        backend.submit(spec)
        with pytest.raises(ExecutionError):
            backend.submit(replace(spec, generation=2))
        deadline = time.monotonic() + 2
        while not backend.poll() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert backend.poll() == (outcome(spec),)
        assert backend.poll() == (outcome(spec),)
        backend.acknowledge(spec.attempt_id)
        backend.acknowledge(spec.attempt_id)
        assert backend.poll() == ()
