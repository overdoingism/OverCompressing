"""Round-trip tests for the ans16 coder in llm_archive.py. Where the optional C decoder is built (ans16_native.c)
and not turned off (OC_NATIVE=0), everything is decoded by it and by NumPy, and the two must agree.

Usage: python -I test_ans16.py [<base.safetensors> <target.safetensors>]
"""

import json
import os
import struct
import sys
import time
import zlib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import numpy as np  # noqa: E402

import llm_archive as la  # noqa: E402

rng = np.random.default_rng(1234)
failures = 0
C_LIBRARY = la.native_ans16()
print(f"ans16 decoder: {la.NATIVE['state']}")


def both(decode, *args):
    """What decode(*args) gives, as ("weights", bytes) or ("refused", the error's type). With the C library in use,
    NumPy must give the same; if it does not, that counts as a failure, and NumPy's answer is the one returned."""
    global failures
    answers = []
    for native in (None, False) if C_LIBRARY else (None,):
        try:
            out = decode(*args, native=native)
            answers.append(("weights", out.dtype.str + out.tobytes().hex() if out.size < 64 else (out.dtype.str, out.size, zlib.crc32(out.tobytes()))))
        except Exception as e:
            answers.append(("refused", type(e).__name__))
    if len(set(answers)) > 1:
        failures += 1
        print(f"  FAIL the C decoder and NumPy disagree: {answers[0][0]} against {answers[1][0]}")
    return answers[-1]


def bf16(values):
    return (np.asarray(values, np.float32).view(np.uint32) >> 16).astype(np.uint16)


def check(name, base, target, dtype="BF16", **kw):
    global failures
    payload = la.ans16_encode(base, target, dtype, **kw)
    both(la.ans16_decode, base, payload, dtype)
    out = la.ans16_decode(base, payload, dtype)
    ok = out.dtype == np.uint16 and np.array_equal(out, target)
    failures += not ok
    bits = len(payload) * 8 / max(base.size, 1)
    print(f"  {'ok  ' if ok else 'FAIL'} {name:<44} n={base.size:>9,}  {bits:6.2f} bits/weight")
    return payload


print("synthetic cases")
for n in (1, 2, 3, 4095, 4096, 4097, 8193, 100_000):
    w = rng.standard_normal(n) * 0.02
    base = bf16(w)
    check(f"small random update, n={n}", base, bf16(w + rng.standard_normal(n) * 1e-4))
w = rng.standard_normal(300_000) * 0.02
base = bf16(w)
check("identical (all residuals 0)", base, base.copy())
check("uniform random 16-bit target", base, rng.integers(0, 65536, base.size, dtype=np.uint16))
check("sign flips everywhere", base, base ^ np.uint16(0x8000))
check("every context rare (min_context huge)", base, bf16(w * 1.01), min_context=10**9)
check("every context kept (min_context 1)", base, bf16(w * 1.01), min_context=1)
w16 = (rng.standard_normal(200_000) * 0.02).astype(np.float16)
check("F16 small update", w16.view(np.uint16), (w16 + np.float16(1e-3)).view(np.uint16), dtype="F16")

print("prefix decode (used to sample archived models)")
target = bf16(w + rng.standard_normal(w.size) * 1e-4)
payload = la.ans16_encode(base, target, "BF16")
for stop in (1, 73, 4096, 150_001, base.size - 1, base.size):
    both(la.ans16_decode, base, payload, "BF16", stop)
    out = la.ans16_decode(base, payload, "BF16", stop)
    ok = out.dtype == np.uint16 and np.array_equal(out, target[:stop])
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} first {stop:,} of {base.size:,} weights")

print("empty input")
for b, t in ((np.zeros(0, np.uint16), np.zeros(0, np.uint16)), (base[:3], base[:2])):
    try:
        la.ans16_encode(b, t, "BF16")
        failures += 1
        print(f"  FAIL sizes {b.size}/{t.size} accepted")
    except ValueError:
        print(f"  ok   sizes {b.size}/{t.size} rejected with ValueError")

print("corruption")
payload = bytearray(la.ans16_encode(base, bf16(w * 1.01), "BF16"))
for where in (len(payload) - 5, len(payload) // 2, la.ANS16_HEAD.size + 3):
    bad = bytearray(payload)
    bad[where] ^= 0x40
    try:
        out = la.ans16_decode(base, bytes(bad), "BF16")
        caught = not np.array_equal(out, bf16(w * 1.01))
        how = "output differs (CRC would catch it)" if caught else "UNDETECTED"
    except Exception as e:
        caught, how = True, f"raised {type(e).__name__}"
    failures += not caught
    print(f"  {'ok  ' if caught else 'FAIL'} flipped byte {where:>9,}: {how}")
head = la.ANS16_HEAD.unpack_from(payload, 0)
malformed = {
    "bytes after the payload": bytes(payload) + b"junk",
    "a word count that does not add up": la.ANS16_HEAD.pack(*head[:7], head[7] + 1) + bytes(payload[la.ANS16_HEAD.size:]),
    "precision 0": la.ANS16_HEAD.pack(0, *head[1:]) + bytes(payload[la.ANS16_HEAD.size:]),
    "300 contexts": la.ANS16_HEAD.pack(*head[:4], 300, *head[5:]) + bytes(payload[la.ANS16_HEAD.size:]),
    "a table length past the end": la.ANS16_HEAD.pack(*head[:5], 1 << 30, *head[6:]) + bytes(payload[la.ANS16_HEAD.size:]),
    "a 10-byte payload": bytes(payload[:10]),
}
for what, bad in malformed.items():
    try:
        la.ans16_decode(base, bad, "BF16")
        ok, how = False, "decoded"
    except ValueError:
        ok, how = True, "ValueError"
    except Exception as e:
        ok, how = False, type(e).__name__
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {what}: {how}")
try:
    la.ans16_decode(base[:-1], bytes(payload), "BF16")
    failures += 1
    print("  FAIL wrong-size base accepted")
except ValueError:
    print("  ok   wrong-size base rejected")

if C_LIBRARY:
    print("the C decoder against NumPy")
    before = failures
    target = bf16(w * 1.01)
    whole = bytes(payload)
    for _ in range(300):  # damage anywhere: the same weights, or the same refusal
        bad = bytearray(whole)
        for where in rng.integers(0, len(bad), int(rng.integers(1, 4))):
            bad[where] ^= 1 << int(rng.integers(0, 8))
        both(la.ans16_decode, base, bytes(bad), "BF16")
        both(la.ans16_decode, base, bytes(bad), "BF16", 5000)
    for cut in (len(whole) - 1, len(whole) - 4, len(whole) - 4000, la.ANS16_HEAD.size + 40):
        both(la.ans16_decode, base, whole[:cut], "BF16")
    other = base.copy()
    other[::3] ^= np.uint16(0x0180)  # other exponents: other contexts, or the same ones for other weights
    both(la.ans16_decode, other, whole, "BF16")
    print(f"  {'ok  ' if failures == before else 'FAIL'} 300 damaged payloads, cut ones and another base: the same weights or the same refusal")
    before = failures
    rows, cols = 300, 1000
    direction = rng.standard_normal(rows)
    direction /= np.linalg.norm(direction)
    matrix = w.reshape(rows, cols)
    edited = bf16((matrix - np.outer(direction, direction @ matrix)).reshape(-1))
    coded = la.rank1_encode(base, edited, "BF16", cols, la.ans16_encode(base, edited, "BF16"))
    for stop in (None, 1234):
        for exact in (False, True):
            both(la.rank1_decode, base, coded, "BF16", stop, exact)
    ok = coded is not None and failures == before and np.array_equal(la.rank1_decode(base, coded, "BF16"), edited)
    failures += not ok and failures == before
    print(f"  {'ok  ' if ok else 'FAIL'} a rank1 region, whole and a prefix, fast and exact")

    crc, state = zlib.crc32(target.tobytes()), la.NATIVE["state"]

    def erring(answer):
        """A library whose decoder flips a bit of what it decodes (answer None), or refuses everything (answer 1)."""
        import ctypes

        def decode(*args):
            if answer is None:
                code = C_LIBRARY.oc_ans16_decode(*args)
                ctypes.c_uint16.from_address(args[16]).value ^= 1
                return code
            return answer
        return type("Erring", (), {"oc_ans16_exponents": C_LIBRARY.oc_ans16_exponents, "oc_ans16_decode": staticmethod(decode)})

    for what, answer in (("gives other weights", None), ("refuses a sound payload", 1)):
        la.NATIVE["decode"] = erring(answer)
        chunk = la.ans16_region(la.CODEC_ANS16, base, whole, "BF16", crc)
        ok = chunk == target.tobytes() and la.native_ans16() is None and "erred" in la.NATIVE["state"]
        failures += not ok
        print(f"  {'ok  ' if ok else 'FAIL'} a library that {what}: the region comes out right by NumPy, and it is not used again")
        la.NATIVE["decode"], la.NATIVE["state"] = C_LIBRARY, state
    bad = bytearray(whole)
    bad[len(bad) // 2] ^= 0x40
    try:
        chunk = la.ans16_region(la.CODEC_ANS16, base, bytes(bad), "BF16", crc)
    except ValueError:
        chunk = b""
    ok = chunk != target.tobytes() and la.native_ans16() is C_LIBRARY
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} a payload that is damaged: no blame on the library, which stays in use")
else:
    print("the C decoder against NumPy\n  skip (no C decoder in use: build ans16_native.c beside llm_archive.py to test it)")

if len(sys.argv) == 3:
    print("real tensors")
    def tensors(path):
        with open(path, "rb") as f:
            n = struct.unpack("<Q", f.read(8))[0]
            return 8 + n, json.loads(f.read(n))
    start, hdr = tensors(sys.argv[1])
    for name in ("model.embed_tokens.weight", "model.layers.0.self_attn.q_proj.weight", "model.norm.weight"):
        s, e = hdr[name]["data_offsets"]
        count = min((e - s) // 2, la.ANS16_BLOCK_ELEMS)
        b = np.fromfile(sys.argv[1], "<u2", count, offset=start + s)
        t = np.fromfile(sys.argv[2], "<u2", count, offset=start + s)
        t0 = time.perf_counter()
        check(name, b, t)
        print(f"       encode+decode {time.perf_counter() - t0:.1f}s")

print("ALL PASSED" if not failures else f"{failures} FAILURE(S)")
sys.exit(1 if failures else 0)
