#include "wasapi.h"
#define MA_ENABLE_ONLY_SPECIFIC_BACKENDS
#define MA_ENABLE_WASAPI
#define MA_NO_DECODING
#define MA_NO_ENCODING
#define MA_NO_RESOURCE_MANAGER
#define MA_NO_NODE_GRAPH
#define MA_NO_ENGINE
#define MA_NO_GENERATION
#define MINIAUDIO_IMPLEMENTATION
#include "miniaudio.h"

#include <algorithm>
#include <atomic>
#include <stdexcept>

namespace {
void check(ma_result result, const char* action) {
    if (result != MA_SUCCESS)
        throw std::runtime_error(std::string("WASAPI ") + action + ": " + ma_result_description(result));
}
// Keep the native WASAPI context alive until its device has released all endpoints.
struct Context {
    ma_context context{};
    Context() {
        ma_backend backend = ma_backend_wasapi;
        check(ma_context_init(&backend, 1, nullptr, &context), "initialize");
    }
    ~Context() { ma_context_uninit(&context); }
    struct Endpoint { std::string name; ma_device_id id; bool preferred; };
    std::vector<Endpoint> endpoints() {
        ma_device_info* infos = nullptr;
        ma_uint32 count = 0;
        check(ma_context_get_devices(&context, &infos, &count, nullptr, nullptr), "enumerate outputs");
        std::vector<Endpoint> out;
        for (ma_uint32 i = 0; i < count; ++i) {
            std::string base = std::string("WASAPI: ") + infos[i].name;
            std::string name = base;
            for (unsigned n = 2; std::any_of(out.begin(), out.end(), [&](const auto& e){ return e.name == name; }); ++n)
                name = base + " (" + std::to_string(n) + ")";
            out.push_back({name, infos[i].id, bool(infos[i].isDefault)});
        }
        std::stable_partition(out.begin(), out.end(), [](const auto& e){ return e.preferred; });
        return out;
    }
};
}

struct WasapiOutput::Impl {
    Context ctx;
    ma_device device{};
    bool opened = false;
    std::atomic<bool> monitoring{false};
    void* owner;
    Render render;
    Lost lost;
    ~Impl() {
        monitoring.store(false);
        if (opened) ma_device_uninit(&device);
    }
};
std::vector<std::string> WasapiOutput::devices() {
    std::vector<std::string> names;
    try {
        Context ctx;
        for (auto& e : ctx.endpoints()) names.push_back(e.name);
    } catch (const std::runtime_error&) { /* Server editions may have no audio service. */ }
    return names;
}
WasapiOutput::WasapiOutput(const std::string& name, int rate, int frames, void* owner, Render render, Lost lost)
    : impl(std::make_unique<Impl>()) {
    auto endpoints = impl->ctx.endpoints();
    auto it = std::find_if(endpoints.begin(), endpoints.end(), [&](const auto& e){ return e.name == name; });
    if (it == endpoints.end()) throw std::runtime_error("WASAPI output disconnected: " + name);
    auto config = ma_device_config_init(ma_device_type_playback);
    config.playback.pDeviceID = &it->id;
    config.playback.format = ma_format_f32;
    config.playback.channels = 2;
    config.sampleRate = rate;
    config.periodSizeInFrames = frames;
    config.pUserData = impl.get();
    impl->owner = owner;
    impl->render = render;
    impl->lost = lost;
    config.dataCallback = [](ma_device* device, void* output, const void*, ma_uint32 count) {
        auto* self = static_cast<Impl*>(device->pUserData);
        self->render(self->owner, static_cast<float*>(output), count);
    };
    config.notificationCallback = [](const ma_device_notification* n) {
        auto* self = static_cast<Impl*>(n->pDevice->pUserData);
        if (n->type == ma_device_notification_type_stopped && self->monitoring.load())
            self->lost(self->owner);
    };
    check(ma_device_init(&impl->ctx.context, &config, &impl->device), "open output");
    impl->opened = true;
}
WasapiOutput::~WasapiOutput() = default;
int WasapiOutput::rate() const { return impl->device.sampleRate; }
int WasapiOutput::frames() const { return impl->device.playback.intermediaryBufferCap; }
void WasapiOutput::start() {
    impl->monitoring.store(true);
    check(ma_device_start(&impl->device), "start output");
}
void WasapiOutput::stop() {
    impl->monitoring.store(false);
    check(ma_device_stop(&impl->device), "stop output");
}
