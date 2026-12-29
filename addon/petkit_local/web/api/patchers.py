"""Applying and removing the on-device binary patches.

The endpoints are thin; the work is `_patcher_apply` / `_patcher_remove`, which
run detached from the request because a run takes minutes (it waits out device
reboots) and narrate every step onto the hub, since from the UI's side this is
a multi-minute silent operation otherwise.

Both compose rather than overwrite: the final step rewrites the device's
`app_init.sh` wrapper from the FULL active set, so removing one patcher leaves
the others working.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from aiohttp import web

from petkit_local.patchers.cacert import (
    PATCHER_INFO as CACERT_PATCHER, load_our_cert, patch_ca_bundle,
)
from petkit_local.patchers.camera import PATCHER_INFO as CAMERA_PATCHER
from petkit_local.patchers.cloud import PATCHER_INFO as CLOUD_PATCHER, patch_cloud
from petkit_local.patchers.common import (
    DEVICE_HTTPD_PORT, STOP_HTTPD_COMMAND, TALK_SINK_NAME, TALK_SINK_SCRIPT,
    app_init_wrapper_path,
    RELOCATED_SYSLIB_CONFIG_KEY, build_patch_state_cmd, build_wrapper_remove_cmd,
    cleanup_staged, detect_patch_storage_dir,
    download_from_device, ensure_space_for, generate_app_init_wrapper, md5hex,
    parse_patch_state,
    patched_file_path, patcher_device_files, run_cmd_capture, send_run_cmd,
    stage_file, wait_for_heartbeat,
)
from petkit_local.patchers.mqtt import PATCHER_INFO as MQTT_PATCHER, patch_ctrl
from petkit_local.patchers.no_nfc import (
    BLE_PATCHED_NAME, CTRL_PATCHED_NAME, PATCHER_INFO as NO_NFC_PATCHER,
    patch_ble, patch_ctrl_nfc,
)
from petkit_local.patchers.ssh import (
    AUTHKEYS_STAGED_NAME,
    PATCHER_INFO as SSH_PATCHER, build_install_commands as ssh_install_commands,
    ARCH_TO_BINARY as SSH_ARCH_TO_BINARY,
    DBKEY_RESERVE_BYTES, dropbear_path_for,
)
from petkit_local.patchers.talk import PATCHER_INFO as TALK_PATCHER
from petkit_local.patchers.verify import assert_download_plausible, elf_arch
from petkit_local.web.api._common import _device_or_404, _json_body

if TYPE_CHECKING:
    from petkit_local.devices.base import Device
    from petkit_local.devices.registry import DeviceRegistry
    from petkit_local.web.hub import EventHub

log = logging.getLogger(__name__)


#: One lock per device id, so patcher runs on the same device serialise. They
#: share the device's `STOP_HTTPD_COMMAND`, its /system writes and its reboot, none
#: of which tolerate a second run interleaving.
_PATCHER_LOCKS: dict[int, asyncio.Lock] = {}

#: `(time.monotonic(), answered)` of the last installed-patches check per device.
#: Deliberately not persisted: after a restart the record is unproven again.
_VERIFIED: dict[int, tuple[float, bool]] = {}

#: Devices whose check is running now.
_VERIFYING: set[int] = set()

#: Opening the tab re-reads the device at most this often. Failed attempts count
#: too, otherwise the reload that reports one would start the next.
VERIFY_INTERVAL = 300.0
VERIFY_TIMEOUT = 60.0

ALL_PATCHERS: dict[str, dict[str, Any]] = {
    p["id"]: p for p in [
        MQTT_PATCHER, CLOUD_PATCHER, CACERT_PATCHER, CAMERA_PATCHER,
        SSH_PATCHER, TALK_PATCHER, NO_NFC_PATCHER,
    ]
}


async def api_patcher_status(request: web.Request) -> web.Response:
    """Per-patcher status for a device: `{"patchers", "device_ip", "supported"}`.

    Only Ingenic Linux devices can be patched at all; anything else answers
    `supported: False` with no patchers rather than a 400. The MQTT patcher is
    reported as active-and-`greyed` while the device holds an MQTT session,
    because a live session is proof the patch took regardless of what was
    recorded.

    `active_patchers` is only what we last wrote. A factory reset wipes /system
    without telling us, so the first look also starts a read-only check that
    corrects the record. `verify` says how far to trust this answer:
    "checking", "verified", or "unverified" (offline, or it did not answer).
    """
    d = _device_or_404(request)
    if not d.is_next_gen:
        return web.json_response({"patchers": {}, "device_ip": "", "supported": False})

    verify = _start_verify_if_due(d, request.app)
    active = _get_active_patchers(d)
    result: dict[str, dict[str, Any]] = {}
    for pid, pinfo in ALL_PATCHERS.items():
        applied = pid in active
        status = "applied" if applied else "not applied"
        if pid == "mqtt" and d.mqtt_connected:
            status = "active (MQTT connected)"
        entry: dict[str, Any] = {
            "id": pid,
            "name": pinfo["name"],
            "description": pinfo["description"],
            "status": status,
            "applied": applied,
            "unavailable": "",
            "greyed": pid == "mqtt" and d.mqtt_connected,
            # What to warn about before we know the model. The actual gate at
            # apply time uses the measured size of the patched file, which is
            # smaller on every model we have measured.
            "needs_bytes": pinfo["needs_bytes"],
        }
        if pinfo.get("needs_pubkey"):
            entry["needs_pubkey"] = True
            entry["ssh_pubkey"] = d.config.get("ssh_pubkey", "")
        result[pid] = entry
    return web.json_response({"patchers": result, "device_ip": d.state.get("ip", ""), "supported": True,
                              "verify": verify})


async def api_patcher_apply(request: web.Request) -> web.Response:
    """Start applying or removing a patcher; answers `{ok, patcher, action}`.

    The 200 means "accepted", not "done": a run takes minutes (it waits out
    device reboots), so it is spawned as a tracked background task and reports
    progress as `patcher` events on the hub, which the UI follows over the
    WebSocket. Failures land there too, never in this response.
    """
    reg = request.app["registry"]
    hub = request.app["hub"]
    d = _device_or_404(request)
    did = d.petkit_id

    if not d.is_next_gen:
        return web.json_response(
            {"error": "patchers only supported on Linux devices"}, status=400)

    body = await _json_body(request)

    patcher_id = body.get("patcher")
    action = body.get("action", "apply")
    if patcher_id not in ALL_PATCHERS:
        return web.json_response({"error": f"unknown patcher: {patcher_id}"}, status=400)
    # SSH needs a public key. Accept it in the request, persist it on the device
    # config so a re-apply after an OTA does not ask again, and validate it
    # before spawning a background task that would fail minutes later.
    pubkey = body.get("pubkey", "").strip() or d.config.get("ssh_pubkey", "")
    if patcher_id == "ssh" and action != "remove":
        if not pubkey:
            return web.json_response({"error": "paste your SSH public key"}, status=400)
        if not any(pubkey.startswith(t) for t in ("ssh-rsa ", "ecdsa-sha2-", "ssh-ed25519 ")):
            return web.json_response({"error": "not a recognised SSH public key format"}, status=400)
        d.config["ssh_pubkey"] = pubkey
        reg.save()

    device_ip = d.state.get("ip", "")
    if not device_ip:
        return web.json_response({"error": "device IP not known - wait for a state_report"}, status=400)

    api_url = request.app["cfg"].get("api_url", "")
    if not api_url:
        return web.json_response({"error": "api_url not configured"}, status=500)

    # Extract host:port from api_url for the device to wget from
    parsed = urlparse(api_url)
    download_base = f"http://{parsed.hostname}:{parsed.port or 80}/patcher/download/{did}"

    # Launch as a background task — the UI tracks progress via WS events. A
    # patcher run outlives its request by minutes (it sleeps between device
    # reboots), so it must be pinned and drained at shutdown, not orphaned.
    async def _run() -> None:
        """Drive one patcher run, reporting progress and failure over the hub.

        Cancellation is re-raised after logging it: this task is drained at
        shutdown, and swallowing CancelledError would hang the drain.
        """
        try:
            # One run at a time per device. Two concurrent runs would race over
            # `STOP_HTTPD_COMMAND` — which stops every httpd, whatever its port — and
            # each would tear down the other's file server mid-transfer.
            lock = _PATCHER_LOCKS.setdefault(did, asyncio.Lock())
            if lock.locked():
                hub.publish("patcher", did,
                            f"[{patcher_id}] waiting for the running patcher to finish...")
            async with lock:
                try:
                    if action == "remove":
                        await _patcher_remove(d, patcher_id, device_ip, download_base,
                                              hub, request.app)
                    else:
                        await _patcher_apply(d, patcher_id, device_ip, download_base,
                                             hub, request.app)
                finally:
                    # A run refused halfway (no space, a conflict) never reaches
                    # the reboot that would have ended the /tmp file server.
                    await send_run_cmd(d, STOP_HTTPD_COMMAND, request.app.get("bridge"))
        except asyncio.CancelledError:
            hub.publish("patcher", did, f"[{patcher_id}] cancelled (shutting down)")
            raise
        except Exception as e:
            log.exception("Patcher %s %s failed for device %d", patcher_id, action, did)
            hub.publish("patcher", did, f"[{patcher_id}] FAILED: {e}")

    # Imported in the call rather than at module scope: `panel.py` owns the
    # background-task set this pins the run to, and it imports this module for
    # its route table — so the dependency only runs one way at import time.
    from petkit_local.web.panel import _spawn_background  # noqa: PLC0415

    _spawn_background(request.app, _run(), name=f"patcher-{patcher_id}-{action}-{did}")
    hub.publish("patcher", did, f"[{patcher_id}] {action} started")
    return web.json_response({"ok": True, "patcher": patcher_id, "action": action})


#: The probe's whole command, a constant: nothing from the request reaches the
#: device's shell. Every part only reads (`cat`, `id`, `uname`, `md5sum` — all
#: present on the stripped busybox these boxes ship), and the only things it
#: leaves behind are in tmpfs, so a reboot clears them.
PROBE_COMMAND = (
    "id; uname -a; cat /proc/uptime; cat /proc/mtd; cat /proc/mounts; "
    "md5sum /app/bin/ble /app/bin/ctrl"
)

#: Long enough for a heartbeat device: one ~10s poll to collect the command,
#: then the capture's own polling of the /tmp httpd.
PROBE_TIMEOUT = 90.0


async def _run_probe(d: Device, device_ip: str, hub: EventHub, app: Any) -> None:
    """Run `PROBE_COMMAND` once and narrate its output onto the hub.

    Answers the question every device write depends on — does `run_cmd`
    execute on THIS model, and can its output be read back — before anything
    is written. `send_run_cmd` is confirmed on a T5 only; a model where it is
    silently ignored would otherwise surface as a patcher that "completes" and
    changes nothing.

    Shares the patcher lock because both use a temporary busybox httpd and
    `STOP_HTTPD_COMMAND` cannot target a port: a probe and a patcher run interleaved
    would each tear down the other's file server.
    """
    did = d.petkit_id
    bridge = app.get("bridge")
    lock = _PATCHER_LOCKS.setdefault(did, asyncio.Lock())
    if lock.locked():
        hub.publish("patcher", did, "[probe] waiting for the running patcher to finish...")
    async with lock:
        hub.publish("patcher", did, "[probe] read-only probe started (no device write)")
        try:
            text = await run_cmd_capture(d, device_ip, PROBE_COMMAND,
                                         bridge=bridge, timeout=PROBE_TIMEOUT)
        finally:
            # The capture leaves its /tmp httpd listening; nothing the probe
            # started should outlive it.
            await send_run_cmd(d, STOP_HTTPD_COMMAND, bridge)
        if text is None:
            hub.publish("patcher", did,
                        f"[probe] FAILED: no answer within {PROBE_TIMEOUT:.0f}s — run_cmd "
                        "may not execute on this model, or the device cannot be reached")
            return
        for line in text.splitlines() or ["(empty output)"]:
            hub.publish("patcher", did, f"[probe] {line}")
        hub.publish("patcher", did, "[probe] done (read-only; a reboot clears what it touched)")


async def api_device_probe(request: web.Request) -> web.Response:
    """Start the read-only probe; its output arrives over the hub as `[probe]` lines."""
    hub = request.app["hub"]
    d = _device_or_404(request)
    device_ip = d.state.get("ip", "")
    if not device_ip:
        return web.json_response({"error": "device IP not known - wait for a state_report"}, status=400)

    # Imported in the call for the same reason as in `api_patcher_apply`.
    from petkit_local.web.panel import _spawn_background  # noqa: PLC0415

    async def _run() -> None:
        try:
            await _run_probe(d, device_ip, hub, request.app)
        except asyncio.CancelledError:
            hub.publish("patcher", d.petkit_id, "[probe] cancelled (shutting down)")
            raise
        except Exception as e:
            log.exception("Probe failed for device %d", d.petkit_id)
            hub.publish("patcher", d.petkit_id, f"[probe] FAILED: {e}")

    _spawn_background(request.app, _run(), name=f"probe-{d.petkit_id}")
    return web.json_response({"ok": True})


def _get_active_patchers(d: Device) -> set[str]:
    """The patchers recorded as installed. This is our bookkeeping, not the
    device's state; `_sync_active_patchers` is what makes the two agree."""
    return set(d.config.get("active_patchers", []))


def _save_active_patchers(d: Device, active: set[str], registry: DeviceRegistry) -> None:
    """Record the active patcher set on the device and persist it."""
    d.config["active_patchers"] = sorted(active)
    registry.save()


async def _sync_active_patchers(d: Device, device_ip: str, bridge: Any,
                                registry: DeviceRegistry, *,
                                timeout: float = VERIFY_TIMEOUT) -> bool:
    """Correct the recorded patcher set from what the device really holds.

    Works both ways. A factory reset leaves patches recorded that are gone, and
    a patch installed over SSH or by the Android tool is missing from the record
    until the next wrapper rewrite silently drops it.

    The same read marks a relocated-flash unit, whose wrapper stops the stock
    init from restoring a partition map it can no longer boot. Every wrapper we
    write for such a unit has to keep doing that.

    Returns:
        Whether the device answered. Without an answer the record is untouched:
        unknown is not "nothing installed".
    """
    files = sorted({f for p in ALL_PATCHERS.values() for f in patcher_device_files(p, d)})
    text = await run_cmd_capture(d, device_ip, build_patch_state_cmd(files, d),
                                 bridge=bridge, timeout=timeout)
    installed = parse_patch_state(text, ALL_PATCHERS, d)
    _VERIFIED[d.petkit_id] = (time.monotonic(), installed is not None)
    if installed is None:
        return False
    if (text and "keep_bootargs.sh" in text and "update_bootargs.sh" in text
            and not d.config.get(RELOCATED_SYSLIB_CONFIG_KEY)):
        d.config[RELOCATED_SYSLIB_CONFIG_KEY] = True
        registry.save()
    recorded = _get_active_patchers(d)
    if installed != recorded:
        log.warning("Device %d: recorded patches %s, but the device holds %s; record corrected",
                    d.petkit_id, sorted(recorded), sorted(installed))
        _save_active_patchers(d, installed, registry)
    return True


async def _run_verify(d: Device, device_ip: str, hub: EventHub, app: Any) -> None:
    """Check the installed patches once, then tell the panel to reload.

    Holds the patcher lock for the reason `_run_probe` does. The httpd is always
    killed afterwards: it serves /tmp, which holds the Wi-Fi password.
    """
    bridge = app.get("bridge")
    answered = False
    try:
        async with _PATCHER_LOCKS.setdefault(d.petkit_id, asyncio.Lock()):
            try:
                answered = await _sync_active_patchers(d, device_ip, bridge, app["registry"])
            finally:
                await send_run_cmd(d, STOP_HTTPD_COMMAND, bridge)
    finally:
        _VERIFYING.discard(d.petkit_id)
    hub.publish("patcher", d.petkit_id,
                "[verify] done - installed patches read from the device" if answered
                else "[verify] FAILED: the device did not answer; showing the last record")


def _start_verify_if_due(d: Device, app: web.Application) -> str:
    """Start `_run_verify` unless one is recent or impossible; returns the state."""
    did = d.petkit_id
    if did in _VERIFYING:
        return "checking"
    device_ip = d.state.get("ip", "")
    last = _VERIFIED.get(did)
    settled = "verified" if last and last[1] else "unverified"
    # A held lock is a patcher run, a probe or a check. The first re-reads the
    # device itself, and none of them can share its httpd.
    lock = _PATCHER_LOCKS.get(did)
    if lock is not None and lock.locked():
        return settled
    if last and time.monotonic() - last[0] < VERIFY_INTERVAL:
        return settled
    if not device_ip or not d.online:
        return "unverified"

    # Imported in the call for the same reason as in `api_patcher_apply`.
    from petkit_local.web.panel import _spawn_background  # noqa: PLC0415

    # Marked before the task runs, so a second request cannot start another.
    _VERIFYING.add(did)
    _spawn_background(app, _run_verify(d, device_ip, app["hub"], app), name=f"patch-verify-{did}")
    return "checking"


def _ctrl_conflict(patcher_id: str, active: set[str]) -> str | None:
    """The installed patch that also replaces /app/bin/ctrl, by display name.
    Stacking the two would leave whichever mount runs last and hide the other."""
    if patcher_id == "no_nfc" and "mqtt" in active:
        return "MQTT"
    if patcher_id == "mqtt" and "no_nfc" in active:
        return "no-NFC"
    return None


async def _patcher_apply(d: Device, patcher_id: str, device_ip: str, download_base: str,
                         hub: EventHub, app: web.Application) -> None:
    """Download the target file from the device, patch it, and put it back.

    Runs detached from the request (see `api_patcher_apply`) and narrates every
    step onto the hub, because from the UI's side this is a multi-minute silent
    operation otherwise. The `asyncio.sleep`s are the device's side of the
    handshake: each step waits out roughly one delivery-plus-execution interval
    before assuming the previous one ran. Over the heartbeat that includes the
    device's ~10s poll; over MQTT the command is pushed immediately and the wait
    is only execution time, so the sleeps are conservative rather than wrong.
    The binary is fetched over a temporary busybox httpd the device is told to
    start, and which is killed again even if patching raises.

    The final step rewrites /system/app_init.sh from the FULL active set and
    reboots, so patchers compose instead of overwriting each other.
    """
    did = d.petkit_id
    reg = app["registry"]
    P = f"[{patcher_id}]"
    conflict = _ctrl_conflict(patcher_id, _get_active_patchers(d))
    if conflict:
        hub.publish("patcher", did,
                    f"{P} FAILED: remove the {conflict} patch first — both replace ctrl")
        return
    # Which transport each run_cmd takes is decided per command by
    # `send_run_cmd`: a device that has joined MQTT stops polling the heartbeat
    # entirely, and the queue it used to be given would never be drained.
    bridge = app.get("bridge")
    cfg = app.get("cfg", {})
    data_dir = cfg.get("data_dir", "/data") if "data_dir" in cfg else "/data"
    storage_dir = await detect_patch_storage_dir(d, device_ip, bridge=bridge)
    reg.save()
    # The wrapper is regenerated from the whole recorded set. Without knowing what
    # the device holds that could drop a patch, or the guard a relocated-flash
    # unit cannot boot without, so no answer means no write.
    if not await _sync_active_patchers(d, device_ip, bridge, reg):
        hub.publish("patcher", did,
                    f"{P} FAILED: the device did not report its installed patches; "
                    "nothing was changed")
        return
    wrapper_path = app_init_wrapper_path(d)
    conflict = _ctrl_conflict(patcher_id, _get_active_patchers(d))
    if conflict:
        hub.publish("patcher", did,
                    f"{P} FAILED: the device already holds the {conflict} patch, "
                    "which also replaces ctrl; remove it first")
        return

    if patcher_id in ("mqtt", "cloud", "cacert"):
        hub.publish("patcher", did, f"{P} starting temp httpd on device...")
        await send_run_cmd(d, f"busybox httpd -p {DEVICE_HTTPD_PORT} -h /app/bin &", bridge)
        await asyncio.sleep(12)

        try:
            if patcher_id == "mqtt":
                hub.publish("patcher", did, f"{P} downloading ctrl from device...")
                binary = await download_from_device(device_ip, "ctrl")
                assert_download_plausible(binary, "ctrl")
                hub.publish("patcher", did, f"{P} downloaded ctrl ({len(binary)} bytes)")
                patched, offset = patch_ctrl(binary)
                hub.publish("patcher", did, f"{P} patched at offset 0x{offset:x} (md5={md5hex(patched)[:12]})")
                staged_name = "ctrl_patched"
                device_path = patched_file_path(staged_name, d)
            elif patcher_id == "cloud":
                hub.publish("patcher", did, f"{P} downloading cloud from device...")
                binary = await download_from_device(device_ip, "cloud")
                assert_download_plausible(binary, "cloud")
                hub.publish("patcher", did, f"{P} downloaded cloud ({len(binary)} bytes)")
                patched, applied = patch_cloud(binary)
                names = ", ".join(a["name"] for a in applied if a["status"] == "applied")
                hub.publish("patcher", did, f"{P} applied {len(applied)} patches: {names}")
                staged_name = "cloud_patched"
                device_path = patched_file_path(staged_name, d)
            else:
                hub.publish("patcher", did, f"{P} downloading ca.crt from device...")
                ca_data = await download_from_device(device_ip, "ca.crt")
                assert_download_plausible(ca_data, "ca.crt")
                hub.publish("patcher", did, f"{P} downloaded ca.crt ({len(ca_data)} bytes)")
                our_cert = load_our_cert(data_dir)
                patched = patch_ca_bundle(ca_data, our_cert)
                hub.publish("patcher", did, f"{P} appended our cert ({len(patched)} bytes)")
                staged_name = "ca_patched.crt"
                device_path = patched_file_path(staged_name, d)
        finally:
            # The space probe starts its OWN httpd on a different port, and
            # `STOP_HTTPD_COMMAND` cannot target one — so the download server has to
            # be gone before the probe runs, not merely before we finish.
            await send_run_cmd(d, STOP_HTTPD_COMMAND, bridge)

        # Only now, with the patched bytes in hand, is the exact requirement
        # known. Checking before staging means a device that cannot fit the
        # write is left completely untouched.
        hub.publish("patcher", did, f"{P} checking free space on device...")
        hub.publish("patcher", did, f"{P} " + await ensure_space_for(
            d, device_ip, write_bytes=len(patched),
            targets=[device_path, wrapper_path], bridge=bridge,
            mount=storage_dir))

        stage_file(staged_name, patched, did)
        hub.publish("patcher", did, f"{P} uploading {staged_name} to device...")
        await asyncio.sleep(12)

        await send_run_cmd(d, f"wget -q -O {device_path} {download_base}/{staged_name} && chmod +x {device_path}", bridge)
        await asyncio.sleep(12)
        cleanup_staged(staged_name, did)
        hub.publish("patcher", did, f"{P} file uploaded to {device_path}")

    elif patcher_id == "ssh":
        pubkey = d.config.get("ssh_pubkey", "")
        if not pubkey:
            hub.publish("patcher", did, f"{P} FAILED: no public key configured")
            return

        hub.publish("patcher", did, f"{P} starting temp httpd on device...")
        await send_run_cmd(d, f"busybox httpd -p {DEVICE_HTTPD_PORT} -h /app/bin &", bridge)
        await asyncio.sleep(12)

        try:
            hub.publish("patcher", did, f"{P} downloading ctrl header to detect CPU...")
            ctrl_head = await download_from_device(device_ip, "ctrl")
            arch = elf_arch(ctrl_head)
            if not arch or arch not in SSH_ARCH_TO_BINARY:
                hub.publish("patcher", did,
                            f"{P} FAILED: ctrl is not a recognised architecture "
                            f"({arch or 'not an ELF'})")
                return
            bin_name = SSH_ARCH_TO_BINARY[arch]
            hub.publish("patcher", did, f"{P} device is {arch}, using {bin_name}")
        finally:
            await send_run_cmd(d, STOP_HTTPD_COMMAND, bridge)
            await asyncio.sleep(2)

        bin_path = dropbear_path_for(arch)
        with open(bin_path, "rb") as f:
            dropbear = f.read()

        authkeys = (pubkey.strip() + "\n").encode()
        ssh_paths = patcher_device_files(SSH_PATCHER, d)
        hub.publish("patcher", did, f"{P} checking free space on device...")
        hub.publish("patcher", did, f"{P} " + await ensure_space_for(
            d, device_ip, write_bytes=len(dropbear) + len(authkeys) + DBKEY_RESERVE_BYTES,
            targets=[*ssh_paths, wrapper_path],
            bridge=bridge, mount=storage_dir))

        stage_file(bin_name, dropbear, did)
        stage_file(AUTHKEYS_STAGED_NAME, authkeys, did)
        hub.publish("patcher", did, f"{P} staged {bin_name} + authorized_keys for download")

        cmds = ssh_install_commands(download_base, bin_name, d)
        for i, cmd in enumerate(cmds, 1):
            hub.publish("patcher", did, f"{P} step {i}/{len(cmds)}: {cmd[:80]}...")
            await send_run_cmd(d, cmd, bridge)
            if not await wait_for_heartbeat(d, timeout=30):
                hub.publish("patcher", did, f"{P} step {i} timed out (device may not have polled)")
            await asyncio.sleep(12)

        cleanup_staged(bin_name, did)
        cleanup_staged(AUTHKEYS_STAGED_NAME, did)
        hub.publish("patcher", did, f"{P} dropbear installed, SSH should be reachable now")

    elif patcher_id == "talk":
        # Nothing to download or patch — the sink is a small stock-shell script
        # we ship. Install it ONCE into the patch store (persistent, cf. dropbear)
        # rather than regenerating it in /tmp at boot; the wrapper below only
        # starts the listener that runs it. The device fetches it from our staging
        # server, the same proven-unchanged path the wrapper itself takes.
        sink = TALK_SINK_SCRIPT.encode()
        sink_path = patched_file_path(TALK_SINK_NAME, d)
        hub.publish("patcher", did, f"{P} checking free space on device...")
        hub.publish("patcher", did, f"{P} " + await ensure_space_for(
            d, device_ip, write_bytes=len(sink),
            targets=[sink_path, wrapper_path], bridge=bridge, mount=storage_dir))

        stage_file(TALK_SINK_NAME, sink, did)
        hub.publish("patcher", did, f"{P} uploading sink script to {sink_path}...")
        await send_run_cmd(
            d,
            f"wget -q -O {sink_path} {download_base}/{TALK_SINK_NAME} && "
            f"chmod +x {sink_path}",
            bridge,
        )
        if not await wait_for_heartbeat(d, timeout=30):
            hub.publish("patcher", did, f"{P} sink upload timed out - staged file kept for retry")
        else:
            await asyncio.sleep(15)
            cleanup_staged(TALK_SINK_NAME, did)

    elif patcher_id == "no_nfc":
        hub.publish("patcher", did, f"{P} starting temp httpd on device...")
        await send_run_cmd(d, f"busybox httpd -p {DEVICE_HTTPD_PORT} -h /app/bin &", bridge)
        await asyncio.sleep(12)
        try:
            hub.publish("patcher", did, f"{P} downloading ble and ctrl from device...")
            ble_bin = await download_from_device(device_ip, "ble")
            ctrl_bin = await download_from_device(device_ip, "ctrl")
            assert_download_plausible(ble_bin, "ble")
            assert_download_plausible(ctrl_bin, "ctrl")
            hub.publish("patcher", did,
                        f"{P} downloaded ble ({len(ble_bin)} bytes) and ctrl ({len(ctrl_bin)} bytes)")
            ble_patched = patch_ble(ble_bin)
            ctrl_patched = patch_ctrl_nfc(ctrl_bin)
            if ble_patched == ble_bin and ctrl_patched == ctrl_bin:
                raise ValueError("ble and ctrl are already the no-NFC build")
            hub.publish("patcher", did,
                        f"{P} patched ble md5={md5hex(ble_patched)[:12]} "
                        f"ctrl md5={md5hex(ctrl_patched)[:12]}")
        finally:
            await send_run_cmd(d, STOP_HTTPD_COMMAND, bridge)

        ble_path = patched_file_path(BLE_PATCHED_NAME, d)
        ctrl_path = patched_file_path(CTRL_PATCHED_NAME, d)
        hub.publish("patcher", did, f"{P} checking free space on device...")
        # The old copies stay on disk until reboot: they are the programs
        # currently running, so the upload writes a second copy and then
        # renames it. Their space is not free yet.
        hub.publish("patcher", did, f"{P} " + await ensure_space_for(
            d, device_ip, write_bytes=len(ble_patched) + len(ctrl_patched),
            targets=[wrapper_path], bridge=bridge,
            mount=storage_dir))

        stage_file(BLE_PATCHED_NAME, ble_patched, did)
        stage_file(CTRL_PATCHED_NAME, ctrl_patched, did)
        hub.publish("patcher", did, f"{P} uploading patched ble and ctrl...")
        # Opening the running program for writing fails, so each file lands
        # beside it and replaces the name. The running process keeps the old
        # copy until the reboot below.
        await send_run_cmd(
            d,
            f"wget -q -O {ble_path}.new {download_base}/{BLE_PATCHED_NAME} && "
            f"chmod +x {ble_path}.new && mv -f {ble_path}.new {ble_path} && "
            f"wget -q -O {ctrl_path}.new {download_base}/{CTRL_PATCHED_NAME} && "
            f"chmod +x {ctrl_path}.new && mv -f {ctrl_path}.new {ctrl_path}",
            bridge,
        )
        if not await wait_for_heartbeat(d, timeout=60):
            hub.publish("patcher", did, f"{P} upload timed out - staged files kept for retry")
            return
        await asyncio.sleep(15)
        cleanup_staged(BLE_PATCHED_NAME, did)
        cleanup_staged(CTRL_PATCHED_NAME, did)
        written = await run_cmd_capture(
            d, device_ip, f"md5sum {ble_path} {ctrl_path}", bridge=bridge)
        ble_md5 = md5hex(ble_patched)
        ctrl_md5 = md5hex(ctrl_patched)
        if not written or ble_md5 not in written or ctrl_md5 not in written:
            raise RuntimeError(
                "uploaded ble/ctrl do not match the patched bytes; not rebooting")
        hub.publish("patcher", did, f"{P} files uploaded to {ble_path} and {ctrl_path}")

    else:
        # camera writes no file of its own — but the wrapper below is still a
        # write to persistent storage, and a full filesystem is exactly why
        # that would fail silently, leaving the patch marked active but inert.
        hub.publish("patcher", did, f"{P} checking free space on device...")
        hub.publish("patcher", did, f"{P} " + await ensure_space_for(
            d, device_ip, write_bytes=0, targets=[wrapper_path], bridge=bridge,
            mount=storage_dir))

    active = _get_active_patchers(d)
    active.add(patcher_id)
    _save_active_patchers(d, active, reg)

    hub.publish("patcher", did, f"{P} uploading {wrapper_path} wrapper...")
    wrapper_content = generate_app_init_wrapper(active, d)
    stage_file("app_init.sh", wrapper_content.encode(), did)
    await send_run_cmd(
        d,
        f"wget -q -O {wrapper_path} {download_base}/app_init.sh && "
        f"chmod +x {wrapper_path}",
        bridge,
    )
    # Wait for the device to actually fetch the file BEFORE cleaning it up.
    # The old code cleaned after a fixed 15 s, which raced with the heartbeat:
    # the device polls every ~10 s, the command reaches it on the next poll, and
    # the wget runs after that — easily 20+ s total. A 404 meant the wrapper
    # was never delivered, and the device rebooted into a stale one.
    if not await wait_for_heartbeat(d, timeout=30):
        hub.publish("patcher", did, f"{P} wrapper upload timed out - staged file kept for retry")
    else:
        await asyncio.sleep(15)
        cleanup_staged("app_init.sh", did)

    hub.publish("patcher", did, f"{P} rebooting device...")
    await send_run_cmd(d, "reboot", bridge)
    hub.publish("patcher", did, f"{P} done - device will reboot, patch active on next boot")


async def _patcher_remove(d: Device, patcher_id: str, device_ip: str, download_base: str,
                          hub: EventHub, app: web.Application) -> None:
    """Drop one patcher from the active set and reboot the device into it.

    Nothing is downloaded or patched here — removal is just deleting the
    patched files and rewriting the app_init.sh wrapper from the REMAINING set,
    so removing one patcher leaves the others working. With none left the
    wrapper itself is removed and the device boots stock again.
    """
    did = d.petkit_id
    reg = app["registry"]
    bridge = app.get("bridge")  # see _patcher_apply
    P = f"[{patcher_id}]"
    await detect_patch_storage_dir(d, device_ip, bridge=bridge)
    reg.save()
    # The wrapper is regenerated from the whole recorded set. Without knowing what
    # the device holds that could drop a patch, or the guard a relocated-flash
    # unit cannot boot without, so no answer means no write.
    if not await _sync_active_patchers(d, device_ip, bridge, reg):
        hub.publish("patcher", did,
                    f"{P} FAILED: the device did not report its installed patches; "
                    "nothing was changed")
        return
    wrapper_path = app_init_wrapper_path(d)

    active = _get_active_patchers(d)
    active.discard(patcher_id)
    _save_active_patchers(d, active, reg)

    pinfo = ALL_PATCHERS[patcher_id]
    # A pure bind-mount patcher (camera) puts no file on the device, and
    # busybox `rm -f` with no operands prints its usage and exits non-zero —
    # which would be a confusing failure for a step that has nothing to do.
    file_paths = patcher_device_files(pinfo, d)
    files = " ".join(file_paths)
    cleanup_cmds = f"rm -f {files}" if files else "true"

    # A relocated-flash unit keeps a wrapper even with no patches left: the guard
    # in it is what lets the unit boot at all.
    if active or d.config.get(RELOCATED_SYSLIB_CONFIG_KEY):
        hub.publish("patcher", did, f"{P} uploading updated wrapper...")
        wrapper_content = generate_app_init_wrapper(active, d)
        stage_file("app_init.sh", wrapper_content.encode(), did)
        # Delete the patched files and download the new wrapper in one command,
        # so the device never boots with a wrapper that references files that
        # no longer exist.
        await send_run_cmd(
            d,
            f"{cleanup_cmds}; "
            f"wget -q -O {wrapper_path} {download_base}/app_init.sh && "
            f"chmod +x {wrapper_path}",
            bridge,
        )
        # Same wait-then-cleanup as apply: the staged file must survive until
        # the device actually fetches it.
        if not await wait_for_heartbeat(d, timeout=30):
            hub.publish("patcher", did, f"{P} wrapper upload timed out - staged file kept for retry")
        else:
            await asyncio.sleep(15)
            cleanup_staged("app_init.sh", did)
        hub.publish("patcher", did, f"{P} rebooting device...")
        await send_run_cmd(d, "reboot", bridge)
    else:
        await send_run_cmd(
            d, f"{cleanup_cmds}; {build_wrapper_remove_cmd(d)} && reboot",
            bridge)

    hub.publish("patcher", did, f"{P} removal queued - device will reboot")
