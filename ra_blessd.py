#!/usr/bin/env python3
"""Bless service for RetroArch's JIT pool on iOS/tvOS 26 TXM devices.

Advertises _ra-bless._tcp on Bonjour and waits.  It discovers nothing and
polls nothing: RetroArch is the one that knows it needs blessing, so it
finds this service and asks, the way AltKit asked AltServer.  Same shape,
except AltServer only had to convince the kernel a debugger existed --
under TXM we have to actually write to every page.

Per request: work out which paired device the caller is on, open a
debugserver channel to it, attach to the pid, ack so the app knows a
debugger is really there (it must not execute brk until then), then
service its brks and detach when it says to.

One-time setup per Apple TV:

    pymobiledevice3 remote pair              # separate from Xcode pairing
    sudo pymobiledevice3 remote tunneld      # tunnels; leave running

Then just leave this running:

    ra-blessd.py
    ra-blessd.py --doctor                    # check the setup
"""

import argparse
import asyncio
import json
import os
import pathlib
import plistlib
import re
import shutil
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from blessd import GdbError, log, run_session          # noqa: E402

from pymobiledevice3.services.dvt.instruments.dvt_provider import (  # noqa: E402
    DvtProvider)
from pymobiledevice3.services.dvt.instruments.process_control import (  # noqa: E402
    ProcessControl)
from pymobiledevice3.services.mobile_image_mounter import (  # noqa: E402
    PersonalizedImageMounter)
from pymobiledevice3.tunneld.api import (  # noqa: E402
    get_tunneld_device_by_udid, get_tunneld_devices)

SERVICE_TYPE = "_ra-bless._tcp.local."
DEFAULT_PORT = 51820
DEBUGPROXY = "com.apple.internal.dt.remote.debugproxy"
# Bump when the wire format or the brk protocol changes, and KEEP the old
# entries: the helper is one file on a Mac, while the app needs rebuilding
# and reinstalling on every device, so the helper is the side that carries
# compatibility. It can only ever serve versions it already knows, though,
# so an app newer than the helper is still an error.
SUPPORTED = (1,)
TUNNELD = "http://127.0.0.1:49151"
DDI_ROOT = pathlib.Path("/Library/Developer/DeveloperDiskImages")
DDI_REPO = ("https://raw.githubusercontent.com/DeveloperDiskImages/"
            "DeveloperDiskImages/main/PersonalizedImages")
DDI_PLATFORMS = ("tvOS_DDI", "iOS_DDI")
DDI_CACHE = pathlib.Path.home() / ".ra-bless" / "ddi"


class BlessError(Exception):
    pass


def tunneld_map():
    """{udid: [tunnel entries]} as tunneld currently sees things."""
    try:
        with urllib.request.urlopen(TUNNELD, timeout=5) as r:
            data = json.load(r)
    except Exception as e:
        raise BlessError("cannot reach tunneld (%s) -- is it running?" % why(e))

    if not data:
        raise BlessError("tunneld knows no devices -- is the device paired "
                         "and awake?")
    return data


def _identity_files(manifest_path, board_id, chip_id):
    """(image, trustcache) paths named by the matching build identity."""
    try:
        parsed = plistlib.loads(manifest_path.read_bytes())
    except Exception:
        return None
    for identity in parsed.get("BuildIdentities", []):
        try:
            if (int(identity["ApBoardID"], 0) != board_id
                    or int(identity["ApChipID"], 0) != chip_id):
                continue
        except (KeyError, TypeError, ValueError):
            continue
        files = identity.get("Manifest", {})
        image = files.get("PersonalizedDMG", {}).get("Info", {}).get("Path")
        cache = files.get("LoadableTrustCache", {}).get("Info", {}).get("Path")
        if image and cache:
            return image, cache
    return None


def _download(url, dest):
    if dest.exists() and dest.stat().st_size:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    with urllib.request.urlopen(url, timeout=120) as r, open(tmp, "wb") as f:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
    tmp.rename(dest)
    return dest


def fetch_ddi(board_id, chip_id):
    """Download a Developer Disk Image for this device.

    Apple's signing server personalizes whatever image it is given, so a
    community-hosted copy works exactly like Xcode's -- which is what makes
    this usable without a Mac.
    """
    for platform in DDI_PLATFORMS:
        base = "%s/%s/Restore" % (DDI_REPO, platform)
        root = DDI_CACHE / platform / "Restore"
        try:
            manifest = _download(base + "/BuildManifest.plist",
                                 root / "BuildManifest.plist")
        except Exception as e:
            log("[serve]   cannot fetch %s manifest (%s)" % (platform, why(e)))
            continue
        names = _identity_files(manifest, board_id, chip_id)
        if not names:
            continue
        image_name, cache_name = names
        log("[serve]   downloading %s from %s (once)" % (image_name, platform))
        try:
            image = _download("%s/%s" % (base, image_name), root / image_name)
            cache = _download("%s/%s" % (base, cache_name), root / cache_name)
        except Exception as e:
            raise BlessError("could not download the Developer Disk Image "
                             "(%s)" % why(e))
        return image, cache, manifest
    return None


def find_ddi(board_id, chip_id):
    """Locate an Xcode-installed Developer Disk Image for this device.

    The community images pymobiledevice3's auto-mount downloads cover no
    Apple TV board at all, but Xcode ships a tvOS set that does. Xcode
    itself need not be running -- these files are world-readable.
    """
    for manifest in sorted(DDI_ROOT.glob("*_DDI/Restore/BuildManifest.plist")):
        try:
            parsed = plistlib.loads(manifest.read_bytes())
        except Exception:
            continue
        for identity in parsed.get("BuildIdentities", []):
            try:
                if (int(identity["ApBoardID"], 0) != board_id
                        or int(identity["ApChipID"], 0) != chip_id):
                    continue
            except (KeyError, TypeError, ValueError):
                continue
            files = identity.get("Manifest", {})
            image = files.get("PersonalizedDMG", {}).get("Info", {}).get("Path")
            cache = files.get("LoadableTrustCache", {}).get("Info", {}).get(
                "Path")
            if image and cache:
                root = manifest.parent
                return root / image, root / cache, manifest
    return None


async def ensure_ddi(rsd):
    """Mount a Developer Disk Image if the device has none.

    Without one the device offers neither debugserver nor instruments.
    This is not one-time setup: the mount does not survive a reboot.
    """
    if DEBUGPROXY in _offered_services(rsd):
        return False

    log("[serve]   no debugserver on the device; it needs a "
        "Developer Disk Image")
    async with PersonalizedImageMounter(rsd) as mounter:
        ids = await mounter.query_personalization_identifiers()
    board, chip = ids["BoardId"], ids["ChipID"]

    # Prefer a locally installed image; fall back to downloading one.
    found = find_ddi(board, chip) or fetch_ddi(board, chip)
    if not found:
        raise BlessError(
            "no Developer Disk Image is available for this device "
            "(board 0x%x, chip 0x%x) -- not installed locally, and none "
            "published for it" % (board, chip))

    image, trust_cache, manifest = found
    log("[serve]   mounting %s" % image.name)
    async with PersonalizedImageMounter(rsd) as mounter:
        await mounter.mount(image, manifest, trust_cache)
    log("[serve]   mounted")
    return True


async def prepared_rsd(udid):
    """A device connection that is guaranteed to offer debugserver."""
    rsd = await asyncio.wait_for(get_tunneld_device_by_udid(udid), timeout=30)
    if rsd is None:
        raise BlessError("tunneld lost device %s" % udid)
    if not await asyncio.wait_for(ensure_ddi(rsd), timeout=300):
        return rsd
    # The service list came from the RSD handshake, so reconnect to see
    # what the device offers now.
    rsd = await asyncio.wait_for(get_tunneld_device_by_udid(udid), timeout=30)
    if rsd is None or DEBUGPROXY not in _offered_services(rsd):
        raise BlessError("mounted a Developer Disk Image but the device "
                         "still does not offer %s" % DEBUGPROXY)
    return rsd


async def resolve_device(peer_ip, bundle_id, pid, udids):
    """Work out which paired device the caller is.

    tunneld reports whichever address it reached the device on, which is
    usually a tunnel-side IPv6 address rather than the LAN address the app
    calls us from, so matching on it only sometimes works. When it does
    not, ask the devices themselves which is running that pid -- pids are
    not unique across devices, so this must be confirmed, not assumed.
    """
    data = tunneld_map()
    allowed = [u for u in data if not udids or u in udids]
    if not allowed:
        raise BlessError("none of the paired devices match --udid")

    # One allowed device is no proof either: a device that is not allowed asks the
    # same way, and its pid may be another process here.
    matches = [u for u in allowed
               if any(e.get("interface") == peer_ip for e in data[u])]
    if len(matches) == 1:
        return matches[0]

    for udid in allowed:
        try:
            rsd = await prepared_rsd(udid)
            async with DvtProvider(rsd) as dvt, ProcessControl(dvt) as pc:
                found = await asyncio.wait_for(
                    pc.process_identifier_for_bundle_identifier(bundle_id),
                    timeout=60)
        except Exception as e:
            log("[serve]   %s: cannot ask (%s)" % (udid, why(e)))
            continue
        if found == pid:
            return udid

    raise BlessError("no paired device reports pid %d running %s"
                     % (pid, bundle_id))


def txm_by_table(model, os_version):
    """StikDebug's table (ProcessInfo+TXM.swift), as ShadowMask and its lldb script have it:
    whether the device needs its pages blessed. A model number reads as StikDebug reads it,
    "14,2" as 14.2 and "14,10" as 14.1."""
    major_os = int(os_version.split(".")[0])
    if major_os >= 27:
        return model not in ("iPad8,11", "iPad8,12")
    if major_os < 26:
        return False
    match = re.match(r"(iPhone|iPad|AppleTV)(\d+),(\d+)$", model)
    if not match:
        return True
    kind, major, minor = match[1], int(match[2]), int(match[3])
    # StikDebug has no Apple TV; the Apple TV with the A15, its first TXM, is AppleTV14,1.
    if kind == "AppleTV":
        return major >= 14
    return major + minor / 10 ** len(str(minor)) >= (14.5 if kind == "iPad" else 14.2)


def needs_blessing(model, os_version):
    """RA_BLESS_TXM=1 or 0 says; else the table, and an unknown device is blessed."""
    forced = os.environ.get("RA_BLESS_TXM")
    if forced in ("0", "1"):
        return forced == "1"
    try:
        return txm_by_table(model or "", os_version or "")
    except ValueError:
        return True


async def open_debug_channel(udid):
    """Open a debugserver channel to a device.

    Talking to the service directly is why there is no local port forward
    here: the forward exists so an external lldb can connect, and our
    gdb-remote client is in-process.
    """
    # prepared_rsd guarantees debugserver is offered, which also matters
    # because the check-in handshake ends in an unbounded read: a device
    # that accepts the connection and says nothing would just hang.
    rsd = await prepared_rsd(udid)

    # Developer services skip the RSD check-in. debugserver switches to
    # gdb-remote straight after connecting, so the generic check-in's
    # second read waits for a plist that never comes.
    conn = await asyncio.wait_for(
        rsd.start_lockdown_developer_service(DEBUGPROXY), timeout=60)
    # pymobiledevice3 10 hands the connection over unopened, with its socket; 11 opens
    # it and keeps the socket behind its asyncio streams.
    if hasattr(conn, "start"):
        await conn.start()
    raw = getattr(conn, "socket", None) or conn.writer.get_extra_info("socket")
    # asyncio owns that socket and refuses to let it block, so take our own
    # descriptor for the gdb-remote client to drive synchronously.
    return (socket.socket(fileno=os.dup(raw.fileno())),
            getattr(rsd, "product_type", ""), getattr(rsd, "product_version", ""))


def _offered_services(rsd):
    try:
        return rsd._require_peer_info()["Services"].keys()
    except Exception:
        return []


class BlessHandler(socketserver.StreamRequestHandler):
    """One request: {"bundle_id": ..., "pid": N} -> attach, ack, service."""

    timeout = 30

    def handle(self):
        """Always answer something.

        If we die without replying, the app just sees the connection drop
        and reports that we never answered, which says nothing about why.
        """
        try:
            self.serve()
        except Exception:
            import traceback
            log("[serve] %s: unhandled error\n%s"
                % (self.client_address[0], traceback.format_exc()))
            self.reply(error="internal error, see helper output")

    def serve(self):
        peer = self.client_address[0]
        try:
            req = json.loads(self.rfile.readline(4096) or b"{}")
        except (ValueError, OSError) as e:
            log("[serve] %s: bad request (%s)" % (peer, e))
            self.reply(error="bad request")
            return

        bundle_id, pid = req.get("bundle_id"), req.get("pid")
        log("[serve] %s: asked to bless pid %r of %r" % (peer, pid, bundle_id))
        if not bundle_id or not isinstance(pid, int):
            self.reply(error="need bundle_id and integer pid")
            return

        speaks = req.get("version")
        if speaks not in SUPPORTED:
            newer = isinstance(speaks, int) and speaks > max(SUPPORTED)
            self.reply(error="protocol mismatch: RetroArch speaks %r, this "
                             "helper speaks %s -- update %s"
                             % (speaks, ", ".join(map(str, SUPPORTED)),
                                "this helper" if newer else "RetroArch"))
            log("[serve] %s: protocol mismatch (app %r, helper %s)"
                % (peer, speaks, list(SUPPORTED)))
            return
        self.protocol = speaks

        try:
            udid = asyncio.run(resolve_device(peer, bundle_id, pid,
                                             self.server.udids))
            log("[serve] %s: device %s, opening debugserver" % (peer, udid))
            sock, model, version = asyncio.run(open_debug_channel(udid))
            stay = needs_blessing(model, version)
            log("[serve] %s: %s on %s: %s" % (peer, model, version,
                "blesses" if stay else "needs no blessing"))
        except Exception as e:
            log("[serve] %s: %s" % (peer, why(e)))
            self.reply(error=why(e))
            return

        log("[serve] %s: attaching to pid %d" % (peer, pid))
        try:
            # Attach first, ack second: the app must not execute a brk
            # until a debugger is genuinely attached, and the ack is the
            # only trustworthy signal of that (CS_DEBUGGED is sticky).
            # It stays buffered while the target is stopped by the attach.
            run_session(sock=sock, pid=pid,
                        on_attached=lambda: self.reply(ok=True),
                        verbose=self.server.verbose, stay=stay)
            log("[serve] %s: done, JIT should be live" % peer)
        except (GdbError, OSError) as e:
            log("[serve] %s: bless failed: %s" % (peer, e))
            self.reply(error=str(e))
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def reply(self, ok=False, error=None):
        if getattr(self, "_replied", False):
            return
        self._replied = True
        version = getattr(self, "protocol", max(SUPPORTED))
        msg = ({"ok": True, "version": version} if ok else
               {"ok": False, "version": version, "error": error})
        try:
            self.wfile.write((json.dumps(msg) + "\n").encode())
            self.wfile.flush()
        except OSError:
            pass


class BlessServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def local_addresses():
    """Addresses to publish, minus loopback and link-local.

    Publishing them explicitly matters off macOS: there, mDNSResponder
    already answers for <host>.local, but where python-zeroconf is the only
    responder an SRV record pointing at a hostname nothing resolves is
    useless to the Apple TV.
    """
    import ifaddr
    addrs = []
    for adapter in ifaddr.get_adapters():
        for ip in adapter.ips:
            if not ip.is_IPv4:
                continue
            a = ip.ip
            if a.startswith(("127.", "169.254.")):
                continue
            addrs.append(a)
    return addrs


def advertise(port):
    """Announce the service; returns a function that withdraws it, and the addresses.

    On macOS the system's mDNSResponder announces it. It owns UDP 5353 there, and a
    unicast query -- what an iPhone sends to refresh a record it has cached -- reaches
    only one of the programs sharing the port, never python-zeroconf: a device then
    resolves the service only while its cache still holds the first announcement.
    """
    host = socket.gethostname().split(".")[0]
    addrs = local_addresses()
    versions = "versions=" + ",".join(map(str, SUPPORTED))
    if sys.platform == "darwin" and shutil.which("dns-sd"):
        proc = subprocess.Popen(
            ["dns-sd", "-R", host, SERVICE_TYPE[:-len(".local.")], "local", str(port),
             versions], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return proc.terminate, addrs
    from zeroconf import ServiceInfo, Zeroconf
    zc = Zeroconf()
    info = ServiceInfo(SERVICE_TYPE, "%s.%s" % (host, SERVICE_TYPE),
                       port=port, parsed_addresses=addrs,
                       properties={"versions": ",".join(map(str, SUPPORTED))},
                       server="%s.local." % host)
    zc.register_service(info, allow_name_change=True)

    def withdraw():
        zc.unregister_service(info)
        zc.close()
    return withdraw, addrs


def why(e):
    """Some pymobiledevice3 exceptions stringify to nothing."""
    return str(e) or type(e).__name__


def doctor(udids):
    try:
        from importlib.metadata import version
        log("pymobiledevice3: %s" % version("pymobiledevice3"))
    except Exception as e:
        log("pymobiledevice3: NOT USABLE (%s)" % why(e))
        return 1

    # Pairing records resolve via ~$SUDO_USER, so plain `sudo tunneld` shares
    # them with you -- but `sudo -i`, `su` and LaunchDaemons land in
    # /var/root and silently see no pairing at all.
    from pymobiledevice3.osu.os_utils import get_os_utils
    home = get_os_utils().get_homedir() / ".pymobiledevice3"
    log("pairing records:  %s%s"
        % (home, "" if home.exists() else "   (does not exist yet)"))

    try:
        devices = asyncio.run(get_tunneld_devices())
    except Exception as e:
        log("tunneld:         NOT REACHABLE (%s)" % why(e))
        log("                 start with: sudo pymobiledevice3 remote tunneld")
        return 1

    if not devices:
        log("tunneld:         running, but no devices")
        log("                 pair with: pymobiledevice3 remote pair")
        return 1

    log("tunneld:         running, %d device(s)" % len(devices))
    try:
        with urllib.request.urlopen(TUNNELD, timeout=5) as r:
            raw = json.load(r)
    except Exception:
        raw = {}
    for udid, entries in raw.items():
        if udids and udid not in udids:
            continue
        for e in entries:
            log("  %s at %s" % (udid, e.get("interface", "?")))
    log("")
    log("RetroArch is matched to a device by the address it calls from,")
    log("so one of those addresses must be your Apple TV.")
    return 0


def main():
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--udid", action="append", default=[],
                    help="restrict to these devices")
    ap.add_argument("--doctor", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    if args.doctor:
        return doctor(args.udid)

    server = BlessServer(("0.0.0.0", args.port), BlessHandler)
    server.udids = args.udid
    server.verbose = args.verbose

    withdraw, addrs = advertise(args.port)
    log("[serve] advertising %s on port %d at %s"
        % (SERVICE_TYPE, args.port, ", ".join(addrs) or "no usable address!"))

    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        withdraw()
        server.shutdown()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
