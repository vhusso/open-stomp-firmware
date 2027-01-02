/* Uniformly partitioned overlap-save convolution, the engine of the Cab (ir_conv.cpp) and, v73, of the Light amp's
 * two filters (nam_light.cpp). 32-sample partitions, 64-point FFT, no latency beyond the 32-sample block.
 *
 * Every 32 samples: FFT the last 64 input samples (previous block + this block) into the frequency-domain delay line
 * X, accumulate Y = sum_k H_k * X_(now-k) over the partitions in use, inverse FFT, output the last 32 samples. H_k is
 * the FFT of the filter's samples [32k, 32k+32) padded with 32 zeros, scaled by 1/64 so the inverse needs no scaling.
 * Real signals: only bins 0..32 are kept. The arrays are bin-major ([bin][partition]) so the inner loop over
 * partitions reads contiguous memory. C++ only. */
#pragma once
#include <stdint.h>

#define PC_BLOCK 32
#define PC_N     64
#define PC_BINS  32               /* bins 0..31 interleaved {re, im}; bin 0 packs {DC, Nyquist} */

struct PConv {
    float *H, *X;                 /* [PC_BINS][P] complex pairs (2 floats each) */
    float *prev;                  /* PC_BLOCK: previous block of 32 real samples */
    int P;                        /* partitions room (a power of two: the ring's index mask) */
    int parts;                    /* partitions of the filter */
    int lim;                      /* partitions in use (<= parts) */
    int head, fill;               /* fill: ring entries written since the last reset */

    static uint32_t floats(int P) { return 4u * PC_BINS * (uint32_t)P + PC_BLOCK; }
    void init(float *mem, int P_);                         /* mem: floats(P_), no filter (parts 0) */
    void set_part(int k, const float *x);                  /* partition k from 32 samples */
    void get_part(int k, float *x) const;                  /* partition k's 32 samples back */
    void save_part(int k, float *spec) const;              /* partition k's 2 * PC_BINS packed spectrum floats */
    void load_part(int k, const float *spec);              /* restore partition k's packed spectrum verbatim */
    void reset();                                          /* silence (cheap: the ring is not cleared) */
    void process(const float *in, float *out, int n);      /* n: a multiple of 32; in may be out */
};
