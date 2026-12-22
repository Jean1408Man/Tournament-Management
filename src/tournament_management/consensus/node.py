"""Nodo Raft: elección, réplica del log, confirmación y aplicación en orden.

Concurrencia. `_lock` protege todo el estado en memoria y nunca se retiene
durante red ni disco. `_disk` ordena los cambios de término, voto y log: quien
lo tiene decide con `_lock` un instante, escribe en la base sin `_lock` y vuelve
a tomarlo para reflejar lo escrito. Como el término solo cambia con `_disk`, no
puede cambiar entre la decisión y la escritura. Orden fijo: primero `_disk` y
después `_lock`, nunca al revés.

Evidencia: cada cambio de término, cada elección ganada, cada entrada aplicada
y cada sustitución de entradas no confirmadas queda en el registro de texto del
nodo.
"""

import logging
import random
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from tournament_management.consensus.messages import (
    AppendReply,
    AppendRequest,
    Entry,
    VoteReply,
    VoteRequest,
)
from tournament_management.consensus.storage import RaftStorage
from tournament_management.consensus.transport import Peer

logger = logging.getLogger(__name__)

JOINING = "joining"  # sin datos, esperando a saber si el clúster se está creando
REFUSED = "refused"  # sin datos en un clúster que ya existe: no participa
FOLLOWER = "follower"
CANDIDATE = "candidate"
LEADER = "leader"
NOOP = {"type": "noop"}


class NotLeader(Exception):
    def __init__(self, leader_id: str | None) -> None:
        super().__init__(f"Este nodo no es líder; líder conocido: {leader_id or 'ninguno'}")
        self.leader_id = leader_id


class ProposalTimeout(Exception):
    """La orden no quedó confirmada y aplicada a tiempo, o la reemplazó otro líder."""


class RaftNode:
    def __init__(
        self,
        node_id: str,
        peers: dict[str, Peer],
        storage: RaftStorage,
        *,
        token: str,
        election_timeout_ms: tuple[int, int],
        heartbeat_ms: int,
        batch_bytes: int,
        propose_timeout_ms: int,
        apply: Callable[[Any, Entry], Any] = lambda connection, entry: None,
        on_refused: Callable[[], None] = lambda: None,
    ) -> None:
        self.node_id = node_id
        self.token = token
        self._peers = peers
        self._storage = storage
        self._election = (election_timeout_ms[0] / 1000, election_timeout_ms[1] / 1000)
        self._heartbeat = heartbeat_ms / 1000
        self._batch_bytes = batch_bytes
        self._propose_timeout = propose_timeout_ms / 1000
        self._apply = apply
        self._on_refused = on_refused
        self._majority = (len(peers) + 1) // 2 + 1
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)
        self._disk = threading.Lock()
        self._stopped = threading.Event()
        self._threads: list[threading.Thread] = []
        self._votes = ThreadPoolExecutor(
            max_workers=max(1, len(peers)), thread_name_prefix="raft-vote"
        )
        self._term, self._voted_for, self._terms, self._applied = storage.load()
        # Lo aplicado ya estaba confirmado; el resto se vuelve a saber del líder.
        self._commit = self._applied
        self._role = JOINING if self._term == 0 and not self._terms else FOLLOWER
        self._leader_id: str | None = None
        # Índice de la entrada vacía del término en que este nodo es líder.
        self._noop_index = 0
        # Resultado de aplicar las entradas que propuso este nodo y que alguien espera.
        self._waiting: set[int] = set()
        self._results: dict[int, Any] = {}
        # La última vuelta del hilo de aplicación falló: repite una entrada que no pasa.
        self._apply_failing = False
        self._deadline = 0.0
        self._reset_deadline()
        self._next = dict.fromkeys(peers, 1)
        self._match = dict.fromkeys(peers, 0)
        self._last_ack = dict.fromkeys(peers, 0.0)
        self._heartbeat_due = dict.fromkeys(peers, 0.0)

    # --- Ciclo de vida y consulta ---

    def start(self) -> None:
        targets = [("raft-ticker", self._tick_loop), ("raft-apply", self._apply_loop)]
        targets += [
            (f"raft-replicate-{peer}", lambda peer=peer: self._replicate_loop(peer))
            for peer in self._peers
        ]
        if self._role == JOINING:
            targets.append(("raft-join", self._join))
        for name, target in targets:
            thread = threading.Thread(target=target, name=name, daemon=True)
            thread.start()
            self._threads.append(thread)

    def stop(self) -> None:
        self._stopped.set()
        with self._lock:
            self._changed.notify_all()
        for thread in self._threads:
            thread.join(timeout=5)
        self._votes.shutdown(wait=False, cancel_futures=True)
        self._storage.close()

    def status(self) -> dict:
        with self._lock:
            return {
                "node_id": self.node_id,
                "role": self._role,
                "term": self._term,
                "leader_id": self._leader_id,
                "commit_index": self._commit,
                "last_applied": self._applied,
                "last_index": len(self._terms),
                "leader_ready": self._leader_ready(),
                "apply_failing": self._apply_failing,
            }

    # --- Mensajes que llegan de otros coordinadores ---

    def on_vote(self, request: VoteRequest) -> VoteReply:
        with self._disk:
            with self._lock:
                if self._role in (JOINING, REFUSED):
                    return VoteReply(self._term, False)
                term, voted = self._term, self._voted_for
                if request.term > term:
                    term, voted = request.term, None
                # Al día: último término mayor o, si es igual, log al menos igual de largo.
                up_to_date = (request.last_log_term, request.last_log_index) >= (
                    self._last_term(),
                    len(self._terms),
                )
                granted = (
                    request.term == term and voted in (None, request.candidate_id) and up_to_date
                )
                if granted:
                    voted = request.candidate_id
                changed = (term, voted) != (self._term, self._voted_for)
            if changed:
                # Término y voto en disco antes de responder.
                self._storage.save_term_vote(term, voted)
                with self._lock:
                    self._adopt(term, voted)
                    if granted:
                        self._reset_deadline()
            return VoteReply(term, granted)

    def on_append(self, request: AppendRequest) -> AppendReply:
        with self._disk:
            with self._lock:
                if self._role in (JOINING, REFUSED) or request.term < self._term:
                    return AppendReply(self._term, False, len(self._terms))
                if request.term == self._term and self._role == LEADER:
                    # Dos líderes en un término no pueden existir; no se acepta nada.
                    return AppendReply(self._term, False, len(self._terms))
                new_term = request.term > self._term
                prev = request.prev_log_index
                matches = prev <= len(self._terms) and (
                    prev == 0 or self._terms[prev - 1] == request.prev_log_term
                )
                # Desde la primera entrada que falta o no coincide; lo que ya
                # coincide no se toca, así una copia vieja nunca borra nada.
                fresh: list[Entry] = []
                if matches:
                    for position, entry in enumerate(request.entries):
                        if (
                            entry.index > len(self._terms)
                            or self._terms[entry.index - 1] != entry.term
                        ):
                            fresh = list(request.entries[position:])
                            break
            # Término y entradas en disco antes de responder.
            if new_term:
                self._storage.save_term_vote(request.term, None)
            if fresh:
                self._storage.append(fresh[0].index, fresh)
            with self._lock:
                if new_term:
                    self._adopt(request.term, None)
                self._role = FOLLOWER
                self._leader_id = request.leader_id
                self._reset_deadline()
                if not matches:
                    return AppendReply(self._term, False, len(self._terms))
                if fresh:
                    if fresh[0].index <= len(self._terms):
                        logger.info(
                            "Sustituidas las entradas %s a %s por las del líder del término %s",
                            fresh[0].index, len(self._terms), request.term,
                        )
                    del self._terms[fresh[0].index - 1 :]
                    self._terms.extend(entry.term for entry in fresh)
                last_new = prev + len(request.entries)
                commit = min(request.leader_commit, last_new)
                if commit > self._commit:
                    self._commit = commit
                    self._changed.notify_all()
                return AppendReply(self._term, True, last_new)

    # --- Propuestas del propio coordinador ---

    def propose(self, command: dict, blob: bytes | None = None) -> tuple[Entry, Any]:
        """Añade la orden al log, espera a que esté confirmada y aplicada en este nodo
        y devuelve la entrada con lo que devolvió la función de aplicación."""
        with self._disk:
            with self._lock:
                if self._role != LEADER:
                    raise NotLeader(self._leader_id)
                entry = Entry(len(self._terms) + 1, self._term, command, blob)
            self._storage.append(entry.index, [entry])
            with self._lock:
                self._terms.append(entry.term)
                self._waiting.add(entry.index)
                # En un grupo de uno, la copia propia ya es la mayoría.
                self._advance_commit()
                self._changed.notify_all()
        with self._lock:
            self._changed.wait_for(
                lambda: self._stopped.is_set() or self._applied >= entry.index,
                timeout=self._propose_timeout,
            )
            applied = self._applied >= entry.index and self._terms[entry.index - 1] == entry.term
            self._waiting.discard(entry.index)
            result = self._results.pop(entry.index, None)
        if not applied:
            # Puede confirmarse más tarde: es "resultado desconocido", no "no se hizo".
            raise ProposalTimeout("La orden no se confirmó a tiempo")
        return entry, result

    def confirm_read(self) -> None:
        """Antes de leer: sigue siendo líder para la mayoría y aplicó todo lo
        confirmado hasta este momento. Así una lectura nunca es anterior a una
        escritura ya respondida, ni siquiera en un líder aislado que aún no lo sabe."""
        with self._lock:
            if not self._leader_ready():
                raise NotLeader(None if self._role == LEADER else self._leader_id)
            term, read_index = self._term, self._commit
            started = time.monotonic()
            # Ronda de latidos ya: solo cuentan las respuestas a mensajes enviados
            # después de empezar, no las de un latido anterior que llega tarde.
            for peer in self._peers:
                self._heartbeat_due[peer] = 0.0
            self._changed.notify_all()

            def confirmed() -> bool:
                heard = 1 + sum(sent >= started for sent in self._last_ack.values())
                return heard >= self._majority and self._applied >= read_index

            self._changed.wait_for(
                lambda: self._stopped.is_set()
                or self._term != term
                or self._role != LEADER
                or confirmed(),
                timeout=self._propose_timeout,
            )
            if self._term != term or self._role != LEADER:
                raise NotLeader(self._leader_id)
            if self._stopped.is_set() or not confirmed():
                raise ProposalTimeout("La mayoría no confirmó la lectura a tiempo")

    # --- Hilos ---

    def _guarded(self, step: Callable[[], None]) -> None:
        """Un error de la base no mata el hilo: se registra y se reintenta."""
        try:
            step()
        except Exception:
            logger.exception("Error en Raft; se reintenta")
            self._stopped.wait(self._heartbeat)

    def _join(self) -> None:
        """Nodo sin datos: entra si una mayoría, contándose él, sigue en el término 0.

        Si alguno ya pasó del término 0, el clúster existe y este nodo pudo haber
        votado antes de perder su disco: se niega. Un miembro nuevo que llega
        después de la primera elección es indistinguible de uno que perdió el
        disco, así que también se niega: hay que recrear el clúster.
        """
        while not self._stopped.is_set():
            replies = [peer.get("/internal/raft/status") for peer in self._peers.values()]
            terms = [reply.get("term") for reply in replies if isinstance(reply, dict)]
            if any(type(term) is int and term > 0 for term in terms):
                with self._lock:
                    self._role = REFUSED
                logger.error(
                    "Nodo sin datos en un clúster que ya existe: se niega a unirse "
                    "(un coordinador que perdió su disco no vuelve)"
                )
                self._on_refused()
                return
            if 1 + len(terms) >= self._majority:
                with self._lock:
                    self._role = FOLLOWER
                    self._reset_deadline()
                logger.info("Clúster nuevo: una mayoría de miembros sigue en el término 0")
                return
            # Mientras no responda una mayoría, ni vota ni se presenta.
            self._stopped.wait(self._heartbeat)

    def _tick_loop(self) -> None:
        while not self._stopped.wait(self._heartbeat / 5):
            with self._lock:
                now = time.monotonic()
                if self._role == LEADER:
                    heard = 1 + sum(
                        now - last < self._election[0] for last in self._last_ack.values()
                    )
                    if heard < self._majority:
                        logger.info(
                            "Deja de ser líder en el término %s: no oye a la mayoría", self._term
                        )
                        self._role = FOLLOWER
                        self._leader_id = None
                        self._reset_deadline()
                        self._changed.notify_all()
                    continue
                if self._role in (JOINING, REFUSED) or now < self._deadline:
                    continue
            self._guarded(self._start_election)

    def _start_election(self) -> None:
        with self._disk:
            with self._lock:
                if self._role not in (FOLLOWER, CANDIDATE) or time.monotonic() < self._deadline:
                    return
                term = self._term + 1
            self._storage.save_term_vote(term, self.node_id)
            with self._lock:
                self._adopt(term, self.node_id)
                self._role = CANDIDATE
                self._reset_deadline()
                request = VoteRequest(term, self.node_id, len(self._terms), self._last_term())
        votes = 1
        if votes >= self._majority:
            # Grupo de uno: su propio voto ya es la mayoría.
            self._become_leader(term)
            return
        pending = [
            self._votes.submit(peer.post, "/internal/raft/vote", request.to_dict())
            for peer in self._peers.values()
        ]
        for future in as_completed(pending):
            reply = self._parse(VoteReply, future.result())
            if reply is None:
                continue
            if reply.term > term:
                self._step_down(reply.term)
                return
            if reply.granted and reply.term == term:
                votes += 1
                if votes >= self._majority:
                    self._become_leader(term)
                    return

    def _become_leader(self, term: int) -> None:
        with self._disk:
            with self._lock:
                if self._term != term or self._role != CANDIDATE:
                    return
                # La entrada vacía confirma también lo heredado de términos anteriores.
                entry = Entry(len(self._terms) + 1, term, NOOP)
            self._storage.append(entry.index, [entry])
            with self._lock:
                self._terms.append(term)
                self._role = LEADER
                self._leader_id = self.node_id
                self._noop_index = entry.index
                now = time.monotonic()
                for peer in self._peers:
                    self._next[peer] = entry.index
                    self._match[peer] = 0
                    self._last_ack[peer] = now
                    self._heartbeat_due[peer] = 0.0
                logger.info("Líder elegido en el término %s", term)
                self._advance_commit()
                self._changed.notify_all()

    def _step_down(self, term: int) -> None:
        with self._disk:
            with self._lock:
                if term <= self._term:
                    return
            self._storage.save_term_vote(term, None)
            with self._lock:
                self._adopt(term, None)
                self._reset_deadline()

    def _replicate_loop(self, peer_id: str) -> None:
        while not self._stopped.is_set():
            self._guarded(lambda: self._replicate_once(peer_id))

    def _replicate_once(self, peer_id: str) -> None:
        with self._lock:

            def ready() -> bool:
                return self._role == LEADER and (
                    self._next[peer_id] <= len(self._terms)
                    or time.monotonic() >= self._heartbeat_due[peer_id]
                )

            if not self._changed.wait_for(
                lambda: self._stopped.is_set() or ready(), timeout=self._heartbeat / 5
            ) or self._stopped.is_set():
                return
            term = self._term
            next_index = self._next[peer_id]
            prev_index = next_index - 1
            prev_term = self._terms[prev_index - 1] if prev_index else 0
            last_index = len(self._terms)
            commit = self._commit
            self._heartbeat_due[peer_id] = time.monotonic() + self._heartbeat
            # La respuesta prueba que el compañero reconocía a este líder cuando
            # se envió: se anota la hora de envío, no la de llegada.
            sent = time.monotonic()
        # Sin entradas es el latido. Las entradas se leen sin el cerrojo.
        entries = (
            self._storage.read(next_index, last_index, self._batch_bytes)
            if next_index <= last_index
            else []
        )
        request = AppendRequest(term, self.node_id, prev_index, prev_term, tuple(entries), commit)
        reply = self._parse(
            AppendReply, self._peers[peer_id].post("/internal/raft/append", request.to_dict())
        )
        if reply is None:
            # Compañero caído o mensaje perdido: se repite al siguiente latido.
            self._stopped.wait(self._heartbeat)
            return
        if reply.term > term:
            self._step_down(reply.term)
            return
        with self._lock:
            if self._term != term or self._role != LEADER:
                return
            self._last_ack[peer_id] = sent
            self._changed.notify_all()
            if reply.success:
                self._match[peer_id] = max(self._match[peer_id], reply.index)
                self._next[peer_id] = self._match[peer_id] + 1
                self._advance_commit()
            else:
                # Se retrocede, sin pasar del final del log del seguidor.
                self._next[peer_id] = max(1, min(next_index - 1, reply.index + 1))

    def _apply_loop(self) -> None:
        while not self._stopped.is_set():
            try:
                self._apply_committed()
                self._apply_failing = False
            except Exception:
                # Nunca se salta una entrada: se repite la misma hasta que pase.
                self._apply_failing = True
                logger.exception("Error al aplicar una entrada confirmada; se reintenta")
                self._stopped.wait(self._heartbeat)

    def _apply_committed(self) -> None:
        with self._lock:
            self._changed.wait_for(
                lambda: self._stopped.is_set() or self._applied < self._commit, timeout=1
            )
            if self._stopped.is_set() or self._applied >= self._commit:
                return
            first, last = self._applied + 1, self._commit
        for entry in self._storage.read(first, last, self._batch_bytes):
            result = self._storage.apply(entry, self._apply)
            with self._lock:
                if entry.index in self._waiting:
                    self._results[entry.index] = result
                self._applied = entry.index
                self._changed.notify_all()
            logger.info("Aplicada la entrada %s del término %s", entry.index, entry.term)

    # --- Auxiliares; los que tocan estado se llaman con `_lock` tomado ---

    def _leader_ready(self) -> bool:
        """Líder con su entrada vacía aplicada: ya tiene todo lo que heredó."""
        return self._role == LEADER and self._applied >= self._noop_index

    def _last_term(self) -> int:
        return self._terms[-1] if self._terms else 0

    def _reset_deadline(self) -> None:
        # Sin compañeros no hay a quién esperar: la elección es inmediata.
        wait = random.uniform(*self._election) if self._peers else 0.0
        self._deadline = time.monotonic() + wait

    def _adopt(self, term: int, voted_for: str | None) -> None:
        """Refleja en memoria un término y un voto que ya están en disco."""
        if term > self._term:
            logger.info("Término %s adoptado", term)
            self._term = term
            self._leader_id = None
            if self._role in (CANDIDATE, LEADER):
                self._role = FOLLOWER
            self._changed.notify_all()
        self._voted_for = voted_for

    def _advance_commit(self) -> None:
        for index in range(len(self._terms), self._commit, -1):
            if self._terms[index - 1] != self._term:
                # Solo se cuentan réplicas de entradas del término actual.
                break
            if 1 + sum(match >= index for match in self._match.values()) >= self._majority:
                self._commit = index
                self._changed.notify_all()
                break

    @staticmethod
    def _parse(kind: Any, data: dict | None) -> Any:
        if data is None:
            return None
        try:
            return kind.from_dict(data)
        except ValueError:
            return None
