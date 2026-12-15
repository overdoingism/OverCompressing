/* ans16_native.c: the inner loops of OverCompressing's ans16 decoder, in C. Optional.
 *
 * llm_archive.py decodes ans16 (and rank1) regions with NumPy, about 20 MiB/s on one core. If this file is built into
 * a library beside llm_archive.py, the tool finds it, checks it against its own decoder, and uses it for those loops;
 * without it, or with OC_NATIVE=0, nothing changes. Either way the bytes are the same. --version says which is in use.
 *
 * One file, C99, nothing but the standard headers. Build it with whatever C compiler is at hand, for the same
 * architecture as the Python that runs the tool (64-bit):
 *
 *   Linux     cc -O2 -shared -fPIC -o ans16_native.so ans16_native.c
 *   macOS     cc -O2 -shared -o ans16_native.dylib ans16_native.c
 *   Windows   cl /O2 /LD ans16_native.c /Fe:ans16_native.dll        (an "x64 Native Tools" prompt of Visual Studio)
 *             gcc -O2 -shared -o ans16_native.dll ans16_native.c    (MinGW-w64)   clang works like gcc
 *
 * What it is given has been checked by llm_archive.py (ans16_decode), which also builds every table: this code
 * allocates nothing, and reads outside its arrays only if that caller is wrong. The one thing it checks itself is
 * what only decoding can tell: that a lane does not run out of words. The format: ARCHIVE_FORMAT.md.
 */

#include <stddef.h>
#include <stdint.h>

#if defined(_WIN32)
#define OC_EXPORT __declspec(dllexport)
#else
#define OC_EXPORT __attribute__((visibility("default")))
#endif

#define OC_RANS_L ((uint64_t)1 << 31)

/* Raised with every change to what these functions take or do: llm_archive.py uses only the version it knows. */
OC_EXPORT int oc_ans16_version(void)
{
    return 1;
}

/* How many of the n base weights have each exponent: counts[256], which the caller has set to zero. A weight's
 * exponent is (weight >> shift) & mask, and mask is at most 255. */
OC_EXPORT void oc_ans16_exponents(const uint16_t *base, uint64_t n, uint32_t shift, uint32_t mask, uint64_t *counts)
{
    uint64_t i;

    mask &= 0xFF;
    for (i = 0; i < n; i++)
        counts[(base[i] >> shift) & mask]++;
}

/* Decode the first m symbols of an interleaved rANS stream (symbol i is of lane i % lanes, coded in the context of
 * base weight i's exponent) and add each to its prediction, as rans_decode and the last line of ans16_decode do in
 * llm_archive.py.
 *
 *   x[lanes]         the lanes' states; changed
 *   next[lanes]      where each lane's next word is in words; changed
 *   end[lanes]       where each lane's words end
 *   words            the 32-bit words of all lanes, lane after lane
 *   prec             frequencies of a context sum to 2^prec
 *   bits             a context's slots are looked up in 2^bits buckets first (bits <= prec)
 *   base[m]          the base weights; shift and mask give a weight's exponent, as above
 *   ctx_of[256]      the context of each exponent, counted from 0
 *   first            per context, 2^bits + 1 entries: [b] is the last table entry whose cum is <= b << (prec - bits),
 *                    [2^bits] the context's last entry
 *   cum, freq, sym   the table entries of all contexts: where an entry's slots start, how many they are, its symbol
 *   pred[m], out[m]  out[i] = pred[i] + the symbol decoded, modulo 2^16
 *   whole            not 0: the m symbols are the stream's all, so its end is checked
 *
 * Returns 0; 1 if a lane ran out of words; 2 if `whole` and the stream did not end where it began. */
OC_EXPORT int oc_ans16_decode(uint64_t *x, uint64_t *next, const uint64_t *end, uint64_t lanes, const uint32_t *words,
                              uint32_t prec, uint32_t bits, const uint16_t *base, uint32_t shift, uint32_t mask,
                              const uint16_t *ctx_of, const uint32_t *first, const uint32_t *cum, const uint32_t *freq,
                              const uint16_t *sym, const uint16_t *pred, uint16_t *out, uint64_t m, int whole)
{
    const uint64_t slots = ((uint64_t)1 << prec) - 1;
    const uint64_t row = ((uint64_t)1 << bits) + 1;
    const uint32_t down = prec - bits;
    uint64_t lane = 0, i;

    mask &= 0xFF;
    for (i = 0; i < m; i++) {
        uint64_t v = x[lane];
        const uint64_t slot = v & slots;
        const uint32_t *bucket = first + ctx_of[(base[i] >> shift) & mask] * row + (slot >> down);
        uint32_t lo = bucket[0], hi = bucket[1]; /* the entry holding slot is one of lo..hi */

        while (lo < hi) {
            const uint32_t mid = lo + (hi - lo + 1) / 2;
            if (cum[mid] <= slot)
                lo = mid;
            else
                hi = mid - 1;
        }
        out[i] = (uint16_t)(pred[i] + sym[lo]);
        v = (uint64_t)freq[lo] * (v >> prec) + slot - cum[lo];
        if (v < OC_RANS_L) {
            const uint64_t at = next[lane];
            if (at >= end[lane])
                return 1;
            v = (v << 32) | words[at];
            next[lane] = at + 1;
        }
        x[lane] = v;
        if (++lane == lanes)
            lane = 0;
    }
    if (whole)
        for (lane = 0; lane < lanes; lane++)
            if (x[lane] != OC_RANS_L || next[lane] != end[lane])
                return 2;
    return 0;
}
