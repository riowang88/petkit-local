"""`STOP_HTTPD_COMMAND` run by a real shell against the process list of a T6."""
import subprocess

import pytest

from petkit_local.patchers.common import STOP_HTTPD_COMMAND, build_run_cmd

#: As a T6 prints it, including the shell that is running the command itself.
PS = f"""\
  PID USER       VSZ STAT COMMAND
  105 root       628 S    /system/dropbear -r /system/dbkey_ecdsa -p 22
  167 root     86404 S    ./ctrl
{{servers}}12241 root      3104 S    sh -c {STOP_HTTPD_COMMAND}
"""


@pytest.mark.parametrize(("servers", "killed"), [
    ("", []),
    ("10485 root      3104 S    busybox httpd -p 8889 -h /tmp\n", ["10485"]),
    ("  901 root      3104 S    busybox httpd -p 8888 -h /app/bin\n"
     "10485 root      3104 S    busybox httpd -p 8889 -h /tmp\n", ["901", "10485"]),
])
def test_it_stops_the_file_servers_and_nothing_else(tmp_path, servers, killed):
    listing = tmp_path / "ps.txt"
    listing.write_text(PS.format(servers=servers))
    script = (f"ps() {{ cat '{listing}'; }}\n"
              "kill() { echo \"$@\"; }\n"
              "killall() { return 1; }\n" + STOP_HTTPD_COMMAND)
    out = subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=False)
    assert out.stdout.split() == killed
    assert out.stderr == ""


def test_it_survives_the_trip_to_the_device():
    assert "busybox [h]ttpd" in str(build_run_cmd(STOP_HTTPD_COMMAND))
