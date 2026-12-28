# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 dw5

import array
import os
import re
import signal
import subprocess
import time
import wave
from gettext import gettext as _

from gi.repository import GLib, GObject

from telephony.shared.utils.log_utils import logger
from telephony.shared.utils.thread_utils import run_in_background

# PulseAudio only exposes these while the call uses the hostful transport. The uplink
# monitor is what the other side is sent, whichever microphone the call uses.
FAR_SOURCE = "audio-manager-call-downlink"
NEAR_SOURCE = "audio-manager-call-uplink.monitor"
SAMPLE_RATE = 48000
MIC_GAIN = 4
MERGE_CHUNK_FRAMES = 48000
WAV_HEADER_BYTES = 44
STOP_TIMEOUT_SECONDS = 5
MONITOR_INTERVAL_MS = 500
# A route change recreates the call endpoints and ends the capture, which then
# continues in a new part. Parts that keep ending early mean it can't continue.
MAX_SHORT_PARTS = 5
SHORT_PART_SECONDS = 3
ENGAGED_STATES = ("dialing", "alerting", "active", "held")
CURRENT_STATES = ("dialing", "alerting", "active")

# Asks for a signal if the daemon dies, then checks the daemon is still the parent,
# because a parent that died before that request would never send one.
ORPHAN_GUARD = ["setpriv", "--pdeathsig", "INT", "sh", "-c",
                '[ "$PPID" = "$1" ] || exit 1; shift; exec "$@"', "capture"]

FORMAT_STEREO = "stereo"
FORMAT_MONO = "mono"
FORMAT_SEPARATE = "separate"
OUTPUT_SUFFIXES = (".wav", "_caller.wav", "_me.wav")


def clamp(sample):
    return max(-32768, min(32767, sample))


def has_audio(path):
    try:
        return os.path.getsize(path) > WAV_HEADER_BYTES
    except OSError:
        return False


def read_blocks(part):
    """Yield both sides of a part, with the shorter side padded so they stay aligned."""
    sides = [wave.open(path) if has_audio(path) else None for path in part]
    try:
        while True:
            blocks = [array.array("h", side.readframes(MERGE_CHUNK_FRAMES) if side else b"")
                      for side in sides]
            frames = max(len(block) for block in blocks)
            if not frames:
                return
            for block in blocks:
                block.frombytes(bytes(2 * (frames - len(block))))
            yield blocks
    finally:
        for side in sides:
            if side:
                side.close()


def open_output(path, channels):
    out = wave.open(path, "wb")
    os.chmod(path, 0o600)
    out.setnchannels(channels)
    out.setsampwidth(2)
    out.setframerate(SAMPLE_RATE)
    return out


def merge_recordings(parts, stem, output_format, mic_gain=MIC_GAIN):
    """Join the parts: mono mixes both sides, stereo puts the far end left and the near end right."""
    if output_format == FORMAT_SEPARATE:
        with open_output(f"{stem}_caller.wav", 1) as far_out, \
                open_output(f"{stem}_me.wav", 1) as near_out:
            for part in parts:
                for far, near in read_blocks(part):
                    far_out.writeframes(far.tobytes())
                    near_out.writeframes(near.tobytes())
        return

    stereo = output_format == FORMAT_STEREO
    with open_output(f"{stem}.wav", 2 if stereo else 1) as out:
        for part in parts:
            for far, near in read_blocks(part):
                if stereo:
                    block = array.array("h", bytes(4 * len(far)))
                    block[::2] = far
                    block[1::2] = array.array("h", [clamp(n * mic_gain) for n in near])
                else:
                    block = array.array("h", [clamp(f + n * mic_gain)
                                              for f, n in zip(far, near)])
                out.writeframes(block.tobytes())


def stop_capture(procs):
    for proc in procs:
        if proc.poll() is None:
            proc.send_signal(signal.SIGINT)
    for proc in procs:
        try:
            proc.wait(timeout=STOP_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def finish_recording(parts, stem, output_format):
    """Runs off the main thread. The parts are only removed after a good merge."""
    recorded = [part for part in parts if any(has_audio(path) for path in part)]
    try:
        if recorded:
            merge_recordings(recorded, stem, output_format)
    except (OSError, EOFError, ValueError, wave.Error) as e:
        logger.error(f"[CallRecording] Merge failed, keeping the parts: {e}")
        for suffix in OUTPUT_SUFFIXES:
            try:
                os.unlink(stem + suffix)
            except OSError:
                pass
        return
    for part in parts:
        for path in part:
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass


class CallRecordingManager(GObject.Object):

    __gsignals__ = {
        "state-changed": (GObject.SignalFlags.RUN_FIRST, None, (bool,)),
    }

    def __init__(self, ofono, call_audio, gsettings_mgr):
        super().__init__()
        self.ofono = ofono
        self.call_audio = call_audio
        self.audio = call_audio.audio
        self.gsettings_mgr = gsettings_mgr
        self.available = False
        self.probing = False
        # From the start request until stop, including the wait for the transport.
        self.active = False
        self.procs = []
        self.parts = []
        self.stem = None
        self.part_started = 0.0
        self.short_parts = 0
        self.monitor_id = 0
        # A transport change is running, or the previous recording is being released.
        self.transport_busy = False
        self.start_pending = False
        # Calls in the current recording. A recording never spans unrelated calls.
        self.recorded_calls = set()
        # Calls where recording was stopped, which "always record" must not restart.
        self.suppressed_calls = set()
        self.ofono.connect("call-added", self.on_calls_changed)
        self.ofono.connect("call-changed", self.on_calls_changed)
        self.ofono.connect("call-removed", self.on_calls_changed)
        self.call_audio.connect("audio-state-applied", lambda _m: self.sync_mic_mute())
        self.probe()

    def probe(self):
        """Ask the PulseAudio module for its default transport.

        Only a module that can switch transports accepts this, and it also ends a
        hostful request left over from a daemon that died while recording.
        """
        if self.available or self.probing:
            return
        self.probing = True

        def done(supported):
            self.probing = False
            self.available = supported
            if supported:
                logger.info("[CallRecording] Available through audio-manager")
                self.on_calls_changed()

        def failed(_error):
            self.probing = False

        run_in_background(self.audio.request_call_transport, False,
                          on_complete=done, on_error=failed)

    def present_calls(self):
        return {path for path, data in self.ofono.active_calls.items()
                if not data.get("disconnect_reason")}

    def engaged_calls(self):
        return {path: data for path, data in self.ofono.active_calls.items()
                if data.get("state") in ENGAGED_STATES and not data.get("disconnect_reason")}

    def current_calls(self, engaged):
        return {path for path, data in engaged.items() if data.get("state") in CURRENT_STATES}

    def on_calls_changed(self, *_args):
        engaged = self.engaged_calls()
        if engaged:
            # PulseAudio may not have been ready when the daemon started.
            self.probe()
        self.suppressed_calls &= self.present_calls()
        if not engaged:
            self.start_pending = False
        if self.active:
            self.update_recorded_calls(engaged)
        if (self.available and not self.active
                and any(data.get("state") == "active" and path not in self.suppressed_calls
                        for path, data in engaged.items())
                and self.gsettings_mgr.gsettings.get_boolean("call-recording-always")):
            self.start()

    def update_recorded_calls(self, engaged):
        current = self.current_calls(engaged)
        if not self.recorded_calls & set(engaged):
            self.stop()
        elif current and not self.recorded_calls & current:
            # Another call took over while the recorded one is on hold.
            self.stop()
        elif any(engaged[path].get("multiparty") for path in self.recorded_calls & current):
            # A conference is one conversation. Two active calls alone aren't: that
            # also happens briefly during a swap, before the old call reports held.
            self.recorded_calls |= {path for path in current if engaged[path].get("multiparty")}

    def stop_by_user(self):
        # With nothing to stop, this keeps "always record" off the calls that are here,
        # so a client can rule out a recording before it answers.
        self.suppressed_calls |= self.recorded_calls if self.active else self.present_calls()
        self.start_pending = False
        self.stop()

    def output_directory(self):
        base = (GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_MUSIC)
                or os.path.join(GLib.get_home_dir(), "Music"))
        directory = os.path.join(base, "Call Recordings")
        os.makedirs(directory, mode=0o700, exist_ok=True)
        return directory

    def choose_stem(self, directory, number):
        base = os.path.join(directory, f"{time.strftime('%Y-%m-%d_%H-%M-%S')}_{number}")
        stem = base
        attempt = 1
        while any(os.path.exists(stem + suffix)
                  for suffix in OUTPUT_SUFFIXES + ("_caller.part1.wav", "_me.part1.wav")):
            attempt += 1
            stem = f"{base}_{attempt}"
        return stem

    def start(self):
        if self.active:
            return True
        calls = self.engaged_calls()
        if not self.available or not calls:
            return False
        if self.transport_busy:
            self.start_pending = True
            return True

        try:
            directory = self.output_directory()
        except OSError as e:
            logger.error(f"[CallRecording] Output directory: {e}")
            self.ofono.emit("action-error", _("Could not start recording"))
            return False

        self.recorded_calls = self.current_calls(calls) or set(calls)
        number = calls[min(self.recorded_calls)].get("number") or ""
        self.stem = self.choose_stem(directory, re.sub(r"[^0-9+]", "", number) or "unknown")
        self.parts = []
        self.short_parts = 0
        self.active = True
        self.transport_busy = True
        run_in_background(self.audio.request_call_transport, True,
                          on_complete=self.on_transport_ready,
                          on_error=lambda _e: self.on_transport_ready(False))
        return True

    def on_transport_ready(self, hostful):
        self.transport_busy = False
        if not self.active:
            # Stopped while the transport was changing.
            self.release([], [], None)
            return
        if not hostful or not self.start_part():
            self.fail(_("Could not start recording"))
            return
        self.monitor_id = GLib.timeout_add(MONITOR_INTERVAL_MS, self.monitor)
        logger.info(f"[CallRecording] Recording to {self.stem}")
        self.emit("state-changed", True)

    def start_part(self):
        index = len(self.parts) + 1
        part = (f"{self.stem}_caller.part{index}.wav", f"{self.stem}_me.part{index}.wav")
        self.parts.append(part)
        self.part_started = time.monotonic()
        # The endpoints are new after a route change, and start unmuted.
        self.sync_mic_mute()
        previous_umask = os.umask(0o077)
        try:
            for source, path in zip((FAR_SOURCE, NEAR_SOURCE), part):
                self.procs.append(subprocess.Popen(
                    ORPHAN_GUARD + [str(os.getpid()), "parecord", f"--device={source}",
                                    "--file-format=wav", "--format=s16le",
                                    f"--rate={SAMPLE_RATE}", "--channels=1", path]))
        except OSError as e:
            logger.error(f"[CallRecording] Start failed: {e}")
            return False
        finally:
            os.umask(previous_umask)
        return True

    def sync_mic_mute(self):
        if self.active:
            self.audio.mute_source(NEAR_SOURCE, self.audio.mic_muted)

    def monitor(self):
        if all(proc.poll() is None for proc in self.procs):
            return GLib.SOURCE_CONTINUE
        if time.monotonic() - self.part_started < SHORT_PART_SECONDS:
            self.short_parts += 1
        else:
            self.short_parts = 0
        # Both sides restart together, so that they stay aligned.
        procs, self.procs = self.procs, []
        stop_capture(procs)
        if self.short_parts < MAX_SHORT_PARTS and self.start_part():
            logger.info(f"[CallRecording] Call audio was recreated, part {len(self.parts)}")
            return GLib.SOURCE_CONTINUE
        self.monitor_id = 0
        self.fail(_("Call recording stopped unexpectedly"))
        return GLib.SOURCE_REMOVE

    def fail(self, message):
        self.suppressed_calls |= self.recorded_calls
        self.stop()
        self.ofono.emit("action-error", message)

    def stop(self):
        if not self.active:
            return
        if self.monitor_id:
            GLib.source_remove(self.monitor_id)
            self.monitor_id = 0
        procs, self.procs = self.procs, []
        parts, self.parts = self.parts, []
        self.active = False
        self.recorded_calls = set()
        logger.info("[CallRecording] Stopped")
        self.emit("state-changed", False)
        if not self.transport_busy:
            self.release(procs, parts, self.stem)

    def release(self, procs, parts, stem):
        self.transport_busy = True

        def work():
            stop_capture(procs)
            self.audio.request_call_transport(False)

        def released(*_args):
            self.transport_busy = False
            if parts:
                output_format = self.gsettings_mgr.gsettings.get_string("call-recording-format")
                run_in_background(finish_recording, parts, stem, output_format)
            if self.start_pending:
                self.start_pending = False
                self.start()
            else:
                self.on_calls_changed()

        run_in_background(work, on_complete=released, on_error=released)
