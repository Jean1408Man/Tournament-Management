"""Cliente HTTP hacia otro coordinador, con la biblioteca estándar.

Cada hilo mantiene su propia conexión abierta con el compañero. Un fallo de red
o una respuesta que no es 200 devuelve None: para Raft es un mensaje perdido.
"""

import http.client
import json
import threading
from urllib.parse import urlsplit


class Peer:
    def __init__(self, url: str, token: str, timeout_ms: int) -> None:
        parts = urlsplit(url)
        self.host = parts.hostname or ""
        self.port = parts.port or 80
        self._token = token
        self._timeout = timeout_ms / 1000
        self._local = threading.local()

    def post(self, path: str, payload: dict) -> dict | None:
        return self._request("POST", path, json.dumps(payload).encode())

    def get(self, path: str) -> dict | None:
        return self._request("GET", path, None)

    def _request(self, method: str, path: str, body: bytes | None) -> dict | None:
        connection = getattr(self._local, "connection", None)
        if connection is None:
            connection = http.client.HTTPConnection(self.host, self.port, timeout=self._timeout)
            self._local.connection = connection
        try:
            connection.request(
                method,
                path,
                body=body,
                headers={
                    "Authorization": f"Bearer {self._token}",
                    "Content-Type": "application/json",
                },
            )
            response = connection.getresponse()
            data = response.read()
            if response.status != 200:
                return None
            return json.loads(data)
        except (OSError, http.client.HTTPException, ValueError):
            # Conexión en estado desconocido: la siguiente petición abre otra.
            connection.close()
            self._local.connection = None
            return None
