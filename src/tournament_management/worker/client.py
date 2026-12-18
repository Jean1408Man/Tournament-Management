"""Cliente del worker hacia los coordinadores: encuentra al líder y aplica el fencing.

El worker solo conoce la lista de coordinadores. Prueba el último que respondió
bien; un coordinador que no es líder indica quién lo es, y si nada responde, se
recorre el resto de la lista. Una respuesta de un término menor que el mayor ya
visto viene de un líder antiguo y se ignora (fencing).
"""

import json
import threading
import urllib.error
import urllib.request
from typing import Any, TypeVar

from tournament_management.competitors.artifact_store import ArtifactIntegrityError
from tournament_management.competitors.remote_store import RemoteArtifactStore
from tournament_management.shared.messages import Message

R = TypeVar("R", bound=Message)
NOT_LEADER = "not_leader"


class NoLeader(Exception):
    """Ningún coordinador contestó como líder válido."""


class LeaderClient:
    def __init__(self, urls: tuple[str, ...], token: str) -> None:
        if not urls:
            raise ValueError("Se necesita al menos un coordinador")
        self._urls = list(urls)
        self._token = token
        self._lock = threading.Lock()
        self._current = 0
        self.max_term = 0

    def ordered(self) -> list[str]:
        """Direcciones con la del último líder conocido primero."""
        with self._lock:
            return self._urls[self._current:] + self._urls[:self._current]

    def call(self, path: str, request: Message, kind: type[R], *, timeout_s: float) -> R:
        tried: set[str] = set()
        queue = self.ordered()
        while queue:
            url = queue.pop(0)
            if url in tried:
                continue
            tried.add(url)
            try:
                response = kind.from_dict(self._post(url + path, request, timeout_s))
            except (OSError, ValueError, urllib.error.URLError):
                continue
            term: int = response.term  # type: ignore[attr-defined]
            if term < self.max_term:
                continue  # fencing: un líder antiguo
            self.max_term = max(self.max_term, term)
            if response.status.value == NOT_LEADER:  # type: ignore[attr-defined]
                hint = response.leader_url  # type: ignore[attr-defined]
                if hint and hint not in tried:
                    queue.insert(0, hint)
                continue
            self._remember(url)
            return response
        raise NoLeader("Ningún coordinador respondió como líder")

    def _remember(self, url: str) -> None:
        with self._lock:
            if url not in self._urls:
                self._urls.append(url)
            self._current = self._urls.index(url)

    def _post(self, url: str, request: Message, timeout_s: float) -> Any:
        http = urllib.request.Request(
            url,
            data=request.to_json().encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self._token}",
            },
            method="POST",
        )
        with urllib.request.urlopen(http, timeout=timeout_s) as reply:
            return json.loads(reply.read())


class CoordinatorArtifacts:
    """Descarga de bots con reintento entre coordinadores dentro de un plazo."""

    def __init__(
        self, client: LeaderClient, token: str, *, max_bytes: int, timeout_ms: int
    ) -> None:
        self._client = client
        self._token = token
        self._max_bytes = max_bytes
        self._timeout_ms = timeout_ms

    def get(self, artifact_hash: str) -> bytes:
        import time

        deadline = time.monotonic() + self._timeout_ms / 1000
        per_try = max(500, self._timeout_ms // 3)
        failure: Exception | None = None
        while True:
            for url in self._client.ordered():
                remaining = int((deadline - time.monotonic()) * 1000)
                if remaining <= 0:
                    raise ArtifactIntegrityError("Descarga fallida: plazo agotado") from failure
                store = RemoteArtifactStore(
                    url, self._token, max_bytes=self._max_bytes,
                    timeout_ms=min(per_try, remaining),
                )
                try:
                    return store.get(artifact_hash)
                except ArtifactIntegrityError as exc:
                    failure = exc
            time.sleep(0.2)
