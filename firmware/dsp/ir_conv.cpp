/* The Cab's IR convolution (see ir_conv.h) and the partitioned convolution engine (pconv.h). */
#include "ir_conv.h"
#include "pconv.h"

namespace {

constexpr int N = 2 * IR_BLOCK;          /* FFT size */
constexpr int PMAX = IR_MAX / IR_BLOCK;  /* 128 partitions; a power of two (ring index masking) */
static_assert((PMAX & (PMAX - 1)) == 0, "PMAX must be a power of two");

const float tw_re[32] = {1.0f, 0.995184727f, 0.98078528f, 0.956940336f, 0.923879533f, 0.881921264f,
    0.831469612f, 0.773010453f, 0.707106781f, 0.634393284f, 0.555570233f, 0.471396737f, 0.382683432f,
    0.290284677f, 0.195090322f, 0.0980171403f, 0.0f, -0.0980171403f, -0.195090322f, -0.290284677f,
    -0.382683432f, -0.471396737f, -0.555570233f, -0.634393284f, -0.707106781f, -0.773010453f,
    -0.831469612f, -0.881921264f, -0.923879533f, -0.956940336f, -0.98078528f, -0.995184727f};
const float tw_im[32] = {0.0f, -0.0980171403f, -0.195090322f, -0.290284677f, -0.382683432f, -0.471396737f,
    -0.555570233f, -0.634393284f, -0.707106781f, -0.773010453f, -0.831469612f, -0.881921264f,
    -0.923879533f, -0.956940336f, -0.98078528f, -0.995184727f, -1.0f, -0.995184727f, -0.98078528f,
    -0.956940336f, -0.923879533f, -0.881921264f, -0.831469612f, -0.773010453f, -0.707106781f,
    -0.634393284f, -0.555570233f, -0.471396737f, -0.382683432f, -0.290284677f, -0.195090322f,
    -0.0980171403f};

/* the Cab: P = PMAX, engine 0 in DTCM; build 139: engine 1 in OCRAM */
float mem0[4 * PC_BINS * PMAX + PC_BLOCK];
#if defined(__arm__)
__attribute__((section(".ocram.cab1"), aligned(8)))
#endif
float mem1[4 * PC_BINS * PMAX + PC_BLOCK];
struct CabE {
    PConv cab;
    int loaded;
    uint32_t length, skip;                   /* skip: leading silence dropped at load */
    /* v73: the Cab's Length (ir_set_len): the last partition in use is faded out over its 32 samples (a half cosine),
     * its original packed spectrum kept in bk to undo it losslessly (faded: its index, -1 none) */
    uint32_t want_len;
    int faded;
    float bk[2 * PC_BINS];
};
CabE ce_[IR_ENGINES];                    /* (zero-initialized; ir_load_at binds each engine's buffers once) */

uint32_t rd32(const uint8_t *p) { return (uint32_t)p[0] | (uint32_t)p[1] << 8 | (uint32_t)p[2] << 16 | (uint32_t)p[3] << 24; }
float rdf(const uint8_t *p) { uint32_t v = rd32(p); float f; __builtin_memcpy(&f, &v, 4); return f; }

/* 32-point forward complex FFT: fused 5-bit reversal + radix-4 stages 1-2 from (sr, si) into (re, im),
 * followed by stages 3-5 (size 8, 16, 32) using even entries of the 64-pt twiddle tables. */
__attribute__((noinline)) void fft32(const float * __restrict__ sr, const float * __restrict__ si,
                                     float * __restrict__ re, float * __restrict__ im)
{
    static const uint8_t rev3[8] = {0, 4, 2, 6, 1, 5, 3, 7};
    for (int g = 0; g < 8; g++) {
        int p = rev3[g];
        float x0r = sr[p],      x0i = si[p];
        float x1r = sr[p + 16], x1i = si[p + 16];
        float x2r = sr[p + 8],  x2i = si[p + 8];
        float x3r = sr[p + 24], x3i = si[p + 24];
        float t0r = x0r + x1r, t0i = x0i + x1i;
        float t1r = x0r - x1r, t1i = x0i - x1i;
        float t2r = x2r + x3r, t2i = x2i + x3i;
        float t3r = x2r - x3r, t3i = x2i - x3i;
        int o = 4 * g;
        re[o]     = t0r + t2r; im[o]     = t0i + t2i;
        re[o + 2] = t0r - t2r; im[o + 2] = t0i - t2i;
        re[o + 1] = t1r + t3i; im[o + 1] = t1i - t3r;
        re[o + 3] = t1r - t3i; im[o + 3] = t1i + t3r;
    }
    /* stage 3: size = 8 (W_8^0 = 1, W_8^1 = c - jc, W_8^2 = -j, W_8^3 = -c - jc) */
    constexpr float S2 = 0.707106781f;
    for (int s = 0; s < 32; s += 8) {
        float ar, ai, br, bi, tr, ti;
        ar = re[s]; ai = im[s]; br = re[s + 4]; bi = im[s + 4];
        re[s] = ar + br; im[s] = ai + bi; re[s + 4] = ar - br; im[s + 4] = ai - bi;
        ar = re[s + 1]; ai = im[s + 1]; br = re[s + 5]; bi = im[s + 5];
        tr = (br + bi) * S2; ti = (bi - br) * S2;
        re[s + 1] = ar + tr; im[s + 1] = ai + ti; re[s + 5] = ar - tr; im[s + 5] = ai - ti;
        ar = re[s + 2]; ai = im[s + 2]; br = re[s + 6]; bi = im[s + 6];
        re[s + 2] = ar + bi; im[s + 2] = ai - br; re[s + 6] = ar - bi; im[s + 6] = ai + br;
        ar = re[s + 3]; ai = im[s + 3]; br = re[s + 7]; bi = im[s + 7];
        tr = (bi - br) * S2; ti = (-br - bi) * S2;
        re[s + 3] = ar + tr; im[s + 3] = ai + ti; re[s + 7] = ar - tr; im[s + 7] = ai - ti;
    }
    /* stages 4-5: size = 16, 32 (step = 4, 2 in 64-pt twiddle table) */
    for (int size = 16; size <= 32; size <<= 1) {
        int half = size >> 1, step = 64 / size;
        for (int s = 0; s < 32; s += size)
            for (int k = 0; k < half; k++) {
                float wr = tw_re[k * step], wi = tw_im[k * step];
                int a = s + k, b = a + half;
                float tr = re[b] * wr - im[b] * wi, ti = re[b] * wi + im[b] * wr;
                re[b] = re[a] - tr; im[b] = im[a] - ti;
                re[a] += tr; im[a] += ti;
            }
    }
}

/* 64-pt real forward FFT via 32-pt complex FFT of (sr[n] = x[2n], si[n] = x[2n+1]);
 * stores packed bins 0..31 into dst[(j * P + slot) * 2] with bin 0 = {DC, Nyquist}. */
__attribute__((noinline)) void rfft64_fwd_store(const float *sr, const float *si, float * __restrict__ dst, int P, int slot)
{
    float zr[32], zi[32];
    fft32(sr, si, zr, zi);
    const int s2 = slot * 2, stride = P * 2;
    dst[s2] = zr[0] + zi[0];
    dst[s2 + 1] = zr[0] - zi[0];
    dst[16 * stride + s2] = zr[16];
    dst[16 * stride + s2 + 1] = -zi[16];
    for (int k = 1; k < 16; k++) {
        int m = 32 - k;
        float er = 0.5f * (zr[k] + zr[m]), ei = 0.5f * (zi[k] - zi[m]);
        float or_ = 0.5f * (zi[k] + zi[m]), oi = 0.5f * (zr[m] - zr[k]);
        float wr = tw_re[k], wi = tw_im[k];
        float tr = or_ * wr - oi * wi, ti = or_ * wi + oi * wr;
        int pk = k * stride + s2, pm = m * stride + s2;
        dst[pk] = er + tr; dst[pk + 1] = ei + ti;
        dst[pm] = er - tr; dst[pm + 1] = ti - ei;
    }
}

/* 64-pt real inverse FFT from packed spectrum yr[0..31], yi[0..31] (1/64 already in H);
 * outputs 32 real samples starting at sample offset 0 (half == 0) or 32 (half == 16). */
__attribute__((noinline)) void rfft64_inv(const float *yr, const float *yi, float * __restrict__ out, int half)
{
    float zr[32], zi[32], re[32], im[32];
    zr[0] = yr[0] + yi[0];
    zi[0] = yi[0] - yr[0];
    zr[16] = 2.0f * yr[16];
    zi[16] = 2.0f * yi[16];
    for (int k = 1; k < 16; k++) {
        int m = 32 - k;
        float pr = yr[k] + yr[m], pi = yi[k] - yi[m];
        float dr = yr[k] - yr[m], di = yi[k] + yi[m];
        float wr = tw_re[k], wi = tw_im[k];
        float qr = dr * wi - di * wr, qi = dr * wr + di * wi;
        zr[k] = pr + qr; zi[k] = -(pi + qi);
        zr[m] = pr - qr; zi[m] = pi - qi;
    }
    fft32(zr, zi, re, im);
    for (int i = 0; i < 16; i++) {
        out[2 * i] = re[half + i];
        out[2 * i + 1] = -im[half + i];
    }
}

/* 4x-unrolled complex MAC: H walks forward, X walks backward through the ring. */
inline void cpx_mac(const float * __restrict__ h, const float * __restrict__ x, int count,
                    float &ar, float &ai)
{
    float r0 = ar, i0 = ai, r1 = 0.0f, i1 = 0.0f;
    int k = 0;
    for (; k + 4 <= count; k += 4) {
        float a0 = h[0], b0 = h[1], c0 = x[0],  d0 = x[1];
        float a1 = h[2], b1 = h[3], c1 = x[-2], d1 = x[-1];
        r0 += a0 * c0 - b0 * d0; i0 += a0 * d0 + b0 * c0;
        r1 += a1 * c1 - b1 * d1; i1 += a1 * d1 + b1 * c1;
        float a2 = h[4], b2 = h[5], c2 = x[-4], d2 = x[-3];
        float a3 = h[6], b3 = h[7], c3 = x[-6], d3 = x[-5];
        r0 += a2 * c2 - b2 * d2; i0 += a2 * d2 + b2 * c2;
        r1 += a3 * c3 - b3 * d3; i1 += a3 * d3 + b3 * c3;
        h += 8; x -= 8;
    }
    for (; k < count; k++) {
        float a = h[0], b = h[1], c = x[0], d = x[1];
        r0 += a * c - b * d; i0 += a * d + b * c;
        h += 2; x -= 2;
    }
    ar = r0 + r1; ai = i0 + i1;
}

}  // namespace

/* ---- PConv ---------------------------------------------------------------------------------- */
void PConv::init(float *mem, int P_)
{
    P = P_;
    H = mem;
    X = H + 2 * PC_BINS * P;
    prev = X + 2 * PC_BINS * P;
    parts = lim = 0;
    reset();
}

__attribute__((cold)) void PConv::set_part(int k, const float *x)
{
    float sr[32], si[32];
    for (int i = 0; i < 16; i++) {
        sr[i] = x[2 * i] * (1.0f / N);
        si[i] = x[2 * i + 1] * (1.0f / N);
        sr[16 + i] = 0.0f;
        si[16 + i] = 0.0f;
    }
    rfft64_fwd_store(sr, si, H, P, k);
}

/* real inverse of partition k's spectrum (the 1/64 is in H) */
__attribute__((cold)) void PConv::get_part(int k, float *x) const
{
    float yr[PC_BINS], yi[PC_BINS];
    const int k2 = k * 2, stride = P * 2;
    for (int j = 0; j < PC_BINS; j++) {
        yr[j] = H[j * stride + k2];
        yi[j] = H[j * stride + k2 + 1];
    }
    rfft64_inv(yr, yi, x, 0);
}

__attribute__((cold)) void PConv::save_part(int k, float *spec) const
{
    const int k2 = k * 2, stride = P * 2;
    for (int j = 0; j < PC_BINS; j++) {
        spec[2 * j] = H[j * stride + k2];
        spec[2 * j + 1] = H[j * stride + k2 + 1];
    }
}

__attribute__((cold)) void PConv::load_part(int k, const float *spec)
{
    const int k2 = k * 2, stride = P * 2;
    for (int j = 0; j < PC_BINS; j++) {
        H[j * stride + k2] = spec[2 * j];
        H[j * stride + k2 + 1] = spec[2 * j + 1];
    }
}

void PConv::reset()
{
    for (int i = 0; i < PC_BLOCK; i++) prev[i] = 0.0f;
    head = 0;
    fill = 0;
}

void PConv::process(const float *in, float *out, int n)
{
    const int mask = P - 1, stride = P * 2;
    for (int b = 0; b < n; b += IR_BLOCK) {
        const float *cur = in + b;
        float sr[32], si[32];
        for (int i = 0; i < 16; i++) {
            sr[i] = prev[2 * i];      si[i] = prev[2 * i + 1];
            sr[16 + i] = cur[2 * i];  si[16 + i] = cur[2 * i + 1];
            prev[2 * i] = cur[2 * i]; prev[2 * i + 1] = cur[2 * i + 1];
        }
        rfft64_fwd_store(sr, si, X, P, head);
        if (fill < P) fill++;

        /* Y_j = sum over k < used of H_j[k] * X_j[head - k]: X runs backwards from head, then wraps */
        const int used = lim < fill ? lim : fill;
        const int n1 = used < head + 1 ? used : head + 1, n2 = used - n1;
        const int head2 = head * 2, mask2 = mask * 2;
        float yr[PC_BINS], yi[PC_BINS];
        {
            /* bin 0: packed real {DC, Nyquist} (no cross terms) */
            const float *h = H, *x = X + head2;
            float dc = 0.0f, nyq = 0.0f;
            for (int k = 0; k < n1; k++) { dc += h[0] * x[0]; nyq += h[1] * x[1]; h += 2; x -= 2; }
            if (n2) {
                x = X + mask2;
                for (int k = 0; k < n2; k++) { dc += h[0] * x[0]; nyq += h[1] * x[1]; h += 2; x -= 2; }
            }
            yr[0] = dc; yi[0] = nyq;
        }
        for (int j = 1; j < PC_BINS; j++) {
            const float *hb = H + j * stride, *xb = X + j * stride;
            float ar = 0.0f, ai = 0.0f;
            cpx_mac(hb, xb + head2, n1, ar, ai);
            if (n2) cpx_mac(hb + n1 * 2, xb + mask2, n2, ar, ai);
            yr[j] = ar; yi[j] = ai;
        }
        rfft64_inv(yr, yi, out + b, 16);
        head = (head + 1) & mask;
    }
}

/* ---- the Cab -------------------------------------------------------------------------------- */
namespace {
__attribute__((cold)) void unfade(CabE &c)
{
    if (c.faded < 0) return;
    c.cab.load_part(c.faded, c.bk);
    c.faded = -1;
}
__attribute__((cold)) void fade(CabE &c, int k)          /* partition k fades out over its 32 samples (spectrum in bk) */
{
    float x[IR_BLOCK];
    c.cab.save_part(k, c.bk);
    c.cab.get_part(k, x);
    for (int i = 0; i < IR_BLOCK; i++) x[i] *= 0.5f + 0.5f * tw_re[i];   /* cos(pi i / 32) */
    c.cab.set_part(k, x);
    c.faded = k;
}
/* the Length: partitions in use, the last faded out (main loop; the audio meanwhile may use a half-changed partition
 * for a block: the IR's tail, not heard) */
__attribute__((cold)) void apply_len(CabE &c)
{
    PConv &cab = c.cab;
    int lp = c.want_len ? (int)((c.want_len + IR_BLOCK - 1) / IR_BLOCK) : cab.parts;
    if (lp > cab.parts) lp = cab.parts;
    if (lp < 1) lp = 1;
    if (lp == cab.lim && (lp == cab.parts) == (c.faded < 0)) return;
    if (lp < cab.lim) {                                  /* shorter: fade the new last one, then stop using the rest */
        unfade(c);
        if (lp < cab.parts) fade(c, lp - 1);
        cab.lim = lp;
    } else {                                             /* longer: use them, then fade the new last one */
        cab.lim = lp;
        unfade(c);
        if (lp < cab.parts) fade(c, lp - 1);
    }
}
}  // namespace

extern "C" __attribute__((cold)) int ir_validate(const void *blob, size_t len)
{
    const uint8_t *p = (const uint8_t *)blob;
    if (!p || len < 20 || p[0] != 'O' || p[1] != 'S' || p[2] != 'I' || p[3] != 'R' || rd32(p + 4) != 1) return -1;
    uint32_t n = rd32(p + 8);
    if (n < 1 || n > IR_MAX || len != 16 + (size_t)n * 4) return -2;
    float sr = rdf(p + 12);
    if (!(sr > 47999.0f && sr < 48001.0f)) return -3;
    for (uint32_t i = 0; i < n; i++) {
        float v = rdf(p + 16 + 4 * i);
        if (!(v > -64.0f && v < 64.0f)) return -4;           /* NaN, inf or absurd */
    }
    return 0;
}

extern "C" __attribute__((cold)) int ir_load_at(int en, const void *blob, size_t len)
{
    int e = ir_validate(blob, len);
    if (e) return e;
    if (en < 0 || en >= IR_ENGINES) return -5;
    CabE &c = ce_[en];
    PConv &cab = c.cab;
    if (!cab.H) {
        cab.init(en ? mem1 : mem0, PMAX);
        c.faded = -1;
    }
    const uint8_t *p = (const uint8_t *)blob;
    c.loaded = 0;
    uint32_t length = rd32(p + 8), skip;
    /* Silence before the impulse (mic distance left in, padding) only delays the sound: start 2 samples before the
     * first one within 40 dB of the peak (v38; tools/ir2os.py trims new files the same way) */
    auto mag = [p](uint32_t i) { float v = rdf(p + 16 + 4 * i); return v < 0 ? -v : v; };
    float peak = 0.0f;
    for (uint32_t i = 0; i < length; i++) if (mag(i) > peak) peak = mag(i);
    uint32_t on = 0;
    while (on < length && mag(on) < peak * 0.01f) on++;
    skip = on > 2 ? on - 2 : 0;
    length -= skip;
    c.skip = skip; c.length = length;
    p += 4 * skip;                                       /* (sample s is now at p + 16 + 4 s) */
    cab.parts = (int)((length + IR_BLOCK - 1) / IR_BLOCK);
    float x[IR_BLOCK];
    for (int k = 0; k < cab.parts; k++) {
        for (int i = 0; i < IR_BLOCK; i++) {
            uint32_t sm = (uint32_t)(k * IR_BLOCK + i);
            x[i] = sm < length ? rdf(p + 16 + 4 * sm) : 0.0f;
        }
        cab.set_part(k, x);
    }
    cab.lim = cab.parts;
    c.faded = -1;
    apply_len(c);
    cab.reset();
    c.loaded = 1;
    return 0;
}

/* Cheap enough for the audio interrupt: the ring is not cleared, only entries written since are used. */
extern "C" void ir_reset_at(int en) { CabE &c = ce_[en]; if (c.loaded) c.cab.reset(); }
extern "C" void ir_unload_at(int en) { ce_[en].loaded = 0; }
extern "C" int ir_loaded_at(int en) { return ce_[en].loaded; }
extern "C" uint32_t ir_length_at(int en) { return ce_[en].loaded ? ce_[en].length : 0; }
extern "C" uint32_t ir_skipped_at(int en) { return ce_[en].loaded ? ce_[en].skip : 0; }
extern "C" void ir_set_len_at(int en, uint32_t n) { CabE &c = ce_[en]; c.want_len = n; if (c.loaded) apply_len(c); }
extern "C" uint32_t ir_used_at(int en) { return ce_[en].loaded ? (uint32_t)ce_[en].cab.lim * IR_BLOCK : 0; }

extern "C" void ir_process_at(int en, const float *in, float *out, int n)
{
    CabE &c = ce_[en];
    if (!c.loaded) {
        if (out != in) for (int i = 0; i < n; i++) out[i] = in[i];
        return;
    }
    c.cab.process(in, out, n);
}

/* engine 0: the first Cab (the API before build 139) */
extern "C" int ir_load(const void *blob, size_t len) { return ir_load_at(0, blob, len); }
extern "C" void ir_reset(void) { ir_reset_at(0); }
extern "C" void ir_unload(void) { ir_unload_at(0); }
extern "C" int ir_loaded(void) { return ir_loaded_at(0); }
extern "C" uint32_t ir_length(void) { return ir_length_at(0); }
extern "C" uint32_t ir_skipped(void) { return ir_skipped_at(0); }
extern "C" void ir_set_len(uint32_t n) { ir_set_len_at(0, n); }
extern "C" uint32_t ir_used(void) { return ir_used_at(0); }
extern "C" void ir_process(const float *in, float *out, int n) { ir_process_at(0, in, out, n); }
