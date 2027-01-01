"""Shared automation for the standalone Zeal headless emulator.

Callers choose working directories, fixtures, media, and command sequences.
Acceptance assertions and report policy belong to the acceptance caller.
"""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
from queue import Empty, Queue
import re
import shutil
import subprocess
import sys
from threading import Thread
import time

ROOT = Path(__file__).resolve().parents[1]
ZEAL = Path(os.environ.get("ZP_ZEAL_ROOT", next(
    (parent for parent in ROOT.parents if (parent / "zeal-dev-environment").is_dir()),
    ROOT.parent))).resolve()
ZDE_HOME = ZEAL / "zeal-dev-environment/home"
if os.environ.get("ZDE") == "true" and "ZDE_HOME" in os.environ:
    ZDE_HOME = Path(os.environ["ZDE_HOME"])
EMULATOR = Path(shutil.which("zeal-headless") or "zeal-headless")
ROM = ZDE_HOME / "Zeal-8-bit-OS/build/os_with_romdisk.img"
LIBRARY_READY_CYCLES = 8000000000


def new_run(parent):
    """Unique workspace identity for concurrent invocations; created by prepare()."""
    return Path(parent) / (datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ') + f'-{os.getpid()}')


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def symbols(target, build=None):
    text = ((build or ROOT / 'build') / f'{target}.map').read_text()
    return {name: int(value, 16) for value, name in
            re.findall(r"^\s+([0-9A-F]{8})\s+([_\w]+)\s", text, re.M)}


def copy_media(source, destination):
    """Use an APFS clone when available; always give the run its own file."""
    source, destination = Path(source), Path(destination)
    if source.resolve() == destination.resolve():raise ValueError('Cannot overwrite a base media image')
    cloned = (sys.platform == 'darwin' and subprocess.run(
        ['/bin/cp', '-c', str(source), str(destination)], stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL).returncode == 0)
    if not cloned:
        destination.unlink(missing_ok=True)
        shutil.copyfile(source, destination)
    destination.chmod(0o600)


KEYS = {' ': 'SPACE', '\n': 'ENTER', '.': 'PERIOD', '/': 'SLASH',
        ';': 'SEMICOLON', "'": 'APOSTROPHE', '-': 'MINUS', '=': 'EQUAL',
        ',': 'COMMA', '[': 'LEFT_BRACKET', ']': 'RIGHT_BRACKET', '\b': 'BACKSPACE'}
SHIFTED = {':': 'SEMICOLON', '(': '9', ')': '0', '+': 'EQUAL', '*': '8', '_': 'MINUS',
           '{': 'LEFT_BRACKET', '}': 'RIGHT_BRACKET'}

def type_text(text, ticks=250000):
    commands = []
    for char in text:
        shifted = char in SHIFTED or char.isupper()
        key = SHIFTED.get(char, KEYS.get(char, char.upper()))
        if shifted:
            commands.append('press SHIFT')
        commands.append(f'tap {key}')
        if shifted:
            commands.append('release SHIFT')
        commands.append(f'run {ticks}')
    return commands


def program_launch(target='zpascal', build=None):
    ready = symbols(target, build)['_code_ready']
    # The child loader reads its versioned library after the small resident image
    # has loaded. Stop at its resident transition before sending IDE input.
    # Arm the ready breakpoint at child entry: direct loading can finish before
    # the old fixed post-Enter delay, leaving the breakpoint behind execution.
    return (type_text(f'H:/{target}.bin H:/{target}.zpl') +
            ['bp 0x4000', 'tap ENTER', 'run 2000000000', 'bc 0x4000',
             f'bp 0x{ready:x}', 's', f'run {LIBRARY_READY_CYCLES}', f'bc 0x{ready:x}'])


class ImageStop:
    """A logical breakpoint qualified by the expected resident image."""
    def __init__(self, address, program, memory_mode=None):
        self.address, self.program, self.memory_mode = address, program, memory_mode


def memory(text):
    result = {}
    for address, values in re.findall(r'\[DBG\] ([0-9a-fA-F]{4}): ((?:[0-9a-fA-F]{2} )+)', text):
        start = int(address, 16)
        result.update({start + i: value for i, value in enumerate(bytes.fromhex(values))})
    return result


# The text console only prints its interactive prompt on a terminal. `info`
# gives piped clients a flushed reply without advancing or changing the guest.
INFO_REPLY = re.compile(rb'Protocol \d+, emulator [^\r\n]+ Hz, trace capacity \d+, '
                        rb'DMA (?:on|off), frame output (?:on|off), scanlines (?:on|off)\r?\n')


class DebugConsole:
    """Supported console protocol; keep raw and captured journals separate."""
    def __init__(self, command, directory, timeout):
        self.directory, self.deadline = directory, time.monotonic()+timeout
        self.pending, self.acceptance = b'', []
        self.raw = (directory/'console-all.txt').open('wb')
        self.journal = (directory/'commands.txt').open('w')
        self.process = subprocess.Popen(command, cwd=directory, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
        # Windows cannot select on a subprocess pipe. Read in a worker so the
        # caller can use the same deadline for pipe output on every host.
        self.output = Queue()
        self.reader = Thread(target=self._read_output, daemon=True)
        self.reader.start()
        try:
            self.send('info')
            self.acceptance.append(self.response())
        except BaseException:
            self.close()
            raise

    def _read_output(self):
        try:
            with self.process.stdout as stream:
                for data in iter(lambda: stream.read(65536), b''):
                    self.output.put(data)
        finally:
            self.output.put(b'')

    def response(self, quitting=False, include_info=False):
        while True:
            match = None if quitting else INFO_REPLY.search(self.pending)
            if match:
                end = match.end() if include_info else match.start()
                result, self.pending = self.pending[:end], self.pending[match.end():]
                return result.decode(errors='replace')
            left = self.deadline-time.monotonic()
            try:
                if left <= 0:
                    raise Empty
                data = self.output.get(timeout=left)
            except Empty:
                raise RuntimeError('emulator console timed out; see console-all.txt') from None
            if not data:
                self.output.put(b'')
                if not quitting: raise RuntimeError('emulator closed before its reply; see console-all.txt')
                result, self.pending = self.pending, b''
                return result.decode(errors='replace')
            self.raw.write(data); self.raw.flush(); self.pending += data

    def send(self, commands):
        self.process.stdin.write((commands+'\n').encode()); self.process.stdin.flush()

    def command(self, command, capture=False):
        self.journal.write(command+'\n'); self.journal.flush()
        quitting = command.strip() == 'quit'
        info = command.strip() == 'info'
        self.send(command if quitting or info else command+'\ninfo')
        result = self.response(quitting, include_info=info)
        if capture: self.acceptance.append(result)
        return result

    def image_matcher(self, stop, image):
        """Snapshot the expected identity before running toward the breakpoint."""
        expected = image[:32]

        def matches():
            observed = memory(self.command('rb 0x4000 32'))
            return bytes(observed.get(0x4000+i, 0) for i in range(32)) == expected

        return matches

    def image_stop(self, stop, capture=True):
        """Stop only when the requested resident image occupies the address space."""
        image = (self.directory/'hostfs'/stop.program).read_bytes()
        matches = self.image_matcher(stop, image)
        self.command(f'bp 0x{stop.address:x}')
        try:
            for _ in range(1000):
                self.command('run 2000000000')
                frame = self.command('regs')
                matched = matches()
                if f'PC={stop.address:04x} ' in frame and matched:
                    if capture: self.acceptance.append(frame)
                    return
                self.command('s')
            raise RuntimeError('resident image breakpoint not reached; see console-all.txt')
        finally:
            self.command(f'bc 0x{stop.address:x}')

    def close(self):
        if self.process.poll() is None: self.process.terminate()
        try: self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill(); self.process.wait()
        self.reader.join(timeout=5)
        self.process.stdin.close(); self.raw.close(); self.journal.close()
        (self.directory/'console.txt').write_text(''.join(self.acceptance))


def prepare(directory, *, emulator=EMULATOR, rom=ROM, fixtures, tf_image, eeprom_image):
    """Create disposable media and HostFS; return launch command and media provenance."""
    directory.mkdir(parents=True, exist_ok=False)
    hostfs = directory / 'hostfs'
    hostfs.mkdir()
    for filename, value in fixtures.items():
        path = hostfs / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(value, (str, os.PathLike)):
            shutil.copyfile(value, path)
        else:
            path.write_bytes(value)
    shutil.copyfile(rom, directory / 'rom.img')
    media = {}
    for name, value in (('tf.img', tf_image), ('eeprom.img', eeprom_image)):
        destination = directory / name
        if isinstance(value, (str, os.PathLike)):
            copy_media(value, destination)
        else:
            destination.write_bytes(value)
        media[name] = {
            'source': str(value) if isinstance(value, (str, os.PathLike)) else 'explicit custom bytes',
            'initial_sha256': sha(destination),
        }
    command = [str(emulator), '--console', '--rom', str(directory / 'rom.img'),
               '--hostfs', str(hostfs),
               '-t', str(directory / 'tf.img'), '-e', str(directory / 'eeprom.img')]
    return command, media


def dispatch_command(console, command):
    if isinstance(command, ImageStop):
        console.image_stop(command)
    else:
        return console.command(command, capture=True)


def execute(command, directory, commands, *, timeout=180, console_class=None, after_command=None, dispatch=dispatch_command):
    """Run batch or live commands, retaining journals and failure details."""
    live = console_class is not None or after_command is not None or any(isinstance(item, ImageStop) for item in commands)
    if not live: (directory / 'commands.txt').write_text('\n'.join(commands) + '\n')
    if live:
        console = (console_class or DebugConsole)(command, directory, timeout)
        active = None
        try:
            for active in commands:
                response = dispatch(console, active)
                if after_command is not None and isinstance(active, str):
                    after_command(active, response, directory)
            code = console.process.wait(timeout=5)
            if code: raise RuntimeError(f'{directory.name}: emulator exit {code}')
        except Exception as error:
            failure = {'kind': type(error).__name__, 'message': str(error),
                       'line': len(getattr(console, 'lines', ()))+1,
                       'program': getattr(active, 'program', None),
                       'memory_mode': getattr(active, 'memory_mode', None),
                       'last_observation': getattr(console, 'last_observation', '')}
            (directory/'input-error.json').write_text(json.dumps(failure, indent=2)+'\n')
        finally: console.close()
        return (directory/'console.txt').read_text()
    try:
        # Keep a live journal: a long run or a failed checkpoint must remain
        # inspectable before the subprocess exits, including on timeout.
        with (directory/'console.txt').open('wb') as capture:
            result = subprocess.run(command, input='\n'.join(['info', *commands]) + '\n', text=True,
                                    stdout=capture, stderr=subprocess.STDOUT,
                                    cwd=directory, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(f'{directory.name}: emulator timed out; see retained capture') from error
    if result.returncode:
        raise RuntimeError(f'{directory.name}: emulator exit {result.returncode}')
    capture = directory/'console.txt'
    raw = capture.read_bytes()
    if not INFO_REPLY.search(raw):
        raise RuntimeError(f'{directory.name}: emulator did not enter its console; see retained capture')
    raw = INFO_REPLY.sub(b'', raw, count=1)
    capture.write_bytes(raw)
    return raw.decode(errors='replace')
