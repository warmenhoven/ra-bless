#!/usr/bin/env python3
"""Bless RetroArch's JIT pool on an iOS/tvOS device from a Mac.

On iOS/tvOS 26 TXM devices, R-X pages only execute after a debugger has
written to each 16KB page.  StikDebug does that on-device, but tvOS can
never run it: it depends on LocalDevVPN, and tvOS forbids VPN apps.  So
this does it over the network the way AltServer used to -- attach, answer
RetroArch's brk #0xf00d requests, detach -- leaving the app with a
pre-blessed pool and no further need for a debugger.

It speaks gdb-remote directly rather than driving lldb, which allows the
same 128-writes-per-batch pipelining StikDebug uses; lldb's synchronous
per-call memory write is otherwise the bottleneck over a wireless link.

Local testing (no device needed):
    debugserver 127.0.0.1:2345 --attach=<pid>
    blessd.py --remote 127.0.0.1:2345 --already-attached

Against a device:
    pymobiledevice3 developer debugserver start-server --local-port 2345
    blessd.py --remote 127.0.0.1:2345 --pid <pid>
"""

import argparse
import os
import re
import socket
import sys
import time

BRK_F00D = 0xD43E01A0            # brk #0xf00d
CMD_DETACH = 0
CMD_PREPARE_REGION = 1
CMD_NEW_BREAKPOINTS = 2          # app pushes JS to StikDebug; not ours

# Left to the app's own fault handlers instead of stopping us. A dynarec
# faults constantly by design -- flycast rewrites fastmem accesses from its
# SIGSEGV handler -- and a debugger round trip per fault would make those
# cores unusable. EXC_BREAKPOINT is deliberately absent: that is our brk.
# EXC_SOFTWARE is absent too: the attach's own SIGSTOP comes as one, and an
# iPhone's debugserver that ignores it cannot pause the app ("attached to
# process, but could not pause execution"). Signals stop us instead, and the
# loop hands each back to the app. debugserver only accepts this before
# attaching.
IGNORED_EXCEPTIONS = "EXC_BAD_ACCESS"

PAGE_SIZE = 0x4000
FILL_BYTE = 0x69                 # the byte StikDebug writes
# Measured over WiFi to an iPhone: 128 (StikDebug's choice) gives 3.7k
# pages/s, 2048 gives 22.7k -- this is almost entirely round-trip bound.
# Going much higher risks deadlock: a batch is sent in full before any
# reply is read, so both directions must fit in the socket buffers.
WRITES_PER_BATCH = int(os.environ.get("RA_BLESS_BATCH", "2048"))

# Set RA_BLESS_BATCH_SWEEP=1 (or a comma-separated list) to time several
# batch sizes across one blessing run.
BATCH_SWEEP = os.environ.get("RA_BLESS_BATCH_SWEEP")
if BATCH_SWEEP:
    BATCH_SWEEP = ([int(x) for x in BATCH_SWEEP.split(",")]
                   if "," in BATCH_SWEEP or BATCH_SWEEP.isdigit()
                   and int(BATCH_SWEEP) > 1 else [32, 128, 512, 2048])

REG_X0 = 0x00
REG_X1 = 0x01
REG_X16 = 0x10
REG_PC = 0x20


def log(msg):
    print(msg, flush=True)


class GdbError(Exception):
    pass


class GdbClient:
    """Minimal gdb-remote client, enough to bless pages."""

    def __init__(self, sock, verbose=False):
        self.sock = sock
        self.buf = b""
        self.acks = True
        self.verbose = verbose

    # ---- packet layer ----

    @staticmethod
    def _checksum(payload):
        return sum(payload) & 0xFF

    def _frame(self, payload):
        body = payload.encode()
        return b"$" + body + b"#" + b"%02x" % self._checksum(body)

    def _fill(self):
        chunk = self.sock.recv(65536)
        if not chunk:
            raise GdbError("connection closed by debugserver")
        self.buf += chunk

    def _read_raw_packet(self):
        """Return one packet's payload, consuming acks."""
        while True:
            while not self.buf:
                self._fill()
            if self.buf[:1] in (b"+", b"-"):
                self.buf = self.buf[1:]
                continue
            if self.buf[:1] != b"$":
                # Out-of-band noise; drop a byte and resync.
                self.buf = self.buf[1:]
                continue
            end = self.buf.find(b"#")
            while end == -1 or len(self.buf) < end + 3:
                self._fill()
                end = self.buf.find(b"#")
            payload = self.buf[1:end]
            self.buf = self.buf[end + 3:]
            if self.acks:
                self.sock.sendall(b"+")
            return self._decode(payload).decode(errors="replace")

    @staticmethod
    def _decode(payload):
        """Undo }-escaping and *-run-length encoding."""
        out = bytearray()
        i = 0
        while i < len(payload):
            b = payload[i]
            if b == 0x7D and i + 1 < len(payload):        # '}'
                out.append(payload[i + 1] ^ 0x20)
                i += 2
            elif b == 0x2A and i + 1 < len(payload):      # '*'
                repeat = payload[i + 1] - 29
                if out:
                    out.extend(out[-1:] * repeat)
                i += 2
            else:
                out.append(b)
                i += 1
        return bytes(out)

    def send(self, payload, expect_reply=True):
        if self.verbose:
            log("  -> %s" % payload[:120])
        self.sock.sendall(self._frame(payload))
        if not expect_reply:
            return None
        reply = self._read_raw_packet()
        if self.verbose:
            log("  <- %s" % reply[:120])
        return reply

    def send_batch(self, payloads):
        """Pipeline many packets, then collect their replies."""
        blob = b"".join(self._frame(p) for p in payloads)
        self.sock.sendall(blob)
        return [self._read_raw_packet() for _ in payloads]

    # ---- convenience ----

    def start_no_ack_mode(self):
        if self.send("QStartNoAckMode") == "OK":
            self.acks = False
            return True
        return False

    def read_memory(self, addr, length):
        reply = self.send("m%x,%x" % (addr, length))
        if reply.startswith("E") or not reply:
            raise GdbError("read at 0x%x failed: %r" % (addr, reply))
        return bytes.fromhex(reply)

    def read_register(self, regno):
        reply = self.send("p%x" % regno)
        if not reply or reply.startswith("E"):
            return None
        try:
            return int.from_bytes(bytes.fromhex(reply), "little")
        except ValueError:
            return None


def parse_stop_reply(reply):
    """Pull the tid out of a T packet.

    Split rather than scan: a regex consuming the field separator makes
    every other field unmatchable.
    """
    if not reply.startswith("T"):
        return None
    for field in reply[3:].split(";"):
        key, _, val = field.partition(":")
        if key == "thread":
            return val
    return None


def _write_pages(client, first, start, count, batch_size):
    """Write the fill byte into count pages, batch_size per round trip."""
    done = 0
    while done < count:
        n = min(batch_size, count - done)
        base = start + done
        batch = ["M%x,1:%02x" % (first + (base + i) * PAGE_SIZE, FILL_BYTE)
                 for i in range(n)]
        for i, reply in enumerate(client.send_batch(batch)):
            if reply != "OK":
                raise GdbError("write failed at page %d: %r"
                               % (base + i, reply))
        done += n


def bless_region(client, addr, size):
    """Write one byte into every page so TXM marks them executable."""
    if size == 0:
        return 0
    first = addr & ~(PAGE_SIZE - 1)
    last = (addr + size + PAGE_SIZE - 1) & ~(PAGE_SIZE - 1)
    pages = (last - first) // PAGE_SIZE

    started = time.monotonic()
    if BATCH_SWEEP and pages >= len(BATCH_SWEEP) * 64:
        # Time each batch size on its own slice of the same run: every
        # page is still written exactly once, and comparing within one
        # run avoids blaming the network for a difference between runs.
        share, at = pages // len(BATCH_SWEEP), 0
        for i, batch_size in enumerate(BATCH_SWEEP):
            count = pages - at if i == len(BATCH_SWEEP) - 1 else share
            leg = time.monotonic()
            _write_pages(client, first, at, count, batch_size)
            secs = time.monotonic() - leg
            log("[bless]   batch=%-5d %6d pages in %5.2fs (%6.0f pages/s)"
                % (batch_size, count, secs, count / secs if secs else 0))
            at += count
    else:
        _write_pages(client, first, 0, pages, WRITES_PER_BATCH)

    elapsed = time.monotonic() - started
    log("[bless] %d pages (%.1f MB) at 0x%x in %.2fs (%.0f pages/s)"
        % (pages, pages * PAGE_SIZE / (1024.0 * 1024.0), addr, elapsed,
           pages / elapsed if elapsed else 0))
    return pages


# PASS: a stop that is not our brk, whose signal goes back to the app.
CONTINUE, DETACHED, HALT, PASS = "continue", "detached", "halt", "pass"
SIGSTOP = 0x11


def service_stop(client, reply):
    """Handle one stop.

    Never advance pc unless the command was actually carried out: doing so
    lets the app's brk return as if it had been serviced, reporting success
    for pages that were never blessed.
    """
    tid = parse_stop_reply(reply)
    suffix = ";thread:%s;" % tid if tid else ""

    def advance(pc):
        client.send("P%x=%s%s" % (REG_PC, (pc + 4).to_bytes(8, "little").hex(),
                                  suffix))

    pc = client.read_register(REG_PC)
    if pc is None:
        log("[warn] stop with no pc, continuing: %s" % reply[:80])
        return PASS

    try:
        instr = int.from_bytes(client.read_memory(pc, 4), "little")
    except GdbError as e:
        log("[warn] %s" % e)
        return PASS

    if instr != BRK_F00D:
        log("[bless] stop at 0x%x is not our brk (0x%08x); passing its signal on"
            % (pc, instr))
        return PASS

    cmd = client.read_register(REG_X16)

    if cmd == CMD_PREPARE_REGION:
        addr = client.read_register(REG_X0) or 0
        size = client.read_register(REG_X1) or 0
        if addr == 0 and size != 0:
            log("[error] x0=0 asks us to allocate the region; not implemented")
            return HALT
        bless_region(client, addr, size)
        # universal.js hands the region back in x0.
        client.send("P%x=%s%s" % (REG_X0, addr.to_bytes(8, "little").hex(),
                                  suffix))
        advance(pc)
        return CONTINUE

    if cmd == CMD_DETACH:
        log("[bless] app asked us to detach")
        advance(pc)
        client.send("D")
        return DETACHED

    if cmd == CMD_NEW_BREAKPOINTS:
        log("[error] x16=2 (push script) is a StikDebug feature, not ours")
    else:
        log("[error] unhandled command x16=%r at 0x%x" % (cmd, pc))
    return HALT


def run_session(host=None, port=None, pid=None, already_attached=False,
                verbose=False, on_attached=None, sock=None, stay=True):
    """Attach, service brks until the app detaches us, then return. With stay False, go as
    soon as the app knows a debugger came, as StikDebug does where nothing needs blessing.

    on_attached fires once the target is attached but still stopped, which
    is the only safe moment to tell the app a debugger is really present:
    it must not execute a brk before that, and CS_DEBUGGED is sticky so it
    cannot answer the question itself.
    """
    if sock is None:
        sock = socket.create_connection((host, int(port)), timeout=60)
        log("[bless] connected to %s:%s" % (host, port))
    # A socket handed to us by pymobiledevice3 may be left non-blocking by
    # the asyncio handshake that opened it.
    sock.setblocking(True)
    sock.settimeout(None)
    client = GdbClient(sock, verbose=verbose)

    log("[bless] no-ack mode: %s" % client.start_no_ack_mode())

    if pid is not None:
        if client.send("QSetIgnoredExceptions:" + IGNORED_EXCEPTIONS) != "OK":
            log("[bless] debugserver would not ignore %s; app faults will "
                "stop us" % IGNORED_EXCEPTIONS)
        reply = client.send("vAttach;%x" % pid)
        if not reply.startswith("T"):
            raise GdbError("attach to pid %d refused: %r" % (pid, reply))
        log("[bless] attached to pid %d: %s" % (pid, reply[:60]))
    elif already_attached:
        reply = client.send("?")
        if not reply.startswith("T"):
            raise GdbError("no stopped target: %r" % reply)
        log("[bless] current stop: %s" % reply[:60])
    else:
        raise GdbError("need a pid or already-attached debugserver")

    if on_attached:
        on_attached()
    if not stay:
        log("[bless] nothing to bless on this device: detaching")
        client.send("D")
        return

    # The attach itself stopped the target wherever it happened to be, and
    # that is never a brk: the app only issues one after our ack. Resume
    # rather than reporting it as an unexpected stop.
    reply = client.send("c")

    while True:
        if reply.startswith(("W", "X")):
            log("[bless] target exited (%s)" % reply[:20])
            return 0
        signal, tid = 0, None
        if reply.startswith("T"):
            outcome = service_stop(client, reply)
            if outcome is DETACHED:
                return 0
            if outcome is HALT:
                log("[bless] leaving the app stopped at the brk for inspection")
                return 1
            if outcome is PASS:
                signal, tid = int(reply[1:3], 16), parse_stop_reply(reply)
        # The app's own signal is its to handle, as with no debugger: continuing without it
        # would run the faulting instruction again, and again. It goes to the thread that
        # stopped; a bare C gives it to whichever thread debugserver holds current.
        if signal and signal != SIGSTOP and tid:
            reply = client.send("vCont;C%02x:%s;c" % (signal, tid))
        else:
            reply = client.send("c")


def main():
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--remote", required=True, metavar="HOST:PORT",
                    help="debugserver endpoint")
    ap.add_argument("--pid", type=lambda s: int(s, 0), help="pid to attach to")
    ap.add_argument("--already-attached", action="store_true",
                    help="debugserver was launched with --attach")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    host, _, port = args.remote.rpartition(":")
    if not args.pid and not args.already_attached:
        ap.error("need --pid or --already-attached")
    return run_session(host, port, args.pid, args.already_attached,
                       args.verbose)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except (GdbError, OSError) as e:
        log("[fatal] %s" % e)
        sys.exit(1)
