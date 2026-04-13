#include <limits.h>
#include <stdint.h>
#include <stdio.h>

#include "hardware/clocks.h"
#include "hardware/pio.h"
#include "pico/multicore.h"
#include "pico/stdlib.h"
#include "pico/stdio.h"
#include "pico/stdio_usb.h"
#include "pico/util/queue.h"
#include "tusb.h"

#include "pdm_microphone.pio.h"

namespace {

constexpr uint PDM_DATA_PIN = 2;
constexpr uint PDM_CLOCK_PIN = 3;
constexpr uint STATUS_LED_PIN = PICO_DEFAULT_LED_PIN;
constexpr bool SAMPLE_ON_HIGH_PHASE = false;
constexpr bool DIAGNOSTIC_MODE = false;
constexpr bool PCM_STATS_MODE = false;

constexpr uint32_t AUDIO_SAMPLE_RATE = 44100;
constexpr uint32_t PDM_DECIMATION = 64;
constexpr uint32_t PDM_CLOCK_HZ = AUDIO_SAMPLE_RATE * PDM_DECIMATION;
constexpr uint32_t PIO_CYCLES_PER_PDM_BIT = 8;
constexpr uint32_t CIC_STAGES = 3;
constexpr uint32_t FIR_TAP_COUNT = 21;
constexpr uint32_t FIR_SCALE_BITS = 15;
constexpr uint32_t CIC_OUTPUT_SHIFT = 3;
constexpr uint32_t SAMPLES_PER_PACKET = 512;
constexpr uint32_t PACKET_QUEUE_LENGTH = 256;
constexpr uint32_t STARTUP_DISCARD_SAMPLES = 512;
constexpr uint32_t USB_WAIT_TIMEOUT_MS = 4000;

struct __attribute__((packed)) AudioPacketHeader {
    char magic[4];
    uint16_t sequence;
    uint16_t sample_count;
};

struct PcmPacket {
    uint16_t sequence;
    int16_t samples[SAMPLES_PER_PACKET];
};

constexpr int32_t FIR_COEFFICIENTS[FIR_TAP_COUNT] = {
    79, -15, -218, -100, 625, 661, -1216,
    -2375, 1748, 9998, 14393, 9998, 1748,
    -2375, -1216, 661, 625, -100, -218, -15, 79,
};

PIO g_pio = pio0;
uint g_sm = 0;
queue_t g_packet_queue;

void send_packet(uint16_t sequence, const int16_t* samples, uint16_t sample_count) {
    AudioPacketHeader header{{'A', 'U', 'D', '0'}, sequence, sample_count};
    const uint8_t* header_bytes = reinterpret_cast<const uint8_t*>(&header);
    const uint8_t* sample_bytes = reinterpret_cast<const uint8_t*>(samples);

    uint32_t header_offset = 0;
    uint32_t sample_offset = 0;
    const uint32_t sample_byte_count = sample_count * sizeof(int16_t);

    while (header_offset < sizeof(header) || sample_offset < sample_byte_count) {
        const uint32_t available = tud_cdc_write_available();
        if (available == 0) {
            tud_cdc_write_flush();
            sleep_us(200);
            continue;
        }

        uint32_t remaining = available;
        if (header_offset < sizeof(header)) {
            const uint32_t header_remaining = sizeof(header) - header_offset;
            const uint32_t header_chunk = header_remaining < remaining ? header_remaining : remaining;
            const uint32_t written = tud_cdc_write(header_bytes + header_offset, header_chunk);
            header_offset += written;
            remaining -= written;
        }

        if (remaining > 0 && sample_offset < sample_byte_count) {
            const uint32_t sample_remaining = sample_byte_count - sample_offset;
            const uint32_t sample_chunk = sample_remaining < remaining ? sample_remaining : remaining;
            const uint32_t written = tud_cdc_write(sample_bytes + sample_offset, sample_chunk);
            sample_offset += written;
        }

    }

    tud_cdc_write_flush();
}

void send_diagnostic_line(
    uint32_t pdm_bits,
    uint32_t ones_count,
    uint32_t transition_count,
    uint32_t pcm_samples,
    int64_t abs_sum
) {
    const float ones_ratio = pdm_bits ? (100.0f * static_cast<float>(ones_count) / static_cast<float>(pdm_bits)) : 0.0f;
    const float transition_ratio =
        pdm_bits ? (100.0f * static_cast<float>(transition_count) / static_cast<float>(pdm_bits)) : 0.0f;
    const float avg_abs = pcm_samples ? static_cast<float>(abs_sum) / static_cast<float>(pcm_samples) : 0.0f;
    uint32_t bar_length = static_cast<uint32_t>(avg_abs / 40.0f);
    if (bar_length > 60) {
        bar_length = 60;
    }
    char level_bar[61];
    for (uint32_t i = 0; i < bar_length; ++i) {
        level_bar[i] = '#';
    }
    level_bar[bar_length] = '\0';

    printf(
        "DIAG bits=%lu ones=%lu ones_pct=%.2f transitions=%lu trans_pct=%.2f avg_abs=%.2f level=%s\n",
        static_cast<unsigned long>(pdm_bits),
        static_cast<unsigned long>(ones_count),
        ones_ratio,
        static_cast<unsigned long>(transition_count),
        transition_ratio,
        avg_abs,
        level_bar);
    fflush(stdout);
}

void send_pcm_stats_line(uint32_t sample_count, int32_t min_sample, int32_t max_sample, int64_t abs_sum) {
    const float avg_abs = sample_count ? static_cast<float>(abs_sum) / static_cast<float>(sample_count) : 0.0f;
    uint32_t bar_length = static_cast<uint32_t>(avg_abs / 400.0f);
    if (bar_length > 60) {
        bar_length = 60;
    }
    char level_bar[61];
    for (uint32_t i = 0; i < bar_length; ++i) {
        level_bar[i] = '#';
    }
    level_bar[bar_length] = '\0';

    printf(
        "PCM samples=%lu min=%ld max=%ld avg_abs=%.2f level=%s\n",
        static_cast<unsigned long>(sample_count),
        static_cast<long>(min_sample),
        static_cast<long>(max_sample),
        avg_abs,
        level_bar);
    fflush(stdout);
}

void capture_core_main() {
    uint32_t decimation_counter = 0;
    int64_t integrator[CIC_STAGES] = {0, 0, 0};
    int64_t comb_delay[CIC_STAGES] = {0, 0, 0};
    int32_t fir_history[FIR_TAP_COUNT] = {0};
    uint32_t fir_index = 0;
    int32_t previous_pcm = 0;
    int32_t previous_dc_blocked = 0;
    uint32_t startup_samples_remaining = STARTUP_DISCARD_SAMPLES;
    PcmPacket packet = {};
    uint32_t packet_sample_index = 0;
    uint16_t packet_sequence = 0;

    uint32_t diagnostic_pdm_bits = 0;
    uint32_t diagnostic_ones = 0;
    uint32_t diagnostic_transitions = 0;
    uint32_t diagnostic_pcm_samples = 0;
    int64_t diagnostic_abs_sum = 0;
    int32_t previous_pdm_sample = 0;
    bool have_previous_pdm_sample = false;
    uint32_t pcm_stats_samples = 0;
    int32_t pcm_stats_min = INT32_MAX;
    int32_t pcm_stats_max = INT32_MIN;
    int64_t pcm_stats_abs_sum = 0;

    while (true) {
        uint32_t word = pio_sm_get_blocking(g_pio, g_sm);
        for (uint bit = 0; bit < 32; ++bit) {
            const int32_t pdm_sample = ((word >> bit) & 0x1) ? 1 : -1;
            if constexpr (DIAGNOSTIC_MODE) {
                ++diagnostic_pdm_bits;
                if (pdm_sample > 0) {
                    ++diagnostic_ones;
                }
                if (have_previous_pdm_sample && pdm_sample != previous_pdm_sample) {
                    ++diagnostic_transitions;
                }
                previous_pdm_sample = pdm_sample;
                have_previous_pdm_sample = true;
            }

            integrator[0] += pdm_sample;
            integrator[1] += integrator[0];
            integrator[2] += integrator[1];
            ++decimation_counter;

            if (decimation_counter == PDM_DECIMATION) {
                int64_t comb_value = integrator[CIC_STAGES - 1];
                for (uint stage = 0; stage < CIC_STAGES; ++stage) {
                    const int64_t delayed = comb_delay[stage];
                    comb_delay[stage] = comb_value;
                    comb_value -= delayed;
                }

                fir_history[fir_index] = static_cast<int32_t>(comb_value);
                int64_t fir_accumulator = 0;
                uint32_t history_index = fir_index;
                for (uint tap = 0; tap < FIR_TAP_COUNT; ++tap) {
                    fir_accumulator += static_cast<int64_t>(FIR_COEFFICIENTS[tap]) *
                                       static_cast<int64_t>(fir_history[history_index]);
                    history_index = (history_index == 0) ? (FIR_TAP_COUNT - 1) : (history_index - 1);
                }
                fir_index = (fir_index + 1) % FIR_TAP_COUNT;

                int32_t pcm = static_cast<int32_t>(fir_accumulator >> (FIR_SCALE_BITS + CIC_OUTPUT_SHIFT));
                int32_t dc_blocked = pcm - previous_pcm + ((previous_dc_blocked * 255) / 256);
                previous_pcm = pcm;
                previous_dc_blocked = dc_blocked;
                if constexpr (DIAGNOSTIC_MODE) {
                    ++diagnostic_pcm_samples;
                    diagnostic_abs_sum += dc_blocked >= 0 ? dc_blocked : -static_cast<int64_t>(dc_blocked);
                }
                if constexpr (PCM_STATS_MODE) {
                    ++pcm_stats_samples;
                    if (dc_blocked < pcm_stats_min) {
                        pcm_stats_min = dc_blocked;
                    }
                    if (dc_blocked > pcm_stats_max) {
                        pcm_stats_max = dc_blocked;
                    }
                    pcm_stats_abs_sum += dc_blocked >= 0 ? dc_blocked : -static_cast<int64_t>(dc_blocked);
                }

                if (startup_samples_remaining > 0) {
                    --startup_samples_remaining;
                    decimation_counter = 0;
                    continue;
                }

                if constexpr (DIAGNOSTIC_MODE) {
                    if (diagnostic_pcm_samples >= AUDIO_SAMPLE_RATE / 4) {
                        send_diagnostic_line(
                            diagnostic_pdm_bits,
                            diagnostic_ones,
                            diagnostic_transitions,
                            diagnostic_pcm_samples,
                            diagnostic_abs_sum);
                        diagnostic_pdm_bits = 0;
                        diagnostic_ones = 0;
                        diagnostic_transitions = 0;
                        diagnostic_pcm_samples = 0;
                        diagnostic_abs_sum = 0;
                    }

                    decimation_counter = 0;
                    continue;
                }

                if constexpr (PCM_STATS_MODE) {
                    if (pcm_stats_samples >= AUDIO_SAMPLE_RATE / 4) {
                        send_pcm_stats_line(pcm_stats_samples, pcm_stats_min, pcm_stats_max, pcm_stats_abs_sum);
                        pcm_stats_samples = 0;
                        pcm_stats_min = INT32_MAX;
                        pcm_stats_max = INT32_MIN;
                        pcm_stats_abs_sum = 0;
                    }

                    decimation_counter = 0;
                    continue;
                }

                if (dc_blocked > INT16_MAX) {
                    dc_blocked = INT16_MAX;
                } else if (dc_blocked < INT16_MIN) {
                    dc_blocked = INT16_MIN;
                }

                packet.samples[packet_sample_index++] = static_cast<int16_t>(dc_blocked);
                if (packet_sample_index == SAMPLES_PER_PACKET) {
                    packet.sequence = packet_sequence++;
                    queue_try_add(&g_packet_queue, &packet);
                    packet_sample_index = 0;
                }
                decimation_counter = 0;
            }
        }
    }
}

}  // namespace

int main() {
    stdio_init_all();
    stdio_set_translate_crlf(&stdio_usb, false);

    if (STATUS_LED_PIN != static_cast<uint>(-1)) {
        gpio_init(STATUS_LED_PIN);
        gpio_set_dir(STATUS_LED_PIN, GPIO_OUT);
        gpio_put(STATUS_LED_PIN, 0);
    }

    absolute_time_t usb_deadline = make_timeout_time_ms(USB_WAIT_TIMEOUT_MS);
    while (!stdio_usb_connected() && absolute_time_diff_us(get_absolute_time(), usb_deadline) > 0) {
        sleep_ms(10);
    }

    printf("# MicChiara PDM streamer\n");
    printf("# sample_rate=%lu\n", static_cast<unsigned long>(AUDIO_SAMPLE_RATE));
    printf("# pdm_clock_hz=%lu\n", static_cast<unsigned long>(PDM_CLOCK_HZ));
    fflush(stdout);

    PIO pio = pio0;
    const uint sm = 0;
    const pio_program_t* selected_program =
        SAMPLE_ON_HIGH_PHASE ? &pdm_microphone_high_program : &pdm_microphone_low_program;
    const uint program_offset = pio_add_program(pio, selected_program);
    const float pio_clock_divider =
        static_cast<float>(clock_get_hz(clk_sys)) /
        (static_cast<float>(PDM_CLOCK_HZ) * static_cast<float>(PIO_CYCLES_PER_PDM_BIT));

    pdm_microphone_program_init(
        g_pio,
        g_sm,
        program_offset,
        PDM_DATA_PIN,
        PDM_CLOCK_PIN,
        pio_clock_divider,
        SAMPLE_ON_HIGH_PHASE);
    pio_sm_set_enabled(g_pio, g_sm, true);
    queue_init(&g_packet_queue, sizeof(PcmPacket), PACKET_QUEUE_LENGTH);
    multicore_launch_core1(capture_core_main);

    PcmPacket packet = {};
    while (true) {
        if (!queue_try_remove(&g_packet_queue, &packet)) {
            sleep_us(500);
            continue;
        }

        send_packet(packet.sequence, packet.samples, SAMPLES_PER_PACKET);

        if (STATUS_LED_PIN != static_cast<uint>(-1)) {
            gpio_xor_mask(1u << STATUS_LED_PIN);
        }
    }
}
