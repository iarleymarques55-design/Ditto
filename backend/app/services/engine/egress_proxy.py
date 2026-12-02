"""Toda conexão do navegador passa por aqui, e o destino é conferido na hora de conectar.

O filtro de requisições do Playwright não vê redirecionamentos: um portal malicioso poderia
responder 302 para a rede interna, e o navegador iria até lá. Conferir aqui cobre esse caso,
além de WebSocket e de DNS rebinding, porque a conexão é feita no mesmo IP que foi conferido.
"""

import ipaddress
import logging
import select
import socket
import sys
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from app.core.config import settings

logger = logging.getLogger(__name__)

_IDLE_TIMEOUT_SECONDS = 60
_CONNECT_TIMEOUT_SECONDS = 10
_BUFFER_BYTES = 64 * 1024
_MAX_LINE_BYTES = 8 * 1024
_HOP_BY_HOP = {"proxy-connection", "proxy-authorization", "connection", "keep-alive"}

Policy = Callable[[str, str], bool]
# Os endereços já conferidos de um nome valem por pouco tempo: sem isso, cada conexão do navegador
# (são dezenas por página) refazia a consulta de DNS. O IP é o mesmo que foi conferido, então o
# DNS rebinding continua barrado
_DNS_CACHE_SECONDS = 30.0


def is_public_address(address: str) -> bool:
    # Só endereços realmente públicos: nada de loopback, rede privada, link-local ou metadados da nuvem
    ip = ipaddress.ip_address(address.split("%")[0])
    return ip.is_global and not ip.is_multicast


def default_policy(_host: str, address: str) -> bool:
    return settings.allow_private_networks or is_public_address(address)


def resolve_allowed(host: str, port: int, policy: Policy) -> list[str]:
    """Devolve os IPs para conectar. Se qualquer endereço do nome for proibido, recusa o nome inteiro."""
    try:
        addresses = [info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]
    except OSError:
        return []
    return addresses if all(policy(host, address) for address in addresses) else []


def _relay(first: socket.socket, second: socket.socket) -> None:
    sockets = [first, second]
    while True:
        readable, _, failed = select.select(sockets, [], sockets, _IDLE_TIMEOUT_SECONDS)
        if failed or not readable:
            return
        for source in readable:
            data = source.recv(_BUFFER_BYTES)
            if not data:
                return
            (second if source is first else first).sendall(data)


class _Handler(BaseHTTPRequestHandler):
    policy: Policy = default_policy
    # Um por proxy (EgressProxy cria a classe): nunca divide respostas entre políticas diferentes
    dns_cache: dict[tuple[str, int], tuple[float, list[str]]] = {}
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args: object) -> None:
        pass  # endereços acessados podem conter dados da planilha: não vão para o log

    def _refuse_tunnel(self) -> None:
        self.send_response(403)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def _refuse_http(self) -> None:
        # Em HTTP simples o navegador trataria um 403 como resposta do próprio site, e o bloqueio
        # pareceria sucesso. Fechar sem responder vira erro de rede, que é o que aconteceu.
        self.close_connection = True

    def _allowed_addresses(self, host: str, port: int) -> list[str]:
        cache: dict[tuple[str, int], tuple[float, list[str]]] = type(self).dns_cache
        now = time.monotonic()
        cached = cache.get((host, port))
        if cached is not None and now - cached[0] < _DNS_CACHE_SECONDS:
            return cached[1]
        addresses = resolve_allowed(host, port, type(self).policy)
        if addresses:
            if len(cache) > 512:
                cache.clear()
            cache[(host, port)] = (now, addresses)
        return addresses

    def _connect_upstream(self, host: str, port: int) -> socket.socket | None:
        addresses = self._allowed_addresses(host, port)
        if not addresses:
            logger.warning("Conexão bloqueada pelo filtro de saída.")
            return None
        # Um site pode ter IPv4 e IPv6: vale o primeiro que atender, sempre entre os já conferidos.
        # IPv4 antes: uma recusa em IPv6 pode levar segundos, e cada recurso da página pagaria isso.
        for address in sorted(addresses, key=lambda item: ":" in item):
            try:
                upstream = socket.create_connection(
                    (address, port), timeout=_CONNECT_TIMEOUT_SECONDS
                )
            except OSError:
                continue
            upstream.settimeout(_IDLE_TIMEOUT_SECONDS)
            return upstream
        return None

    def do_CONNECT(self) -> None:
        host, _, port_text = self.path.rpartition(":")
        upstream = self._connect_upstream(host.strip("[]"), int(port_text or 443))
        if upstream is None:
            self._refuse_tunnel()
            return

        self.send_response(200, "Connection Established")
        self.end_headers()
        self.close_connection = True
        with upstream:
            _relay(self.connection, upstream)

    def _forward_http(self) -> None:
        parts = urlsplit(self.path)
        if parts.scheme != "http" or not parts.hostname:
            self._refuse_http()
            return

        upstream = self._connect_upstream(parts.hostname, parts.port or 80)
        if upstream is None:
            self._refuse_http()
            return

        self.close_connection = True
        path = parts.path or "/"
        if parts.query:
            path = f"{path}?{parts.query}"

        headers = [
            f"{name}: {value}"
            for name, value in self.headers.items()
            if name.lower() not in _HOP_BY_HOP
        ]
        request = "\r\n".join(
            [f"{self.command} {path} HTTP/1.1", *headers, "Connection: close", "", ""]
        )
        with upstream:
            upstream.sendall(request.encode("latin-1", errors="replace"))
            # O corpo (de um POST, por exemplo) começa no mesmo pacote dos cabeçalhos e já está
            # no buffer de leitura: vai antes de ligar os dois lados direto
            self._forward_body(upstream)
            _relay(self.connection, upstream)

    def _forward_body(self, upstream: socket.socket) -> None:
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            self._forward_chunked(upstream)
            return
        try:
            remaining = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return  # tamanho inválido: o destino recebe só os cabeçalhos e decide
        while remaining > 0:
            data = self.rfile.read(min(remaining, _BUFFER_BYTES))
            if not data:
                return
            upstream.sendall(data)
            remaining -= len(data)

    def _forward_chunked(self, upstream: socket.socket) -> None:
        """Repassa os pedaços como chegaram, até o pedaço vazio e os cabeçalhos finais."""
        while True:
            size_line = self.rfile.readline(_MAX_LINE_BYTES)
            if not size_line:
                return
            upstream.sendall(size_line)
            try:
                size = int(size_line.split(b";", 1)[0].strip() or b"0", 16)
            except ValueError:
                return
            if size == 0:
                while True:
                    trailer = self.rfile.readline(_MAX_LINE_BYTES)
                    if not trailer:
                        return
                    upstream.sendall(trailer)
                    if trailer in {b"\r\n", b"\n"}:
                        return
            remaining = size + 2  # o pedaço e o \r\n que fecha
            while remaining > 0:
                data = self.rfile.read(min(remaining, _BUFFER_BYTES))
                if not data:
                    return
                upstream.sendall(data)
                remaining -= len(data)

    do_GET = _forward_http
    do_POST = _forward_http
    do_PUT = _forward_http
    do_PATCH = _forward_http
    do_DELETE = _forward_http
    do_HEAD = _forward_http
    do_OPTIONS = _forward_http


class _ProxyServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: object, client_address: object) -> None:
        # O navegador fecha ao fim de cada linha e derruba o que estava aberto: isso é o normal.
        # Qualquer outro erro é defeito. O padrão imprimiria no terminal, fora do log.
        if not isinstance(sys.exc_info()[1], OSError):
            logger.exception("Erro inesperado no proxy de saída.")


class EgressProxy:
    def __init__(self, policy: Policy = default_policy) -> None:
        handler = type(
            "EgressHandler", (_Handler,), {"policy": staticmethod(policy), "dns_cache": {}}
        )
        self._server = _ProxyServer(("127.0.0.1", 0), handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._stop_lock = threading.Lock()
        self.stopped = False
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        """Pode ser chamado mais de uma vez: o navegador avisa que fechou e quem o abriu também."""
        with self._stop_lock:
            if self.stopped:
                return
            self.stopped = True
        self._server.shutdown()
        self._server.server_close()
