"""Registro de workers en la memoria del líder: quién hay y si está vivo.

No se replica: los latidos cambian cada segundo y replicarlos costaría una ronda
con la mayoría cada vez. Tras un cambio de líder el registro se reconstruye con
las primeras esperas de trabajo de cada worker.

Un worker pasa de disponible a sospechoso (deja de recibir trabajo) y de
sospechoso a perdido (sus intentos se dan por fallidos) solo por tiempo sin
señal. Una encarnación perdida no vuelve: si reaparece, se le ordena presentarse
de nuevo con otra. Sin cerrojo propio: lo toma quien lo usa (NativeExecution).
"""

import time
from collections.abc import Callable
from dataclasses import dataclass

from tournament_management.shared.messages import WorkerStatus


@dataclass
class Member:
    name: str
    incarnation: str
    slots: int
    last_seen: float
    draining: bool


class WorkerRegistry:
    def __init__(
        self,
        *,
        suspect_s: float,
        lost_s: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not 0 < suspect_s < lost_s:
            raise ValueError("Se requiere 0 < sospechoso < perdido")
        self.suspect_s = suspect_s
        self.lost_s = lost_s
        self.clock = clock
        self.members: dict[str, Member] = {}
        # Encarnaciones dadas por perdidas (o sustituidas): nunca vuelven a valer.
        self.dead: set[tuple[str, str]] = set()

    def beat(self, name: str, incarnation: str, slots: int, draining: bool) -> bool:
        """Registra una señal; False si la encarnación está perdida y debe reiniciarse."""
        self.sweep()
        if (name, incarnation) in self.dead:
            return False
        member = self.members.get(name)
        if member is not None and member.incarnation != incarnation:
            # Arranque nuevo del mismo worker: lo anterior ya no existe.
            self.dead.add((name, member.incarnation))
            member = None
        now = self.clock()
        if member is None:
            self.members[name] = Member(name, incarnation, slots, now, draining)
        else:
            member.slots, member.last_seen, member.draining = slots, now, draining
        return True

    def remove(self, name: str, incarnation: str) -> None:
        member = self.members.get(name)
        if member is not None and member.incarnation == incarnation:
            del self.members[name]
            self.dead.add((name, incarnation))

    def status(self, member: Member) -> WorkerStatus:
        silent = self.clock() - member.last_seen
        if (member.name, member.incarnation) in self.dead or silent >= self.lost_s:
            return WorkerStatus.LOST
        if silent >= self.suspect_s:
            return WorkerStatus.SUSPECTED
        return WorkerStatus.AVAILABLE

    def sweep(self) -> None:
        for member in self.members.values():
            if self.status(member) is WorkerStatus.LOST:
                self.dead.add((member.name, member.incarnation))

    def alive(self, name: str, incarnation: str) -> bool:
        """Misma encarnación y no perdida (sospechosa aún cuenta como viva)."""
        member = self.members.get(name)
        return (
            member is not None
            and member.incarnation == incarnation
            and self.status(member) is not WorkerStatus.LOST
        )
