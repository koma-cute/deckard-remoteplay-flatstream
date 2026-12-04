#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""flatstream: make Steam Remote Play on the Steam Frame stream the flat game/desktop
capture (gamescope's PipeWire node) instead of the VR Headset View.

Why: CGameStreamManager's video-source selector (steamui.so 0xdd6e90 in build sha256
845c124d...) picks source 4 (VR stream) whenever Steam is in VR mode and a VR stream object
exists, and either the app is a VR app or the Valve-hardware check (reads
/proc/device-tree, returns >=5000 on the Frame) passes. There is no setting for it. Both
selection paths (game process / desktop only) begin with the same gate:

    ldrb wA, [xO, #VRMODE]      ; "Steam is in VR mode"
    cbz  wA, <non-VR path>
    ldr  x0, [xO, #VRSTREAM]    ; VR stream object
    cbz  x0, <non-VR path>
    ldrb w0, [xO, #ISVRAPP]
    ...                         ; game path: cbnz w0 / bl hwcheck / mov w2,#-5000
                                ; desktop path: cbz w0 -> block starting with bl hwcheck

Each first cbz becomes an unconditional b to the same target, so the selector behaves as
if VR mode were off and falls through to game/desktop capture.

Porting: every patch site is found by instruction shape (not by fixed offsets), so builds
that only move code keep working. The three patches (flat, cursor, encoder) are found and
applied independently: one whose shape isn't found exactly once is reported NEEDS-PORT
(`check` exits 3) and skipped, and the others still apply.

Patches the live `steam` process through /proc/<pid>/mem. Nothing on disk changes, so each
new Steam process (restart, reboot, client update) starts stock until `watch` (the root
systemd service) patches it too: it checks every POLL_S seconds and keeps every Steam
process in the chosen mode. The mode is a flag file in a directory the steamos user owns, so
`on`/`off`/`toggle` need no sudo; they wait for the service to report the change in its
status file. A mode change affects the next stream start.

Cursor fix (always applied, whatever the mode): Remote Play sends the cursor of the X
display Steam associates with the focused window. On a gamescope focus change to an app,
Steam's X event pump (0xe08a48) records the window as living on the *last* Xwayland (:1,
where games run). The Frame's Desktop app runs KWin on Steam's own :0, so Steam streamed
:1's idle X cursor instead of KDE's. The load of that last display entry becomes a call to
the cursor-fix cave (see Caves): it tries the displays from last to first and takes the
first one where XGetWindowAttributes finds the window (Steam's ignore-all X error handler
is installed for the pump), else the last one as before. Games on :1 resolve exactly as
stock.

Encoder fix (always applied): when the capture size changes mid-stream (a popup, splash
or a game window of another size gets focus), CGameStreamVideoStageV4L2's reinit
(0xe214b0) tears the encoder down with STREAMOFF + munmap only, then VIDIOC_S_FMT at the
new size. The iris encoder still has buffers allocated, so S_FMT fails with EBUSY, Steam
marks V4L2 as failed for the rest of the streaming session and falls back to libx264
(~20 ms encode instead of hardware). The reinit's call to that teardown becomes a call to
the encoder-fix cave, which runs the teardown and then VIDIOC_REQBUFS(count 0) on the
output and capture queues, which frees the buffers so S_FMT works.

Caves: the fixes' new code goes in the zero padding after the first PT_LOAD, inside its
last page, which is already mapped r-x. Each cave is written before the branch to it, and
stays when unpatching (see live).

Caveat: with no game window focused, gamescope captures the empty focus of the headset's
keyboard-focus connector (black with an X cursor) until something is focused.

usage: flatstream status | on | off | toggle   (as steamos)
       flatstream check [steamui.so]           (any user)
       flatstream watch                        (root, the service)
       flatstream restore                      (root, service stopped: unpatch Steam)
"""
import hashlib
import json
import os
import re
import struct
import sys
import time

STATE_DIR = '/var/opt/flatstream'
CACHE = f'{STATE_DIR}/sites.json'    # {"finder": sha256 of this file, "builds": {steamui sha256: groups}}
OFF_FLAG = f'{STATE_DIR}/mode/off'   # present = mode off (stock VR view); mode/ is steamos's
STATUS = '/run/flatstream/status'    # "<on|off> <patched|stock|no-steam|error> detail"
STEAMUI = '/home/steamos/.local/share/Steam/steamrtarm64/steamui.so'
POLL_S = 2
EXIT_NEEDS_PORT = 3


class NeedsPort(Exception):
    pass


# --- AArch64 decoding of the few instructions in the gate ---------------------------------
def _ldr_imm(w, opbits, scale):   # LDRB Wt / LDR Xt, [Xn, #imm] (unsigned offset)
    if w & 0xFFC00000 != opbits:
        return None
    return w & 31, (w >> 5) & 31, ((w >> 10) & 0xFFF) * scale


def ldrb(w):
    return _ldr_imm(w, 0x39400000, 1)


def ldrx(w):
    return _ldr_imm(w, 0xF9400000, 8)


def cb(w, top):   # top byte: 0x34 cbz w, 0x35 cbnz w, 0xb4 cbz x -> (rt, offset)
    if w >> 24 != top:
        return None
    imm = (w >> 5) & 0x7FFFF
    return w & 31, (imm - (1 << 19) if imm & (1 << 18) else imm) * 4


def bl(w):
    if w & 0xFC000000 != 0x94000000:
        return None
    imm = w & 0x3FFFFFF
    return (imm - (1 << 26) if imm & (1 << 25) else imm) * 4


def branch(src, dst):
    return 0x14000000 | (((dst - src) >> 2) & 0x3FFFFFF)


MOVN_W2_MINUS_5000 = 0x128270E2   # mov w2, #-0x1388 (hwcheck result - 5000)


def word_regex(value, mask):
    """Regex for one little-endian 4-byte word matching value under mask (lookahead, so
    overlapping hits are all reported; callers filter 4-byte alignment)."""
    parts = []
    for i in range(4):
        v, m = (value >> 8 * i) & 0xFF, (mask >> 8 * i) & 0xFF
        ok = [b for b in range(256) if b & m == v & m]
        parts.append(b'[' + b''.join(b'\\x%02x' % b for b in ok) + b']')
    return re.compile(b'(?=' + b''.join(parts) + b')', re.DOTALL)


def find_flat_sites(data):
    """Return [(vaddr, original, patched), ...] for the two gates, file offset == vaddr
    (steamui.so's first PT_LOAD maps offset 0 at vaddr 0, checked by caller)."""
    w = lambda a: struct.unpack_from('<I', data, a)[0]
    game = []
    for m in re.finditer(re.escape(struct.pack('<I', MOVN_W2_MINUS_5000)), data):
        p = m.start()
        if p % 4 or p < 28:
            continue
        a, c1, l, c3, b, c5, f = (w(p - 28), w(p - 24), w(p - 20), w(p - 16), w(p - 12), w(p - 8), w(p - 4))
        a, c1, l, c3, b, c5, f = ldrb(a), cb(c1, 0x34), ldrx(l), cb(c3, 0xB4), ldrb(b), cb(c5, 0x35), bl(f)
        if None in (a, c1, l, c3, b, c5, f):
            continue
        if not (c1[0] == a[0] and l[1] == a[1] == b[1] and c3[0] == l[0] and c5[0] == b[0]):
            continue
        target = p - 24 + c1[1]
        if p - 16 + c3[1] != target:
            continue
        game.append(dict(site=p - 24, target=target, obj=a[1], vrmode=a[2], vrstream=l[2],
                         isvrapp=b[2], hwcheck=p - 4 + f))
    if len(game) != 1:
        raise NeedsPort(f'game-path gate found {len(game)} times, want 1')
    g = game[0]

    desk = []
    first = 0x39400000 | (g['vrmode'] << 10) | (g['obj'] << 5)
    for m in word_regex(first, 0xFFFFFFE0).finditer(data):
        q = m.start()
        if q % 4 or q == g['site'] - 4 or q + 24 > len(data):
            continue
        a, c1, l, c3, b, c5 = (ldrb(w(q)), cb(w(q + 4), 0x34), ldrx(w(q + 8)), cb(w(q + 12), 0xB4),
                               ldrb(w(q + 16)), cb(w(q + 20), 0x34))
        if None in (a, c1, l, c3, b, c5):
            continue
        if not (c1[0] == a[0] and l[1] == b[1] == g['obj'] and l[2] == g['vrstream']
                and b[2] == g['isvrapp'] and c3[0] == l[0] and c5[0] == b[0]):
            continue
        target = q + 4 + c1[1]
        if q + 12 + c3[1] != target:
            continue
        u = q + 20 + c5[1]   # app-not-VR branch: must go straight to the hardware check
        if not any(bl(w(u + 4 * i)) == g['hwcheck'] - (u + 4 * i) for i in range(4)):
            continue
        desk.append(dict(site=q + 4, target=target))
    if len(desk) != 1:
        raise NeedsPort(f'desktop-path gate found {len(desk)} times, want 1')

    return [(s['site'], w(s['site']), branch(s['site'], s['target'])) for s in (g, desk[0])]


# Cursor cave, origin-independent except the bl at CURSOR_XGWA_INDEX (filled in per build).
# In: x1 = &window (map key), x4/w4 = displays count - 1, x5 = displays array (pointers to
# entries whose first field is the Display*). Out: x4 = chosen entry; x0-x3 preserved.
#   stp x29,x30,[sp,#-0xf0]!; mov x29,sp; stp x0,x1,[sp,#0x10]; stp x2,x3,[sp,#0x20]
#   stp x19,x20,[sp,#0x30]; stp x21,x22,[sp,#0x40]; str x23,[sp,#0x50]
#   mov x19,x5; sxtw x20,w4; mov x23,x20; ldr x21,[x1]
# loop: ldr x22,[x19,x20,lsl #3]; ldr x0,[x22]; mov x1,x21; add x2,sp,#0x60 (attrs)
#   bl XGetWindowAttributes; cbnz w0,done; sub x20,x20,#1; tbz x20,#63,loop
#   ldr x22,[x19,x23,lsl #3]
# done: mov x4,x22; restore x0-x3, x19-x23; ldp x29,x30,[sp],#0xf0; ret
CURSOR_CAVE = bytes.fromhex(
    'fd7bb1a9fd030091e00701a9e20f02a9f35303a9f55b04a9f72b00f9f30305aa947c4093f70314aa'
    '350040f9767a74f8c00240f9e10315aae2830191' '1f2003d5' '80000035940600d134ffffb6'
    '767a77f8e40316aae00741a9e20f42a9f35343a9f55b44a9f72b40f9fd7bcfa8c0035fd6')
CURSOR_XGWA_INDEX = 15
LDR_X4_X5_W4_SXTW3 = 0xF864D8A4   # ldr x4, [x5, w4, sxtw #3]   (displays[count - 1])
SUB_W4_W4_1 = 0x51000484
MOV_W3_1 = 0x52800023

# Replaces the reinit's `bl teardown` (x0 = the V4L2 stage). Placeholders (nop) per build:
# ENCODER_TEARDOWN_INDEX = bl teardown, ENCODER_FD_INDEX = ldr w0,[x19,#fd],
# ENCODER_IOCTL_INDEX = bl ioctl.
#   stp x29,x30,[sp,#-0x20]!; mov x29,sp; str x19,[sp,#0x10]; mov x19,x0; bl teardown
#   mov w1,#10 (OUTPUT_MPLANE); bl reqbufs0; mov w1,#9 (CAPTURE_MPLANE); bl reqbufs0
#   ldr x19,[sp,#0x10]; ldp x29,x30,[sp],#0x20; ret
# reqbufs0: stp x29,x30,[sp,#-0x30]!; mov x29,sp; zero struct v4l2_requestbuffers at sp+0x10
#   (count 0); type = w1; memory = 1 (MMAP); ioctl(fd, VIDIOC_REQBUFS, sp+0x10)
#   ldp x29,x30,[sp],#0x30; ret
ENCODER_CAVE = bytes.fromhex(
    'fd7bbea9fd030091f30b00f9f30300aa' '1f2003d5' '41018052060000942101805204000094'
    'f30b40f9fd7bc2a8c0035fd6fd7bbda9fd030091ff7f01a9ff2300b9e11700b921008052e11b00b9'
    '1f2003d5' '01c18ad28102b8f2e2430091' '1f2003d5' 'fd7bc3a8c0035fd6')
ENCODER_TEARDOWN_INDEX, ENCODER_FD_INDEX, ENCODER_IOCTL_INDEX = 4, 19, 23
REINIT_LOG = b'CGameStreamVideoStageV4L2: Reinitializing %dx%d'
MOV_W3_9 = 0x52800123             # mov w3, #9 (V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE)
GROUPS = ('flat', 'cursor', 'encoder')   # independent; flat follows the mode, the fixes are always on


def bl_to(src, dst):
    return 0x94000000 | (((dst - src) >> 2) & 0x3FFFFFF)


def plt_stub(data, name):
    """Address of the .plt stub that jumps through `name`'s JUMP_SLOT GOT entry."""
    shoff, = struct.unpack_from('<Q', data, 0x28)
    shentsize, shnum, shstrndx = struct.unpack_from('<HHH', data, 0x3A)
    secs = [struct.unpack_from('<IIQQQQIIQQ', data, shoff + i * shentsize) for i in range(shnum)]
    shstr = secs[shstrndx][4]
    sec = {data[shstr + s[0]:data.index(b'\0', shstr + s[0])].decode(): s for s in secs}
    rela, plt = sec.get('.rela.plt'), sec.get('.plt')
    if not rela or not plt:
        raise NeedsPort('no .rela.plt/.plt')
    dynsym = secs[rela[6]]
    dynstr = secs[dynsym[6]][4]
    got = None
    for off in range(rela[4], rela[4] + rela[5], 24):
        r_offset, r_info = struct.unpack_from('<QQ', data, off)
        st_name, = struct.unpack_from('<I', data, dynsym[4] + (r_info >> 32) * 24)
        if data[dynstr + st_name:data.index(b'\0', dynstr + st_name)] == name.encode():
            got = r_offset
    if got is None:
        raise NeedsPort(f'{name} not imported')
    for a in range(plt[3] + 32, plt[3] + plt[5], 16):   # stubs: adrp x16; ldr x17,[x16,#lo]; ...
        adrp, ldr = struct.unpack_from('<II', data, a)
        if adrp & 0x9F00001F != 0x90000010 or ldrx(ldr) is None or ldrx(ldr)[:2] != (17, 16):
            continue
        imm = ((adrp >> 5) & 0x7FFFF) << 2 | (adrp >> 29) & 3
        page = (a & ~0xFFF) + ((imm - (1 << 21) if imm & (1 << 20) else imm) << 12)
        if page + ldrx(ldr)[2] == got:
            return a
    raise NeedsPort(f'no .plt stub for {name}')


def cave_sites(cave, code, hook, orig):
    """Cave words (original 0) first, then the hook word branching to the cave."""
    words = struct.unpack(f'<{len(code) // 4}I', code)
    return [(cave + 4 * i, 0, v) for i, v in enumerate(words)] + [(hook, orig, bl_to(hook, cave))]


def find_cursor_sites(data, cave):
    w = lambda a: struct.unpack_from('<I', data, a)[0]
    hooks = []
    for m in re.finditer(re.escape(struct.pack('<I', LDR_X4_X5_W4_SXTW3)), data):
        p = m.start()
        if p % 4 or p < 28:
            continue
        # ... str x4,[sp,#key]; bl <map insert>, preceded by the (any order) set-up of
        # w4 = [ctx+L+0x10] - 1, x5 = [ctx+L], x0 = ctx+L+0x18 (map), x1 = &window, w3 = 1
        if w(p + 4) & 0xFFC003FF != 0xF90003E4 or bl(w(p + 8)) is None:
            continue
        prev = [w(p - 4 * i) for i in range(1, 8)]
        x5 = [ldrx(v) for v in prev if ldrx(v) and ldrx(v)[0] == 5]
        w4 = [v for v in prev if v & 0xFFC0001F == 0xB9400004]                # ldr w4,[xN,#imm]
        x0 = [v for v in prev if v & 0xFFC0001F == 0x91000000]                # add x0,xN,#imm
        x1 = [v for v in prev if v & 0xFFE0FFFF == 0xAA0003E1]                # mov x1,xM
        if len(x5) != 1 or len(w4) != 1 or len(x0) != 1 or len(x1) != 1 or \
                SUB_W4_W4_1 not in prev or MOV_W3_1 not in prev:
            continue
        ctx, lst = x5[0][1], x5[0][2]
        if (w4[0] >> 5) & 31 != ctx or ((w4[0] >> 10) & 0xFFF) * 4 != lst + 0x10 or \
                (x0[0] >> 5) & 31 != ctx or (x0[0] >> 10) & 0xFFF != lst + 0x18:
            continue
        hooks.append(p)
    if len(hooks) != 1:
        raise NeedsPort(f'focus display insert found {len(hooks)} times, want 1')
    code = bytearray(CURSOR_CAVE)
    struct.pack_into('<I', code, 4 * CURSOR_XGWA_INDEX,
                     bl_to(cave + 4 * CURSOR_XGWA_INDEX, plt_stub(data, 'XGetWindowAttributes')))
    return cave_sites(cave, code, hooks[0], LDR_X4_X5_W4_SXTW3)


def find_encoder_sites(data, cave):
    w = lambda a: struct.unpack_from('<I', data, a)[0]
    s = data.find(REINIT_LOG)
    if s < 0 or data.find(REINIT_LOG, s + 1) >= 0:
        raise NeedsPort('V4L2 reinit log string not found exactly once')
    refs = []   # adrp x0, page(s); add x0, x0, #lo12(s)
    for m in re.finditer(re.escape(struct.pack('<I', 0x91000000 | (s & 0xFFF) << 10)), data):
        p = m.start()
        adrp = w(p - 4) if p % 4 == 0 and p >= 4 else 0
        if adrp & 0x9F00001F != 0x90000000:
            continue
        imm = ((adrp >> 5) & 0x7FFFF) << 2 | (adrp >> 29) & 3
        if ((p - 4) & ~0xFFF) + ((imm - (1 << 21) if imm & (1 << 20) else imm) << 12) == s & ~0xFFF:
            refs.append(p - 4)
    if len(refs) != 1:
        raise NeedsPort(f'V4L2 reinit log referenced {len(refs)} times, want 1')
    # The teardown call is the only bl in the 12 instructions before the log's adrp.
    calls = [p for p in range(refs[0] - 48, refs[0], 4) if bl(w(p)) is not None]
    if len(calls) != 1:
        raise NeedsPort(f'{len(calls)} calls before the V4L2 reinit log, want 1 (teardown)')
    site = calls[0]
    teardown = site + bl(w(site))
    # Teardown: ldr w0,[xThis,#fd] ... mov w3,#9 ... ioctl(VIDIOC_STREAMOFF) -> fd offset
    fds = [((w(a) >> 10) & 0xFFF) * 4 for a in range(teardown, teardown + 256, 4)
           if w(a) & 0xFFC0001F == 0xB9400000 and MOV_W3_9 in (w(a + 4), w(a + 8), w(a + 12))]
    if len(set(fds)) != 1:
        raise NeedsPort(f'V4L2 fd offset in teardown {teardown:#x}: {fds}')
    code = bytearray(ENCODER_CAVE)
    put = lambda i, v: struct.pack_into('<I', code, 4 * i, v)
    put(ENCODER_TEARDOWN_INDEX, bl_to(cave + 4 * ENCODER_TEARDOWN_INDEX, teardown))
    put(ENCODER_FD_INDEX, 0xB9400000 | (fds[0] // 4) << 10 | 19 << 5)   # ldr w0, [x19, #fd]
    put(ENCODER_IOCTL_INDEX, bl_to(cave + 4 * ENCODER_IOCTL_INDEX, plt_stub(data, 'ioctl')))
    return cave_sites(cave, code, site, w(site))


def padding(data, load_end, cave, size):
    """`cave`, if [cave, cave + size) is zero padding in the first PT_LOAD's last page."""
    if cave + size > (load_end + 0xFFF) & ~0xFFF or any(data[cave:cave + size]):
        raise NeedsPort(f'no zero padding for a {size:#x}-byte cave at {cave:#x}')
    return cave


def find_groups(data):
    """{group: [(vaddr, original, patched), ...], or the NEEDS-PORT reason as a string}.
    The fixes' caves sit back to back after the first PT_LOAD at fixed positions, so one
    group's result never moves another's."""
    load_end = check_elf(data)
    cursor_cave = (load_end + 15) & ~15
    encoder_cave = (cursor_cave + len(CURSOR_CAVE) + 15) & ~15
    finders = {
        'flat': lambda: find_flat_sites(data),
        'cursor': lambda: find_cursor_sites(
            data, padding(data, load_end, cursor_cave, len(CURSOR_CAVE))),
        'encoder': lambda: find_encoder_sites(
            data, padding(data, load_end, encoder_cave, len(ENCODER_CAVE))),
    }
    out = {}
    for group, find in finders.items():
        try:
            out[group] = find()
        except NeedsPort as e:
            out[group] = str(e)
    return out


def check_elf(data):
    """Return the end of the first PT_LOAD, which must map offset 0 at vaddr 0 (so file
    offset == vaddr) with no bss."""
    if data[:5] != b'\x7fELF\x02':
        raise NeedsPort('not an ELF64 file')
    phoff, = struct.unpack_from('<Q', data, 0x20)
    phentsize, phnum = struct.unpack_from('<HH', data, 0x36)
    for i in range(phnum):
        ptype, _, off, vaddr, _, filesz, memsz = struct.unpack_from('<IIQQQQQ', data, phoff + i * phentsize)
        if ptype == 1:
            if off or vaddr or filesz != memsz:
                raise NeedsPort(f'first PT_LOAD at offset {off:#x} vaddr {vaddr:#x} filesz {filesz:#x} memsz {memsz:#x}')
            return filesz
    raise NeedsPort('no PT_LOAD')


def sites_for(path):
    """(sha256, groups) for a steamui.so. Cached per build, and dropped whenever this file
    changes, so a ported finder takes effect on install."""
    data = open(path, 'rb').read()
    sha = hashlib.sha256(data).hexdigest()
    finder = hashlib.sha256(open(__file__, 'rb').read()).hexdigest()
    try:
        cache = json.load(open(CACHE))
    except (OSError, ValueError):
        cache = None
    if not isinstance(cache, dict) or cache.get('finder') != finder:
        cache = {'finder': finder, 'builds': {}}
    if sha not in cache['builds']:
        cache['builds'][sha] = find_groups(data)
        try:
            os.makedirs(STATE_DIR, exist_ok=True)
            with open(CACHE + '.new', 'w') as f:
                json.dump(cache, f)
            os.replace(CACHE + '.new', CACHE)
        except OSError:
            pass   # `check` as a user: no cache, still fine
    return sha, cache['builds'][sha]


# --- live process ------------------------------------------------------------------------
def find_steam():
    """(pid, starttime, base, mapped-file path) of the steam process with steamui.so
    mapped, or None. The path goes through map_files so a steamui.so replaced on disk by an
    update is still read as the copy actually mapped."""
    for pid in filter(str.isdigit, os.listdir('/proc')):
        try:
            if open(f'/proc/{pid}/comm').read().strip() != 'steam':
                continue
            for line in open(f'/proc/{pid}/maps'):
                f = line.rstrip('\n').split(maxsplit=5)
                if len(f) == 6 and f[1] == 'r-xp' and f[2] == '00000000' and \
                        f[5].split(' (deleted)')[0].endswith('/steamui.so'):
                    return int(pid), starttime(pid), int(f[0].split('-')[0], 16), f'/proc/{pid}/map_files/{f[0]}'
        except OSError:
            pass
    return None


def starttime(pid):
    try:
        return int(open(f'/proc/{pid}/stat').read().rsplit(')', 1)[1].split()[19])
    except (OSError, IndexError, ValueError):
        return None


def live(proc, flat, fixes):
    """Bring each group in the live Steam to its wanted state: `flat` for the flat gates,
    `fixes` for cursor and encoder (True patched, False stock). Returns
    [(group, state, reason)], state patched | stock | needs-port | error. A group's words are
    all checked before any is written. Caves are written before their hook; unpatching
    restores only the hook and leaves the cave in place, since a Steam thread may still be
    running in it (waiting on X or an ioctl) and nothing can enter it once the hook is gone."""
    pid, _, base, path = proc
    _, groups = sites_for(path)
    out = []
    with open(f'/proc/{pid}/mem', 'r+b', buffering=0) as mem:
        def word(va):
            mem.seek(base + va)
            return struct.unpack('<I', mem.read(4))[0]
        for group in GROUPS:
            sites = groups[group]
            if isinstance(sites, str):
                out.append((group, 'needs-port', sites))
                continue
            want = flat if group == 'flat' else fixes
            # Behind a stock hook a cave is unreachable, so whatever is left there (from a
            # restore, maybe by an older flatstream) is safe to overwrite: check the hook only.
            hook, hook_orig, _ = sites[-1]
            check = sites if group == 'flat' or word(hook) != hook_orig else sites[-1:]
            bad = [f'{va:#x} is {c:#010x}, not {o:#010x} or {n:#010x}'
                   for va, o, n in check if (c := word(va)) not in (o, n)]
            if bad:
                out.append((group, 'error', f'live word {bad[0]}'))
                continue
            for va, o, n in sites if want or group == 'flat' else sites[-1:]:
                if word(va) != (n if want else o):
                    mem.seek(base + va)
                    mem.write(struct.pack('<I', n if want else o))
            out.append((group, 'patched' if want else 'stock', ''))
    return out


def fmt(states):
    """'flat=patched cursor=patched encoder=needs-port | encoder: <reason>'"""
    line = ' '.join(f'{group}={state}' for group, state, _ in states)
    reasons = '; '.join(f'{group}: {reason}' for group, _, reason in states if reason)
    return f'{line} | {reasons}' if reasons else line


def mode_on():
    return not os.path.exists(OFF_FLAG)


def read_status():
    try:
        return open(STATUS).read().strip()
    except OSError:
        return ''


def write_status(line):
    with open(STATUS + '.new', 'w') as f:
        f.write(line + '\n')
    os.replace(STATUS + '.new', STATUS)


# --- commands ----------------------------------------------------------------------------
def cmd_status():
    print(f"mode: {'on (flat capture)' if mode_on() else 'off (stock VR Headset View)'}")
    print(f"service: {read_status() or 'no status (flatstream.service not running?)'}")


def cmd_set(on):
    """Set the mode and wait for the service to apply it. Returns (ok, status line)."""
    try:
        if on:
            if os.path.exists(OFF_FLAG):
                os.unlink(OFF_FLAG)
        else:
            open(OFF_FLAG, 'w').close()
    except OSError as e:
        return False, f'cannot set the mode ({e}): run as steamos'
    word = 'on' if on else 'off'
    for _ in range(int(3 * POLL_S / 0.2)):
        st = read_status()
        if st.split()[:1] == [word]:
            return st.split()[1] in ('patched', 'stock', 'no-steam'), st
        time.sleep(0.2)
    return False, f'{word} not confirmed: flatstream.service not running? (status: {st or "none"})'


VRCMD = '/opt/steamvr/bin/linuxarm64/vrcmd'
VR_NOTIFY_S = 4


def notify(title, body):
    """Show a SteamVR notification in the headset if SteamVR is up (Steam drops desktop
    notifications while in VR), plus a desktop one, which the nested KDE desktop shows when
    the toggle is launched from there. vrcmd keeps the notification only while it runs.
    Guarded on vrcompositor: an OpenVR client could otherwise start SteamVR."""
    os.spawnlp(os.P_WAIT, 'notify-send', 'notify-send', '-a', 'flatstream', '-t', '4000', title, body)
    if os.spawnlp(os.P_WAIT, 'pgrep', 'pgrep', '-x', 'vrcompositor') == 0:
        os.spawnlp(os.P_WAIT, 'timeout', 'timeout', str(VR_NOTIFY_S), VRCMD, '--notify', f'{title}. {body}')


def cmd_toggle():
    on = not mode_on()
    ok, st = cmd_set(on)
    print(st)
    if ok:
        notify('Flat stream ON: game capture' if on else 'Flat stream OFF: VR Headset View',
               'Applies at the next Remote Play stream start.')
    else:
        notify('flatstream failed', st)
    return ok


def cmd_check(path):
    sha, groups = sites_for(path)
    out, broken = [], []
    for group in GROUPS:
        sites = groups[group]
        if isinstance(sites, str):
            out.append(f'{group} NEEDS-PORT')
            broken.append(f'{group}: {sites}')
        elif group == 'flat':
            out.append('flat ' + ' '.join(f'{va:#x}:{o:08x}->{n:08x}' for va, o, n in sites))
        else:
            *cave, (hva, ho, hn) = sites
            out.append(f'{group} {hva:#x}:{ho:08x}->{hn:08x} cave {cave[0][0]:#x}+{4 * len(cave):#x}')
    print(f'{path}: {sha[:8]} ' + ' '.join(out))
    if broken:
        raise NeedsPort('; '.join(broken))


def cmd_restore():
    """Put the running Steam back to stock, for uninstalling (stop the service first, or it
    patches Steam again)."""
    proc = find_steam()
    print(f'pid {proc[0]} {fmt(live(proc, False, False))}' if proc else 'no-steam')


def cmd_watch():
    key = proc = applied = None   # key: (pid, starttime) of the Steam process `proc`
    last = None
    while True:
        want = mode_on()
        if key is None or starttime(key[0]) != key[1]:
            proc = find_steam()
            key = proc[:2] if proc else None
            applied = None
        word = 'on' if want else 'off'
        healthy = True
        if proc is None:
            st = f'{word} no-steam'
        elif want != applied:   # a failed group is not retried until the mode or process changes
            try:
                states = live(proc, want, True)
                flat = states[GROUPS.index('flat')][1]
                head = flat if flat == ('patched' if want else 'stock') else 'error'
                healthy = all(s in ('patched', 'stock') for _, s, _ in states)
                st = f'{word} {head} pid {proc[0]} {fmt(states)}'
            except (NeedsPort, OSError) as e:
                st, healthy = f'{word} error pid {proc[0]} NOT applied: {e}', False
            applied = want
        else:
            st = last
        if st != last:
            print(st, file=sys.stdout if healthy else sys.stderr, flush=True)
            write_status(st)
            last = st
        time.sleep(POLL_S)


def main():
    cmd, *args = sys.argv[1:] or ['status']
    try:
        if cmd == 'status':
            cmd_status()
        elif cmd in ('on', 'off'):
            ok, st = cmd_set(cmd == 'on')
            print(st)
            sys.exit(0 if ok else 1)
        elif cmd == 'toggle':
            sys.exit(0 if cmd_toggle() else 1)
        elif cmd == 'check':
            cmd_check(args[0] if args else STEAMUI)
        elif cmd == 'watch':
            cmd_watch()
        elif cmd == 'restore':
            cmd_restore()
        else:
            sys.exit('usage' + __doc__.rsplit('usage', 1)[1])
    except NeedsPort as e:
        print(f'NEEDS-PORT: {e}', file=sys.stderr)
        sys.exit(EXIT_NEEDS_PORT)


if __name__ == '__main__':
    main()
