/* Hall, on the SDK: the firmware's Hall (Reverb type 1, dsp/fx_types.h), rewritten. A pre-delay, four all-pass
 * diffusers, then an 8-line feedback delay network (Hadamard mixing, damped, two lines wobbling slowly), decaying
 * in 0.8 .. 8 s. Stereo: the right side another orthogonal mix of the lines (a mono block: the left alone). */
#pragma once
#include "../os/osfx.h"

struct Hall : os::Effect<Hall> {
    static constexpr os::Info info = os::Info{"Hall", os::Kind::Reverb}.id("sdk.hall").author("Open Stomp").ring_out()
                                         .stereo();
    os::Knob decay{"Decay", 0.0f, 1.0f, 0.5f};
    os::Knob predelay{"Pre-delay", 0.0f, 99.0f, 20.0f, os::Unit::ms};
    os::Knob tone{"Tone", 0.0f, 1.0f, 0.5f};
    os::Knob mix{"Mix", 0.0f, 1.0f, 0.3f, os::Unit::Percent};

    static constexpr int LINES[8] = {1601, 1867, 2053, 2251, 2399, 2617, 2789, 3011}, DIFF[4] = {229, 173, 613, 449};
    os::DelayLine pre, diff[4];
    os::Fdn<8, 0b00100001> fdn;                                /* lines 0 and 5 wobble */
    os::Lfo wob1, wob2;
    os::Smooth t60, damp{0.3f};                                /* (glided again: long tails change gently) */
    int pd = 1;

    void init(os::Host &h)
    {
        pre.init(h, 4800);
        for (int i = 0; i < 4; i++) diff[i].init(h, DIFF[i]);
        fdn.init(h, LINES, 24);
        wob2.ph = 0.37f;
    }
    void block()
    {
        t60.to(0.8f * os::pow10(decay));                       /* 0.8 .. 8 s */
        t60.glide(glide_k());
        fdn.decay(t60, fs());
        os::LowPass1 lp;
        lp.set_fast(1500.0f * os::exp2(3.0f * tone), fs());
        damp.to(lp.a);
        damp.glide(glide_k());
        fdn.damp = damp;
        pd = (int)(predelay * 0.001f * fs()) + 1;
        wob1.block(0.6f, n(), fs());
        wob2.block(0.83f, n(), fs());
    }
    void run(const float *x, float *y, int n) { run_impl(x, nullptr, y, nullptr, n); }
    void run(const float *xl, const float *xr, float *yl, float *yr, int n) { run_impl(xl, xr, yl, yr, n); }
    void run_impl(const float *xl, const float *xr, float *yl, float *yr, int n)
    {
        constexpr float NORM = os::Fdn<8, 0b00100001>::NORM;
        const float cd_ = fdn.damp;
        const float g0 = fdn.g[0], g1 = fdn.g[1], g2 = fdn.g[2], g3 = fdn.g[3];
        const float g4 = fdn.g[4], g5 = fdn.g[5], g6 = fdn.g[6], g7 = fdn.g[7];
        const float L0 = (float)fdn.len[0], L5 = (float)fdn.len[5];
        const float w1a = wob1.a, w1d = wob1.d, w2a = wob2.a, w2d = wob2.d;
        const float m0 = mix.previous(), dm = (float)mix - m0, inv = 1.0f / (float)n;
        const int pd_ = pd;
        float z0 = fdn.z[0], z1 = fdn.z[1], z2 = fdn.z[2], z3 = fdn.z[3];
        float z4 = fdn.z[4], z5 = fdn.z[5], z6 = fdn.z[6], z7 = fdn.z[7];
        for (int i = 0; i < n; i++) {
            float fi = (float)(i + 1);
            float f = fi * inv;
            float level = m0 + dm * f;
            float in = xr ? 0.5f * (xl[i] + xr[i]) : xl[i];
            pre.in(in);
            float x = pre.tap(pd_) * 0.35f;
            x = os::allpass(diff[0], x, 0.7f); x = os::allpass(diff[1], x, 0.7f);
            x = os::allpass(diff[2], x, 0.6f); x = os::allpass(diff[3], x, 0.6f);
            z0 += cd_ * (fdn.line[0].tapf(L0 + 8.0f * (w1a + w1d * fi)) - z0);
            z1 += cd_ * (fdn.line[1].out() - z1);
            z2 += cd_ * (fdn.line[2].out() - z2);
            z3 += cd_ * (fdn.line[3].out() - z3);
            z4 += cd_ * (fdn.line[4].out() - z4);
            z5 += cd_ * (fdn.line[5].tapf(L5 + 8.0f * (w2a + w2d * fi)) - z5);
            z6 += cd_ * (fdn.line[6].out() - z6);
            z7 += cd_ * (fdn.line[7].out() - z7);
            auto gain = [](float z, float g) {
#if defined(__GNUC__) && !defined(__clang__) && __GNUC__ >= 12
                return __builtin_assoc_barrier(z * g);
#else
                return z * g;
#endif
            };
            float o0 = gain(z0, g0), o1 = gain(z1, g1), o2 = gain(z2, g2), o3 = gain(z3, g3);
            float o4 = gain(z4, g4), o5 = gain(z5, g5), o6 = gain(z6, g6), o7 = gain(z7, g7);
            float a0 = o0 + o1, a1 = o0 - o1, a2 = o2 + o3, a3 = o2 - o3;
            float a4 = o4 + o5, a5 = o4 - o5, a6 = o6 + o7, a7 = o6 - o7;
            float b0 = a0 + a2, b2 = a0 - a2, b1 = a1 + a3, b3 = a1 - a3;
            float b4 = a4 + a6, b6 = a4 - a6, b5 = a5 + a7, b7 = a5 - a7;
            fdn.line[0].in(x + (b0 + b4) * NORM);
            fdn.line[1].in(x + (b1 + b5) * NORM);
            fdn.line[2].in(x + (b2 + b6) * NORM);
            fdn.line[3].in(x + (b3 + b7) * NORM);
            fdn.line[4].in(x + (b0 - b4) * NORM);
            fdn.line[5].in(x + (b1 - b5) * NORM);
            fdn.line[6].in(x + (b2 - b6) * NORM);
            fdn.line[7].in(x + (b3 - b7) * NORM);
            yl[i] = (z0 - z1 + z2 - z3 + z4 - z5 + z6 - z7) * 0.45f * level;
            if (yr) yr[i] = (z0 + z1 - z2 - z3 + z4 + z5 - z6 - z7) * 0.45f * level;
        }
        wob1.i = n; wob2.i = n;
        fdn.z[0] = z0; fdn.z[1] = z1; fdn.z[2] = z2; fdn.z[3] = z3;
        fdn.z[4] = z4; fdn.z[5] = z5; fdn.z[6] = z6; fdn.z[7] = z7;
    }
};
OS_EFFECT(Hall)
