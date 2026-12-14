"""Minimal stdlib PostgreSQL v3 Unix-socket client for verify_p1.py.

Sends Simple Query ('Q') messages directly over the local Unix domain socket
with trust authentication, giving server-side transaction and error semantics
identical to `psql -X -A -t -q -v ON_ERROR_STOP=1 -v VERBOSITY=verbose` while
eliminating thousands of per-query psql process forks.
"""
from __future__ import annotations

import os
import re
import socket
import struct

_SESSION_STATE_RE = re.compile(r"\b(set|role|session|reset|search_path|discard)\b", re.I)


class PgWireError(RuntimeError):
    pass


class PgWire:
    def __init__(self):
        self._target: tuple[str, int, str, str] | None = None
        self._sock: socket.socket | None = None
        self._buf = bytearray()

    @staticmethod
    def _current_target() -> tuple[str, int, str, str]:
        return (
            os.environ["PGHOST"],
            int(os.environ["PGPORT"]),
            os.environ["PGUSER"],
            os.environ.get("PGDATABASE", "postgres"),
        )

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.sendall(b"X\x00\x00\x00\x04")
            except OSError:
                pass
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        self._target = None
        self._buf.clear()

    def _connect(self, target: tuple[str, int, str, str], timeout: float) -> None:
        self.close()
        host, port, user, database = target
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect(f"{host}/.s.PGSQL.{port}")
        self._sock = sock
        self._target = target
        params = (
            b"user\x00" + user.encode("utf-8")
            + b"\x00database\x00" + database.encode("utf-8")
            + b"\x00client_encoding\x00UTF8\x00\x00"
        )
        sock.sendall(struct.pack("!II", len(params) + 8, 196608) + params)
        while True:
            tag, payload = self._read_msg()
            if tag == b"R":
                auth_code = struct.unpack("!I", payload[:4])[0]
                if auth_code != 0:
                    self.close()
                    raise PgWireError(f"unsupported auth code {auth_code} (expected trust=0)")
            elif tag == b"E":
                err = self._format_error(payload)
                self.close()
                raise PgWireError(f"startup failed: {err}")
            elif tag == b"Z":
                return

    def _recv_exact(self, n: int) -> bytes:
        assert self._sock is not None
        while len(self._buf) < n:
            chunk = self._sock.recv(max(65536, n - len(self._buf)))
            if not chunk:
                raise EOFError("PostgreSQL socket closed")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _read_msg(self) -> tuple[bytes, bytes]:
        header = self._recv_exact(5)
        tag = header[:1]
        length = struct.unpack("!I", header[1:5])[0]
        payload = self._recv_exact(length - 4) if length > 4 else b""
        return tag, payload

    @staticmethod
    def _format_error(payload: bytes) -> str:
        fields: dict[str, str] = {}
        i = 0
        n = len(payload)
        while i < n and payload[i] != 0:
            code = chr(payload[i])
            end = payload.index(0, i + 1)
            fields[code] = payload[i + 1:end].decode("utf-8", errors="replace")
            i = end + 1
        sev = fields.get("S", "ERROR")
        sqlstate = fields.get("C", "")
        msg = fields.get("M", "")
        lines = [f"{sev}:  {sqlstate}: {msg}" if sqlstate else f"{sev}:  {msg}"]
        if "D" in fields:
            lines.append(f"DETAIL:  {fields['D']}")
        if "H" in fields:
            lines.append(f"HINT:  {fields['H']}")
        if "W" in fields:
            lines.append(f"CONTEXT:  {fields['W']}")
        return "\n".join(lines) + "\n"

    def _simple_query(self, sql_text: str, timeout: float) -> tuple[list[str], str, bytes]:
        assert self._sock is not None
        self._sock.settimeout(timeout)
        encoded = sql_text.encode("utf-8") + b"\x00"
        self._sock.sendall(b"Q" + struct.pack("!I", len(encoded) + 4) + encoded)
        rows: list[str] = []
        errors: list[str] = []
        tx_status = b"I"
        while True:
            tag, payload = self._read_msg()
            if tag == b"D":
                ncols = struct.unpack("!H", payload[:2])[0]
                pos = 2
                cols: list[str] = []
                for _ in range(ncols):
                    clen = struct.unpack("!i", payload[pos:pos + 4])[0]
                    pos += 4
                    if clen < 0:
                        cols.append("")
                    else:
                        cols.append(payload[pos:pos + clen].decode("utf-8", errors="replace"))
                        pos += clen
                rows.append("|".join(cols))
            elif tag == b"E":
                errors.append(self._format_error(payload))
            elif tag == b"Z":
                tx_status = payload[:1]
                return rows, "".join(errors), tx_status

    def execute(self, query: str, timeout: float = 130.0) -> tuple[int, str, str]:
        """Run one Simple Query string. Returns (returncode, stdout, stderr)."""
        target = self._current_target()
        if self._sock is not None and self._target != target:
            self.close()
        for attempt in range(2):
            reused = self._sock is not None
            try:
                if not reused:
                    self._connect(target, timeout)
                rows, err, tx_status = self._simple_query(query, timeout)
                if tx_status != b"I":
                    try:
                        _, _, tx_after = self._simple_query("ROLLBACK", 10.0)
                        if tx_after != b"I":
                            self.close()
                    except OSError:
                        self.close()
                if self._sock is not None and _SESSION_STATE_RE.search(query):
                    try:
                        _, reset_err, _ = self._simple_query("RESET ROLE; RESET ALL", 10.0)
                        if reset_err:
                            self.close()
                    except OSError:
                        self.close()
                if err:
                    return 1, "\n".join(rows), err
                return 0, "\n".join(rows), ""
            except (EOFError, ConnectionResetError, BrokenPipeError, OSError) as exc:
                self.close()
                if reused and attempt == 0:
                    continue
                return 1, "", f"PgWire connection error: {exc}\n"
        return 1, "", "PgWire retry exhausted\n"
