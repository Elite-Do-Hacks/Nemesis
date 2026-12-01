"""Nemesis voice helper: device listing, microphone listener and speaker player in one file.

  python voice.py --list     prints one JSON line describing the audio devices, then exits
  python voice.py --test     listens for speech and prints a live level meter (no bot needed)
  python voice.py listen     microphone listener (default; this is how Nemesis runs it)
  python voice.py play       speaker player: reads "PLAY<TAB><audio file>" lines from stdin

Listener output (one line per event):  READY / INFO / HEARD / ERROR  (tab separated)
Player output:                         READY / INFO / DONE / ERROR

Setup:  pip install sounddevice soundfile numpy SpeechRecognition
Environment: MAIN_STT_LANG, MAIN_STT_DEVICE, MAIN_STT_THRESHOLD, MAIN_STT_METER, MAIN_TTS_DEVICE
"""
import collections
import json
import os
import queue
import sys
import threading
import time

ARGS = sys.argv[1:]
TEST = "--test" in ARGS
PARENT = os.getppid()
SAMPLE_RATE = 16000
BLOCK_SECONDS = 0.1
SILENCE_END = 0.8
MIN_SPEECH = 0.35
MAX_PHRASE = 15.0
PRE_ROLL = 0.3
MIN_TRIGGER = 40.0
MAX_TRIGGER = 1800.0

np = sd = sf = sr = None


def say(kind, text=""):
    if TEST:
        sys.stdout.write("%-6s %s\n" % (kind, text))
    else:
        sys.stdout.write(kind + ("\t" + text if text else "") + "\n")
    sys.stdout.flush()


def import_error(exc):
    if isinstance(exc, ImportError):
        say("ERROR", "Missing package (%s). Run: pip install sounddevice soundfile numpy SpeechRecognition" % exc.name)
    else:
        say("ERROR", "Audio library not found (%s). On Linux run: sudo apt install libportaudio2 libsndfile1" % exc)
    sys.exit(1)


def load_audio(need_recognizer):
    global np, sd, sf, sr
    try:
        import numpy as _np
        import sounddevice as _sd
        import soundfile as _sf
        np, sd, sf = _np, _sd, _sf
        if need_recognizer:
            import speech_recognition as _sr
            sr = _sr
    except (ImportError, OSError) as exc:
        import_error(exc)


def device_from_env(name):
    value = os.environ.get(name, "").strip()
    return int(value) if value.lstrip("-").isdigit() else None


def list_devices():
    try:
        import sounddevice as lsd
    except (ImportError, OSError) as exc:
        import_error(exc)
    host = lsd.query_hostapis(lsd.default.hostapi)
    devices = lsd.query_devices()
    default_in = host.get("default_input_device", -1)
    default_out = host.get("default_output_device", -1)
    result = {"hostapi": host["name"], "input": [], "output": []}
    for index, dev in enumerate(devices):
        if dev["hostapi"] != lsd.default.hostapi:
            continue
        if dev["max_input_channels"] > 0:
            result["input"].append({"index": index, "name": dev["name"], "default": index == default_in})
        if dev["max_output_channels"] > 0:
            result["output"].append({"index": index, "name": dev["name"], "default": index == default_out})
    print(json.dumps(result), flush=True)


def run_play():
    load_audio(False)
    device = device_from_env("MAIN_TTS_DEVICE")
    try:
        info = sd.query_devices(device, "output")
    except Exception as exc:
        say("ERROR", "Cannot use output device %s: %s" % (device if device is not None else "default", exc))
        return 1
    target_rate = int(info["default_samplerate"])
    channels = max(1, min(2, int(info["max_output_channels"])))
    say("READY", str(info["name"]))

    def play(path):
        data, rate = sf.read(path, dtype="float32", always_2d=True)
        mono = data.mean(axis=1)
        if rate != target_rate and len(mono) > 1:
            count = int(len(mono) * target_rate / rate)
            mono = np.interp(np.linspace(0, len(mono) - 1, count), np.arange(len(mono)), mono)
        out = np.tile(mono[:, None], (1, channels)).astype("float32")
        say("INFO", "playing %.1fs on '%s' (%d Hz, %d ch)" % (len(mono) / target_rate, info["name"], target_rate, channels))
        sd.play(out, target_rate, device=device)
        sd.wait()

    for line in sys.stdin:
        line = line.rstrip("\r\n")
        if not line.startswith("PLAY\t"):
            continue
        path = line.split("\t", 1)[1]
        try:
            play(path)
        except Exception as exc:
            say("ERROR", "Playback failed: %s" % exc)
        say("DONE")
    return 0


def run_listen():
    load_audio(True)
    language = os.environ.get("MAIN_STT_LANG", "en-US")
    device = device_from_env("MAIN_STT_DEVICE")
    try:
        fixed_threshold = float(os.environ.get("MAIN_STT_THRESHOLD", "0") or 0)
    except ValueError:
        fixed_threshold = 0.0
    try:
        meter_seconds = float(os.environ.get("MAIN_STT_METER", "15") or 15)
    except ValueError:
        meter_seconds = 15.0
    if TEST:
        meter_seconds = max(meter_seconds, 3600.0)

    blocks = queue.Queue(maxsize=600)
    muted = threading.Event()

    def on_audio(indata, frames, time_info, status):
        try:
            blocks.put_nowait(indata.copy())
        except queue.Full:
            pass

    def watch_stdin():
        try:
            for line in sys.stdin:
                command = line.strip().upper()
                if command == "MUTE":
                    muted.set()
                elif command == "UNMUTE":
                    muted.clear()
        except Exception:
            pass

    def rms(block):
        return float(np.sqrt(np.mean(np.square(block.astype(np.float64)))))

    def normalize(samples):
        peak = int(np.max(np.abs(samples.astype(np.int32))))
        if peak <= 0:
            return samples, 1.0
        gain = min(40.0, 20000.0 / peak)
        if gain < 1.2:
            return samples, 1.0
        return np.clip(samples.astype(np.float32) * gain, -32768, 32767).astype("int16"), gain

    def transcribe(recognizer, samples):
        import io
        buf = io.BytesIO()
        sf.write(buf, samples, SAMPLE_RATE, format="WAV", subtype="PCM_16")
        buf.seek(0)
        with sr.AudioFile(buf) as source:
            audio = recognizer.record(source)
        return recognizer.recognize_google(audio, language=language)

    def meter_line(level, trigger, noise):
        bar_len = 24
        filled = int(min(bar_len, bar_len * level / max(trigger * 2.0, 1.0)))
        mark = min(bar_len - 1, bar_len // 2)
        bar = "".join("#" if i < filled else ("|" if i == mark else "-") for i in range(bar_len))
        return "level %6.0f | speech trigger %5.0f | noise %5.0f | [%s]%s" % (
            level, trigger, noise, bar, "  <-- speech" if level > trigger else "")

    if not TEST and not sys.stdin.isatty():
        threading.Thread(target=watch_stdin, daemon=True).start()
    recognizer = sr.Recognizer()
    blocksize = int(SAMPLE_RATE * BLOCK_SECONDS)
    try:
        info = sd.query_devices(device, "input")
        say("INFO", "using input device %s (%s), %d Hz capture" % (
            device if device is not None else "default", info["name"], SAMPLE_RATE))
        stream = sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16",
                                blocksize=blocksize, device=device, callback=on_audio)
        stream.start()
    except Exception as exc:
        say("ERROR", "Cannot open the microphone: %s" % exc)
        return 1

    recent = collections.deque(maxlen=50)
    first = []
    while len(first) < int(1.0 / BLOCK_SECONDS):
        try:
            block = blocks.get(timeout=0.5)
        except queue.Empty:
            break
        if muted.is_set():
            continue
        first.append(rms(block))
    if not first:
        say("ERROR", "The microphone produced no audio. Pick another input device or check the OS microphone permission.")
        return 1
    if max(first) < 0.5:
        say("ERROR", "The microphone is delivering pure silence (all zeros). Check: Windows Settings > Privacy & security > "
                     "Microphone > 'Let desktop apps access your microphone', that this input device is not muted, and "
                     "that you picked the right input device number.")
    recent.extend(first)

    def noise_floor():
        return float(np.percentile(recent, 25)) if len(recent) >= 5 else 30.0

    def trigger():
        if fixed_threshold > 0:
            return fixed_threshold
        noise = noise_floor()
        return min(MAX_TRIGGER, max(MIN_TRIGGER, noise * 2.8, noise + 35.0))

    say("INFO", "noise floor %.0f -> speech trigger %.0f%s. Live level meter for the next %d s - say something!" % (
        noise_floor(), trigger(), " (fixed)" if fixed_threshold > 0 else " (automatic)", meter_seconds))
    say("READY", str(info["name"]))

    meter_until = time.time() + meter_seconds
    last_meter = 0.0
    last_idle_note = time.time()
    pre = []
    phrase = []
    speaking = False
    quiet_blocks = 0
    loud_blocks = 0
    peak = 0.0
    max_blocks = int(MAX_PHRASE / BLOCK_SECONDS)
    end_blocks = int(SILENCE_END / BLOCK_SECONDS)
    pre_blocks = int(PRE_ROLL / BLOCK_SECONDS)
    was_muted = False

    while True:
        if os.name != "nt" and not TEST and os.getppid() != PARENT:
            return 0
        try:
            block = blocks.get(timeout=1.0)
        except queue.Empty:
            continue
        if muted.is_set():
            if not was_muted:
                say("INFO", "muted while the bot is speaking")
                was_muted = True
            phrase, pre, speaking, quiet_blocks, loud_blocks = [], [], False, 0, 0
            continue
        if was_muted:
            was_muted = False
            while not blocks.empty():
                try:
                    blocks.get_nowait()
                except queue.Empty:
                    break
            say("INFO", "listening again")
            continue

        level = rms(block)
        trig = trigger()
        now = time.time()
        if now < meter_until and now - last_meter >= 1.0:
            last_meter = now
            say("INFO", meter_line(level, trig, noise_floor()))

        if not speaking:
            if level <= trig:
                recent.append(level)
            pre.append(block)
            if len(pre) > pre_blocks:
                pre.pop(0)
            if level > trig:
                speaking = True
                phrase = list(pre)
                pre = []
                quiet_blocks = 0
                loud_blocks = 1
                peak = level
                say("INFO", "speech detected (level %.0f > trigger %.0f)" % (level, trig))
            elif now - last_idle_note > 60:
                last_idle_note = now
                say("INFO", "still listening (level %.0f, trigger %.0f). If you are speaking and nothing is detected, "
                            "lower stt.threshold in VoicePlayers.json." % (level, trig))
            continue

        phrase.append(block)
        peak = max(peak, level)
        if level > trig * 0.7:
            quiet_blocks = 0
            loud_blocks += 1
        else:
            quiet_blocks += 1
        if quiet_blocks >= end_blocks or len(phrase) >= max_blocks:
            hit_cap = quiet_blocks < end_blocks
            speech_len = (len(phrase) - quiet_blocks) * BLOCK_SECONDS
            samples = np.concatenate(phrase, axis=0)
            if hit_cap:
                recent.extend([float(np.median([rms(b) for b in phrase]))] * 25)
            phrase, speaking, quiet_blocks = [], False, 0
            if speech_len < MIN_SPEECH:
                say("INFO", "ignored a %.2fs blip" % speech_len)
                continue
            samples, gain = normalize(samples)
            say("INFO", "captured %.1fs of speech (peak %.0f%s), sending to recognizer" % (
                speech_len, peak, ", boosted x%.1f" % gain if gain > 1 else ""))
            started = time.time()
            try:
                text = " ".join(transcribe(recognizer, samples).split())
            except sr.UnknownValueError:
                say("INFO", "could not understand that audio (try speaking a little closer/louder)")
                continue
            except sr.RequestError as exc:
                say("ERROR", "Speech service unreachable: %s" % exc)
                time.sleep(2)
                continue
            except Exception as exc:
                say("ERROR", "Recognition failed: %s" % exc)
                continue
            say("INFO", "recognised in %.1fs" % (time.time() - started))
            if text:
                say("HEARD", text)
            while not blocks.empty():
                try:
                    blocks.get_nowait()
                except queue.Empty:
                    break


def entry():
    if "--list" in ARGS or "list" in ARGS:
        list_devices()
        return 0
    if "play" in ARGS or "--play" in ARGS:
        return run_play()
    return run_listen()


if __name__ == "__main__":
    try:
        sys.exit(entry())
    except KeyboardInterrupt:
        sys.exit(0)
