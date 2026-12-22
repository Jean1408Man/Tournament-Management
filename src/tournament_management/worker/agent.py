"""Agente del worker: espera de trabajo, partidas por hueco y entrega de resultados.

Un hilo hace la espera de trabajo (que es también el latido y declara lo que se
juega) y cada partida corre en su propio hilo, con su árbitro. Nada se guarda en
disco: si el proceso cae, el líder lo nota por la falta de señal.
"""

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from uuid import uuid4

from tournament_management.execution.backends.registered import run_registered_match
from tournament_management.execution.protocol import (
    PollRequest,
    PollResponse,
    PollStatus,
    ResultRequest,
    ResultResponse,
    ResultStatus,
)
from tournament_management.shared.messages import AttemptOutcome, AttemptSpec, OutcomeKind
from tournament_management.worker.client import CoordinatorArtifacts, LeaderClient, NoLeader

logger = logging.getLogger(__name__)
POLL = "/internal/workers/poll"
RESULT = "/internal/workers/result"
# Pausa tras un fallo de red o un líder que aún no está listo.
BACKOFF_S = 0.5
# Margen sobre la espera del líder para el plazo HTTP de una espera de trabajo.
HTTP_MARGIN_S = 5.0

Play = Callable[[AttemptSpec, threading.Event], AttemptOutcome]


@dataclass
class _Running:
    cancel: threading.Event = field(default_factory=threading.Event)
    epoch: int = 0


class WorkerAgent:
    def __init__(
        self,
        *,
        name: str,
        slots: int,
        client: LeaderClient,
        play: Play,
        poll_wait_s: float,
    ) -> None:
        self.name = name
        self.slots = slots
        self.client = client
        self._play = play
        self._poll_wait_s = poll_wait_s
        self.incarnation = uuid4().hex
        self._epoch = 0
        self._lock = threading.Lock()
        self._attempts: dict[str, _Running] = {}
        self._draining = threading.Event()
        self._abort = threading.Event()
        self.finished = threading.Event()

    @classmethod
    def from_settings(cls, settings) -> "WorkerAgent":
        import socket

        name = settings.worker_name or socket.gethostname()
        client = LeaderClient(settings.coordinator_urls, settings.worker_token)
        store = CoordinatorArtifacts(
            client, settings.worker_token, max_bytes=settings.artifact_max_bytes,
            timeout_ms=settings.artifact_download_timeout_ms,
        )

        def play(attempt: AttemptSpec, cancel: threading.Event) -> AttemptOutcome:
            return run_registered_match(
                attempt, store, worker_id=name, cancel=cancel, delay_ms=settings.worker_delay_ms
            )

        return cls(
            name=name, slots=settings.worker_slots, client=client, play=play,
            poll_wait_s=settings.worker_poll_wait_ms / 1000,
        )

    # --- Control desde fuera ----------------------------------------------------

    def request_stop(self) -> None:
        """Retirada ordenada: termina lo que juega, entrega y se va."""
        self._draining.set()

    def abort(self) -> None:
        """Parada en seco (pruebas): no entrega nada más."""
        self._abort.set()
        with self._lock:
            for running in self._attempts.values():
                running.cancel.set()

    @property
    def running(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._attempts)

    # --- Bucle principal --------------------------------------------------------

    def run(self) -> None:
        logger.info("Worker %s arrancado (encarnación %s)", self.name, self.incarnation)
        try:
            while not self._abort.is_set():
                running = self.running
                bye = self._draining.is_set() and not running
                request = PollRequest(
                    worker_id=self.name, incarnation=self.incarnation, slots=self.slots,
                    running=running, draining=self._draining.is_set(), bye=bye,
                )
                try:
                    response = self.client.call(
                        POLL, request, PollResponse,
                        timeout_s=self._poll_wait_s + HTTP_MARGIN_S,
                    )
                except NoLeader:
                    self._abort.wait(BACKOFF_S)
                    continue
                if bye and response.status is PollStatus.OK:
                    logger.info("Worker %s retirado", self.name)
                    return
                if response.status is PollStatus.RESET:
                    self._reset()
                elif response.status is PollStatus.OK:
                    self._apply(response)
                else:
                    self._abort.wait(BACKOFF_S)
        finally:
            self.finished.set()

    def _apply(self, response: PollResponse) -> None:
        with self._lock:
            for attempt_id in response.cancel:
                running = self._attempts.get(attempt_id)
                if running is not None:
                    running.cancel.set()
        for item in response.work:
            self._start(AttemptSpec.from_dict(item))

    def _reset(self) -> None:
        """El líder dio por perdida esta encarnación: abandonar todo y presentarse de nuevo."""
        with self._lock:
            logger.warning("Encarnación %s perdida: abandono mis partidas", self.incarnation)
            self._epoch += 1
            for running in self._attempts.values():
                running.cancel.set()
            self._attempts.clear()
            self.incarnation = uuid4().hex
            logger.info(
                "Worker %s se presenta de nuevo (encarnación %s)", self.name, self.incarnation
            )

    def _start(self, attempt: AttemptSpec) -> None:
        with self._lock:
            if attempt.attempt_id in self._attempts:
                return
            running = _Running(epoch=self._epoch)
            self._attempts[attempt.attempt_id] = running
            incarnation = self.incarnation
        threading.Thread(
            target=self._play_and_deliver, args=(attempt, running, incarnation),
            name=f"tm-match-{attempt.attempt_id[:8]}", daemon=True,
        ).start()

    # --- Una partida ------------------------------------------------------------

    def _play_and_deliver(self, attempt: AttemptSpec, running: _Running, incarnation: str) -> None:
        try:
            try:
                outcome = self._play(attempt, running.cancel)
            except Exception:
                logger.exception("Fallo inesperado jugando %s", attempt.attempt_id)
                outcome = AttemptOutcome(
                    match_id=attempt.match.match_id, attempt_id=attempt.attempt_id,
                    generation=attempt.generation, worker_id=self.name,
                    kind=OutcomeKind.INFRASTRUCTURE_FAILURE, winner_id="", reason="worker_error",
                )
            # Cancelada por orden del líder: él ya no la espera.
            if running.cancel.is_set() and outcome.reason == "cancelled":
                return
            self._deliver(outcome, running, incarnation)
        finally:
            with self._lock:
                if self._attempts.get(attempt.attempt_id) is running:
                    del self._attempts[attempt.attempt_id]

    def _deliver(self, outcome: AttemptOutcome, running: _Running, incarnation: str) -> None:
        request = ResultRequest(worker_id=self.name, incarnation=incarnation, outcome=outcome)
        while not self._abort.is_set() and running.epoch == self._epoch:
            try:
                reply = self.client.call(
                    RESULT, request, ResultResponse, timeout_s=self._poll_wait_s + 20.0
                )
            except NoLeader:
                self._abort.wait(BACKOFF_S)
                continue
            if reply.status in {ResultStatus.ACKED, ResultStatus.STALE}:
                logger.info("Resultado de %s: %s", outcome.attempt_id, reply.status.value)
                return
            self._abort.wait(BACKOFF_S)
