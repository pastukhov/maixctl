#!/usr/bin/env python3
"""MaixPy IDE protocol client (UART / ide=True mode) without MaixPy IDE.

Implements a subset of the OpenMV/MaixPy binary IDE protocol used by MaixPy IDE:
- query status / firmware version
- upload file (USBDBG_FILE_SAVE)
- run/stop script (USBDBG_SCRIPT_EXEC / USBDBG_SCRIPT_STOP)
- read script stdout buffer (USBDBG_TX_BUF_LEN / USBDBG_TX_BUF)
- download file (helper script + stdout transport)

This is intentionally dependency-light. `pyserial` is only required for real UART use.
"""

from __future__ import annotations

import argparse
import ast
import base64
import hashlib
import os
import struct
import sys
import textwrap
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Protocol


IDE_DBG_CMD_START_FLAG = 0x30
IDE_QUERY_MAGIC = 0xFFEEBBAA
IDE_MAX_PACKET = 64


class Cmd:
    FW_VERSION = 0x80
    FRAME_SIZE = 0x81
    FRAME_DUMP = 0x82
    ARCH_STR = 0x83
    SCRIPT_EXEC = 0x05
    SCRIPT_STOP = 0x06
    FILE_SAVE = 0x07
    FILE_SAVE_STATUS = 0x88
    SCRIPT_RUNNING = 0x87
    TEMPLATE_SAVE = 0x08
    DESCRIPTOR_SAVE = 0x09
    ATTR_READ = 0x8A
    ATTR_WRITE = 0x0B
    SYS_RESET = 0x0C
    FB_ENABLE = 0x0D
    QUERY_STATUS = 0x8D
    TX_BUF_LEN = 0x8E
    TX_BUF = 0x8F


FILE_SAVE_STATUS_TEXT = {
    0: "ok",
    1: "receiving-data",
    2: "no-memory",
    3: "open-file-error",
    4: "write-file-error",
    5: "saving",
    6: "sha256-mismatch",
}


class Transport(Protocol):
    def write(self, data: bytes) -> int: ...

    def read(self, size: int) -> bytes: ...

    def close(self) -> None: ...

    def reset_input_buffer(self) -> None: ...

    def reset_output_buffer(self) -> None: ...


class SerialTransport:
    def __init__(self, port: str, baudrate: int, timeout: float = 0.5):
        try:
            import serial  # type: ignore
        except ImportError as exc:
            raise SystemExit(
                "pyserial is required for UART access. Install with: pip install pyserial"
            ) from exc
        self._serial = serial.Serial(port=port, baudrate=baudrate, timeout=timeout)

    def write(self, data: bytes) -> int:
        return int(self._serial.write(data))

    def read(self, size: int) -> bytes:
        return bytes(self._serial.read(size))

    def close(self) -> None:
        self._serial.close()

    def reset_input_buffer(self) -> None:
        self._serial.reset_input_buffer()

    def reset_output_buffer(self) -> None:
        self._serial.reset_output_buffer()


class FakeTransport:
    """Used by selftest/smoke tests."""

    def __init__(self, scripted_reads: bytes = b""):
        self.writes = bytearray()
        self._reads = bytearray(scripted_reads)

    def write(self, data: bytes) -> int:
        self.writes.extend(data)
        return len(data)

    def read(self, size: int) -> bytes:
        out = self._reads[:size]
        del self._reads[:size]
        return bytes(out)

    def close(self) -> None:
        return None

    def reset_input_buffer(self) -> None:
        self._reads.clear()

    def reset_output_buffer(self) -> None:
        return None


class RawReplClient:
    """Classic MicroPython raw REPL helper (Ctrl-A / Ctrl-D)."""

    def __init__(self, port: str, baudrate: int = 115200):
        self.transport = SerialTransport(port, baudrate, timeout=0.2)

    def close(self) -> None:
        self.transport.close()

    def _read_until(self, marker: bytes, timeout_s: float = 8.0) -> bytes:
        deadline = time.time() + timeout_s
        buf = bytearray()
        while time.time() < deadline:
            chunk = self.transport.read(512)
            if chunk:
                buf.extend(chunk)
                if marker in buf:
                    return bytes(buf)
            else:
                time.sleep(0.02)
        raise TimeoutError(f"timeout waiting for marker {marker!r}")

    def _write_paced(self, data: bytes, chunk: int = 32, sleep_s: float = 0.005) -> None:
        for i in range(0, len(data), chunk):
            self.transport.write(data[i : i + chunk])
            if sleep_s:
                time.sleep(sleep_s)

    def _ensure_prompt(self) -> None:
        self.transport.reset_input_buffer()
        self.transport.reset_output_buffer()
        self.transport.write(b"\r\n")
        try:
            self._read_until(b">>> ", timeout_s=3.0)
            return
        except TimeoutError:
            pass
        self.transport.write(b"\x03\x03")
        self._read_until(b">>> ", timeout_s=10.0)

    def enter_raw(self) -> None:
        self._ensure_prompt()
        self.transport.write(b"\x01")  # Ctrl-A
        self._read_until(b"raw REPL; CTRL-B to exit\r\n>", timeout_s=3.0)

    def exit_raw(self) -> None:
        self.transport.write(b"\x02")  # Ctrl-B
        try:
            self._read_until(b">>> ", timeout_s=3.0)
        except TimeoutError:
            pass

    def _exec_raw_command(self, code: bytes, timeout_s: float = 30.0, stream_stdout_live: bool = False) -> tuple[bytes, bytes]:
        # Some old MaixPy builds lose bytes in raw REPL if script is sent too fast.
        self._write_paced(code)
        if not code.endswith(b"\n"):
            self.transport.write(b"\n")
        self.transport.write(b"\x04")  # Ctrl-D execute

        deadline = time.time() + timeout_s
        recent = bytearray()
        stdout_buf = bytearray()
        stderr_buf = bytearray()
        phase = "ok"

        while time.time() < deadline:
            chunk = self.transport.read(256)
            if not chunk:
                time.sleep(0.02)
                continue
            recent.extend(chunk)

            while True:
                if phase == "ok":
                    if len(recent) < 2:
                        break
                    if recent[:2] != b"OK":
                        raise RuntimeError(f"raw REPL expected 'OK', got {bytes(recent[:16])!r}")
                    del recent[:2]
                    phase = "stdout"
                elif phase == "stdout":
                    idx = recent.find(b"\x04")
                    if idx == -1:
                        if recent:
                            if stream_stdout_live:
                                sys.stdout.buffer.write(recent)
                                sys.stdout.buffer.flush()
                            stdout_buf.extend(recent)
                            recent.clear()
                        break
                    if idx:
                        out_chunk = bytes(recent[:idx])
                        if stream_stdout_live:
                            sys.stdout.buffer.write(out_chunk)
                            sys.stdout.buffer.flush()
                        stdout_buf.extend(out_chunk)
                    del recent[: idx + 1]
                    phase = "stderr"
                elif phase == "stderr":
                    idx = recent.find(b"\x04")
                    if idx == -1:
                        if recent:
                            stderr_buf.extend(recent)
                            recent.clear()
                        break
                    if idx:
                        stderr_buf.extend(recent[:idx])
                    del recent[: idx + 1]
                    phase = "prompt"
                else:  # prompt
                    if b">" in recent:
                        return bytes(stdout_buf), bytes(stderr_buf)
                    break
        raise TimeoutError("timeout waiting for raw REPL command completion")

    def exec(self, code: bytes, timeout_s: float = 30.0, stream_stdout_live: bool = False) -> tuple[bytes, bytes]:
        self.enter_raw()
        try:
            return self._exec_raw_command(code, timeout_s=timeout_s, stream_stdout_live=stream_stdout_live)
        finally:
            self.exit_raw()

    def exec_in_session(self, code: bytes, timeout_s: float = 30.0, stream_stdout_live: bool = False) -> tuple[bytes, bytes]:
        """Execute a command while already inside raw REPL (no enter/exit)."""
        return self._exec_raw_command(code, timeout_s=timeout_s, stream_stdout_live=stream_stdout_live)


@dataclass
class MaixPyIDEClient:
    transport: Transport

    def close(self) -> None:
        self.transport.close()

    def _read_exact(self, size: int, timeout_s: float = 2.0) -> bytes:
        deadline = time.time() + timeout_s
        chunks = bytearray()
        while len(chunks) < size:
            if time.time() > deadline:
                raise TimeoutError(f"timeout while reading {size} bytes (got {len(chunks)})")
            part = self.transport.read(size - len(chunks))
            if not part:
                time.sleep(0.01)
                continue
            chunks.extend(part)
        return bytes(chunks)

    @staticmethod
    def _frame(cmd: int, length: int) -> bytes:
        return bytes([IDE_DBG_CMD_START_FLAG, cmd]) + struct.pack("<I", length)

    def command(self, cmd: int, payload: bytes = b"", response_len: int = 0, timeout_s: float = 2.0) -> bytes:
        self.transport.write(self._frame(cmd, response_len if (cmd & 0x80) else len(payload)))
        if payload:
            self.transport.write(payload)
        if cmd & 0x80:
            return self._read_exact(response_len, timeout_s=timeout_s)
        return b""

    def query_status(self) -> bool:
        raw = self.command(Cmd.QUERY_STATUS, response_len=4)
        (magic,) = struct.unpack("<I", raw)
        return magic == IDE_QUERY_MAGIC

    def fw_version(self) -> tuple[int, int, int]:
        raw = self.command(Cmd.FW_VERSION, response_len=12)
        return struct.unpack("<III", raw)

    def script_running(self) -> bool:
        raw = self.command(Cmd.SCRIPT_RUNNING, response_len=4)
        return struct.unpack("<I", raw)[0] != 0

    def file_save_status(self) -> int:
        raw = self.command(Cmd.FILE_SAVE_STATUS, response_len=4)
        return struct.unpack("<I", raw)[0]

    def tx_buf_len(self) -> int:
        raw = self.command(Cmd.TX_BUF_LEN, response_len=4)
        return struct.unpack("<I", raw)[0]

    def tx_buf_read(self, n: int) -> bytes:
        if n <= 0:
            return b""
        return self.command(Cmd.TX_BUF, response_len=n, timeout_s=max(2.0, n / 10000.0))

    def drain_tx_buf(self, max_bytes: Optional[int] = None) -> bytes:
        n = self.tx_buf_len()
        if max_bytes is not None:
            n = min(n, max_bytes)
        if n <= 0:
            return b""
        return self.tx_buf_read(n)

    def script_exec(self, source: bytes) -> None:
        self.command(Cmd.SCRIPT_EXEC, payload=source, timeout_s=2.0)

    def script_stop(self) -> None:
        self.command(Cmd.SCRIPT_STOP, payload=b"")

    def sys_reset(self) -> None:
        self.command(Cmd.SYS_RESET, payload=b"")

    def file_save(self, remote_path: str, data: bytes, poll_timeout_s: float = 10.0) -> int:
        payload = build_file_save_payload(remote_path, data)
        self.command(Cmd.FILE_SAVE, payload=payload, timeout_s=5.0)
        deadline = time.time() + poll_timeout_s
        last = None
        while time.time() < deadline:
            st = self.file_save_status()
            last = st
            if st not in (1, 5):
                return st
            time.sleep(0.05)
        raise TimeoutError(f"file_save_status timeout; last status={last}")


def pad4(b: bytes) -> bytes:
    rem = len(b) % 4
    if rem == 0:
        return b
    return b + (b"\x00" * (4 - rem))


def build_file_save_payload(remote_path: str, data: bytes) -> bytes:
    if "\x00" in remote_path:
        raise ValueError("remote_path contains NUL byte")
    path_bytes = remote_path.encode("utf-8") + b"\x00"
    body = pad4(path_bytes) + data
    digest = hashlib.sha256(body).digest()
    return digest + body


def status_text(code: int) -> str:
    return FILE_SAVE_STATUS_TEXT.get(code, f"unknown({code})")


def stream_stdout(client: MaixPyIDEClient, duration: Optional[float] = None, idle_break_s: Optional[float] = None) -> None:
    start = time.time()
    last_rx = time.time()
    while True:
        chunk = client.drain_tx_buf()
        if chunk:
            sys.stdout.buffer.write(chunk)
            sys.stdout.buffer.flush()
            last_rx = time.time()
        if duration is not None and time.time() - start >= duration:
            break
        if idle_break_s is not None and (time.time() - last_rx) >= idle_break_s:
            break
        time.sleep(0.03)


def wait_script_end(client: MaixPyIDEClient, timeout_s: float = 30.0) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            running = client.script_running()
        except TimeoutError:
            running = True
        stream_stdout(client, duration=0.1)
        if not running:
            stream_stdout(client, duration=0.3)
            return True
        time.sleep(0.1)
    return False


def connect_client(port: str, baud: int) -> MaixPyIDEClient:
    transport = SerialTransport(port, baud)
    return MaixPyIDEClient(transport)


def try_enter_ide_mode(port: str, repl_baud: int, ide_baud: int, read_buf_len: int = 2048, wait_s: float = 0.35) -> None:
    def _wait_for_prompt(tr: Transport, timeout_s: float = 6.0) -> bool:
        deadline = time.time() + timeout_s
        buf = bytearray()
        while time.time() < deadline:
            chunk = tr.read(512)
            if chunk:
                buf.extend(chunk)
                if b">>> " in buf:
                    return True
            else:
                time.sleep(0.05)
        return False

    t = SerialTransport(port, repl_baud, timeout=0.2)
    try:
        t.reset_input_buffer()
        t.reset_output_buffer()
        # Wake REPL first; some firmwares print a long banner/traceback before prompt.
        t.write(b"\r\n")
        if not _wait_for_prompt(t, timeout_s=3.0):
            t.write(b"\x03\x03")
            _wait_for_prompt(t, timeout_s=8.0)
        lines = [
            "from machine import UART\r\n",
            "repl=UART.repl_uart()\r\n",
            f"repl.init({ide_baud},8,None,1,read_buf_len={read_buf_len},ide=True,from_ide=False)\r\n",
        ]
        for idx, line in enumerate(lines):
            t.write(line.encode("ascii"))
            if idx < len(lines) - 1:
                _wait_for_prompt(t, timeout_s=2.0)
            else:
                time.sleep(0.35)
                _ = t.read(4096)
        time.sleep(wait_s)
    finally:
        t.close()


def ensure_ide_mode(port: str, repl_baud: int, ide_baud: int, auto_enter: bool) -> MaixPyIDEClient:
    client = connect_client(port, ide_baud)
    try:
        if client.query_status():
            return client
    except Exception:
        pass
    client.close()
    if not auto_enter:
        raise SystemExit(
            "Board is not responding to MaixPy IDE protocol. Use --enter-ide or switch the board to ide=True mode first."
        )
    try_enter_ide_mode(port, repl_baud=repl_baud, ide_baud=ide_baud)
    client = connect_client(port, ide_baud)
    if not client.query_status():
        client.close()
        raise SystemExit("Failed to enter IDE mode or query protocol status (magic mismatch).")
    return client


def make_download_script(remote_path: str) -> bytes:
    # Marker-based, chunked base64 output; host reconstructs file from stdout buffer.
    script = textwrap.dedent(
        f"""
        import ubinascii
        _p = {remote_path!r}
        print("__MX_BEGIN__")
        f = open(_p, "rb")
        try:
            while True:
                _c = f.read(192)
                if not _c:
                    break
                print(ubinascii.b2a_base64(_c).decode().strip())
        finally:
            f.close()
        print("__MX_END__")
        """
    ).strip() + "\n"
    return script.encode("utf-8")


def decode_markered_b64_output(text: str, remote_path: str) -> bytes:
    begin = text.find("__MX_BEGIN__")
    end = text.find("__MX_END__")
    if begin == -1 or end == -1 or end <= begin:
        raise RuntimeError(f"download markers not found in script output:\n{text}")
    body = text[begin + len("__MX_BEGIN__") : end]
    out = bytearray()
    for line in body.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("Traceback") or line.startswith("OSError"):
            raise RuntimeError(f"device error while downloading {remote_path}:\n{text}")
        try:
            out.extend(base64.b64decode(line))
        except Exception as exc:
            raise RuntimeError(f"failed to decode base64 line {line!r}") from exc
    return bytes(out)


def _raw_repl_with_uos(port: str, repl_baud: int, timeout_s: float = 10.0) -> RawReplClient:
    rr = RawReplClient(port, repl_baud)
    rr.enter_raw()
    # Old firmware may produce a transient SyntaxError on the first command in raw mode.
    for code in (b"a=0\n", b"import uos\n"):
        try:
            rr.exec_in_session(code, timeout_s=timeout_s)
        except Exception:
            pass
    return rr


def raw_read_file_via_repl_bytes(
    port: str,
    repl_baud: int,
    remote_path: str,
    timeout_s: float = 30.0,
    binary_mode: bool = False,
) -> bytes:
    rr = RawReplClient(port, repl_baud)
    try:
        rr.enter_raw()
        try:
            rr.exec_in_session(b"a=0\n", timeout_s=timeout_s, stream_stdout_live=False)
        except Exception:
            pass
        mode = "rb" if binary_mode else "r"
        out, err = rr.exec_in_session(
            f"f=open({remote_path!r},{mode!r})\n".encode("utf-8"),
            timeout_s=timeout_s,
            stream_stdout_live=False,
        )
        if err:
            raise RuntimeError(err.decode("utf-8", "replace"))
        out_buf = bytearray()
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            out, err = rr.exec_in_session(
                b"print(repr(f.read(128)))\n",
                timeout_s=timeout_s,
                stream_stdout_live=False,
            )
            if err:
                raise RuntimeError(err.decode("utf-8", "replace"))
            text = out.decode("utf-8", "replace").strip()
            try:
                chunk = ast.literal_eval(text)
            except Exception as exc:
                raise RuntimeError(f"failed to parse raw bytes repr: {text!r}") from exc
            if isinstance(chunk, str):
                if chunk == "":
                    break
                out_buf.extend(chunk.encode("utf-8"))
            elif isinstance(chunk, (bytes, bytearray)):
                if len(chunk) == 0:
                    break
                out_buf.extend(chunk)
            else:
                raise RuntimeError(f"unexpected raw chunk type: {type(chunk).__name__}")
        else:
            raise TimeoutError("raw REPL read loop timeout")
        return bytes(out_buf)
    finally:
        try:
            rr.exit_raw()
        except Exception:
            pass
        rr.close()


def download_file_via_raw_repl(
    port: str,
    repl_baud: int,
    remote_path: str,
    local_path: Path,
    timeout_s: float = 30.0,
    binary_mode: bool = False,
) -> None:
    out_buf = raw_read_file_via_repl_bytes(
        port=port,
        repl_baud=repl_baud,
        remote_path=remote_path,
        timeout_s=timeout_s,
        binary_mode=binary_mode,
    )
    local_path.parent.mkdir(parents=True, exist_ok=True)
    local_path.write_bytes(bytes(out_buf))


def raw_fs_listdir(port: str, repl_baud: int, path: str, timeout_s: float = 15.0) -> list[str]:
    rr = _raw_repl_with_uos(port, repl_baud, timeout_s=timeout_s)
    try:
        out, err = rr.exec_in_session(
            f"print(repr(uos.listdir({path!r})))\n".encode("utf-8"),
            timeout_s=timeout_s,
            stream_stdout_live=False,
        )
        if err:
            raise RuntimeError(err.decode("utf-8", "replace"))
        text = out.decode("utf-8", "replace").strip()
        try:
            items = ast.literal_eval(text)
        except Exception as exc:
            raise RuntimeError(f"failed to parse listdir output: {text!r}") from exc
        if not isinstance(items, list):
            raise RuntimeError(f"unexpected listdir type: {type(items).__name__}")
        return [str(x) for x in items]
    finally:
        try:
            rr.exit_raw()
        except Exception:
            pass
        rr.close()


def raw_fs_remove(port: str, repl_baud: int, path: str, timeout_s: float = 15.0) -> str:
    rr = _raw_repl_with_uos(port, repl_baud, timeout_s=timeout_s)
    try:
        code = textwrap.dedent(
            f"""
            try:
                uos.remove({path!r})
                print("REMOVED_FILE")
            except Exception as _e1:
                try:
                    uos.rmdir({path!r})
                    print("REMOVED_DIR")
                except Exception as _e2:
                    print("ERROR")
                    print(repr(_e2))
            """
        ).strip() + "\n"
        out, err = rr.exec_in_session(code.encode("utf-8"), timeout_s=timeout_s, stream_stdout_live=False)
        if err:
            raise RuntimeError(err.decode("utf-8", "replace"))
        lines = [ln.strip() for ln in out.decode("utf-8", "replace").splitlines() if ln.strip()]
        if not lines:
            raise RuntimeError("empty response from raw rm helper")
        if lines[0] == "REMOVED_FILE":
            return "file"
        if lines[0] == "REMOVED_DIR":
            return "dir"
        if lines[0] == "ERROR":
            detail = lines[1] if len(lines) > 1 else "unknown error"
            raise RuntimeError(detail)
        raise RuntimeError(f"unexpected rm helper output: {lines!r}")
    finally:
        try:
            rr.exit_raw()
        except Exception:
            pass
        rr.close()


def raw_fs_mkdir(port: str, repl_baud: int, path: str, timeout_s: float = 15.0) -> None:
    rr = _raw_repl_with_uos(port, repl_baud, timeout_s=timeout_s)
    try:
        out, err = rr.exec_in_session(
            f"uos.mkdir({path!r})\n".encode("utf-8"),
            timeout_s=timeout_s,
            stream_stdout_live=False,
        )
        if err:
            raise RuntimeError(err.decode("utf-8", "replace"))
        if out.strip():
            # mkdir normally produces no stdout in raw REPL
            text = out.decode("utf-8", "replace").strip()
            if text:
                raise RuntimeError(f"unexpected mkdir output: {text!r}")
    finally:
        try:
            rr.exit_raw()
        except Exception:
            pass
        rr.close()


def raw_fs_stat(port: str, repl_baud: int, path: str, timeout_s: float = 15.0) -> dict[str, int]:
    rr = _raw_repl_with_uos(port, repl_baud, timeout_s=timeout_s)
    try:
        out, err = rr.exec_in_session(
            f"print(repr(uos.stat({path!r})))\n".encode("utf-8"),
            timeout_s=timeout_s,
            stream_stdout_live=False,
        )
        if err:
            raise RuntimeError(err.decode("utf-8", "replace"))
        text = out.decode("utf-8", "replace").strip()
        try:
            st = ast.literal_eval(text)
        except Exception as exc:
            raise RuntimeError(f"failed to parse stat output: {text!r}") from exc
        if not isinstance(st, tuple) or len(st) < 7:
            raise RuntimeError(f"unexpected stat result: {st!r}")
        mode = int(st[0])
        size = int(st[6])
        return {"mode": mode, "size": size}
    finally:
        try:
            rr.exit_raw()
        except Exception:
            pass
        rr.close()


def raw_repl_stat_size(port: str, repl_baud: int, remote_path: str, timeout_s: float = 10.0) -> Optional[int]:
    rr = RawReplClient(port, repl_baud)
    try:
        rr.enter_raw()
        try:
            rr.exec_in_session(b"import uos\n", timeout_s=timeout_s)
        except Exception:
            pass
        out, err = rr.exec_in_session(
            f"print(uos.stat({remote_path!r})[6])\n".encode("utf-8"),
            timeout_s=timeout_s,
            stream_stdout_live=False,
        )
        if err:
            text = err.decode("utf-8", "replace")
            if "ENOENT" in text:
                return None
            raise RuntimeError(text)
        txt = out.decode("utf-8", "replace").strip()
        return int(txt)
    finally:
        try:
            rr.exit_raw()
        except Exception:
            pass
        rr.close()


def upload_file_via_raw_repl(
    port: str,
    repl_baud: int,
    remote_path: str,
    data: bytes,
    timeout_s: float = 30.0,
    binary_mode: bool = False,
) -> None:
    rr = RawReplClient(port, repl_baud)
    try:
        rr.enter_raw()
        try:
            rr.exec_in_session(b"import uos\n", timeout_s=timeout_s)
        except Exception:
            pass
        mode = "wb" if binary_mode else "w"
        out, err = rr.exec_in_session(
            f"f=open({remote_path!r},{mode!r})\n".encode("utf-8"),
            timeout_s=timeout_s,
            stream_stdout_live=False,
        )
        if err:
            raise RuntimeError(err.decode("utf-8", "replace"))
        # Chunk commands to keep raw REPL stable on old firmware.
        if binary_mode:
            for i in range(0, len(data), 64):
                chunk = data[i : i + 64]
                cmd = f"f.write({chunk!r})\n".encode("utf-8")
                out, err = rr.exec_in_session(cmd, timeout_s=timeout_s, stream_stdout_live=False)
                if err:
                    raise RuntimeError(err.decode("utf-8", "replace"))
        else:
            text = data.decode("utf-8")
            for i in range(0, len(text), 96):
                chunk = text[i : i + 96]
                cmd = f"f.write({chunk!r})\n".encode("utf-8")
                out, err = rr.exec_in_session(cmd, timeout_s=timeout_s, stream_stdout_live=False)
                if err:
                    raise RuntimeError(err.decode("utf-8", "replace"))
        out, err = rr.exec_in_session(b"f.close()\n", timeout_s=timeout_s, stream_stdout_live=False)
        if err:
            raise RuntimeError(err.decode("utf-8", "replace"))
    finally:
        try:
            rr.exit_raw()
        except Exception:
            pass
        rr.close()


def download_file_via_script(client: MaixPyIDEClient, remote_path: str, local_path: Path, timeout_s: float = 30.0) -> None:
    client.script_exec(make_download_script(remote_path))
    deadline = time.time() + timeout_s
    buf = bytearray()
    while time.time() < deadline:
        buf.extend(client.drain_tx_buf())
        try:
            running = client.script_running()
        except TimeoutError:
            running = True
        if not running:
            time.sleep(0.2)
            buf.extend(client.drain_tx_buf())
            break
        time.sleep(0.05)
    text = buf.decode("utf-8", errors="replace")
    out = decode_markered_b64_output(text, remote_path)
    local_path.parent.mkdir(parents=True, exist_ok=True)
    local_path.write_bytes(bytes(out))


def cmd_ping(args: argparse.Namespace) -> int:
    client = ensure_ide_mode(args.port, args.repl_baud, args.baud, args.enter_ide)
    try:
        ok = client.query_status()
        print("ok" if ok else "bad-magic")
        return 0 if ok else 2
    finally:
        client.close()


def cmd_version(args: argparse.Namespace) -> int:
    client = ensure_ide_mode(args.port, args.repl_baud, args.baud, args.enter_ide)
    try:
        v = client.fw_version()
        print(f"{v[0]}.{v[1]}.{v[2]}")
        return 0
    finally:
        client.close()


def cmd_upload(args: argparse.Namespace) -> int:
    data = Path(args.local).read_bytes()
    client = ensure_ide_mode(args.port, args.repl_baud, args.baud, args.enter_ide)
    ide_status = None
    try:
        ide_status = client.file_save(args.remote, data, poll_timeout_s=args.timeout)
        print(f"upload status: {ide_status} ({status_text(ide_status)})")
    finally:
        client.close()
    if ide_status != 0 and not args.raw_fallback:
        return 3

    if args.verify:
        try:
            size = raw_repl_stat_size(args.port, args.repl_baud, args.remote, timeout_s=min(args.timeout, 10.0))
        except Exception as exc:
            print(f"[verify-failed] {exc}", file=sys.stderr)
            size = None
        if size == len(data) and ide_status == 0:
            print(f"[verify] remote size ok: {size}")
            return 0
        if not args.raw_fallback:
            print(f"[verify] remote size mismatch: got {size}, expected {len(data)}", file=sys.stderr)
            return 3
        print(f"[ide-upload-invalid] remote size={size}, expected={len(data)}; using raw-repl fallback", file=sys.stderr)
    elif ide_status == 0:
        return 0

    use_raw_binary = bool(args.raw_binary)
    if not use_raw_binary:
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            use_raw_binary = True
    upload_file_via_raw_repl(
        args.port,
        args.repl_baud,
        args.remote,
        data,
        timeout_s=args.timeout,
        binary_mode=use_raw_binary,
    )
    if args.verify:
        size = raw_repl_stat_size(args.port, args.repl_baud, args.remote, timeout_s=min(args.timeout, 10.0))
        if size != len(data):
            print(f"[raw-upload-verify] size mismatch: got {size}, expected {len(data)}", file=sys.stderr)
            return 3
        suffix = ", binary" if use_raw_binary else ""
        print(f"[raw-upload] ok (size={size}{suffix})")
    else:
        print("[raw-upload] done")
    return 0


def cmd_download(args: argparse.Namespace) -> int:
    client = ensure_ide_mode(args.port, args.repl_baud, args.baud, args.enter_ide)
    try:
        try:
            download_file_via_script(client, args.remote, Path(args.local), timeout_s=args.timeout)
            print(f"saved to {args.local}")
            return 0
        except Exception as exc:
            if not args.raw_fallback:
                raise
            print(f"[ide-download-failed] {exc}", file=sys.stderr)
    finally:
        client.close()
    download_file_via_raw_repl(
        args.port,
        args.repl_baud,
        args.remote,
        Path(args.local),
        timeout_s=args.timeout,
        binary_mode=bool(args.raw_binary),
    )
    suffix = ", binary" if args.raw_binary else ""
    print(f"saved to {args.local} (raw-repl fallback{suffix})")
    return 0


def cmd_fs_ls(args: argparse.Namespace) -> int:
    path = args.path or "/flash"
    items = raw_fs_listdir(args.port, args.repl_baud, path, timeout_s=args.timeout)
    for name in items:
        print(name)
    return 0


def cmd_fs_cat(args: argparse.Namespace) -> int:
    data = raw_read_file_via_repl_bytes(
        port=args.port,
        repl_baud=args.repl_baud,
        remote_path=args.remote,
        timeout_s=args.timeout,
        binary_mode=bool(args.raw_binary),
    )
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(data)
        suffix = " (binary)" if args.raw_binary else ""
        print(f"saved to {args.out}{suffix}")
        return 0
    if args.raw_binary:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
        return 0
    sys.stdout.write(data.decode("utf-8", "replace"))
    return 0


def cmd_fs_rm(args: argparse.Namespace) -> int:
    kind = raw_fs_remove(args.port, args.repl_baud, args.path, timeout_s=args.timeout)
    print(f"removed {kind}: {args.path}")
    return 0


def cmd_fs_mkdir(args: argparse.Namespace) -> int:
    raw_fs_mkdir(args.port, args.repl_baud, args.path, timeout_s=args.timeout)
    print(f"created dir: {args.path}")
    return 0


def cmd_fs_stat(args: argparse.Namespace) -> int:
    st = raw_fs_stat(args.port, args.repl_baud, args.path, timeout_s=args.timeout)
    # POSIX-ish mode bits are not guaranteed, but common MicroPython ports use dir bit 0x4000.
    kind = "dir" if (st["mode"] & 0x4000) else "file"
    print(f"path: {args.path}")
    print(f"type: {kind}")
    print(f"size: {st['size']}")
    print(f"mode: 0x{st['mode']:04x}")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    source = Path(args.script).read_bytes() if args.script else args.code.encode("utf-8")
    client = ensure_ide_mode(args.port, args.repl_baud, args.baud, args.enter_ide)
    try:
        client.script_exec(source)
        if args.follow:
            ok = wait_script_end(client, timeout_s=args.timeout)
            return 0 if ok else 4
        return 0
    finally:
        client.close()


def cmd_run_file(args: argparse.Namespace) -> int:
    code = f'execfile("{args.remote}")\n'.encode("utf-8")
    client = ensure_ide_mode(args.port, args.repl_baud, args.baud, args.enter_ide)
    try:
        client.script_exec(code)
        if args.follow:
            ok = wait_script_end(client, timeout_s=args.timeout)
            return 0 if ok else 4
        return 0
    finally:
        client.close()


def cmd_stop(args: argparse.Namespace) -> int:
    client = ensure_ide_mode(args.port, args.repl_baud, args.baud, args.enter_ide)
    try:
        client.script_stop()
        stream_stdout(client, duration=0.5)
        print("\n[stopped]")
        return 0
    finally:
        client.close()


def cmd_tail(args: argparse.Namespace) -> int:
    client = ensure_ide_mode(args.port, args.repl_baud, args.baud, args.enter_ide)
    try:
        deadline = time.time() + args.timeout if args.timeout else None
        while True:
            chunk = client.drain_tx_buf()
            if chunk:
                sys.stdout.buffer.write(chunk)
                sys.stdout.buffer.flush()
            if deadline and time.time() > deadline:
                break
            time.sleep(0.03)
        return 0
    finally:
        client.close()


def cmd_debug(args: argparse.Namespace) -> int:
    local = Path(args.local_script)
    remote = args.remote
    client = ensure_ide_mode(args.port, args.repl_baud, args.baud, args.enter_ide)
    try:
        st = client.file_save(remote, local.read_bytes(), poll_timeout_s=args.timeout)
        print(f"[upload] {st} ({status_text(st)})", file=sys.stderr)
        if st != 0:
            return 3
        client.script_exec(f'execfile("{remote}")\n'.encode("utf-8"))
        got_output = False
        start_mono = time.monotonic()
        try:
            while True:
                chunk = client.drain_tx_buf()
                if chunk:
                    got_output = True
                    sys.stdout.buffer.write(chunk)
                    sys.stdout.buffer.flush()
                try:
                    running = client.script_running()
                except TimeoutError:
                    running = True
                if not running and not chunk:
                    stream_stdout(client, duration=0.2)
                    break
                if args.raw_fallback and not got_output:
                    # Some old firmwares accept FILE_SAVE but do not execute file ops via SCRIPT_EXEC.
                    # If nothing arrived shortly, drop to raw REPL fallback.
                    if time.monotonic() - start_mono > 2.5:
                        print("[debug] no IDE output, switching to raw REPL fallback", file=sys.stderr)
                        break
                time.sleep(0.03)
        except KeyboardInterrupt:
            print("\n[ctrl-c] stop requested", file=sys.stderr)
            client.script_stop()
            stream_stdout(client, duration=0.5)
            return 0
        if got_output or not args.raw_fallback:
            return 0
    finally:
        client.close()
    rr = RawReplClient(args.port, args.repl_baud)
    try:
        try:
            print("[debug] raw REPL fallback executing local script", file=sys.stderr)
            rr.exec(local.read_bytes(), timeout_s=args.timeout, stream_stdout_live=True)
        except KeyboardInterrupt:
            try:
                rr.transport.write(b"\x03\x03")
            except Exception:
                pass
            print("\n[ctrl-c] raw repl interrupt sent", file=sys.stderr)
    finally:
        rr.close()
    return 0


def cmd_selftest(_args: argparse.Namespace) -> int:
    fake = FakeTransport(scripted_reads=struct.pack("<I", IDE_QUERY_MAGIC))
    client = MaixPyIDEClient(fake)
    assert client.query_status() is True
    expected = bytes([IDE_DBG_CMD_START_FLAG, Cmd.QUERY_STATUS]) + struct.pack("<I", 4)
    assert bytes(fake.writes) == expected, (fake.writes, expected)

    payload = build_file_save_payload("/flash/main.py", b"print(1)\n")
    digest = payload[:32]
    body = payload[32:]
    assert hashlib.sha256(body).digest() == digest
    assert body.startswith(pad4(b"/flash/main.py\x00"))
    print("selftest: ok")
    return 0


def add_common_serial_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--port", required=False, help="Serial port, e.g. /dev/ttyUSB0")
    p.add_argument("--baud", type=int, default=1500000, help="IDE mode UART baudrate (default: 1500000)")
    p.add_argument("--repl-baud", type=int, default=115200, help="Normal REPL baudrate used before --enter-ide")
    p.add_argument("--enter-ide", action="store_true", help="Try to switch board from normal REPL into ide=True mode first")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="MaixPy IDE UART protocol client (without MaixPy IDE)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("selftest", help="Run protocol unit smoke tests (no hardware)")
    sp.set_defaults(func=cmd_selftest)

    sp = sub.add_parser("ping", help="Check MaixPy IDE protocol magic")
    add_common_serial_args(sp)
    sp.set_defaults(func=cmd_ping)

    sp = sub.add_parser("version", help="Get firmware version via IDE protocol")
    add_common_serial_args(sp)
    sp.set_defaults(func=cmd_version)

    sp = sub.add_parser("upload", help="Upload local file to board via USBDBG_FILE_SAVE")
    add_common_serial_args(sp)
    sp.add_argument("local", help="Local file path")
    sp.add_argument("remote", help="Remote device path (e.g. /flash/main.py)")
    sp.add_argument("--timeout", type=float, default=15.0)
    sp.add_argument(
        "--raw-fallback",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Fallback to raw REPL upload if IDE upload fails or verification mismatch is detected",
    )
    sp.add_argument(
        "--verify",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Verify uploaded file by checking remote size via raw REPL",
    )
    sp.add_argument(
        "--raw-binary",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Force raw REPL fallback to use binary mode (wb + bytes chunks). Auto-enabled for non-UTF-8 files.",
    )
    sp.set_defaults(func=cmd_upload)

    sp = sub.add_parser("download", help="Download remote file via helper script + TX buffer")
    add_common_serial_args(sp)
    sp.add_argument("remote", help="Remote device path (e.g. /flash/main.py)")
    sp.add_argument("local", help="Local output path")
    sp.add_argument("--timeout", type=float, default=30.0)
    sp.add_argument(
        "--raw-fallback",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Fallback to classic raw REPL if IDE SCRIPT_EXEC helper fails",
    )
    sp.add_argument(
        "--raw-binary",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Use binary mode in raw REPL fallback (rb + bytes repr decoding)",
    )
    sp.set_defaults(func=cmd_download)

    sp = sub.add_parser("fs-ls", help="List directory via raw REPL (uos.listdir)")
    add_common_serial_args(sp)
    sp.add_argument("path", nargs="?", default="/flash", help="Remote directory path (default: /flash)")
    sp.add_argument("--timeout", type=float, default=15.0)
    sp.set_defaults(func=cmd_fs_ls)

    sp = sub.add_parser("fs-cat", help="Read remote file via raw REPL")
    add_common_serial_args(sp)
    sp.add_argument("remote", help="Remote file path")
    sp.add_argument("--out", help="Save output to local path instead of stdout")
    sp.add_argument("--timeout", type=float, default=30.0)
    sp.add_argument(
        "--raw-binary",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Read file in binary mode (rb). Without this, reads as text mode.",
    )
    sp.set_defaults(func=cmd_fs_cat)

    sp = sub.add_parser("fs-rm", help="Remove remote file or empty dir via raw REPL")
    add_common_serial_args(sp)
    sp.add_argument("path", help="Remote file or empty directory path")
    sp.add_argument("--timeout", type=float, default=15.0)
    sp.set_defaults(func=cmd_fs_rm)

    sp = sub.add_parser("fs-mkdir", help="Create remote directory via raw REPL")
    add_common_serial_args(sp)
    sp.add_argument("path", help="Remote directory path")
    sp.add_argument("--timeout", type=float, default=15.0)
    sp.set_defaults(func=cmd_fs_mkdir)

    sp = sub.add_parser("fs-stat", help="Show remote file/dir stat via raw REPL")
    add_common_serial_args(sp)
    sp.add_argument("path", help="Remote file or directory path")
    sp.add_argument("--timeout", type=float, default=15.0)
    sp.set_defaults(func=cmd_fs_stat)

    sp = sub.add_parser("run", help="Execute inline code or local script via USBDBG_SCRIPT_EXEC")
    add_common_serial_args(sp)
    g = sp.add_mutually_exclusive_group(required=True)
    g.add_argument("--script", help="Local script file to send")
    g.add_argument("--code", help="Inline code string to send")
    sp.add_argument("--follow", action="store_true", help="Follow output until script finishes")
    sp.add_argument("--timeout", type=float, default=30.0)
    sp.set_defaults(func=cmd_run)

    sp = sub.add_parser("run-file", help='Execute remote file with execfile("/path")')
    add_common_serial_args(sp)
    sp.add_argument("remote", help="Remote path on device")
    sp.add_argument("--follow", action="store_true")
    sp.add_argument("--timeout", type=float, default=30.0)
    sp.set_defaults(func=cmd_run_file)

    sp = sub.add_parser("stop", help="Stop currently running script")
    add_common_serial_args(sp)
    sp.set_defaults(func=cmd_stop)

    sp = sub.add_parser("tail", help="Read stdout buffer from device")
    add_common_serial_args(sp)
    sp.add_argument("--timeout", type=float, default=0.0, help="Stop after N seconds (0 = run forever)")
    sp.set_defaults(func=cmd_tail)

    sp = sub.add_parser("debug", help="Upload script, run it, and stream output (simple debug loop)")
    add_common_serial_args(sp)
    sp.add_argument("local_script", help="Local script to upload")
    sp.add_argument("--remote", default="/flash/main.py", help="Remote path to upload to (default: /flash/main.py)")
    sp.add_argument("--timeout", type=float, default=30.0)
    sp.add_argument(
        "--raw-fallback",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Fallback to raw REPL execfile when IDE SCRIPT_EXEC produces no output",
    )
    sp.set_defaults(func=cmd_debug)

    return p


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "cmd", None) != "selftest" and not getattr(args, "port", None):
        parser.error("--port is required for this command")
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
