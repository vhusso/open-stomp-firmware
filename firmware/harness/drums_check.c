/* Desktop checks of the drum machine core (dsp/drums.c, v51): every hit where its pattern says, on the sample;
 * swing and 12/8 step lengths; a start begins the pattern at once, a stop lets the voices ring out, then exact
 * silence; levels sane for every pattern; tempo changes mid-pattern; plus .oskit sample-kit validation, choke,
 * in-place reload, and Synth fallback. With a directory argument it writes 4-bar WAVs (100 BPM) there; pass
 * `--kit FILE.oskit` to test and optionally render WAVs through an external .oskit file. */
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "drums.h"

#define N 32
static struct drums D;
static int fails, passes;
static struct { int v; float vel; uint32_t step, at; } hits[4096];
static int nhits;

static void check(const char *what, int ok, const char *detail)
{
    printf("%s  %s%s%s\n", ok ? "PASS" : "FAIL", what, ok ? "" : ": ", ok ? "" : detail);
    if (ok) passes++; else fails++;
}
static void on_hit(int v, float vel, uint32_t step)
{
    if (nhits < 4096) { hits[nhits].v = v; hits[nhits].vel = vel; hits[nhits].step = step; hits[nhits].at = D.clock; nhits++; }
}
static float peak, sumsq;
static long count;
static int bad;
static void run(long samples, float *dst)
{
    float out[N];
    for (long done = 0; done < samples; done += N) {
        drums_process(&D, out, N);
        for (int i = 0; i < N; i++) {
            if (!isfinite(out[i])) bad++;
            float a = fabsf(out[i]);
            if (a > peak) peak = a;
            sumsq += out[i] * out[i]; count++;
            if (dst) dst[done + i] = out[i];
        }
    }
}
static void reset_stats(void) { peak = 0; sumsq = 0; count = 0; bad = 0; nhits = 0; }
static int find_pat(const char *name)
{
    for (int i = 0; i < drums_count(); i++) if (!strcmp(drums_name(i), name)) return i;
    return -1;
}
static void wav(const char *path, const float *x, long n)
{
    FILE *f = fopen(path, "wb");
    if (!f) return;
    uint32_t data = (uint32_t)n * 2u, riff = 36u + data, sr = 48000, br = 96000, fmt = 16;
    uint16_t pcm = 1, ch = 1, ba = 2, bits = 16;
    fwrite("RIFF", 1, 4, f); fwrite(&riff, 4, 1, f); fwrite("WAVEfmt ", 1, 8, f); fwrite(&fmt, 4, 1, f);
    fwrite(&pcm, 2, 1, f); fwrite(&ch, 2, 1, f); fwrite(&sr, 4, 1, f); fwrite(&br, 4, 1, f);
    fwrite(&ba, 2, 1, f); fwrite(&bits, 2, 1, f); fwrite("data", 1, 4, f); fwrite(&data, 4, 1, f);
    for (long i = 0; i < n; i++) {
        float v = x[i] * 32767.0f;
        int16_t s = (int16_t)(v > 32767 ? 32767 : v < -32768 ? -32768 : v);
        fwrite(&s, 2, 1, f);
    }
    fclose(f);
}

static void wr_u32(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)v; p[1] = (uint8_t)(v >> 8); p[2] = (uint8_t)(v >> 16); p[3] = (uint8_t)(v >> 24);
}
static void wr_i16(uint8_t *p, int16_t s)
{
    uint16_t u = (uint16_t)s;
    p[0] = (uint8_t)u; p[1] = (uint8_t)(u >> 8);
}
static void wr_f32(uint8_t *p, float f)
{
    uint32_t u;
    memcpy(&u, &f, sizeof u);
    wr_u32(p, u);
}
static size_t make_test_kit_blob(uint8_t *buf, size_t cap)
{
    const uint32_t vlen[DR_VOICES] = { 2400, 2400, 1200, 24000, 1200 }; /* OHAT 500 ms > 250 ms Disco gap */
    const float vgain[DR_VOICES] = { 1.0f, 1.0f, 0.7f, 0.7f, 0.9f };
    const uint32_t vchoke[DR_VOICES] = { 0, 0, (1u << DR_OHAT) | (1u << DR_HAT), 0, 0 }; /* self-bit must mask off */
    uint32_t total = 0;
    for (int v = 0; v < DR_VOICES; v++) total += vlen[v];
    size_t need = DRUMS_KIT_HDR_SIZE + (size_t)DR_VOICES * 16u + (size_t)total * 2u;
    if (need > cap) return 0;
    memset(buf, 0, need);
    memcpy(buf, "OSKT", 4);
    wr_u32(buf + 4, 1u);
    wr_u32(buf + 8, 48000u);
    wr_u32(buf + 12, DR_VOICES);
    wr_u32(buf + 16, total);
    wr_u32(buf + 20, 0u);
    memcpy(buf + 24, "Synthetic Test Kit", 18);
    uint8_t *vt = buf + DRUMS_KIT_HDR_SIZE;
    uint8_t *pcm = buf + DRUMS_KIT_HDR_SIZE + (size_t)DR_VOICES * 16u;
    uint32_t off = 0;
    const float freq[DR_VOICES] = { 70.0f, 220.0f, 4200.0f, 2800.0f, 1200.0f };
    for (int v = 0; v < DR_VOICES; v++, vt += 16) {
        wr_u32(vt, off);
        wr_u32(vt + 4, vlen[v]);
        wr_f32(vt + 8, vgain[v]);
        wr_u32(vt + 12, vchoke[v]);
        for (uint32_t i = 0; i < vlen[v]; i++) {
            float env = 1.0f - (float)i / (float)vlen[v];
            if (i < 8) env *= (float)i / 8.0f;
            float s = sinf(6.2831853f * freq[v] * (float)i / 48000.0f) * env;
            wr_i16(pcm + (size_t)(off + i) * 2u, (int16_t)(s * 28000.0f));
        }
        off += vlen[v];
    }
    return need;
}

static struct drum_kit K_TEST;
static uint8_t kit_blob[DRUMS_KIT_HDR_SIZE + DR_VOICES * 16 + DRUMS_KIT_MAX_SAMPLES * 2];
static uint8_t bad_blob[sizeof kit_blob];

int main(int argc, char **argv)
{
    const char *outdir = NULL, *kit_path = NULL;
    for (int a = 1; a < argc; a++) {
        if (!strcmp(argv[a], "--kit") && a + 1 < argc) kit_path = argv[++a];
        else outdir = argv[a];
    }
    char d[300];
    drums_init(&D);
    D.on_hit = on_hit;
    float out[N];
    drums_process(&D, out, N);
    check("stopped at start: silence", out[0] == 0.0f && out[N - 1] == 0.0f && !D.run, "");

    /* Rock at 120 BPM: a sixteenth is 6000 samples; the hits exactly where the pattern has them */
    int rock = find_pat("Rock");
    D.pat = rock; D.bpm = 120.0f; D.level = 1.0f;
    reset_stats();
    drums_cmd(&D, 1);
    run(6000L * 32, 0);                                       /* two bars */
    int ok = nhits > 0, wrong = 0;
    for (int h = 0; h < nhits; h++) {
        uint32_t s = hits[h].step;
        if (hits[h].at != s * 6000u) wrong++;
        if (drums_mark(rock, hits[h].v, (int)(s % 16)) == '.') wrong++;
    }
    int expect = 0;
    for (int s = 0; s < 32; s++) for (int v = 0; v < DR_VOICES; v++) if (drums_mark(rock, v, s) != '.') expect++;
    snprintf(d, sizeof d, "hits %d (expected %d), wrong %d, first at %u", nhits, expect, wrong, nhits ? hits[0].at : 0);
    check("Rock, 120 BPM: every hit on its step, on the sample (6000 a sixteenth), the first at once", ok && !wrong &&
          nhits == expect && hits[0].at == 0, d);
    snprintf(d, sizeof d, "peak %.3f rms %.3f bad %d", peak, sqrtf(sumsq / (float)count), bad);
    check("Rock: sound (rms > 0.03), peak under 1.05 at level 1, nothing not finite", !bad && peak < 1.05f &&
          sqrtf(sumsq / (float)count) > 0.03f, d);

    /* swing: Hip-hop's off-sixteenths late (6720 / 5280 at 120 BPM, swing 0.12) */
    int hh = find_pat("Hip-hop");
    D.pat = hh; reset_stats(); drums_cmd(&D, 1); run(6000L * 16, 0);
    uint32_t at[17] = {0};
    for (int h = 0; h < nhits; h++) if (hits[h].step <= 16) at[hits[h].step] = hits[h].at;
    snprintf(d, sizeof d, "steps 2, 7 at %u %u", at[2], at[7]);
    check("Hip-hop: swing (step 2 at 12000, the kick on step 7 late: 3 x 12000 + 6720)", at[2] == 12000u && at[7] == 42720u, d);

    /* 12/8: Shuffle at 120 BPM: a triplet eighth is 8000 samples */
    int sh = find_pat("Shuffle");
    D.pat = sh; reset_stats(); drums_cmd(&D, 1); run(8000L * 12, 0);
    wrong = 0;
    for (int h = 0; h < nhits; h++) if (hits[h].at != hits[h].step * 8000u) wrong++;
    snprintf(d, sizeof d, "%d hits, %d off", nhits, wrong);
    check("Shuffle (12/8): triplet steps, 8000 samples at 120 BPM", nhits > 0 && !wrong, d);

    /* a tempo change mid-pattern: the next steps at the new length */
    D.pat = rock; D.bpm = 120.0f; reset_stats(); drums_cmd(&D, 1); run(6000L * 4, 0);
    D.bpm = 60.0f; run(12000L * 4, 0);
    uint32_t last = 0, prev = 0;
    for (int h = 0; h < nhits; h++) { if (hits[h].at != last) { prev = last; last = hits[h].at; } }
    snprintf(d, sizeof d, "last hits at %u, %u", prev, last);
    check("tempo 120 -> 60 mid-pattern: the steps lengthen (12000)", last - prev >= 12000u && (last - prev) % 12000u == 0u, d);

    /* stop: the voices ring out, then exact silence (nothing computed) */
    drums_cmd(&D, 0);
    float tail[N * 1600];
    reset_stats(); run(N * 1600L, tail);
    float late = 0;
    for (int i = N * 1500; i < N * 1600; i++) if (fabsf(tail[i]) > late) late = fabsf(tail[i]);
    drums_process(&D, out, N);
    snprintf(d, sizeof d, "after ~1 s %g, then %g; hits %d", late, out[0], nhits);
    check("stop: no new hits, rings out (< 1e-4 after 1 s), then exactly 0", nhits == 0 && late < 1e-4f && out[0] == 0.0f &&
          !D.run, d);

    /* a start always begins at the first step */
    D.pat = rock; reset_stats(); drums_cmd(&D, 1); run(N, 0);
    check("start: the first step at once (a kick, step 0)", nhits > 0 && hits[0].step == 0 && hits[0].v == DR_KICK &&
          D.now == 0, "");

    /* every pattern: sound, sane level, the step count right */
    int allok = 1;
    for (int p = 0; p < drums_count(); p++) {
        D.pat = p; D.bpm = 100.0f; D.level = 1.0f; reset_stats(); drums_cmd(&D, 1);
        long len = (long)(48000.0f * 60.0f / (100.0f * (float)drums_per_beat(p))) * drums_steps(p) * 2;
        static float buf[48000 * 30];
        run(len, len <= (long)(sizeof buf / sizeof buf[0]) ? buf : 0);
        float rms = sqrtf(sumsq / (float)count);
        if (bad || peak > 1.05f || rms < 0.02f) {
            allok = 0;
            printf("  %s: peak %.3f rms %.3f bad %d\n", drums_name(p), peak, rms, bad);
        }
        if (outdir && !kit_path && len <= (long)(sizeof buf / sizeof buf[0])) {
            char path[256], nm[40];
            int k = 0;
            for (const char *q = drums_name(p); *q && k < 39; q++) nm[k++] = (*q == ' ' || *q == '/') ? '-' : *q;
            nm[k] = 0;
            snprintf(path, sizeof path, "%s/drums-%02d-%s.wav", outdir, p + 1, nm);
            wav(path, buf, len);
        }
    }
    snprintf(d, sizeof d, "%d patterns", drums_count());
    check("every pattern: sound, peak under 1.05, nothing not finite", allok && drums_count() >= 12, d);

    /* sample-kit (.oskit) loader validation and playback checks */
    size_t blen = make_test_kit_blob(kit_blob, sizeof kit_blob);
    int loaded = drums_kit_load(&K_TEST, kit_blob, blen);
    check("oskit load: valid kit accepted, self-choke masked", loaded && !strcmp(K_TEST.name, "Synthetic Test Kit") &&
          K_TEST.v[DR_HAT].choke_mask == (1u << DR_OHAT), "");
    /* reject corrupt blobs (full-size scratch buffer prevents over-read) */
    memcpy(bad_blob, kit_blob, blen);
    bad_blob[0] = 'X';
    int rej = !drums_kit_load(&K_TEST, bad_blob, blen) && K_TEST.v[0].length == 0;
    rej = rej && !drums_kit_load(&K_TEST, kit_blob, DRUMS_KIT_HDR_SIZE);    /* len < min_len */
    memcpy(bad_blob, kit_blob, blen);
    wr_u32(bad_blob + 4, 2u);                               /* bad version */
    rej = rej && !drums_kit_load(&K_TEST, bad_blob, blen);
    memcpy(bad_blob, kit_blob, blen);
    wr_u32(bad_blob + 8, 44100u);                           /* bad sample rate */
    rej = rej && !drums_kit_load(&K_TEST, bad_blob, blen);
    memcpy(bad_blob, kit_blob, blen);
    wr_u32(bad_blob + 12, 4u);                              /* bad voice count */
    rej = rej && !drums_kit_load(&K_TEST, bad_blob, blen);
    memcpy(bad_blob, kit_blob, blen);
    wr_u32(bad_blob + 20, 1u);                              /* non-zero flags */
    rej = rej && !drums_kit_load(&K_TEST, bad_blob, blen);
    memcpy(bad_blob, kit_blob, blen);
    wr_u32(bad_blob + 16, DRUMS_KIT_MAX_SAMPLES + 1u);      /* too large */
    rej = rej && !drums_kit_load(&K_TEST, bad_blob, blen);
    rej = rej && !drums_kit_load(&K_TEST, kit_blob, blen - 2u); /* truncated PCM */
    memcpy(bad_blob, kit_blob, blen);
    wr_f32(bad_blob + DRUMS_KIT_HDR_SIZE + 8, -1.0f);       /* negative gain */
    rej = rej && !drums_kit_load(&K_TEST, bad_blob, blen);
    memcpy(bad_blob, kit_blob, blen);
    wr_f32(bad_blob + DRUMS_KIT_HDR_SIZE + 8, 5.0f);        /* > 4.0 gain */
    rej = rej && !drums_kit_load(&K_TEST, bad_blob, blen);
    memcpy(bad_blob, kit_blob, blen);
    wr_f32(bad_blob + DRUMS_KIT_HDR_SIZE + 8, NAN);         /* NaN gain */
    rej = rej && !drums_kit_load(&K_TEST, bad_blob, blen);
    memcpy(bad_blob, kit_blob, blen);
    wr_f32(bad_blob + DRUMS_KIT_HDR_SIZE + 8, INFINITY);    /* Inf gain */
    rej = rej && !drums_kit_load(&K_TEST, bad_blob, blen);
    memcpy(bad_blob, kit_blob, blen);
    wr_u32(bad_blob + DRUMS_KIT_HDR_SIZE, 100u);            /* off + vlen uint32 wraparound */
    wr_u32(bad_blob + DRUMS_KIT_HDR_SIZE + 4, 0xFFFFFFFCu);
    rej = rej && !drums_kit_load(&K_TEST, bad_blob, blen);
    check("oskit load: rejects bad header/flags/size/truncation/gain/NaN/Inf/wrap", rej, "");

    /* reload clean test kit and verify timing, choke, in-place reload, stop-to-silence, and fallback */
    drums_kit_load(&K_TEST, kit_blob, blen);
    drums_set_kit(&D, &K_TEST);
    D.pat = rock; D.bpm = 120.0f; D.level = 1.0f; reset_stats(); drums_cmd(&D, 1);
    run(6000L * 16, 0);
    wrong = 0;
    for (int h = 0; h < nhits; h++) if (hits[h].at != hits[h].step * 6000u) wrong++;
    snprintf(d, sizeof d, "hits %d wrong %d peak %.3f rms %.3f", nhits, wrong, peak, sqrtf(sumsq / (float)count));
    check("oskit playback: Rock sample-accurate timing and finite audio", nhits > 0 && !wrong && !bad && peak < 1.05f &&
          sqrtf(sumsq / (float)count) > 0.02f, d);

    /* Disco: open hat (500 ms) triggered at step 2 (12000), still ringing at step 4 (24000) when HAT chokes it */
    int disco = find_pat("Disco");
    D.pat = disco; D.bpm = 120.0f; D.level = 1.0f; reset_stats(); drums_cmd(&D, 1);
    run(6000L * 4, 0);                                      /* 24000 samples: OHAT is at pos 12000 / 24000 */
    int ringing = D.sv[DR_OHAT].pos < K_TEST.v[DR_OHAT].length && !D.sv[DR_OHAT].choking && D.sv[DR_OHAT].env > 0.99f;
    run(N, 0);                                              /* step 4 fires HAT at clock 24000 -> starts choke */
    int started_choke = D.sv[DR_OHAT].choking == 1;
    run(1920L, 0);                                          /* ~40 ms after step 4: 0.995^1920 < 1e-4 -> choked to 0 */
    snprintf(d, sizeof d, "ringing=%d started=%d pos=%u len=%u env=%g", ringing, started_choke,
             D.sv[DR_OHAT].pos, K_TEST.v[DR_OHAT].length, D.sv[DR_OHAT].env);
    check("oskit choke: closed hat smoothly chokes ringing open hat", ringing && started_choke &&
          D.sv[DR_OHAT].pos == K_TEST.v[DR_OHAT].length && D.sv[DR_OHAT].env == 0.0f, d);

    /* in-place reload (same &K_TEST address, no intermediate NULL block): generation bump must reset voices */
    D.pat = disco; D.bpm = 120.0f; drums_cmd(&D, 1);
    run(6000L * 3, 0);                                      /* OHAT mid-ring */
    drums_cmd(&D, 0);
    drums_kit_load(&K_TEST, kit_blob, blen);
    drums_set_kit(&D, &K_TEST);                             /* same pointer, bumped kit_gen */
    drums_process(&D, out, N);
    check("oskit in-place reload: kit_gen resets voices with zero stale playback", out[0] == 0.0f &&
          out[N - 1] == 0.0f && D.sv[DR_OHAT].pos == K_TEST.v[DR_OHAT].length, "");

    /* stop: active samples finish, then exact 0.0f silence */
    D.pat = disco; drums_cmd(&D, 1); run(6000L * 3, 0);
    drums_cmd(&D, 0);
    reset_stats(); run(N * 1600L, tail);
    late = 0;
    for (int i = N * 1500; i < N * 1600; i++) if (fabsf(tail[i]) > late) late = fabsf(tail[i]);
    drums_process(&D, out, N);
    snprintf(d, sizeof d, "late %g then %g hits %d", late, out[0], nhits);
    check("oskit stop: rings out then exact silence", nhits == 0 && late == 0.0f && out[0] == 0.0f && !D.run, d);

    /* fallback: NULL restores Synth engine cleanly */
    drums_set_kit(&D, NULL);
    D.pat = rock; D.bpm = 120.0f; D.level = 1.0f; reset_stats(); drums_cmd(&D, 1);
    run(6000L * 8, 0);
    check("oskit fallback: NULL restores built-in Synth", !bad && peak > 0.1f && peak < 1.05f, "");

    /* optional external .oskit file verification & WAV rendering */
    if (kit_path) {
        FILE *f = fopen(kit_path, "rb");
        size_t nread = f ? fread(kit_blob, 1, sizeof kit_blob, f) : 0;
        int extra = f ? fgetc(f) : EOF;
        if (f) fclose(f);
        int ext_ok = nread > 0 && extra == EOF && drums_kit_load(&K_TEST, kit_blob, nread);
        snprintf(d, sizeof d, "%s (%zu bytes)", kit_path, nread);
        check("external oskit loaded", ext_ok, d);
        if (ext_ok) {
            drums_set_kit(&D, &K_TEST);
            int kit_allok = 1;
            printf("External kit '%s' (%u samples):\n", K_TEST.name, K_TEST.total_samples);
            for (int p = 0; p < drums_count(); p++) {
                D.pat = p; D.bpm = 100.0f; D.level = 1.0f; reset_stats(); drums_cmd(&D, 1);
                long len = (long)(48000.0f * 60.0f / (100.0f * (float)drums_per_beat(p))) * drums_steps(p) * 2;
                static float kbuf[48000 * 30];
                run(len, len <= (long)(sizeof kbuf / sizeof kbuf[0]) ? kbuf : 0);
                float rms = sqrtf(sumsq / (float)count);
                printf("  %-12s peak=%.3f  rms=%.3f  bad=%d\n", drums_name(p), peak, rms, bad);
                if (bad || peak > 1.05f || rms < 0.015f) kit_allok = 0;
                if (outdir && len <= (long)(sizeof kbuf / sizeof kbuf[0])) {
                    char path[256], nm[40];
                    int k = 0;
                    for (const char *q = drums_name(p); *q && k < 39; q++) nm[k++] = (*q == ' ' || *q == '/') ? '-' : *q;
                    nm[k] = 0;
                    snprintf(path, sizeof path, "%s/drums-%02d-%s.wav", outdir, p + 1, nm);
                    wav(path, kbuf, len);
                }
            }
            check("external oskit: all patterns finite, peak < 1.05, rms >= 0.015", kit_allok, K_TEST.name);
        }
    }

    printf("%s (%d passed, %d failed)\n", fails ? "FAIL" : "PASS", passes, fails);
    return fails ? 1 : 0;
}
