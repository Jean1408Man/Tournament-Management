"""Ejecución en workers propios, en el líder: implementa el puerto ExecutionBackend.

El líder asigna cada intento a un worker con hueco libre y lo deja en su buzón;
el worker lo recoge en su siguiente espera de trabajo. De vuelta, el worker lo
declara en cada espera: lo que declara y el líder no reconoce se le ordena
cancelar, y lo que el líder asignó y el worker no declara pasa a fallido. Un
resultado se acepta solo del worker (nombre y encarnación) al que se asignó el
intento. Todo vive en la memoria de este líder; al cambiar de líder el nuevo
planificador da por perdidos los intentos en curso (recovery.py) y los workers
cancelan lo que sigan jugando.

Un solo cerrojo, nunca retenido durante red ni disco: lo toman el hilo del
coordinador (submit/poll/...) y los manejadores HTTP (exchange/deliver).
"""

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from tournament_management.execution.backend import ExecutionError
from tournament_management.execution.membership import WorkerRegistry
from tournament_management.shared.messages import (
    AttemptOutcome,
    AttemptSpec,
    OutcomeKind,
    WorkerInfo,
    WorkerStatus,
)

# Cuánto se recuerda un intento ya cerrado, para registrar sus resultados tardíos.
KEEP_CLOSED_S = 600.0


@dataclass
class _Assignment:
    attempt: AttemptSpec
    worker: str
    incarnation: str
    # Hora en que salió en una respuesta a la espera de trabajo del worker.
    delivered_at: float | None = None
    # Hay resultado o fallo registrado: ya no ocupa hueco.
    ended: bool = False
    cancel: bool = False
    closed_at: float | None = None


class NativeExecution:
    def __init__(
        self,
        registry: WorkerRegistry,
        *,
        declare_grace_s: float,
        poll_wait_s: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.registry = registry
        self.declare_grace_s = declare_grace_s
        self.poll_wait_s = poll_wait_s
        self._clock = clock
        self._lock = threading.RLock()
        self._assignments: dict[str, _Assignment] = {}
        # Resultados y fallos aún sin acuse del coordinador.
        self._pending: dict[str, AttemptOutcome] = {}
        self._closed = False

    # --- Puerto ExecutionBackend (hilo del coordinador) -------------------------

    def submit(self, attempt: AttemptSpec) -> None:
        with self._lock:
            if self._closed:
                raise ExecutionError("Backend cerrado")
            previous = self._assignments.get(attempt.attempt_id)
            if previous is not None:
                if previous.attempt != attempt:
                    raise ExecutionError("ID de intento reutilizado con otro contenido")
                return
            self.registry.sweep()
            best = None
            for member in self.registry.members.values():
                if member.draining or self.registry.status(member) is not WorkerStatus.AVAILABLE:
                    continue
                free = member.slots - self._running(member.name, member.incarnation)
                if free > 0 and (best is None or (free, member.name) > best[0]):
                    best = ((free, member.name), member)
            if best is None:
                raise ExecutionError("Ningún worker disponible con hueco libre")
            member = best[1]
            self._assignments[attempt.attempt_id] = _Assignment(
                attempt, member.name, member.incarnation
            )

    def poll(self) -> tuple[AttemptOutcome, ...]:
        with self._lock:
            now = self._clock()
            self.registry.sweep()
            for attempt_id, item in self._assignments.items():
                if not item.ended and not self.registry.alive(item.worker, item.incarnation):
                    self._fail(attempt_id, item, "worker_lost")
            for attempt_id in [
                key for key, item in self._assignments.items()
                if item.closed_at is not None and now - item.closed_at > KEEP_CLOSED_S
            ]:
                del self._assignments[attempt_id]
            return tuple(self._pending.values())

    def acknowledge(self, attempt_id: str) -> None:
        with self._lock:
            self._pending.pop(attempt_id, None)
            item = self._assignments.get(attempt_id)
            if item is not None:
                item.ended = True
                item.closed_at = self._clock()

    def cancel(self, attempt_id: str) -> None:
        with self._lock:
            item = self._assignments.get(attempt_id)
            if item is not None:
                item.cancel = True

    def workers(self) -> tuple[WorkerInfo, ...]:
        with self._lock:
            self.registry.sweep()
            infos = []
            for member in sorted(self.registry.members.values(), key=lambda m: m.name):
                running = self._running(member.name, member.incarnation)
                status = self.registry.status(member)
                # Un worker que se retira sigue disponible hasta irse, pero ya no
                # ofrece huecos: su capacidad es lo que está terminando.
                capacity = running if member.draining else member.slots
                if status is WorkerStatus.LOST:
                    running = 0
                infos.append(WorkerInfo(
                    worker_id=member.name, status=status,
                    capacity=max(capacity, running), running_attempts=running,
                ))
            return tuple(infos)

    def worker_of(self, attempt_id: str) -> str:
        with self._lock:
            item = self._assignments.get(attempt_id)
            return item.worker if item else ""

    def close(self) -> None:
        with self._lock:
            self._closed = True

    # --- Lado del worker (manejadores HTTP) -------------------------------------

    @property
    def ready(self) -> bool:
        return not self._closed

    def exchange(
        self,
        worker: str,
        incarnation: str,
        *,
        slots: int,
        running: tuple[str, ...],
        draining: bool,
        bye: bool,
    ) -> tuple[bool, tuple[AttemptSpec, ...], tuple[str, ...]]:
        """Una espera de trabajo: (reiniciar, trabajo nuevo, cancelaciones)."""
        with self._lock:
            if not self.registry.beat(worker, incarnation, slots, draining or bye):
                return True, (), ()
            if bye:
                self.registry.remove(worker, incarnation)
                return False, (), ()
            now = self._clock()
            declared = set(running)
            work, cancel = [], []
            for attempt_id, item in self._assignments.items():
                if (item.worker, item.incarnation) != (worker, incarnation) or item.ended:
                    continue
                if item.delivered_at is None:
                    # También a un worker que se retira: se le asignó antes de
                    # avisar, y perderlo gastaría un reintento.
                    item.delivered_at = now
                    work.append(item.attempt)
                elif attempt_id not in declared:
                    if now - item.delivered_at > self.declare_grace_s:
                        self._fail(attempt_id, item, "attempt_not_declared")
                elif item.cancel:
                    cancel.append(attempt_id)
            for attempt_id in declared:
                item = self._assignments.get(attempt_id)
                mine = (
                    item is not None
                    and (item.worker, item.incarnation) == (worker, incarnation)
                )
                # Intento desconocido (de un mandato anterior), cerrado o ajeno.
                if not mine or item.ended:
                    cancel.append(attempt_id)
            return False, tuple(work), tuple(dict.fromkeys(cancel))

    def deliver(self, worker: str, incarnation: str, outcome: AttemptOutcome) -> bool:
        """Recibe un resultado; False si no es de este worker/intento (descartar)."""
        with self._lock:
            item = self._assignments.get(outcome.attempt_id)
            if (
                item is None
                or (item.worker, item.incarnation) != (worker, incarnation)
                or outcome.worker_id != worker
            ):
                return False
            try:
                outcome.validate_for(item.attempt)
            except ValueError:
                return False
            # Un fallo ya anotado (worker perdido) no impide registrar el resultado
            # real: el coordinador lo acepta o lo descarta por la generación.
            self._pending[outcome.attempt_id] = outcome
            item.ended = True
            return True

    def settled(self, attempt_id: str) -> bool:
        """El coordinador ya procesó y confirmó lo que había de este intento."""
        with self._lock:
            return attempt_id not in self._pending

    # --- Internos ---------------------------------------------------------------

    def _running(self, worker: str, incarnation: str) -> int:
        return sum(
            1 for item in self._assignments.values()
            if (item.worker, item.incarnation) == (worker, incarnation) and not item.ended
        )

    def _fail(self, attempt_id: str, item: _Assignment, reason: str) -> None:
        item.ended = True
        self._pending.setdefault(attempt_id, AttemptOutcome(
            match_id=item.attempt.match.match_id,
            attempt_id=attempt_id,
            generation=item.attempt.generation,
            worker_id=item.worker,
            kind=OutcomeKind.INFRASTRUCTURE_FAILURE,
            winner_id="",
            reason=reason,
        ))
