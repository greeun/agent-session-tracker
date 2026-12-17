"""WezTerm windows open inside the running GUI (`wezterm cli spawn`), not as a
new wezterm-gui process: each process `wezterm start` launches outside
LaunchServices makes macOS ask for the Local Network permission again."""
import os
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import tracker

SOCK_A = "/home/u/.local/share/wezterm/gui-sock-111"
SOCK_B = "/home/u/.local/share/wezterm/gui-sock-222"


def _done(stdout="", returncode=0):
    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr="")


class SpawnSocketTests(unittest.TestCase):
    def test_none_without_a_running_gui(self):
        with mock.patch.object(tracker, "_wezterm_gui_sockets", return_value=[]):
            self.assertIsNone(tracker._wezterm_spawn_socket())

    def test_prefers_the_inherited_socket(self):
        with mock.patch.object(tracker, "_wezterm_gui_sockets",
                               return_value=[SOCK_A, SOCK_B]), \
             mock.patch.dict(os.environ, {"WEZTERM_UNIX_SOCKET": SOCK_A}):
            self.assertEqual(tracker._wezterm_spawn_socket(), SOCK_A)

    def test_dead_inherited_socket_falls_to_newest_live(self):
        mtimes = {SOCK_A: 10.0, SOCK_B: 20.0}
        with mock.patch.object(tracker, "_wezterm_gui_sockets",
                               return_value=[SOCK_A, SOCK_B]), \
             mock.patch.dict(os.environ,
                             {"WEZTERM_UNIX_SOCKET": "/gone/gui-sock-9"}), \
             mock.patch("os.stat",
                        side_effect=lambda s: mock.Mock(st_mtime=mtimes[s])):
            self.assertEqual(tracker._wezterm_spawn_socket(), SOCK_B)

    def test_sock_pid(self):
        self.assertEqual(tracker._wezterm_sock_pid(SOCK_B), 222)
        self.assertIsNone(tracker._wezterm_sock_pid("/x/gui-sock-abc"))


class SpawnWindowTests(unittest.TestCase):
    def _spawn(self, run_result, raised=True):
        with mock.patch.object(tracker, "_wezterm_spawn_socket",
                               return_value=SOCK_B), \
             mock.patch("subprocess.run", return_value=run_result) as run, \
             mock.patch.object(tracker, "_run_applescript_focus",
                               return_value=(raised, "")) as focus, \
             mock.patch.object(tracker, "_activate_macos_app") as activate:
            ok = tracker._spawn_wezterm_window(
                "/bin/wezterm", "/tmp", ["bash", "-lc", "echo hi"])
        return ok, run, focus, activate

    def test_spawns_a_new_window_in_the_chosen_gui(self):
        ok, run, focus, activate = self._spawn(_done("7\n"))
        self.assertTrue(ok)
        argv = run.call_args[0][0]
        self.assertEqual(argv, ["/bin/wezterm", "cli", "spawn", "--new-window",
                                "--cwd", "/tmp", "--", "bash", "-lc", "echo hi"])
        self.assertEqual(run.call_args.kwargs["env"]["WEZTERM_UNIX_SOCKET"],
                         SOCK_B)
        self.assertIn("unix id is 222", focus.call_args[0][0])
        activate.assert_not_called()

    def test_activates_the_app_when_the_raise_fails(self):
        ok, _run, _focus, activate = self._spawn(_done("7\n"), raised=False)
        self.assertTrue(ok)
        activate.assert_called_once_with("WezTerm")

    def test_failed_spawn_reports_false(self):
        ok, _run, focus, _activate = self._spawn(_done("", returncode=1))
        self.assertFalse(ok)
        focus.assert_not_called()

    def test_no_gui_skips_the_cli(self):
        with mock.patch.object(tracker, "_wezterm_spawn_socket",
                               return_value=None), \
             mock.patch("subprocess.run") as run:
            self.assertFalse(tracker._spawn_wezterm_window(
                "/bin/wezterm", "/tmp", ["bash"]))
        run.assert_not_called()


class OpenMacosUsesCliSpawnTests(unittest.TestCase):
    def test_running_gui_means_no_new_process(self):
        with mock.patch.object(tracker, "_find_terminal_cli",
                               return_value="/bin/wezterm"), \
             mock.patch.object(tracker, "_spawn_wezterm_window",
                               return_value=True) as spawn, \
             mock.patch("subprocess.Popen") as popen:
            ok, info = tracker._open_macos("WezTerm", "echo hi", "/tmp")
        self.assertTrue(ok)
        self.assertIn("WezTerm", info)
        spawn.assert_called_once_with("/bin/wezterm", "/tmp",
                                      ["bash", "-lc", "echo hi"])
        popen.assert_not_called()

    def test_falls_back_to_wezterm_start(self):
        with mock.patch.object(tracker, "_find_terminal_cli",
                               return_value="/bin/wezterm"), \
             mock.patch.object(tracker, "_spawn_wezterm_window",
                               return_value=False), \
             mock.patch("subprocess.Popen") as popen, \
             mock.patch.object(tracker, "_raise_spawned_window",
                               return_value=True):
            ok, _info = tracker._open_macos("WezTerm", "echo hi", "/tmp")
        self.assertTrue(ok)
        self.assertEqual(popen.call_args[0][0][:2], ["/bin/wezterm", "start"])


if __name__ == "__main__":
    unittest.main()
