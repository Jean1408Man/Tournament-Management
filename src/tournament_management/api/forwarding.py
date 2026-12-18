"""Reenvío al líder: un cliente puede llamar a cualquier coordinador.

Un seguidor no atiende /api/v1: copia la petición al líder y devuelve su
respuesta por partes según llega, también los flujos de eventos. La marca
X-TM-Forwarded con el token de coordinadores impide reenviar dos veces: un nodo
que la recibe sin ser líder responde 503. Una marca con otro token se ignora.

Solo biblioteca estándar: cada reenvío ocupa un hilo del seguidor mientras dura.
"""

import asyncio
import hmac
import http.client
import json
import socket
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit

from starlette.concurrency import run_in_threadpool

from tournament_management.api.errors import UNAVAILABLE_RETRY_AFTER_SECONDS

MARK = "x-tm-forwarded"
# Cabeceras de un solo salto: no se copian en ninguno de los dos sentidos.
HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te",
    "trailer", "transfer-encoding", "upgrade", "host", MARK,
}
LEADER_CHANGED = b'event: stream.error\ndata: {"code":"leader_changed"}\n\n'
CHUNK = 65536

Scope = dict
Receive = Callable[[], Awaitable[dict]]
Send = Callable[[dict], Awaitable[None]]


class ForwardToLeader:
    def __init__(
        self, app, *, node_id: str, members: dict[str, str], token: str, timeout_s: float
    ) -> None:
        self.app = app
        self.node_id = node_id
        self.members = members
        self.token = token
        self.timeout_s = timeout_s

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        raft = scope["app"].state.raft if "app" in scope else None
        if (
            scope["type"] != "http"
            or not scope["path"].startswith("/api/v1/")
            or scope["path"] == "/api/v1/openapi.json"
            or raft is None
        ):
            await self.app(scope, receive, send)
            return
        status = raft.status()
        if status["role"] == "leader":
            await self.app(scope, receive, send)
            return
        headers = [
            (name.decode("latin-1").lower(), value.decode("latin-1"))
            for name, value in scope["headers"]
        ]
        marked = dict(headers).get(MARK, "")
        if self.token and hmac.compare_digest(marked.encode(), self.token.encode()):
            await unavailable(send, "La petición venía reenviada y este coordinador no es líder")
            return
        leader = status["leader_id"]
        if leader is None or leader == self.node_id or leader not in self.members:
            await unavailable(send, "No hay líder conocido; reintenta en un momento")
            return
        await self._forward(self.members[leader], scope, receive, send, headers)

    async def _forward(
        self, url: str, scope: Scope, receive: Receive, send: Send, headers: list
    ) -> None:
        target = urlsplit(url)
        path = scope.get("raw_path") or scope["path"].encode()
        if scope.get("query_string"):
            path += b"?" + scope["query_string"]
        connection = http.client.HTTPConnection(
            target.hostname, target.port, timeout=self.timeout_s
        )
        try:
            try:
                response = await self._send_request(connection, path, scope, receive, headers)
            except (OSError, http.client.HTTPException):
                # Antes de la primera línea de respuesta todavía cabe un 503 normal.
                await unavailable(send, "El líder no respondió; reintenta")
                return
            await self._relay(connection, response, receive, send)
        finally:
            connection.close()

    async def _send_request(self, connection, path, scope, receive, headers):
        """Cabeceras y cuerpo por partes según llegan (subidas de hasta 1 MiB)."""
        length = dict(headers).get("content-length")
        message = await receive()
        body, more = message.get("body", b""), message.get("more_body", False)
        chunked = length is None and more

        def start() -> None:
            connection.putrequest(
                scope["method"], path.decode("latin-1"), skip_accept_encoding=True
            )
            for name, value in headers:
                if name not in HOP and name != "content-length":
                    connection.putheader(name, value)
            connection.putheader("X-TM-Forwarded", self.token)
            if chunked:
                connection.putheader("Transfer-Encoding", "chunked")
            elif length is not None or body:
                connection.putheader("Content-Length", length or str(len(body)))
            connection.endheaders()

        def write(data: bytes) -> None:
            if chunked:
                data = b"%x\r\n%s\r\n" % (len(data), data) if data else b""
            if data:
                connection.send(data)

        await run_in_threadpool(start)
        await run_in_threadpool(write, body)
        while more:
            message = await receive()
            if message["type"] == "http.disconnect":
                raise ConnectionError("El cliente cortó la subida")
            more = message.get("more_body", False)
            await run_in_threadpool(write, message.get("body", b""))
        if chunked:
            await run_in_threadpool(connection.send, b"0\r\n\r\n")
        return await run_in_threadpool(connection.getresponse)

    async def _relay(self, connection, response, receive: Receive, send: Send) -> None:
        events = (response.getheader("content-type") or "").startswith("text/event-stream")
        await send({
            "type": "http.response.start",
            "status": response.status,
            "headers": [
                (name.lower().encode("latin-1"), value.encode("latin-1"))
                for name, value in response.getheaders()
                # Fecha y servidor los pone este mismo proceso.
                if name.lower() not in HOP | {"date", "server"}
            ],
        })

        async def watch() -> None:
            # Si el cliente se va, se corta la lectura del líder y se libera el hilo.
            while (await receive())["type"] != "http.disconnect":
                pass
            try:
                connection.sock.shutdown(socket.SHUT_RDWR)
            except (AttributeError, OSError):
                pass

        watcher = asyncio.create_task(watch())
        try:
            while True:
                try:
                    chunk = await run_in_threadpool(response.read1, CHUNK)
                except (OSError, http.client.HTTPException):
                    if not events:
                        raise
                    # El líder cayó o se cortó a mitad de un flujo (X3b).
                    await send({"type": "http.response.body", "body": LEADER_CHANGED,
                                "more_body": True})
                    break
                if not chunk:
                    break
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
            await send({"type": "http.response.body", "body": b"", "more_body": False})
        finally:
            watcher.cancel()


async def unavailable(send: Send, message: str) -> None:
    body = json.dumps({"error": {"code": "storage_unavailable", "message": message}}).encode()
    await send({
        "type": "http.response.start",
        "status": 503,
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            (b"retry-after", str(UNAVAILABLE_RETRY_AFTER_SECONDS).encode()),
        ],
    })
    await send({"type": "http.response.body", "body": body})
