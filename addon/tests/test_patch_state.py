"""The panel's patch list follows the device, not only what we once recorded."""
import asyncio
import subprocess
from unittest.mock import AsyncMock, MagicMock

import pytest

from petkit_local.devices.base import Device
from petkit_local.patchers.common import (
    build_patch_state_cmd, generate_app_init_wrapper, parse_patch_state, patcher_device_files,
)
from petkit_local.web.api import patchers as P

ALL = P.ALL_PATCHERS
EVERY_FILE = sorted({f for p in ALL.values() for f in patcher_device_files(p)})

#: Verbatim from a T6 whose /system was rebuilt by hand after a reset: SSH is
#: there, and none of the four other patches the panel still listed.
HAND_WRITTEN = """\
#!/bin/sh
mount --bind /system/keep_bootargs.sh /app/script/update_bootargs.sh
# Persistent SSH (dropbear on port 22)
mkdir -p /tmp/.ssh
cp /system/authorized_keys /tmp/.ssh/authorized_keys
/system/dropbear -r /system/dbkey_ecdsa -p 22 &
. /app/script/app_init.sh
"""
SSH_FILES = ["/system/dropbear", "/system/dbkey_ecdsa", "/system/authorized_keys"]


def reply(wrapper, files):
    return "\n".join(["PK_WRAPPER_BEGIN", wrapper, "PK_WRAPPER_END",
                      *(f"PK_HAVE {f}" for f in files), "PK_STATE_OK"])


@pytest.fixture(autouse=True)
def _clean():
    P._VERIFIED.clear()
    P._VERIFYING.clear()
    P._PATCHER_LOCKS.clear()


def device(*active):
    d = Device(device_type="t6", petkit_id=901, serial_number="SN")
    d.config["active_patchers"] = list(active)
    d.state["ip"] = "192.0.2.10"
    d.online = True
    return d


@pytest.mark.parametrize("pid", sorted(ALL))
def test_every_patcher_is_recognised_in_the_wrapper_we_generate(pid):
    text = reply(generate_app_init_wrapper({pid}), EVERY_FILE)
    assert parse_patch_state(text, ALL) == {pid}


def test_a_hand_written_wrapper_reports_only_what_it_runs():
    assert parse_patch_state(reply(HAND_WRITTEN, SSH_FILES), ALL) == {"ssh"}


def test_a_mount_whose_file_is_gone_is_not_installed():
    text = reply(generate_app_init_wrapper({"cloud", "camera"}), [])
    assert parse_patch_state(text, ALL) == {"camera"}


def test_a_commented_out_mount_is_not_installed():
    wrapper = "# mount --bind /system/cloud_patched /app/bin/cloud"
    assert parse_patch_state(reply(wrapper, EVERY_FILE), ALL) == set()


@pytest.mark.parametrize("text", [None, "", "PK_WRAPPER_BEGIN", "PK_WRAPPER_BEGIN\nPK_STATE_OK"])
def test_an_incomplete_answer_is_unknown_not_empty(text):
    assert parse_patch_state(text, ALL) is None


@pytest.mark.parametrize("exists", [True, False])
def test_the_command_round_trips_through_a_real_shell(tmp_path, exists):
    """/system is swapped for a temp dir; everything else is what ships."""
    if exists:
        (tmp_path / "app_init.sh").write_text(generate_app_init_wrapper({"cloud"}))
        (tmp_path / "cloud_patched").write_bytes(b"x")
    cmd = build_patch_state_cmd(EVERY_FILE).replace("/system/", f"{tmp_path}/")
    out = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True, check=True).stdout
    got = parse_patch_state(out.replace(f"{tmp_path}/", "/system/"), ALL)
    assert got == ({"cloud"} if exists else set())


async def test_sync_corrects_a_record_a_reset_left_behind(monkeypatch):
    monkeypatch.setattr(P, "run_cmd_capture",
                        AsyncMock(return_value=reply(HAND_WRITTEN, SSH_FILES)))
    d, reg = device("cacert", "camera", "cloud", "no_nfc", "ssh"), MagicMock()
    assert await P._sync_active_patchers(d, "192.0.2.10", None, reg)
    assert d.config["active_patchers"] == ["ssh"]
    assert d.config["relocated_syslib"] is True
    reg.save.assert_called()


async def test_sync_keeps_the_record_when_the_device_does_not_answer(monkeypatch):
    monkeypatch.setattr(P, "run_cmd_capture", AsyncMock(return_value=None))
    d, reg = device("cloud", "ssh"), MagicMock()
    assert not await P._sync_active_patchers(d, "192.0.2.10", None, reg)
    assert d.config["active_patchers"] == ["cloud", "ssh"]
    reg.save.assert_not_called()


def _flow(monkeypatch, text):
    """Drive apply/remove against a device answering `text`; returns what was sent."""
    monkeypatch.setattr(P, "detect_patch_storage_dir", AsyncMock(return_value="/system"))
    monkeypatch.setattr(P, "run_cmd_capture", AsyncMock(return_value=text))
    monkeypatch.setattr(P, "wait_for_heartbeat", AsyncMock(return_value=True))
    monkeypatch.setattr(P.asyncio, "sleep", AsyncMock())
    send = AsyncMock()
    monkeypatch.setattr(P, "send_run_cmd", send)
    return send


async def test_apply_refuses_a_conflict_only_the_device_knew_about(monkeypatch):
    send = _flow(monkeypatch, reply(generate_app_init_wrapper({"mqtt"}), EVERY_FILE))
    d, hub = device(), MagicMock()
    await P._patcher_apply(d, "no_nfc", "192.0.2.10", "http://h", hub, {"registry": MagicMock()})
    assert d.config["active_patchers"] == ["mqtt"]
    send.assert_not_called()
    assert "FAILED" in hub.publish.call_args.args[-1]


@pytest.mark.parametrize("flow", [P._patcher_apply, P._patcher_remove])
async def test_nothing_is_written_when_the_device_does_not_answer(monkeypatch, flow):
    send = _flow(monkeypatch, None)
    d, hub = device("cloud", "ssh"), MagicMock()
    await flow(d, "cloud", "192.0.2.10", "http://h", hub, {"registry": MagicMock()})
    send.assert_not_called()
    assert d.config["active_patchers"] == ["cloud", "ssh"]
    assert "FAILED" in hub.publish.call_args.args[-1]


@pytest.mark.parametrize("installed", [{"ssh"}, {"ssh", "camera"}])
async def test_removing_a_patch_keeps_the_relocated_flash_guard(monkeypatch, installed):
    """Deleting the wrapper, or writing one without the guard, bricks this unit."""
    extra = "mount --bind /app/bin/tserver /app/bin/agora" if "camera" in installed else ""
    send = _flow(monkeypatch, reply(HAND_WRITTEN + extra, SSH_FILES))
    staged = {}
    monkeypatch.setattr(P, "stage_file", lambda name, data, did: staged.update({name: data}))
    d = device("ssh")
    await P._patcher_remove(d, "ssh", "192.0.2.10", "http://h", MagicMock(),
                            {"registry": MagicMock()})
    wrapper = staged["app_init.sh"].decode()
    assert "mount --bind /system/keep_bootargs.sh /app/script/update_bootargs.sh" in wrapper
    assert wrapper.index("keep_bootargs.sh") < wrapper.index(". /app/script/app_init.sh")
    assert "dropbear" not in wrapper
    assert not any("rm -f /system/app_init.sh" in c.args[1] for c in send.await_args_list)


async def test_an_ordinary_unit_still_goes_back_to_stock(monkeypatch):
    send = _flow(monkeypatch, reply(generate_app_init_wrapper({"ssh"}), SSH_FILES))
    await P._patcher_remove(device("ssh"), "ssh", "192.0.2.10", "http://h", MagicMock(),
                            {"registry": MagicMock()})
    assert "rm -f /system/app_init.sh" in send.await_args.args[1]


async def test_opening_the_tab_checks_once_and_closes_the_httpd(monkeypatch):
    from petkit_local.web import panel

    monkeypatch.setattr(P, "run_cmd_capture",
                        AsyncMock(return_value=reply(HAND_WRITTEN, SSH_FILES)))
    send = AsyncMock()
    monkeypatch.setattr(P, "send_run_cmd", send)
    d = device("cloud", "ssh")
    app = {"registry": MagicMock(), "hub": MagicMock(), panel.BACKGROUND_TASKS: set()}
    assert P._start_verify_if_due(d, app) == "checking"
    assert P._start_verify_if_due(d, app) == "checking"  # the same one, not a second
    await asyncio.gather(*app[panel.BACKGROUND_TASKS])
    assert P._start_verify_if_due(d, app) == "verified"
    assert d.config["active_patchers"] == ["ssh"]
    assert P.run_cmd_capture.await_count == 1
    assert send.await_args.args[1] == P.STOP_HTTPD_COMMAND


def test_an_offline_device_is_not_asked():
    d = device("cloud")
    d.online = False
    assert P._start_verify_if_due(d, {}) == "unverified"
    assert d.config["active_patchers"] == ["cloud"]


async def test_a_refused_run_still_closes_the_httpd(monkeypatch):
    """No room on the device means no reboot, so nothing else would end it."""
    from petkit_local.web import panel

    monkeypatch.setattr(P, "_patcher_apply", AsyncMock(side_effect=RuntimeError("no space")))
    send = AsyncMock()
    monkeypatch.setattr(P, "send_run_cmd", send)
    d = device("ssh")
    monkeypatch.setattr(P, "_device_or_404", lambda request: d)
    request = MagicMock()
    request.app = {"registry": MagicMock(), "hub": MagicMock(),
                   "cfg": {"api_url": "http://192.0.2.1:80"}, panel.BACKGROUND_TASKS: set()}
    request.json = AsyncMock(return_value={"patcher": "cloud"})
    monkeypatch.setattr(P, "_json_body", AsyncMock(return_value={"patcher": "cloud"}))
    assert (await P.api_patcher_apply(request)).status == 200
    await asyncio.gather(*request.app[panel.BACKGROUND_TASKS])
    assert [c.args[1] for c in send.await_args_list] == [P.STOP_HTTPD_COMMAND]
