/* Desktop-only comparison adapter for the upstream ViBe grayscale model. */
#include "vibe/vibe-background-sequential.h"

#ifdef _WIN32
#define EXPORT __declspec(dllexport)
#else
#define EXPORT
#endif

enum { W = 160, H = 120, PIXELS = W * H };

typedef struct {
    vibeModel_Sequential_t *model;
    uint8_t previous[PIXELS], foreground[PIXELS], core[PIXELS];
    int queue[PIXELS];
    uint32_t threshold, update_factor;
} gate_t;

typedef struct {
    int foreground_pixels, largest_core, global_shift;
} measurement_t;

static void prime(gate_t *gate, const uint8_t *gray) {
    if (gate->model) libvibeModel_Sequential_Free(gate->model);
    gate->model = libvibeModel_Sequential_New();
    libvibeModel_Sequential_AllocInit_8u_C1R(gate->model, gray, W, H);
    libvibeModel_Sequential_SetMatchingThreshold(gate->model, gate->threshold);
    libvibeModel_Sequential_SetUpdateFactor(gate->model, gate->update_factor);
}

EXPORT gate_t *nvr_vibe_open(uint32_t threshold, uint32_t update_factor, unsigned seed) {
    gate_t *gate = calloc(1, sizeof(*gate));
    if (gate) {
        gate->threshold = threshold;
        gate->update_factor = update_factor;
        srand(seed);
    }
    return gate;
}

/* A single camera's exposure or color gains can change across several
   disjoint regions on the same sample. Discard shifts shared by those
   regions and the unchanged clock plate while testing other pixels. */
static int suppress_light_step(gate_t *gate, const uint8_t *gray) {
    int hist[4][511] = {{0}}, changed[4] = {0};
    for (int y = 0; y < H; y += 4) {
        for (int x = 0; x < W; x += 4) {
            int q = 2 * (y >= H / 2) + (x >= W / 2);
            int d = (int)gray[y*W+x] - gate->previous[y*W+x];
            hist[q][255+d]++;
            if (abs(d) >= 10) changed[q]++;
        }
    }
    int broad = 0;
    for (int q = 0; q < 4; q++)
        if (changed[q] >= W*H/16/4/4) broad++;
    if (broad < 3) return 0;
    uint8_t common[511] = {0};
    for (int bin = 0; bin < 511; bin++) {
        int regions = 0;
        for (int q = 0; q < 4; q++) {
            int support = 0;
            for (int j = bin - 4; j <= bin + 4; j++)
                if (j >= 0 && j < 511) support += hist[q][j];
            if (support >= 16) regions++;
        }
        common[bin] = regions >= 3 || abs(bin-255) < 10;
    }
    for (int i = 0; i < PIXELS; i++)
        if (common[255+(int)gray[i]-gate->previous[i]]) gate->foreground[i] = 0;
    return 1;
}

/* Erode thin glyph strokes before measuring the largest 4-connected core. */
static int largest_core(gate_t *gate) {
    uint8_t *fg = gate->foreground, *core = gate->core;
    for (int y = 1; y < H-1; y++) {
        for (int x = 1; x < W-1; x++) {
            int i = y*W+x;
            core[i] = fg[i] && fg[i-1] && fg[i+1] &&
                      fg[i-W-1] && fg[i-W] && fg[i-W+1] &&
                      fg[i+W-1] && fg[i+W] && fg[i+W+1];
        }
    }
    const int offsets[] = {-W, W, -1, 1};
    int largest = 0;
    for (int i = W+1; i < PIXELS-W-1; i++) {
        if (!core[i]) continue;
        int size = 1;
        gate->queue[0] = i;
        core[i] = 0;
        for (int k = 0; k < size; k++) {
            for (int j = 0; j < 4; j++) {
                int n = gate->queue[k] + offsets[j];
                if (core[n]) {
                    core[n] = 0;
                    gate->queue[size++] = n;
                }
            }
        }
        if (size > largest) largest = size;
    }
    return largest;
}

EXPORT void nvr_vibe_sample(gate_t *gate, const uint8_t *gray, measurement_t *result) {
    *result = (measurement_t){0};
    if (gate->model) {
        libvibeModel_Sequential_Segmentation_8u_C1R(gate->model, gray, gate->foreground);
        for (int i = 0; i < PIXELS; i++)
            result->foreground_pixels += gate->foreground[i] != 0;
        result->global_shift = suppress_light_step(gate, gray);
        result->largest_core = largest_core(gate);
        if (result->global_shift)
            prime(gate, gray);
        else
            libvibeModel_Sequential_Update_8u_C1R(gate->model, gray, gate->foreground);
    } else {
        prime(gate, gray);
    }
    memcpy(gate->previous, gray, PIXELS);
}

EXPORT void nvr_vibe_close(gate_t *gate) {
    if (gate->model) libvibeModel_Sequential_Free(gate->model);
    free(gate);
}
