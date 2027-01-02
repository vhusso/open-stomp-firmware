/* Drum machine (v51): synthesised drums (or an optional loaded .oskit sample kit) playing a pattern,
 * mixed into the outputs.
 *
 * Five voices: kick, snare, closed and open hi-hat (the closed one chokes the open), and rim (also the
 * metronome). With no kit attached (kit == NULL) the built-in synth voices run; with a loaded .oskit
 * attached via drums_set_kit(), mono 48 kHz 16-bit PCM samples play from SDRAM with smooth choking,
 * retrigger de-click, and subtle velocity tone shaping. Patterns are steps (sixteenths, or triplet
 * eighths for 12/8 feels), written as text in drums.c: X accent, x hit, o ghost, . rest.
 *
 * Threads: drums_process runs in the DSP interrupt. The main loop sets `pat`, `bpm`, `level` at any time (read once
 * a step / a block) and starts / stops with drums_cmd (the interrupt acts on it at its next block: a start begins
 * the pattern from its first step at once; a stop lets the voices ring out). */
#pragma once
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define DRUMS_PATTERNS 15            /* (drums.c checks it) */
#define DRUMS_KIT_MAX_SAMPLES 65400u /* fits 32 flash pool sectors / rx_buf (130,944 <= 131,008 B) and .sdram */
#define DRUMS_KIT_HDR_SIZE 64u
#define DRUMS_KIT_NAME_MAX 32u
#define DRUMS_KIT_FILE_MAX (DRUMS_KIT_HDR_SIZE + 5u * 16u + DRUMS_KIT_MAX_SAMPLES * 2u)
enum { DR_KICK, DR_SNARE, DR_HAT, DR_OHAT, DR_RIM, DR_VOICES };

struct drum_voice_sample {
    uint32_t offset;                /* start index in drum_kit.pcm[] */
    uint32_t length;                /* sample count (0: silent) */
    float gain;                     /* linear mix gain (applied before drums.c MIX) */
    uint32_t choke_mask;            /* bitmask of voices choked when this voice triggers */
};

/* Loaded sample kit (.oskit v1). Kept in SDRAM on target; struct drums only holds a pointer.
 * To reload the same struct drum_kit in place, either pause the audio interrupt across drums_kit_load()
 * + drums_set_kit(D, &K), or call drums_set_kit(D, NULL) and wait one audio block before reloading. */
struct drum_kit {
    char name[DRUMS_KIT_NAME_MAX];
    uint32_t total_samples;
    struct drum_voice_sample v[DR_VOICES];
    int16_t pcm[DRUMS_KIT_MAX_SAMPLES];
};

struct drum_sv {
    uint32_t pos;                   /* playback cursor in voice sample (>= length when idle) */
    float gain;                     /* velocity * voice.gain * (1 / 32768) */
    float env;                      /* choke envelope (1.0 normally, decays when choked) */
    float lp;                       /* 1-pole velocity tone filter state */
    float lpa;                      /* 1-pole coefficient (brighter on accents, warmer on ghosts) */
    float prev;                     /* last rendered sample for smooth retrigger de-click */
    float tail;                     /* decaying retrigger continuity tail */
    uint8_t choking;                /* 1 while being choked */
};

struct drums {
    /* set by the main loop */
    volatile int pat;               /* pattern index (drums_count()) */
    volatile float bpm;             /* beats a minute (30..300) */
    volatile float level;           /* linear */
    volatile int cmd;               /* 1 start, 2 stop: taken by the interrupt */
    const struct drum_kit *volatile kit; /* NULL: built-in Synth engine; non-NULL: sample kit */
    volatile uint32_t kit_gen;      /* bumped by drums_set_kit so in-place reloads never ABA-alias */
    /* read by the main loop */
    volatile int run;               /* playing */
    volatile uint32_t now;          /* the step playing now (in the pattern) */
    volatile uint32_t steps;        /* steps begun since the start */
    uint32_t step;                  /* the next step */
    uint32_t clock;                 /* samples since the start (tests: when a hit came) */
    /* the interrupt's own */
    float t;                        /* samples left in this step */
    uint32_t rng;
    float g;                        /* level, ramped per block */
    const struct drum_kit *cur_kit; /* last kit pointer observed by the interrupt */
    uint32_t cur_gen;               /* last kit_gen observed by the interrupt */
    /* synth voices */
    float k_ph, k_penv, k_amp, k_click;
    float s_ph1, s_ph2, s_tamp, s_namp, s_x1, s_y;
    float h_amp, oh_amp, h_x1, h_x2, h_y1, h_y2;
    float r_ph, r_amp;
    /* sample voices */
    struct drum_sv sv[DR_VOICES];
    float active;                   /* the voices' total envelope (0: silent: nothing computed) */
    /* constants (drums_init) */
    float k_pk, k_ak, k_ck, s_tk, s_nk, s_hpa, h_ck, h_ok, r_k;
    float hb0, hb1, hb2, ha1, ha2;  /* the hi-hats' high-pass (a biquad) */
    /* tests: each trigger's voice, step and sample (NULL: none kept) */
    void (*on_hit)(int voice, float vel, uint32_t step);
};

void drums_init(struct drums *D);
/* Validate a .oskit v1 binary blob without modifying any drum_kit. Returns 1 if valid, 0 otherwise. */
int drums_kit_check(const void *blob, size_t len);
/* Parse a .oskit v1 binary blob into K. Returns 1 on success, 0 on invalid/corrupt data. */
int drums_kit_load(struct drum_kit *K, const void *blob, size_t len);
/* Main loop: attach a loaded sample kit, or pass NULL to fall back to the built-in Synth engine. */
void drums_set_kit(struct drums *D, const struct drum_kit *K);
void drums_cmd(struct drums *D, int start);          /* main loop: 1 start (from the first step), 0 stop */
/* Interrupt: n samples of the drums (mono, level applied) into out (written, not added). */
void drums_process(struct drums *D, float *out, int n);
int drums_count(void);
const char *drums_name(int i);
int drums_steps(int i);                             /* steps in pattern i */
int drums_per_beat(int i);                          /* its steps a beat (4: sixteenths, 3: triplet eighths) */
/* build 140 (the looper's sync), main loop, interrupts off: samples from the next one processed until the next bar
 * (4 beats from the start) begins (0: stopped), and a bar's samples at the tempo */
uint32_t drums_to_bar(const struct drums *D);
uint32_t drums_bar_len(const struct drums *D);
/* For tests: pattern i's mark for a voice at a step ('.' none) */
char drums_mark(int i, int voice, int step);

#ifdef __cplusplus
}
#endif
