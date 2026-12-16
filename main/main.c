#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdatomic.h>
#include <errno.h>
#include <fcntl.h>
#include <unistd.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/stream_buffer.h"
#include "driver/i2s_std.h"
#include "driver/gpio.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "esp_event.h"
#include "esp_netif.h"
#include "nvs_flash.h"
#include "lwip/sockets.h"
#include "led_strip.h"

#include "esp_wn_iface.h"
#include "esp_wn_models.h"
#include "esp_afe_sr_iface.h"
#include "esp_afe_sr_models.h"
#include "esp_afe_config.h"
#include "model_path.h"
#include "secrets.h"

static const char *TAG = "WAKE_LED";

// --- Network Settings (change these) ---
#define PI_IP                "192.168.0.142"
#define PI_PORT              65515
#define DEVICE_ID            "mic1"   // unique per board

#define AUDIO_BUF_BYTES      (32 * 1024)  // about 1s of 16kHz 16-bit audio
#define VOL_HISTORY          64           // recent frames of volume

// --- Onboard NeoPixel Pin (GPIO 48 on most S3-DevKitC boards; try 38 if it doesn't light) ---
#define NEOPIXEL_GPIO        GPIO_NUM_48

// --- Listening Timeout Settings ---
#define SILENCE_TIMEOUT_MS   1500   // Turn off 1.5s after speaker finishes
#define NO_SPEECH_TIMEOUT_MS 3000   // Turn off if nobody speaks 3s after wake word
#define MAX_LISTEN_MS        10000  // Hard limit: 10 seconds max

// --- I2S Microphone Pins ---
#define I2S_SCK_PIN          GPIO_NUM_4
#define I2S_WS_PIN           GPIO_NUM_5
#define I2S_SD_PIN           GPIO_NUM_6

static i2s_chan_handle_t rx_handle = NULL;
static const esp_afe_sr_iface_t *afe_handle = NULL;
static led_strip_handle_t led_strip = NULL;

// --- Shared between detect task and network task ---
static StreamBufferHandle_t audio_buf = NULL;
static TaskHandle_t net_task_handle = NULL;
static atomic_bool capturing;   // detect task is still adding audio
static atomic_bool net_busy;    // network task is handling a session
static atomic_bool net_done;    // Pi hung up, or the connection ended
static float wake_volume = 0;

// --- NeoPixel Initialization & Helper ---
static void init_neopixel(void) {
    led_strip_config_t strip_config = {
        .strip_gpio_num = NEOPIXEL_GPIO,
        .max_leds = 1,
        .led_model = LED_MODEL_WS2812,
        .color_component_format = LED_STRIP_COLOR_COMPONENT_FMT_GRB,
        .flags = { .invert_out = false },
    };

    led_strip_rmt_config_t rmt_config = {
        .clk_src = RMT_CLK_SRC_DEFAULT,
        .resolution_hz = 10 * 1000 * 1000, // 10 MHz
        .flags = { .with_dma = false },
    };

    ESP_ERROR_CHECK(led_strip_new_rmt_device(&strip_config, &rmt_config, &led_strip));
    led_strip_clear(led_strip); // Ensure LED is OFF at boot
}

static void set_led_listening(bool listening) {
    if (listening) {
        // Set GREEN (moderate brightness so it isn't blinding)
        led_strip_set_pixel(led_strip, 0, 0, 50, 0);
        led_strip_refresh(led_strip);
    } else {
        // Turn OFF
        led_strip_clear(led_strip);
    }
}

// --- Wi-Fi ---
static void wifi_event_handler(void *arg, esp_event_base_t base, int32_t id, void *data) {
    if (id == WIFI_EVENT_STA_START || id == WIFI_EVENT_STA_DISCONNECTED) {
        esp_wifi_connect();
    }
}

static void init_wifi(void) {
    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        err = nvs_flash_init();
    }
    ESP_ERROR_CHECK(err);
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    esp_netif_t *netif = esp_netif_create_default_wifi_sta();
    ESP_ERROR_CHECK(esp_netif_set_hostname(netif, "esp32-" DEVICE_ID));

    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&cfg));
    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, wifi_event_handler, NULL));

    wifi_config_t wifi_config = { .sta = { .ssid = WIFI_SSID, .password = WIFI_PASS } };
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &wifi_config));
    ESP_ERROR_CHECK(esp_wifi_start());
    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_NONE)); // lower latency
}

// --- TCP Helpers ---
static int connect_to_pi(void) {
    int sock = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (sock < 0) return -1;

    struct sockaddr_in addr = { .sin_family = AF_INET, .sin_port = htons(PI_PORT) };
    inet_pton(AF_INET, PI_IP, &addr.sin_addr);

    // Non-blocking connect so an offline Pi only costs 1 second
    int flags = fcntl(sock, F_GETFL, 0);
    fcntl(sock, F_SETFL, flags | O_NONBLOCK);
    if (connect(sock, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
        fd_set wfds;
        FD_ZERO(&wfds);
        FD_SET(sock, &wfds);
        struct timeval tv = { .tv_sec = 1 };
        int so_err = 0;
        socklen_t len = sizeof(so_err);
        if (errno != EINPROGRESS ||
            select(sock + 1, NULL, &wfds, NULL, &tv) <= 0 ||
            getsockopt(sock, SOL_SOCKET, SO_ERROR, &so_err, &len) != 0 ||
            so_err != 0) {
            close(sock);
            return -1;
        }
    }
    fcntl(sock, F_SETFL, flags);

    struct timeval send_timeout = { .tv_sec = 1 };
    setsockopt(sock, SOL_SOCKET, SO_SNDTIMEO, &send_timeout, sizeof(send_timeout));
    return sock;
}

static bool send_all(int sock, const void *data, size_t len) {
    const uint8_t *p = data;
    while (len > 0) {
        int n = send(sock, p, len, 0);
        if (n <= 0) return false;
        p += n;
        len -= n;
    }
    return true;
}

static bool pi_closed(int sock) {
    char c;
    int n = recv(sock, &c, 1, MSG_DONTWAIT);
    return n == 0 || (n < 0 && errno != EAGAIN && errno != EWOULDBLOCK);
}

// --- Network Task ---
static void net_task(void *arg) {
    static uint8_t chunk[1024];

    while (1) {
        ulTaskNotifyTake(pdTRUE, portMAX_DELAY); // wait for a wake word

        int sock = connect_to_pi();
        if (sock >= 0) {
            char header[80];
            int len = snprintf(header, sizeof(header), "{\"id\":\"%s\",\"volume\":%.1f}\n",
                               DEVICE_ID, wake_volume);
            bool ok = send_all(sock, header, len);

            while (ok && !pi_closed(sock)) {
                size_t n = xStreamBufferReceive(audio_buf, chunk, sizeof(chunk), pdMS_TO_TICKS(20));
                if (n > 0) {
                    ok = send_all(sock, chunk, n);
                } else if (!capturing && xStreamBufferIsEmpty(audio_buf)) {
                    break; // everything has been sent
                }
            }
            close(sock);
        } else {
            ESP_LOGW(TAG, "Could not connect to Pi");
        }

        net_done = true;
        net_busy = false;
    }
}

// --- I2S Microphone Initialization ---
static void init_i2s_mic(void) {
    i2s_chan_config_t chan_cfg = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_0, I2S_ROLE_MASTER);
    ESP_ERROR_CHECK(i2s_new_channel(&chan_cfg, NULL, &rx_handle));

    i2s_std_config_t std_cfg = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(16000),
        .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_32BIT, I2S_SLOT_MODE_MONO),
        .gpio_cfg = {
            .mclk = I2S_GPIO_UNUSED,
            .bclk = I2S_SCK_PIN,
            .ws = I2S_WS_PIN,
            .dout = I2S_GPIO_UNUSED,
            .din = I2S_SD_PIN,
        },
    };
    std_cfg.slot_cfg.slot_mask = I2S_STD_SLOT_LEFT;

    ESP_ERROR_CHECK(i2s_channel_init_std_mode(rx_handle, &std_cfg));
    ESP_ERROR_CHECK(i2s_channel_enable(rx_handle));
}

// --- Audio Feed Task ---
static void feed_task(void *arg) {
    esp_afe_sr_data_t *afe_data = (esp_afe_sr_data_t *)arg;
    int chunksize = afe_handle->get_feed_chunksize(afe_data);

    int32_t *raw_buff = malloc(chunksize * sizeof(int32_t));
    int16_t *afe_buff = malloc(chunksize * sizeof(int16_t));
    size_t bytes_read = 0;

    while (1) {
        if (i2s_channel_read(rx_handle, raw_buff, chunksize * sizeof(int32_t), &bytes_read, portMAX_DELAY) == ESP_OK) {
            for (int i = 0; i < chunksize; i++) {
                afe_buff[i] = (int16_t)(raw_buff[i] >> 14);
            }
            afe_handle->feed(afe_data, afe_buff);
        }
    }
}

// --- Wake Word + VAD State Task ---
static void detect_and_listen_task(void *arg) {
    esp_afe_sr_data_t *afe_data = (esp_afe_sr_data_t *)arg;

    bool is_listening = false;
    bool speech_started = false;
    int64_t listen_start_ms = 0;
    int64_t last_speech_ms = 0;

    float vol_history[VOL_HISTORY] = {0};
    uint32_t frame_count = 0;

    while (1) {
        afe_fetch_result_t *res = afe_handle->fetch(afe_data);
        if (!res || res->ret_value == ESP_FAIL) continue;

        int64_t now_ms = esp_timer_get_time() / 1000;
        vol_history[frame_count++ % VOL_HISTORY] = res->data_volume;

        // 1. Trigger listening state on wake word
        if (!is_listening && !net_busy && res->wakeup_state == WAKENET_DETECTED) {
            // Average the volume over the frames covering the wake word
            int frames = res->wake_word_length / (int)(res->data_size / sizeof(int16_t));
            if (frames > VOL_HISTORY) frames = VOL_HISTORY;
            if (frames > (int)frame_count) frames = frame_count;
            if (frames < 1) frames = 1;

            float sum = 0;
            for (int i = 1; i <= frames; i++) {
                sum += vol_history[(frame_count - i) % VOL_HISTORY];
            }
            wake_volume = sum / frames;

            ESP_LOGI(TAG, ">>> WAKE WORD DETECTED! volume %.1f dB, LED -> GREEN <<<", wake_volume);
            is_listening = true;
            speech_started = false;
            listen_start_ms = now_ms;
            last_speech_ms = now_ms;
            set_led_listening(true);

            xStreamBufferReset(audio_buf);
            capturing = true;
            net_done = false;
            net_busy = true;
            xTaskNotifyGive(net_task_handle);
        }

        // 2. Stream audio and monitor speech activity while listening
        if (is_listening) {
            // Drop whole frames if the buffer is full, never partial ones
            if (xStreamBufferSpacesAvailable(audio_buf) >= (size_t)res->data_size) {
                xStreamBufferSend(audio_buf, res->data, res->data_size, 0);
            }

            if (res->vad_state == VAD_SPEECH) {
                speech_started = true;
                last_speech_ms = now_ms;
            }

            int64_t total_elapsed = now_ms - listen_start_ms;
            int64_t silence_elapsed = now_ms - last_speech_ms;
            int64_t active_timeout = speech_started ? SILENCE_TIMEOUT_MS : NO_SPEECH_TIMEOUT_MS;

            if (net_done || silence_elapsed >= active_timeout || total_elapsed >= MAX_LISTEN_MS) {
                ESP_LOGI(TAG, "Listening finished (%lld ms, reason: %s). LED -> OFF",
                         total_elapsed,
                         net_done ? "connection closed" :
                         (total_elapsed >= MAX_LISTEN_MS) ? "max time" : "silence");
                is_listening = false;
                capturing = false;
                set_led_listening(false);
            }
        }
    }
}

void app_main(void) {
    init_neopixel();
    init_wifi();
    init_i2s_mic();

    srmodel_list_t *models = esp_srmodel_init("model");
    if (models == NULL) {
        ESP_LOGE(TAG, "Failed to load models!");
        return;
    }

    char *wn_name = esp_srmodel_filter(models, ESP_WN_PREFIX, NULL);
    ESP_LOGI(TAG, "Loaded WakeNet model: %s", wn_name);

    afe_config_t *afe_config = afe_config_init("M", models, AFE_TYPE_SR, AFE_MODE_HIGH_PERF);
    afe_config->vad_init = true;
    afe_config->vad_mode = VAD_MODE_3;
    afe_handle = esp_afe_handle_from_config(afe_config);
    esp_afe_sr_data_t *afe_data = afe_handle->create_from_config(afe_config);
    afe_config_free(afe_config);

    audio_buf = xStreamBufferCreate(AUDIO_BUF_BYTES, 1);
    assert(audio_buf != NULL);

    xTaskCreatePinnedToCore(net_task, "net_task", 4 * 1024, NULL, 4, &net_task_handle, 0);
    xTaskCreatePinnedToCore(feed_task, "feed_task", 8 * 1024, afe_data, 5, NULL, 0);
    xTaskCreatePinnedToCore(detect_and_listen_task, "detect_listen", 4 * 1024, afe_data, 5, NULL, 1);
}