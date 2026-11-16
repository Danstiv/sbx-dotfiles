"""A throwaway CONNECT proxy, standing in for one the host has to go through."""

import base64
import socket
import socketserver
import threading


class FakeProxy:
    """Records every CONNECT it is asked for; refuses any without `auth`."""

    def __init__(self, auth: str | None = None) -> None:
        self.connects: list[str] = []
        expected = None if auth is None else "Basic " + base64.b64encode(auth.encode()).decode()
        recorder = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                request_line = self.rfile.readline().decode("latin-1").strip()
                headers = {}
                while (line := self.rfile.readline().decode("latin-1").strip()):
                    name, _, value = line.partition(":")
                    headers[name.strip().lower()] = value.strip()

                method, target, _ = request_line.split(" ", 2)
                if method != "CONNECT":
                    self.wfile.write(b"HTTP/1.1 405 Method Not Allowed\r\nContent-Length: 0\r\n\r\n")
                    return
                if expected is not None and headers.get("proxy-authorization") != expected:
                    self.wfile.write(
                        b"HTTP/1.1 407 Proxy Authentication Required\r\nContent-Length: 0\r\n\r\n"
                    )
                    return
                recorder.connects.append(target)

                host, _, port = target.rpartition(":")
                with socket.create_connection((host, int(port))) as remote:
                    self.wfile.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                    self.wfile.flush()
                    pump = threading.Thread(target=self.copy, args=(remote, self.connection), daemon=True)
                    pump.start()
                    self.copy(self.connection, remote)
                    pump.join(timeout=5)

            @staticmethod
            def copy(source: socket.socket, sink: socket.socket) -> None:
                try:
                    while data := source.recv(65536):
                        sink.sendall(data)
                except OSError:
                    pass
                finally:
                    try:
                        sink.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass

        class Server(socketserver.ThreadingTCPServer):
            daemon_threads = True

            def handle_error(self, request, client_address):
                pass

        self._server = Server(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> FakeProxy:
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)
