"""Deterministic NAM fixtures, instruction measurements and streaming invariants.

No recordings are needed: model weights and test signals are generated here.
Instruction counts are emulator observations, never Cortex-M7 cycle estimates.
"""

import hashlib
import math
import random
import struct

from arm import Machine, SCRATCH


BLOB = SCRATCH
INPUT = SCRATCH + 0x40000
OUTPUT = SCRATCH + 0x80000
SCRATCH_BYTES = 0x40000


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _floats(values):
    return struct.pack("<%df" % len(values), *values)


def _model(c, layers=8, kernel=3, head=16, dilations=None, slope=0.1):
    """The default shapes and weight seed match the historical nam-114 study."""
    ds = list(dilations) if dilations is not None else [1 << i for i in range(layers)]
    if len(ds) != layers:
        raise ValueError("a dilation is required for every layer")
    rng = random.Random(434)
    nw = c + layers * (kernel * c * c + 3 * c + c * c) + head * c + 1
    header = struct.pack("<4s4I2f32x", b"OSNM", 1, c, layers, head, 1, 48000)
    descriptors = b"".join(struct.pack("<IIf", kernel, d, slope) for d in ds)
    return header + descriptors + _floats([rng.uniform(-0.25, 0.25) for _ in range(nw)])


def models(a2: bytes, full: bool) -> dict[str, bytes]:
    fixtures = {f"C{c}": _model(c) for c in (2, 3, 4, 8)}
    fixtures["A2"] = a2
    if full:
        fixtures.update({
            "C3-k1": _model(3, 1, 1, 1, slope=0),
            "C2-mixed": _model(2, 4, 2, 7, [1, 3, 8, 17], 1),
            "C3-fallback": _model(3, 3, 3, 3, [1, 5, 16], -0.1),
            "C4-wide": _model(4, 3, 5, 32, [1, 3, 16], 1.1),
            "C8-wide": _model(8, 2, 9, 3, [1, 7]),
        })
    return fixtures


def _shape(blob):
    if len(blob) < 60 or blob[:4] != b"OSNM":
        raise ValueError("expected a converted OSNM fixture")
    version, c, layers, head = struct.unpack_from("<4I", blob, 4)
    if version != 1 or c not in (2, 3, 4, 8) or not 1 <= layers <= 32 or not 1 <= head <= 32:
        raise ValueError("invalid NAM fixture header")
    if len(blob) < 60 + layers * 12:
        raise ValueError("truncated NAM layer descriptors")
    lookbacks = []
    for i in range(layers):
        k, d, slope = struct.unpack_from("<IIf", blob, 60 + i * 12)
        if not 1 <= k <= 64 or not 1 <= d <= 4096 or not math.isfinite(slope):
            raise ValueError("invalid NAM layer descriptor")
        lookbacks.append((k - 1) * d)
    return c, layers, head, 1 + sum(lookbacks) + head - 1, max(lookbacks) + 32


def _signals(length):
    rng = random.Random(53)
    pieces = {
        "silence": _floats([0.0] * 64),
        "impulse": _floats([0.45] + [0.0] * 63),
        "sine": _floats([0.3 * math.sin(2 * math.pi * 997 * i / 48000) for i in range(128)]),
        "noise": _floats([rng.uniform(-0.45, 0.45) for _ in range(256)]),
    }
    period = b"".join(pieces.values())
    stream = (period * ((length * 4 + len(period) - 1) // len(period)))[:length * 4]
    return stream, {key: _sha(value) for key, value in pieces.items()}


def _load(machine, engine, blob, count=False):
    if len(blob) > SCRATCH_BYTES:
        raise ValueError("NAM fixture exceeds scratch buffer")
    machine.mu.mem_write(BLOB, blob)
    result = machine.call("nam_load_at", engine, BLOB, len(blob), count=count)
    if result != 0:
        raise ValueError(f"NAM fixture rejected by engine {engine}: {result:#x}")
    return machine.ticks if count else None


def _stream(machine, engine, data, sizes=(32,), inplace=False):
    """Return raw output, rejecting non-finite samples before any hash comparison."""
    result = bytearray()
    offset, turn = 0, 0
    while offset < len(data):
        size = min(sizes[turn % len(sizes)], (len(data) - offset) // 4)
        if size <= 0 or size * 4 > SCRATCH_BYTES:
            raise ValueError("invalid stream partition")
        chunk = data[offset:offset + 4 * size]
        machine.mu.mem_write(INPUT, chunk)
        dest = INPUT if inplace else OUTPUT
        machine.call("nam_process_at", engine, INPUT, dest, size)
        out = bytes(machine.mu.mem_read(dest, size * 4))
        _finite(out, f"engine {engine}, frame {offset // 4}")
        result.extend(out)
        offset += size * 4
        turn += 1
    return bytes(result)


def _finite(data, label):
    if not all(math.isfinite(x[0]) for x in struct.iter_unpack("<f", data)):
        raise ValueError(f"non-finite NAM output: {label}")


def _same(actual, expected, label):
    if actual != expected:
        if len(actual) != len(expected):
            raise ValueError(f"NAM {label}: output lengths differ")
        frame = next(i // 4 for i, (a, b) in enumerate(zip(actual, expected)) if a != b)
        raise ValueError(f"NAM {label}: output differs at frame {frame}")


def measure(path, name, blob, full) -> dict:
    c, layers, head, rf, ring = _shape(blob)
    stream, signal_hashes = _signals(max(513, ring + 65, rf + 65 if full else 0))
    warm = stream * ((rf * 4 // len(stream)) + 1)
    counts, audio = {}, {}
    sizes = (1, 7, 32, 64) if full else (32,)
    repetitions = 8 if full else 2
    # Each engine starts in a fresh emulator: neither benefits from a previous load.
    for engine in (0, 1):
        m = Machine(path)
        prefix = f"e{engine}"
        time_setup = full or name != "A2" or engine == 0
        ticks = _load(m, engine, blob, count=time_setup)
        if time_setup:
            counts[f"{prefix}/cold"] = [ticks]
        observed_rf = m.call("nam_rf_at", engine)
        if observed_rf != rf:
            raise ValueError(f"{name}: receptive field {observed_rf} != expected {rf}")
        # A nonzero probe avoids timing only silent activation branches. The
        # stream's noise segment begins after 64 silence + 64 impulse + 128 sine.
        probe = stream[256 * 4:320 * 4]
        m.mu.mem_write(INPUT, probe[:128])
        m.call("nam_process_at", engine, INPUT, OUTPUT, 32, count=True)
        counts[f"{prefix}/first32"] = [m.ticks]
        first = bytes(m.mu.mem_read(OUTPUT, 128))
        _finite(first, f"{prefix} first32")
        audio[f"{prefix}/first32"] = _sha(first)
        m.call("nam_reset_at", engine)
        _same(_stream(m, engine, probe[:128]), first, f"{prefix} first32 reset")
        # Advance through the full receptive field so timing represents a settled
        # stream, then sample ring phases independently for each processing size.
        for size in sizes:
            m.call("nam_reset_at", engine)
            _stream(m, engine, warm)
            m.mu.mem_write(INPUT, probe[:size * 4])
            series, timed = [], bytearray()
            for _ in range(repetitions):
                m.call("nam_process_at", engine, INPUT, OUTPUT, size, count=True)
                series.append(m.ticks)
                out = bytes(m.mu.mem_read(OUTPUT, size * 4))
                _finite(out, f"{prefix}/{size}")
                timed.extend(out)
            counts[f"{prefix}/{size}"] = series
            m.call("nam_reset_at", engine)
            _stream(m, engine, warm)
            untimed = _stream(m, engine, probe[:size * 4] * repetitions, (size,))
            _same(bytes(timed), untimed, f"{prefix}/{size} instruction instrumentation")
            audio[f"{prefix}/{size}"] = _sha(timed)

        m.call("nam_reset_at", engine, count=time_setup)
        if time_setup:
            counts[f"{prefix}/reset"] = [m.ticks]
        reference = _stream(m, engine, stream)
        values = [value[0] for value in struct.iter_unpack("<f", reference)]
        if min(values) == max(values):
            raise ValueError(f"{name} {prefix}: flat output for varying test signals")
        audio[f"{prefix}/stream"] = _sha(reference)
        m.call("nam_reset_at", engine)
        _same(_stream(m, engine, stream, inplace=True), reference, f"{prefix} in-place")
        m.call("nam_reset_at", engine)
        _same(_stream(m, engine, stream, (1, 7, 31, 33, 64), True), reference,
              f"{prefix} variable boundaries")
        # reset() promises clear + receptive-field silent prewarm. Compare the
        # observable continuation after dirty histories, not just immediate silence.
        m.call("nam_clear_at", engine)
        _stream(m, engine, bytes(rf * 4), (64,))
        _same(_stream(m, engine, stream), reference, f"{prefix} silent initialization")
        time_reload = full or name != "A2"
        ticks = _load(m, engine, blob, count=time_reload)
        if time_reload:
            counts[f"{prefix}/reload"] = [ticks]
        _same(_stream(m, engine, stream), reference, f"{prefix} reload")
        # Distinct model B dirties the shared arena before A is restored.
        _load(m, engine, _model(2 if c != 2 else 3, 1, 1, 1))
        _stream(m, engine, stream[:256])
        _load(m, engine, blob)
        _same(_stream(m, engine, stream), reference, f"{prefix} A-B-A switching")
        # Loading/resetting the other engine must not change this engine's
        # continuation. Use two identical dirty states and compare the next block.
        continuation = stream[:256]
        expected = _stream(m, engine, continuation)
        _load(m, engine, blob)
        _stream(m, engine, stream)
        _load(m, 1 - engine, _model(3, 1, 1, 1))
        m.call("nam_reset_at", 1 - engine)
        _same(_stream(m, engine, continuation), expected, f"{prefix} engine isolation")
    if audio["e0/stream"] != audio["e1/stream"]:
        raise ValueError(f"{name}: processing engines produce different audio")
    return {"counts": counts, "audio": audio, "model_sha256": _sha(blob),
            "signal_sha256": signal_hashes, "stream_sha256": _sha(stream),
            "warmup_sha256": _sha(warm), "warmup_frames": len(warm) // 4,
            "frames": len(stream) // 4, "channels": c, "layers": layers,
            "head": head, "receptive_field": rf}
