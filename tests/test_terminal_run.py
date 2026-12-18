"""Pure terminal runner coverage, including the sudo authentication gate."""

from __future__ import annotations

import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

import pytest

from simple_network_dashboard import config
from simple_network_dashboard.terminal_run import OutputBatcher, SudoGate, build_command, clamp_size, read_channel
from tests.test_session_enforcement import _FakeChannel


def test_clamp_size_uses_defaults_and_bounds():
    assert clamp_size(None, None) == (120, 30)
    assert clamp_size(1, 999) == (20, 200)
    assert clamp_size(700, 1) == (500, 5)


def test_batcher_flushes_by_time_size_and_final_without_merging():
    now = [0.0]
    batcher = OutputBatcher(lambda: now[0])
    assert batcher.add(b"one") == []
    now[0] = config.TERM_BATCH_INTERVAL
    assert batcher.flush() == [("one", 1)]
    assert batcher.add(b"x" * config.TERM_BATCH_MAX_CHARS) == [("x" * config.TERM_BATCH_MAX_CHARS, 2)]
    assert batcher.add(b"three") == []
    assert batcher.flush(final=True) == [("three", 3)]


def test_batcher_incrementally_decodes_utf8():
    batcher = OutputBatcher(lambda: 0)
    assert batcher.add("café".encode()[:-1]) == []
    assert batcher.add("café".encode()[-1:]) == []
    assert batcher.flush(final=True) == [("café", 1)]


@pytest.mark.parametrize("split", range(len(b"noiseSNDsudopromptABCpasswordSNDtermmarkXYZ") + 1))
def test_gate_hides_everything_until_mark_across_every_split(split):
    phrase, mark = "SNDsudopromptABC", "SNDtermmarkXYZ"
    hidden = b"wrapper" + phrase.encode() + b"password echo***Sorry, try again."
    data = hidden + mark.encode() + b"visible"
    gate = SudoGate(phrase, mark)
    first, second = data[:split], data[split:]
    one, two = gate.feed(first), gate.feed(second)
    assert one.output + two.output == b"visible"
    assert one.send_password + two.send_password == 1
    assert not one.refused and not two.refused


def test_gate_refuses_on_second_phrase_and_retains_after_mark_bytes():
    gate = SudoGate("SNDsudopromptA", "SNDtermmarkB")
    assert gate.feed(b"SNDsudopromptA").send_password
    assert gate.feed(b"junkSNDsudopromptA").refused
    gate = SudoGate("SNDsudopromptA", "SNDtermmarkB")
    assert gate.feed(b"SNDtermmarkBafter").output == b"after"


@pytest.mark.parametrize("raw", ["echo 'x'; echo y", "a | b || c && d", "sudo echo 'x'; echo y"])
def test_build_command_leaves_single_line_commands_unchanged_without_sudo(raw):
    command, phrase, mark = build_command(raw, False)
    assert (command, phrase, mark) == (raw, None, None)


@pytest.mark.parametrize("raw", ["echo first\necho second", "sudo a\nb", "bash -c '\n  echo \"x\"\n'"])
def test_build_command_runs_multiline_scripts_through_bash_without_sudo(raw):
    command, phrase, mark = build_command(raw, False)
    assert (phrase, mark) == (None, None)
    assert shlex.split(command) == ["exec", "bash", "-c", raw]


@pytest.mark.parametrize("raw", ["echo 'x'; echo y", "echo first\necho second", "a | b || c && d",
                                 "sudo echo 'x'; echo y", "sudo a\nb"])
def test_sudo_wrapper_quotes_the_whole_command_as_one_unit(raw):
    command, phrase, mark = build_command(raw, True)
    assert shlex.split(shlex.split(command)[-1]) == ["sudo", "bash", "-c", raw]
    assert command.startswith(f"set +x 2>/dev/null; sudo -S -p {phrase} -v || exit 97; printf '%s' {mark}; exec bash -c ")


_needs_bash = pytest.mark.skipif(sys.platform == "win32" or shutil.which("bash") is None,
                                 reason="requires a Unix bash")


def _fake_sudo(tmp_path: Path) -> dict:
    """A stand-in sudo that marks what it runs with SND_AS_ROOT=1."""
    fake = tmp_path / "sudo"
    fake.write_text("#!/bin/sh\n[ \"$1\" = -S ] && shift\n[ \"$1\" = -p ] && shift 2\n"
                    "[ \"$1\" = -v ] && exit 0\nSND_AS_ROOT=1 exec \"$@\"\n")
    fake.chmod(0o755)
    return {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "SND_AS_ROOT": "0"}


def _run(command: str, env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(["sh", "-c", command], env=env, capture_output=True, text=True, check=False)


_SCRIPT = "echo one\n  echo \"two  spaced\"\nbash -c '\n  echo three\n'\nfalse_cmd_snd\necho \"root=$SND_AS_ROOT\""


@_needs_bash
@pytest.mark.parametrize("use_sudo", [False, True])
def test_multiline_script_keeps_lines_quoting_and_reports_errors(tmp_path: Path, use_sudo):
    env = _fake_sudo(tmp_path)
    command, _phrase, mark = build_command(_SCRIPT, use_sudo)
    result = _run(command, env)
    out = result.stdout.replace(mark, "") if mark else result.stdout
    assert out.splitlines() == ["one", "two  spaced", "three", f"root={int(use_sudo)}"]
    assert "false_cmd_snd" in result.stderr and "not found" in result.stderr
    assert result.returncode == 0
    command, _phrase, _mark = build_command("echo a\nexit 3", use_sudo)
    assert _run(command, env).returncode == 3


@_needs_bash
def test_ticked_command_starting_with_sudo_runs_every_part_as_root(tmp_path: Path):
    env = _fake_sudo(tmp_path)
    command, _phrase, mark = build_command("sudo echo \"a=$SND_AS_ROOT\"; echo \"b=$SND_AS_ROOT\"", True)
    assert _run(command, env).stdout.replace(mark, "").splitlines() == ["a=1", "b=1"]


def test_reader_announces_the_gate_before_reading_further_output():
    order = []
    phrase, mark = "SNDsudopromptA", "SNDtermmarkB"
    chan = _FakeChannel([("out", phrase.encode() + mark.encode()), ("out", b"later")],
                        on_event=lambda _stream: order.append("recv"))
    read_channel(chan, SudoGate(phrase, mark), OutputBatcher(lambda: 0),
                 lambda _text, _seq: True, lambda: True, lambda: None,
                 lambda: order.append("start"))
    assert order[:3] == ["recv", "start", "recv"]


def test_reader_closes_an_abandoned_channel():
    chan = _FakeChannel([("out", b"x")])
    result = read_channel(chan, None, OutputBatcher(lambda: 0), lambda _text, _seq: True,
                          lambda: False, lambda: None)
    assert result.superseded and chan._closed


@pytest.mark.skipif(sys.platform == "win32" or shutil.which("bash") is None, reason="requires a Unix bash")
def test_sudo_wrapper_refusal_prevents_typed_command_and_acceptance_marks_once(tmp_path: Path):
    marker = tmp_path / "ran"
    fake = tmp_path / "sudo"
    fake.write_text("#!/bin/sh\n[ \"$1\" = -S ] && shift\n[ \"$1\" = -p ] && shift 2\n[ \"$1\" = -v ] && exit \"${FAKE_SUDO_V:-0}\"\nexec \"$@\"\n")
    fake.chmod(0o755)
    raw = f"sudo sh -c 'touch {marker}'; true\necho ignored | cat || true && true"
    command, phrase, mark = build_command(raw, True)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "FAKE_SUDO_V": "1"}
    refused = subprocess.run(["bash", "-c", command], env=env, capture_output=True, check=False)
    assert refused.returncode == 97 and not marker.exists()
    env["FAKE_SUDO_V"] = "0"
    accepted = subprocess.run(["bash", "-c", command], env=env, capture_output=True, check=False)
    assert accepted.stdout.count(mark.encode()) == 1 and marker.exists()
    traced = subprocess.run(["bash", "-x", "-c", command], env=env, capture_output=True, check=False)
    assert traced.stdout.count(mark.encode()) == 1 and mark.encode() not in traced.stderr
