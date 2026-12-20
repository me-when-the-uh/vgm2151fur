"""HuC6280 (PC Engine / TurboGrafx-16) PSG -> notes, wavetables and PCM.

The HuC6280 PSG is a six-voice wavetable chip.  VGM writes arrive on command
``0xB9`` as a register/value pair; the register file starts with a channel
select latch at 0x00 followed by per-channel writes:

    0x00  channel select (bits 0-2, six voices)
    0x01  global balance (left/right nibbles)
    0x02  frequency low byte
    0x03  frequency high nibble (12-bit period)
    0x04  control: bit 7 enable, bit 6 direct-D/A, bits 0-4 volume (0-31)
    0x05  channel balance (left/right nibbles)
    0x06  waveform data (5-bit) / direct-D/A sample
    0x07  noise (bit 7 enable on voices 4/5, bits 0-4 period)
    0x08  LFO frequency
    0x09  LFO control

A voice sounds at ``clock / (32 * period)`` and its waveform is 32 five-bit
samples.  There is no key-on register: the enable bit plus a non-zero control
volume is the gate, exactly like the SN76489 collector.

Furnace's PC Engine platform writes the pitch-table value straight into the
period register (no -1), so a period round-trips through ``_pitch`` with
``period_offset=0`` at the PSG clock and a divider of 32.

The waveform buffer is written through 0x06 while the voice is disabled and
not in direct-D/A mode; the write index resets on a 1->0 direct-D/A transition
and advances on each disabled write (``pce_psg.cpp``).  A driver usually
reloads all 32 bytes before a note, and that image becomes the instrument's
wavetable.  Rapid mid-note rewrites become the instrument's wave macro.

Direct-D/A mode turns 0x06 into a 5-bit PCM register.  The DAC stream control
commands (0x90-0x95) feed those 8-bit DDA levels from a type-0x05 data block;
each play becomes an 8-bit sample body.
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field

from vgm2151fur.pitch import furnace_period_note
from vgm2151fur.vgm import STREAM_C6280, VGM_RATE, VgmFile

HUC6280_CHANNELS = 6
HUC6280_WAVE_LEN = 32
HUC6280_DEFAULT_CLOCK = 3579545  # PSG clock (COLOR_NTSC)
# The chip's counter runs at PSG clock / 32 with a 12-bit period register.
HUC6280_CPU_DIVIDER = 32
HUC6280_MAX_PERIOD = 0xFFF
# A driver writing the note's own registers a few milliseconds after the gate
# is still describing this note, not a bend (same rule as SCC/C140).
HUC6280_REFIT_SAMPLES = 735
# The LO and HI bytes of one 12-bit frequency update land within a few samples.
HUC6280_FREQ_PAIR_GAP = 64
# A driver writes the note's attack volume/balance a few samples after the
# gate. A change this close is that note's first level, not an envelope step;
# folding it into the note's own volume keeps the attack transient on the row
# instead of dropping it as a same-row volume step.
HUC6280_ATTACK_WINDOW = 64
# A whole-waveform rewrite is a burst of byte writes; only the settled image is
# a step of a morph.
WAVE_BURST_SAMPLES = 64
WAVE_PTS_MAX = 4096
# Shorter gates are driver housekeeping, not music.
HUC6280_MIN_NOTE = 100

REG_SELECT = 0x00
REG_GLOBAL_BALANCE = 0x01
REG_FREQ_LO = 0x02
REG_FREQ_HI = 0x03
REG_CTRL = 0x04
REG_CH_BALANCE = 0x05
REG_WAVE = 0x06
REG_NOISE = 0x07
REG_LFO_FREQ = 0x08
REG_LFO_CTRL = 0x09

CTRL_ENABLE = 0x80
CTRL_DDA = 0x40
CTRL_VOLUME = 0x1F
NOISE_ENABLE = 0x80
NOISE_MASK = 0x1F

# The chip scales a 4-bit balance nibble through this table before summing the
# three attenuators.  The converter maps the balance register straight to
# Furnace's 08xy, so the core applies the same table itself; the constant is
# only used for the effective-level helper and docs.
BALANCE_SCALE = (
    0x00, 0x03, 0x05, 0x07, 0x09, 0x0B, 0x0D, 0x0F,
    0x10, 0x13, 0x15, 0x17, 0x19, 0x1B, 0x1D, 0x1F,
)


def _scale_inv(att: int) -> int:
    """The balance nibble whose BALANCE_SCALE entry is closest to `att`."""
    return min(range(16), key=lambda i: abs(BALANCE_SCALE[i] - att))


_BALANCE_INV = tuple(_scale_inv(a) for a in range(32))


def pce_effective(control_vol: int, balance: int) -> tuple[int, int]:
    """Split the PCE attenuators into (volume column, 08xy pan).

    The chip's per-side level is ``0x1F - min(0x1F, gbal + bal + al)`` where
    ``al = 0x1F - control_vol`` and each balance nibble becomes
    ``0x1F - BALANCE_SCALE[nibble]``.  A driver may use the control volume or
    the balance register (or both) for its envelope, so the converter puts the
    louder side's level on the volume column and the left/right ratio on the
    pan.  Feeding that back through the same chip model reproduces the original
    two levels exactly: the louder side is nibble 15 with ``al = 0x1F - peak``,
    and the quieter side picks the nibble whose attenuation closes the gap.
    """
    al = 0x1F - (control_vol & 0x1F)
    bl = 0x1F - BALANCE_SCALE[(balance >> 4) & 0x0F]
    br = 0x1F - BALANCE_SCALE[balance & 0x0F]
    left = 0x1F - min(0x1F, bl + al)
    right = 0x1F - min(0x1F, br + al)
    peak = max(left, right)
    if peak <= 0:
        return 0, 0
    pl = _BALANCE_INV[left + 0x1F - peak]
    pr = _BALANCE_INV[right + 0x1F - peak]
    return peak, ((pl & 15) << 4) | (pr & 15)


def huc6280_period_hz(clock: int, period: int) -> float:
    """Voice frequency for a 12-bit period register, in Hz."""
    p = period if period else 4096
    return (clock or HUC6280_DEFAULT_CLOCK) / (HUC6280_CPU_DIVIDER * p)


def huc6280_note(clock: int, period: int) -> tuple[int, int]:
    """Period register -> (Furnace note, E5) for the same register.

    Furnace's PC Engine platform writes the pitch-table value without an
    offset, and its table runs at the doubled CPU clock with a divider of 64,
    which is the PSG clock with a divider of 32.
    """
    return furnace_period_note(
        clock=clock or HUC6280_DEFAULT_CLOCK,
        divider=HUC6280_CPU_DIVIDER,
        value=max(0, min(HUC6280_MAX_PERIOD, period)),
        period_offset=0,
        maximum=HUC6280_MAX_PERIOD,
    )


def huc6280_noise_note(noise: int) -> int:
    """Furnace note for a ``0x07`` periodic-noise value (properNoiseLayout).

    The platform writes ``note - 60`` back to the noise register, so the
    register value is the note's offset from C-4.
    """
    return 60 + (noise & NOISE_MASK)


def _effective_period(period: int) -> int:
    # A period of 0 loads the counter with 4096, the longest (lowest) period.
    return period if period else 4096


def _period_delta(base: int, new: int) -> int:
    """1/64-semitone change from one 12-bit period to another."""
    base = _effective_period(max(0, base))
    new = _effective_period(max(0, new))
    return int(round(64.0 * 12.0 * math.log2(base / new)))


@dataclass
class Huc6280Hit:
    sample_time: int
    chip_id: int
    voice: int
    period: int
    vol: int                  # control volume (0-31)
    wave: bytes               # 32 five-bit samples
    balance: int = 0          # channel balance register (0x05)
    noise: int = 0            # 0x07 register
    off_sample: int = 0
    pitch_pts: list[tuple[int, int]] = field(default_factory=list)
    vol_pts: list[tuple[int, int]] = field(default_factory=list)
    balance_pts: list[tuple[int, int]] = field(default_factory=list)
    wave_pts: list[tuple[int, bytes]] = field(default_factory=list)
    noise_pts: list[tuple[int, int]] = field(default_factory=list)


@dataclass
class Huc6280Off:
    sample_time: int
    chip_id: int
    voice: int


@dataclass
class Huc6280Note:
    """A gate-to-gate interval of one voice, with everything it needs."""

    hit: Huc6280Hit
    end_sample: int  # 0 = still sounding
    wave_index: int = 0


def _blank_chip() -> dict:
    return {
        "select": 0,
        "wave": [bytearray(HUC6280_WAVE_LEN) for _ in range(HUC6280_CHANNELS)],
        "widx": [0] * HUC6280_CHANNELS,
        "freq": [0] * HUC6280_CHANNELS,
        "control": [0] * HUC6280_CHANNELS,
        "balance": [0] * HUC6280_CHANNELS,
        "noise": [0] * HUC6280_CHANNELS,
        "global_balance": 0,
        "lfo_freq": 0,
        "lfo_ctrl": 0,
        "active": [None] * HUC6280_CHANNELS,
        "gate_time": [0] * HUC6280_CHANNELS,
        "refit_until": [0] * HUC6280_CHANNELS,
    }


def collect_huc6280(
    vgm: VgmFile,
) -> tuple[list[Huc6280Note], list[Huc6280Off], list[bytes], list[str]]:
    """Walk the 0xB9 register stream into notes.

    Returns (notes, key-offs, distinct waveforms, warnings).  Waveforms are
    deduplicated so voices or notes sharing one image share one instrument.
    """
    warnings: list[str] = []
    notes: list[Huc6280Note] = []
    offs: list[Huc6280Off] = []
    waves: dict[bytes, int] = {}
    chips = sorted({w.chip_id for w in vgm.writes if w.chip == "huc6280"})
    if not chips:
        return [], [], [], warnings
    state: dict[int, dict] = {cid: _blank_chip() for cid in chips}
    acc: Counter = Counter()

    def wave_index(wave: bytes) -> int:
        idx = waves.get(wave)
        if idx is None:
            idx = len(waves)
            waves[wave] = idx
        return idx

    def _on(st: dict, voice: int) -> bool:
        control = st["control"][voice]
        # Direct-D/A mode is a 5-bit PCM stream, not a wavetable gate.
        if control & CTRL_DDA:
            return False
        return bool(control & CTRL_ENABLE) and (control & CTRL_VOLUME) > 0

    def open_gate(st: dict, cid: int, voice: int, t: int) -> None:
        wave = bytes(st["wave"][voice])
        hit = Huc6280Hit(
            sample_time=t,
            chip_id=cid,
            voice=voice,
            period=st["freq"][voice],
            vol=st["control"][voice] & CTRL_VOLUME,
            wave=wave,
            balance=st["balance"][voice],
            noise=st["noise"][voice],
        )
        st["active"][voice] = hit
        st["gate_time"][voice] = t
        st["refit_until"][voice] = t + HUC6280_REFIT_SAMPLES

    def close(st: dict, cid: int, voice: int, t: int, *, emit_off: bool = True) -> None:
        hit = st["active"][voice]
        if hit is None:
            return
        hit.off_sample = t
        if t - hit.sample_time >= HUC6280_MIN_NOTE:
            if emit_off:
                offs.append(Huc6280Off(t, cid, voice))
            notes.append(Huc6280Note(
                hit=hit, end_sample=t, wave_index=wave_index(hit.wave),
            ))
        else:
            acc["glitch"] += 1
        st["active"][voice] = None

    def update_gate(st: dict, cid: int, voice: int, t: int) -> None:
        on = _on(st, voice)
        hit = st["active"][voice]
        if on and hit is None:
            open_gate(st, cid, voice, t)
        elif not on and hit is not None:
            close(st, cid, voice, t)

    def note_live(st: dict, voice: int):
        return st["active"][voice]

    def update_pitch(st: dict, voice: int, t: int) -> None:
        hit = note_live(st, voice)
        if hit is None:
            return
        period = st["freq"][voice]
        cur = hit.pitch_pts[-1][1] if hit.pitch_pts else hit.period
        if cur == period:
            return
        if t <= st["refit_until"][voice]:
            # The driver rewrote the note's own pitch inside the frame.
            hit.period = period
            return
        # A 12-bit update is a LO/HI pair; the two writes can land a few
        # samples apart. Keep only the settled value so the transient low byte
        # never becomes a pitch step (a 730-sample merge would instead eat the
        # driver's per-frame vibrato).
        if hit.pitch_pts and t - hit.pitch_pts[-1][0] <= HUC6280_FREQ_PAIR_GAP:
            hit.pitch_pts[-1] = (t, period)
        else:
            hit.pitch_pts.append((t, period))

    def update_volume(st: dict, voice: int, t: int) -> None:
        hit = note_live(st, voice)
        if hit is None:
            return
        vol = st["control"][voice] & CTRL_VOLUME
        if t == hit.sample_time:
            hit.vol = vol
        elif not hit.vol_pts or hit.vol_pts[-1][1] != vol:
            hit.vol_pts.append((t, vol))

    def update_balance(st: dict, voice: int, t: int) -> None:
        hit = note_live(st, voice)
        if hit is None:
            return
        balance = st["balance"][voice]
        if t == hit.sample_time:
            hit.balance = balance
        elif not hit.balance_pts or hit.balance_pts[-1][1] != balance:
            hit.balance_pts.append((t, balance))

    def update_noise(st: dict, voice: int, t: int) -> None:
        hit = note_live(st, voice)
        if hit is None:
            return
        noise = st["noise"][voice]
        if t == hit.sample_time:
            hit.noise = noise
        elif not hit.noise_pts or hit.noise_pts[-1][1] != noise:
            hit.noise_pts.append((t, noise))

    def write_wave(st: dict, voice: int, val: int, t: int) -> None:
        control = st["control"][voice]
        if not (control & CTRL_DDA):
            # A waveform byte, not a direct-D/A sample.
            st["wave"][voice][st["widx"][voice]] = val & 0x1F
        if (control & 0xC0) == 0x00:
            st["widx"][voice] = (st["widx"][voice] + 1) & 0x1F
        hit = note_live(st, voice)
        if hit is None or (control & CTRL_DDA):
            return
        img = bytes(st["wave"][voice])
        if not any(img):
            return
        last = hit.wave_pts[-1] if hit.wave_pts else None
        if last is not None and t - last[0] <= WAVE_BURST_SAMPLES:
            # A whole-image rewrite is a burst of byte writes.
            hit.wave_pts[-1] = (last[0], img)
            return
        if last is not None and img == last[1]:
            return
        if len(hit.wave_pts) >= WAVE_PTS_MAX:
            acc["wave_mid"] += 1
            return
        hit.wave_pts.append((t, img))

    for w in vgm.writes:
        if w.chip != "huc6280":
            continue
        cid = w.chip_id
        st = state.setdefault(cid, _blank_chip())
        reg = w.reg & 0x7F
        val = w.val & 0xFF
        t = w.sample
        if reg == REG_SELECT:
            st["select"] = val & 0x07
            continue
        if reg == REG_GLOBAL_BALANCE:
            st["global_balance"] = val
            continue
        if reg == REG_LFO_FREQ:
            st["lfo_freq"] = val
            continue
        if reg == REG_LFO_CTRL:
            st["lfo_ctrl"] = val
            continue
        voice = st["select"]
        if voice >= HUC6280_CHANNELS:
            continue
        if reg == REG_FREQ_LO:
            st["freq"][voice] = (st["freq"][voice] & 0x0F00) | val
            update_pitch(st, voice, t)
        elif reg == REG_FREQ_HI:
            st["freq"][voice] = (st["freq"][voice] & 0x00FF) | ((val & 0x0F) << 8)
            update_pitch(st, voice, t)
        elif reg == REG_CTRL:
            old = st["control"][voice]
            if (old & CTRL_DDA) and not (val & CTRL_DDA):
                st["widx"][voice] = 0
            if not (old & CTRL_ENABLE) and (val & CTRL_ENABLE):
                if not (val & CTRL_DDA):
                    st["widx"][voice] = (st["widx"][voice] + 1) & 0x1F
            st["control"][voice] = val
            update_gate(st, cid, voice, t)
            update_volume(st, voice, t)
        elif reg == REG_CH_BALANCE:
            st["balance"][voice] = val
            update_balance(st, voice, t)
        elif reg == REG_WAVE:
            write_wave(st, voice, val, t)
        elif reg == REG_NOISE:
            st["noise"][voice] = val
            update_noise(st, voice, t)

    for cid, st in state.items():
        for voice in range(HUC6280_CHANNELS):
            if st["active"][voice] is not None:
                hit = st["active"][voice]
                notes.append(Huc6280Note(
                    hit=hit, end_sample=0, wave_index=wave_index(hit.wave),
                ))
                st["active"][voice] = None

    if acc.get("glitch"):
        warnings.append(
            f"HuC6280: ignored {acc['glitch']} sub-frame tone gates"
        )
    if acc.get("wave_mid"):
        warnings.append(
            f"{acc['wave_mid']} HuC6280 waveform changes past the "
            f"{WAVE_PTS_MAX}-entry cap were dropped from a note's morph"
        )
    wave_list = [b""] * len(waves)
    for wave, idx in waves.items():
        wave_list[idx] = wave
    return notes, offs, wave_list, warnings


# ---------------------------------------------------------------------------
# Direct-D/A PCM (DAC stream control 0x90-0x95 and direct 0x06 writes)

PCM_MAX_GAP = 64
PCM_MAX_MEDIAN_DT = 16
PCM_MIN_WRITES = 8
PCM_SPLIT_GAP = 2048
PCM_MIN_RATE = 4000
PCM_MAX_RATE = 32000
# Direct-D/A bodies repeat the same hit with resampling jitter and sometimes
# at a different scale (driver volume baked into the 5-bit stream).  Compare
# opening frames after normalizing their mean/RMS, keep the longest body, and
# fold the scale ratio into each replayed hit's volume.  Furnace interrupts a
# longer sample when the next short hit triggers, so the shorter fragment can
# safely reuse the longer body.
PCM_SIMILAR_FRAMES = 4096
PCM_SIMILAR_SHIFT = 8
PCM_SIMILAR_STEP = 4
PCM_SIMILAR_MAD = 0.16
PCM_SIMILAR_COARSE = 128


@dataclass
class Huc6280PcmSample:
    """One 8-bit body converted from a stream of 5-bit DDA levels."""

    name: str
    data: bytes
    rate: int
    loop: bool = False
    start: int = 0
    end: int = 0
    # Direct 0x06 streams group 120 bodies into a DIV_INS_AMIGA sample map.
    sample_map: bool = False


@dataclass
class Huc6280PcmHit:
    sample_time: int
    end_time: int
    sample_index: int
    voice: int  # channel the DDA stream writes (0-5)
    chip_id: int = 0
    # The DAC stream byte rate at this play.  The driver changes it 23442
    # times on the faceball rip, so it is the note's pitch, not a fixed
    # per-body property.
    rate: int = 0
    # Direct-D/A hits carry the control-volume/balance level as an effective
    # PCE volume (0-31) and 08xy pan; DAC-stream plays have no register state.
    vol: int = 31
    pan: int = 0
    no_pan: bool = True
    sample_map: bool = False


@dataclass
class _DdaSegment:
    chip_id: int
    voice: int
    start: int
    vol: int
    balance: int
    points: list[tuple[int, int]] = field(default_factory=list)
    end: int = 0


def _dda_to_s8(body: bytes) -> bytes:
    """5-bit DDA level -> the 8-bit body Furnace's PCE sample path replays.

    Furnace turns a sample byte back into its DDA register with
    ``(int8_t)(b ^ 0x80) >> 3 & 0x1f``.  Choosing ``b = ((v << 3) + 0x80)``
    makes that expression return ``v`` for all 0-31, so the register stream is
    reproduced exactly.
    """
    return bytes((((v & 0x1F) << 3) + 0x80) & 0xFF for v in body)


def _pcm_body(
    play, vgm: VgmFile,
) -> tuple[bytes, bool] | None:
    """The DDA body one DAC-stream play reads, or None if the bank is absent."""
    if play.block >= 0:
        blocks = getattr(vgm, "huc6280_pcm_blocks", ())
        if 0 <= play.block < len(blocks):
            return blocks[play.block], play.loop
        return None
    bank = getattr(vgm, "huc6280_pcm", b"")
    if not bank:
        return None
    start = max(0, play.offset & 0x7FFFFFFF)
    if play.length > 0:
        end = start + play.length
    else:
        end = len(bank)
    body = bytes(bank[start:end])
    return body, play.loop


def _direct_dda_rate(pieces: list[list[tuple[int, int]]]) -> int:
    """Playback rate shared by one voice's direct 0x06 writes.

    VGM sample timestamps quantize a fixed timer period to adjacent integer
    gaps (6/7 here), so the median gap rounds the rate noticeably sharp.  The
    modal gap identifies the normal cadence; averaging the small cluster
    around it recovers the true average interval while ignoring stalls.
    """
    gaps: list[int] = []
    for points in pieces:
        for i in range(len(points) - 1):
            gap = points[i + 1][0] - points[i][0]
            if 0 < gap <= PCM_MAX_GAP:
                gaps.append(gap)
    if not gaps:
        return 0
    counts = Counter(gaps)
    mode, _n = max(counts.items(), key=lambda item: (item[1], -item[0]))
    if mode > PCM_MAX_MEDIAN_DT:
        return 0
    core = [g for g in gaps if mode - 1 <= g <= mode + 2]
    if not core:
        core = gaps
    mean = sum(core) / len(core)
    if mean <= 0:
        return 0
    rate = int(round(VGM_RATE / mean))
    return max(PCM_MIN_RATE, min(PCM_MAX_RATE, rate))


def _resample_dda(points: list[tuple[int, int]], rate: int) -> bytes:
    """Sample-and-hold the 5-bit DDA register on a uniform timeline."""
    t0 = points[0][0]
    t1 = points[-1][0]
    span = max(1, t1 - t0)
    frames = max(1, int(round(span * rate / VGM_RATE)) + 1)
    out = bytearray(frames)
    i = 0
    cur = points[0][1]
    step = VGM_RATE / rate
    for k in range(frames):
        t = t0 + k * step
        while i + 1 < len(points) and points[i + 1][0] <= t:
            i += 1
            cur = points[i][1]
        out[k] = cur
    return bytes(out)


def _split_dda_pauses(
    points: list[tuple[int, int]],
) -> list[list[tuple[int, int]]]:
    """Split a direct stream at pauses long enough to be a new sample."""
    out: list[list[tuple[int, int]]] = []
    cur: list[tuple[int, int]] = []
    prev = None
    for point in points:
        if prev is not None and point[0] - prev > PCM_SPLIT_GAP:
            if cur:
                out.append(cur)
            cur = []
        cur.append(point)
        prev = point[0]
    if cur:
        out.append(cur)
    return out


def _direct_shape_values(data: bytes) -> list[int]:
    """Signed 5-bit steps (-16..15) for shape comparison."""
    return [(b if b < 128 else b - 256) // 8 for b in data]


def _shape_score(
    xs: list[int], ys: list[int],
) -> tuple[float, float] | None:
    """Return (normalized MAD, member/anchor RMS ratio)."""
    n = len(xs)
    if n <= 0:
        return None
    ma = sum(xs) / n
    mb = sum(ys) / n
    va = sum((x - ma) * (x - ma) for x in xs) / n
    vb = sum((y - mb) * (y - mb) for y in ys) / n
    if va < 1e-9 or vb < 1e-9:
        if va < 1e-9 and vb < 1e-9:
            return 0.0, 1.0
        return None
    rmsa = math.sqrt(va)
    rmsb = math.sqrt(vb)
    mad = sum(
        abs((x - ma) / rmsa - (y - mb) / rmsb)
        for x, y in zip(xs, ys)
    ) / n
    return mad, rmsa / rmsb


def _overlap_at_shift(la: int, lb: int, shift: int) -> int:
    if shift >= 0:
        return max(0, min(la - shift, lb))
    return max(0, min(la, lb + shift))


def _shape_score_at_shift(
    a: list[int], b: list[int], shift: int, n_used: int,
) -> tuple[float, float] | None:
    if shift >= 0:
        aa = a[shift:shift + n_used]
        bb = b[:n_used]
    else:
        aa = a[:n_used]
        bb = b[-shift:-shift + n_used]
    return _shape_score(
        aa[::PCM_SIMILAR_STEP], bb[::PCM_SIMILAR_STEP],
    )


def _coarse_direct_score(a: list[int], b: list[int], limit: int) -> float:
    la = len(a)
    lb = len(b)
    clim = min(limit, PCM_SIMILAR_COARSE)
    best = 99.0
    for shift in range(-PCM_SIMILAR_SHIFT, PCM_SIMILAR_SHIFT + 1):
        n = min(_overlap_at_shift(la, lb, shift), clim)
        if n <= PCM_SIMILAR_STEP:
            continue
        score = _shape_score_at_shift(a, b, shift, n)
        if score is not None and score[0] < best:
            best = score[0]
    return best


def _best_direct_similarity(
    a: list[int], b: list[int], limit: int,
) -> tuple[float, float] | None:
    la = len(a)
    lb = len(b)
    short = min(la, lb)
    min_overlap = max(1, short // 2)
    best: tuple[float, float] | None = None
    for shift in range(-PCM_SIMILAR_SHIFT, PCM_SIMILAR_SHIFT + 1):
        n = min(_overlap_at_shift(la, lb, shift), limit)
        if n <= 0 or n < min_overlap:
            continue
        score = _shape_score_at_shift(a, b, shift, n)
        if score is None:
            continue
        if best is None or score[0] < best[0]:
            best = score
        if best[0] <= PCM_SIMILAR_MAD:
            break
    return best


def _share_similar_direct_samples(
    samples: list[Huc6280PcmSample],
    hits: list[Huc6280PcmHit],
    stream_count: int,
) -> None:
    """Keep the longest of each similar body and fold its scale into volume."""
    n_direct = len(samples) - stream_count
    if n_direct < 2:
        return
    direct = samples[stream_count:]
    vals = [_direct_shape_values(smp.data) for smp in direct]
    rates = [smp.rate for smp in direct]
    order = sorted(
        range(n_direct), key=lambda i: len(vals[i]), reverse=True,
    )
    anchors: list[int] = []
    rep = list(range(n_direct))
    gains = [1.0] * n_direct
    for i in order:
        limit = min(len(vals[i]), PCM_SIMILAR_FRAMES)
        matched = None
        info: tuple[float, float] | None = None
        for anchor in anchors:
            if rates[anchor] != rates[i]:
                continue
            if limit > PCM_SIMILAR_COARSE:
                coarse = _coarse_direct_score(vals[i], vals[anchor], limit)
                if coarse > max(PCM_SIMILAR_MAD * 2.0, PCM_SIMILAR_MAD + 0.2):
                    continue
            score = _best_direct_similarity(vals[i], vals[anchor], limit)
            if score is not None and score[0] <= PCM_SIMILAR_MAD:
                matched = anchor
                info = score
                break
        if matched is None:
            anchors.append(i)
        else:
            rep[i] = matched
            gains[i] = info[1] if info is not None else 1.0

    kept = sorted(anchors)
    if len(kept) == n_direct:
        return
    new_index = {old: stream_count + pos for pos, old in enumerate(kept)}
    new_samples = samples[:stream_count]
    for old in kept:
        smp = samples[stream_count + old]
        gl = len(new_samples)
        new_samples.append(Huc6280PcmSample(
            name=f"HuC6280 PCM {gl:02d}",
            data=smp.data,
            rate=smp.rate,
            loop=smp.loop,
            start=smp.start,
            end=smp.end,
            sample_map=smp.sample_map,
        ))
    for hit in hits:
        if not hit.sample_map:
            continue
        old_local = hit.sample_index - stream_count
        if old_local < 0 or old_local >= n_direct:
            continue
        target = rep[old_local]
        hit.sample_index = new_index[target]
        gain = gains[old_local]
        if gain != 1.0:
            hit.vol = max(0, min(31, int(round(hit.vol * gain))))
    samples[:] = new_samples


def _collect_direct_dda(
    vgm: VgmFile,
    add_sample,
) -> list[Huc6280PcmHit]:
    """Collect direct reg 0x06 writes made in register-0x04 DDA mode."""
    state: dict[int, dict] = {}
    segments: list[_DdaSegment] = []

    def close_segment(st: dict, voice: int, t: int) -> None:
        seg = st["active"][voice]
        if seg is not None:
            seg.end = t
            if seg.points:
                segments.append(seg)
            st["active"][voice] = None

    for w in vgm.writes:
        if w.chip != "huc6280":
            continue
        cid = w.chip_id
        st = state.get(cid)
        if st is None:
            st = {
                "select": 0,
                "control": [0] * HUC6280_CHANNELS,
                "balance": [0] * HUC6280_CHANNELS,
                "dda": [0] * HUC6280_CHANNELS,
                "active": [None] * HUC6280_CHANNELS,
            }
            state[cid] = st
        reg = w.reg & 0x7F
        val = w.val & 0xFF
        t = w.sample
        if reg == REG_SELECT:
            st["select"] = val & 0x07
            continue
        if reg in (REG_GLOBAL_BALANCE, REG_LFO_FREQ, REG_LFO_CTRL):
            continue
        voice = st["select"]
        if voice >= HUC6280_CHANNELS:
            continue
        if reg == REG_CTRL:
            old = st["control"][voice]
            old_on = (
                (old & (CTRL_ENABLE | CTRL_DDA))
                == (CTRL_ENABLE | CTRL_DDA)
                and (old & CTRL_VOLUME) > 0
            )
            new_on = (
                (val & (CTRL_ENABLE | CTRL_DDA))
                == (CTRL_ENABLE | CTRL_DDA)
                and (val & CTRL_VOLUME) > 0
            )
            if old_on and not new_on:
                close_segment(st, voice, t)
            elif new_on and not old_on:
                if st["active"][voice] is not None:
                    close_segment(st, voice, t)
                seg = _DdaSegment(
                    chip_id=cid,
                    voice=voice,
                    start=t,
                    vol=val & CTRL_VOLUME,
                    balance=st["balance"][voice],
                )
                # The DDA register keeps its previous level until a 0x06
                # write arrives; include it so a delayed first write is
                # still timed correctly.
                seg.points.append((t, st["dda"][voice]))
                st["active"][voice] = seg
            st["control"][voice] = val
        elif reg == REG_CH_BALANCE:
            st["balance"][voice] = val
        elif reg == REG_WAVE:
            ctrl = st["control"][voice]
            if not (ctrl & CTRL_DDA):
                continue
            level = val & 0x1F
            st["dda"][voice] = level
            on = (
                (ctrl & (CTRL_ENABLE | CTRL_DDA))
                == (CTRL_ENABLE | CTRL_DDA)
                and (ctrl & CTRL_VOLUME) > 0
            )
            if not on:
                continue
            seg = st["active"][voice]
            if seg is None:
                seg = _DdaSegment(
                    chip_id=cid,
                    voice=voice,
                    start=t,
                    vol=ctrl & CTRL_VOLUME,
                    balance=st["balance"][voice],
                )
                st["active"][voice] = seg
            if seg.points and seg.points[-1][0] == t:
                seg.points[-1] = (t, level)
            else:
                seg.points.append((t, level))

    for st in state.values():
        for voice in range(HUC6280_CHANNELS):
            close_segment(st, voice, 0)
    segments.sort(key=lambda seg: (seg.start, seg.chip_id, seg.voice))

    candidates: list[tuple[_DdaSegment, list[tuple[int, int]], int]] = []
    by_voice: dict[tuple[int, int], list[list[tuple[int, int]]]] = {}
    for seg in segments:
        pieces = _split_dda_pauses(seg.points)
        for i, piece in enumerate(pieces):
            if len(piece) < PCM_MIN_WRITES:
                continue
            if not _direct_dda_rate([piece]):
                continue
            end = pieces[i + 1][0][0] if i + 1 < len(pieces) else seg.end
            candidates.append((seg, piece, end))
            by_voice.setdefault((seg.chip_id, seg.voice), []).append(piece)

    rates: dict[tuple[int, int], int] = {}
    for key, pieces in by_voice.items():
        rate = _direct_dda_rate(pieces)
        if rate:
            rates[key] = rate

    hits: list[Huc6280PcmHit] = []
    for seg, piece, end in candidates:
        rate = rates.get((seg.chip_id, seg.voice), 0)
        if rate <= 0:
            continue
        data = _dda_to_s8(_resample_dda(piece, rate))
        if not data:
            continue
        idx = add_sample(
            data, rate, False, piece[0][0], end,
            sample_map=True,
            key=(data, False, True, rate),
        )
        vol, pan = pce_effective(seg.vol, seg.balance)
        hits.append(Huc6280PcmHit(
            sample_time=piece[0][0],
            end_time=end,
            sample_index=idx,
            voice=seg.voice,
            chip_id=seg.chip_id,
            rate=rate,
            vol=vol,
            pan=pan,
            no_pan=False,
            sample_map=True,
        ))
    return hits


def collect_huc6280_pcm(
    vgm: VgmFile,
) -> tuple[list[Huc6280PcmSample], list[Huc6280PcmHit], list[str]]:
    """DAC-stream plays (0x90-0x95) and direct 0x06 DDA writes."""
    warnings: list[str] = []
    samples: list[Huc6280PcmSample] = []
    hits: list[Huc6280PcmHit] = []
    by_data: dict[tuple, int] = {}

    def add_sample(
        data: bytes,
        rate: int,
        loop: bool,
        start: int,
        end: int,
        *,
        sample_map: bool = False,
        key: tuple | None = None,
    ) -> int:
        if key is None:
            key = (data, loop)
        idx = by_data.get(key)
        if idx is None:
            idx = len(samples)
            by_data[key] = idx
            samples.append(Huc6280PcmSample(
                name=f"HuC6280 PCM {idx:02d}",
                data=data,
                rate=rate,
                loop=loop,
                start=start,
                end=end,
                sample_map=sample_map,
            ))
        return idx

    plays = [
        p for p in getattr(vgm, "dac_stream_plays", ())
        if p.chip_type == STREAM_C6280
    ]
    if plays:
        readable = bool(getattr(vgm, "huc6280_pcm", b"")) or bool(
            getattr(vgm, "huc6280_pcm_blocks", ())
        )
        if not readable:
            warnings.append(
                f"{len(plays)} HuC6280 DAC stream play(s) but no type-0x05 "
                "PCM data block; those samples are silent"
            )
        else:
            unreadable = 0
            for play in plays:
                got = _pcm_body(play, vgm)
                if got is None or not got[0]:
                    unreadable += 1
                    continue
                body, loop = got
                data = _dda_to_s8(body)
                rate = max(1, play.rate or 16000)
                idx = add_sample(data, rate, loop, play.sample, play.stop_sample or 0)
                voice = (
                    (play.port if play.port is not None else play.stream) & 0x07
                )
                if voice >= HUC6280_CHANNELS:
                    voice = 0
                end = play.stop_sample
                if not end and play.length > 0 and play.rate > 0:
                    end = play.sample + int(round(
                        (len(body) / play.rate) * VGM_RATE
                    ))
                hits.append(Huc6280PcmHit(
                    sample_time=play.sample,
                    end_time=end or 0,
                    sample_index=idx,
                    voice=voice,
                    chip_id=play.chip_id,
                    rate=rate,
                ))
            if unreadable:
                warnings.append(
                    f"{unreadable} HuC6280 DAC stream play(s) point at missing "
                    "block or bank data; those samples are silent"
                )

    stream_count = len(samples)
    hits.extend(_collect_direct_dda(vgm, add_sample))
    _share_similar_direct_samples(samples, hits, stream_count)
    return samples, hits, warnings
