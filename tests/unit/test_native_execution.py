"""Membresía de workers y backend nativo, con reloj simulado (sin dormir)."""

from dataclasses import replace

import pytest

from tournament_management.execution.backend import ExecutionError
from tournament_management.execution.backends.native import NativeExecution
from tournament_management.execution.membership import WorkerRegistry
from tournament_management.shared.messages import (
    AttemptOutcome,
    AttemptSpec,
    MatchSpec,
    OutcomeKind,
    WorkerStatus,
)


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def attempt(identifier="a1", generation=1):
    return AttemptSpec(
        attempt_id=identifier, generation=generation,
        match=MatchSpec(
            tournament_id="t1", match_id="m1", competitor_ids=("a", "b"),
            artifact_hashes=("a" * 64, "b" * 64), initial_piles=(1, 2),
            first_player=0, seed=42,
        ),
        turn_timeout_ms=100, match_timeout_ms=1000,
        memory_limit_bytes=1_000_000, output_limit_bytes=65536,
    )


def result(spec, worker="w1", kind=OutcomeKind.COMPLETED):
    return AttemptOutcome(
        match_id=spec.match.match_id, attempt_id=spec.attempt_id,
        generation=spec.generation, worker_id=worker, kind=kind,
        winner_id="a" if kind is OutcomeKind.COMPLETED else "", reason="test",
    )


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def backend(clock):
    registry = WorkerRegistry(suspect_s=3, lost_s=10, clock=clock)
    return NativeExecution(registry, declare_grace_s=3, poll_wait_s=1, clock=clock)


def beat(backend, worker="w1", incarnation="i1", running=(), slots=1, **flags):
    return backend.exchange(
        worker, incarnation, slots=slots, running=tuple(running),
        draining=flags.get("draining", False), bye=flags.get("bye", False),
    )


def status_of(backend, worker="w1"):
    return next(w.status for w in backend.workers() if w.worker_id == worker)


def test_silence_makes_a_worker_suspected_then_lost_and_it_must_restart(backend, clock):
    beat(backend)
    assert status_of(backend) is WorkerStatus.AVAILABLE
    clock.now += 3
    assert status_of(backend) is WorkerStatus.SUSPECTED
    # Sospechoso: no recibe trabajo nuevo.
    with pytest.raises(ExecutionError):
        backend.submit(attempt())
    clock.now += 7
    assert status_of(backend) is WorkerStatus.LOST
    reset, work, cancel = beat(backend)
    assert (reset, work, cancel) == (True, (), ())
    # Con otra encarnación vuelve a ser un worker normal.
    reset, *_ = beat(backend, incarnation="i2")
    assert not reset
    assert status_of(backend) is WorkerStatus.AVAILABLE


def test_a_suspected_worker_recovers_with_its_own_incarnation(backend, clock):
    beat(backend)
    clock.now += 5
    reset, *_ = beat(backend)
    assert not reset
    assert status_of(backend) is WorkerStatus.AVAILABLE


def test_assignment_goes_to_free_slots_and_is_delivered_once(backend):
    beat(backend, "w1", slots=1)
    beat(backend, "w2", slots=2)
    spec = attempt()
    backend.submit(spec)
    backend.submit(spec)  # idempotente
    assert backend.worker_of("a1") == "w2"  # el de más huecos libres
    with pytest.raises(ExecutionError):
        backend.submit(replace(spec, turn_timeout_ms=200))
    assert beat(backend, "w1")[1] == ()
    _, work, _ = beat(backend, "w2", slots=2)
    assert work == (spec,)
    _, again, _ = beat(backend, "w2", running=("a1",), slots=2)
    assert again == ()


def test_no_capacity_is_an_execution_error(backend):
    beat(backend, slots=1)
    backend.submit(attempt("a1"))
    with pytest.raises(ExecutionError):
        backend.submit(attempt("a2", 2))
    info = backend.workers()[0]
    assert (info.capacity, info.running_attempts) == (1, 1)


def test_result_is_accepted_only_from_the_assigned_worker_and_incarnation(backend):
    beat(backend)
    spec = attempt()
    backend.submit(spec)
    beat(backend)
    assert not backend.deliver("w2", "i1", result(spec, "w2"))
    assert not backend.deliver("w1", "other", result(spec))
    assert backend.deliver("w1", "i1", result(spec))
    assert not backend.settled("a1")
    assert [o.attempt_id for o in backend.poll()] == ["a1"]
    backend.acknowledge("a1")
    assert backend.settled("a1")
    assert backend.poll() == ()
    # Entregado el resultado, el hueco queda libre.
    backend.submit(attempt("a2", 2))


def test_lost_worker_fails_its_attempts_and_late_result_still_reaches_coordinator(
    backend, clock
):
    beat(backend)
    spec = attempt()
    backend.submit(spec)
    beat(backend)
    clock.now += 11
    (failure,) = backend.poll()
    assert failure.kind is OutcomeKind.INFRASTRUCTURE_FAILURE
    assert failure.reason == "worker_lost"
    backend.acknowledge("a1")
    # El resultado tardío del intento ya cerrado llega para que quede descartado.
    assert backend.deliver("w1", "i1", result(spec))
    assert [o.reason for o in backend.poll()] == ["test"]


def test_attempt_not_declared_fails_after_the_grace(backend, clock):
    beat(backend)
    backend.submit(attempt())
    _, work, _ = beat(backend)
    assert len(work) == 1
    clock.now += 2
    beat(backend)  # dentro del margen
    assert backend.poll() == ()
    clock.now += 2
    beat(backend)
    (failure,) = backend.poll()
    assert failure.reason == "attempt_not_declared"


def test_declared_unknown_attempts_are_cancelled(backend):
    beat(backend)
    _, _, cancel = beat(backend, running=("viejo",))
    assert cancel == ("viejo",)


def test_cancel_is_sent_to_the_worker_playing_it(backend):
    beat(backend)
    backend.submit(attempt())
    beat(backend)
    backend.cancel("a1")
    _, _, cancel = beat(backend, running=("a1",))
    assert cancel == ("a1",)


def test_draining_worker_gets_no_new_work_but_keeps_what_it_has(backend):
    beat(backend, slots=2)
    backend.submit(attempt("a1"))
    _, work, _ = beat(backend, slots=2, draining=True)
    assert len(work) == 1
    with pytest.raises(ExecutionError):
        backend.submit(attempt("a2", 2))
    info = backend.workers()[0]
    assert info.status is WorkerStatus.AVAILABLE
    assert info.capacity == info.running_attempts == 1
    assert backend.deliver("w1", "i1", result(attempt("a1")))
    backend.acknowledge("a1")
    beat(backend, draining=True, bye=True)
    assert backend.workers() == ()


def test_a_restarted_worker_loses_the_previous_incarnation_attempts(backend):
    beat(backend)
    backend.submit(attempt())
    beat(backend)
    beat(backend, incarnation="i2")
    (failure,) = backend.poll()
    assert failure.reason == "worker_lost"
