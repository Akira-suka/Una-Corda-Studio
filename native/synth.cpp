#include "synth.h"
#include "vst3_host.h"
#ifndef NOMINMAX
#define NOMINMAX
#endif
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <cmath>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <stdexcept>
#include <string>
#include <vector>

#define TSF_IMPLEMENTATION
#include "tsf.h"

namespace {
// Only the VST 2.4 instrument calls used by the installed Synchron Pianos
// plug-in. The existing CordaFlow capture tool uses the same binary interface.
struct Effect;
using Word = intptr_t;
using Dispatch = Word (*)(Effect*, int32_t, int32_t, Word, void*, float);
using Process = void (*)(Effect*, float**, float**, int32_t);
struct Effect {
    int32_t magic;
    Dispatch dispatch;
    void *process, *set, *get;
    int32_t programs, params, inputs, outputs, flags;
    void *reserved1, *reserved2;
    int32_t delay, quality1, quality2;
    float ratio;
    void *object, *user;
    int32_t id, version;
    Process replacing;
};
struct MidiEvent {
    int32_t type = 1, size = 32, delta = 0, flags = 0, length = 0, offset = 0;
    unsigned char data[4]{}, detune = 0, offVelocity = 0, reserved[2]{};
};
constexpr int batchSize = 1024;
struct EventList {
    int32_t count = 0;
    Word reserved = 0;
    MidiEvent* item[batchSize]{};
};
static_assert(sizeof(void*) == 8 && offsetof(Effect, replacing) == 120);
static_assert(sizeof(MidiEvent) == 32 && offsetof(EventList, item) == 16);
struct EditorRect { int16_t top, left, bottom, right; };
using Clock = std::chrono::steady_clock;
thread_local std::string lastError;
thread_local SynthLoadError loadError = LoadOk;
constexpr auto editorClass = L"PianoHost_VslEditor_1";
constexpr UINT resizeEditor = WM_APP + 41;
constexpr DWORD windowStyle = WS_OVERLAPPED | WS_CAPTION | WS_SYSMENU | WS_MINIMIZEBOX | WS_CLIPCHILDREN;

void resizeClient(HWND window, int width, int height) {
    if (width < 32 || height < 32 || width > 8192 || height > 8192) return;
    RECT bounds{0, 0, width, height};
    AdjustWindowRectEx(&bounds, windowStyle, FALSE, 0);
    SetWindowPos(window, nullptr, 0, 0, bounds.right - bounds.left, bounds.bottom - bounds.top,
                 SWP_NOACTIVATE | SWP_NOMOVE | SWP_NOZORDER);
}

LRESULT CALLBACK editorProc(HWND window, UINT message, WPARAM wp, LPARAM lp) {
    if (message == WM_CLOSE) {
        ShowWindow(window, SW_HIDE);
        return 0;
    }
    if (message == resizeEditor) {
        resizeClient(window, static_cast<int>(wp), static_cast<int>(lp));
        return 0;
    }
    return DefWindowProcW(window, message, wp, lp);
}

HWND makeEditor() {
    WNDCLASSW wc{};
    wc.lpfnWndProc = editorProc;
    wc.hInstance = GetModuleHandleW(nullptr);
    wc.hCursor = LoadCursorW(nullptr, MAKEINTRESOURCEW(32512));
    wc.lpszClassName = editorClass;
    if (!RegisterClassW(&wc) && GetLastError() != ERROR_CLASS_ALREADY_EXISTS)
        throw std::runtime_error("Cannot register VSL editor window");
    HWND window = CreateWindowExW(0, editorClass, L"Vienna Synchron Pianos",
                                  windowStyle, CW_USEDEFAULT, CW_USEDEFAULT, 1040, 780,
                                  nullptr, nullptr, wc.hInstance, nullptr);
    if (!window) throw std::runtime_error("Cannot create VSL editor window");
    return window;
}

std::vector<char> readPreset(const wchar_t* path) {
    if (!path || !*path) throw std::runtime_error("Select a Synchron Pianos preset");
    std::ifstream f(std::filesystem::path(path), std::ios::binary | std::ios::ate);
    const auto size = static_cast<std::streamoff>(f.tellg());
    if (size < 8 || size > 64 * 1024 * 1024)
        throw std::runtime_error("Cannot read this Synchron Pianos preset");
    std::vector<char> data(static_cast<size_t>(size));
    f.seekg(0);
    if (!f.read(data.data(), size)) throw std::runtime_error("Incomplete preset file");
    return data;
}

void saveNewFile(const wchar_t* path, const void* data, DWORD size) {
    if (!path || !*path) throw std::runtime_error("Missing snapshot path");
    // CREATE_NEW reserves a unique sibling; rename makes the complete state
    // visible without ever replacing an older user's preset or snapshot.
    static std::atomic<unsigned> sequence{0};
    std::wstring tmp;
    HANDLE file;
    do {
        tmp = std::wstring(path) + L".tmp-" + std::to_wstring(GetCurrentProcessId())
            + L"-" + std::to_wstring(sequence++);
        file = CreateFileW(tmp.c_str(), GENERIC_WRITE, 0, nullptr, CREATE_NEW,
                           FILE_ATTRIBUTE_NORMAL, nullptr);
    } while (file == INVALID_HANDLE_VALUE && GetLastError() == ERROR_FILE_EXISTS);
    if (file == INVALID_HANDLE_VALUE) throw std::runtime_error("Cannot create snapshot file");
    DWORD written{};
    bool ok = WriteFile(file, data, size, &written, nullptr) && written == size && FlushFileBuffers(file);
    ok = CloseHandle(file) && ok;
    if (ok && MoveFileExW(tmp.c_str(), path, MOVEFILE_WRITE_THROUGH)) return;
    DeleteFileW(tmp.c_str());
    throw std::runtime_error("Cannot publish snapshot. Choose an unused, writable file name");
}
}

struct Synth::Impl {
    int rate, block;
    HMODULE library = nullptr;
    HWND window = nullptr;
    Effect* fx = nullptr;
    std::unique_ptr<Vst3Host> vst3;
    std::unique_ptr<tsf, decltype(&tsf_close)> sf{nullptr, tsf_close};
    std::vector<float> sfBuffer;
    int outputs() const { return vst3 || sf ? 2 : fx->outputs; }

    void loadSoundFont(const wchar_t* path) {
        std::ifstream file(std::filesystem::path(path), std::ios::binary);
        if (!file) throw std::runtime_error("Cannot open SoundFont");
        tsf_stream stream{
            &file,
            [](void* src, void* dst, unsigned size) {
                auto& in = *static_cast<std::ifstream*>(src);
                in.read(static_cast<char*>(dst), size);
                if (in.gcount() != size) throw std::runtime_error("Incomplete SoundFont");
                return static_cast<int>(size);
            },
            [](void* src, unsigned size) {
                return static_cast<int>(bool(static_cast<std::ifstream*>(src)->seekg(size, std::ios::cur)));
            }
        };
        sf.reset(tsf_load(&stream));
        if (!sf || tsf_get_presetcount(sf.get()) < 1) throw std::runtime_error("Invalid or empty SF2 SoundFont");
        tsf_set_output(sf.get(), TSF_STEREO_UNWEAVED, rate, 0);
        if (!tsf_set_max_voices(sf.get(), 256)) throw std::bad_alloc();
        int piano = std::max(0, tsf_get_presetindex(sf.get(), 0, 0));
        for (int ch = 0; ch < 16; ++ch)
            if (!tsf_channel_set_presetindex(sf.get(), ch, piano)) throw std::bad_alloc();
        sfBuffer.resize(2 * block);
    }

    void processSoundFont(float** out, int frames, const MidiPacket* events, int count) {
        int pos = 0;
        for (int i = 0; i <= count; ++i) {
            int end = i == count ? frames : events[i].offset;
            if (end > pos) {
                int n = end - pos;
                tsf_render_float(sf.get(), sfBuffer.data(), n);
                std::copy_n(sfBuffer.data(), n, out[0] + pos);
                std::copy_n(sfBuffer.data() + n, n, out[1] + pos);
                pos = end;
            }
            if (i == count) break;
            const auto& e = events[i];
            int ch = e.status & 15;
            switch (e.status & 0xf0) {
            case 0x90:
                if (e.b) { tsf_channel_note_on(sf.get(), ch, e.a, e.b / 127.f); break; }
                [[fallthrough]];
            case 0x80: tsf_channel_note_off(sf.get(), ch, e.a); break;
            case 0xb0:
                // TinySoundFont's Reset All Controllers leaves sustain latched.
                if (e.a == 121) tsf_channel_set_sustain(sf.get(), ch, 0);
                // Mono/Poly and Omni mode switches also release all held keys.
                tsf_channel_midi_control(sf.get(), ch, e.a >= 124 ? 123 : e.a, e.b);
                break;
            case 0xc0: tsf_channel_set_presetnumber(sf.get(), ch, e.a); break;
            case 0xe0: tsf_channel_set_pitchwheel(sf.get(), ch, e.a + 128 * e.b); break;
            }
        }
    }
    bool opened = false, editorOpened = false, active = false;
    std::atomic<bool> offlineMode{true};
    std::array<MidiEvent, batchSize> midi{};
    EventList batch{};
    // During VSTPluginMain the effect has not yet been returned to us.
    static thread_local Impl* creating;

    Impl(int sampleRate, int blockSize) : rate(sampleRate), block(blockSize) {
        if (rate < 8000 || rate > 384000 || block < 1 || block > 32768)
            throw std::runtime_error("Unsupported sample rate or block size");
        for (int i = 0; i < batchSize; ++i) batch.item[i] = &midi[i];
    }
    ~Impl() {
        if (active) { call(72); call(12); }
        if (editorOpened) call(15);
        if (opened) call(1);
        vst3.reset();
        if (window) DestroyWindow(window);
        if (library) FreeLibrary(library);
    }
    Word call(int op, int index = 0, Word value = 0, void* ptr = nullptr, float opt = 0) {
        return fx->dispatch(fx, op, index, value, ptr, opt);
    }
    static Word host(Effect* fx, int32_t op, int32_t index, Word value, void* ptr, float) {
        Impl* self = creating ? creating : (fx ? static_cast<Impl*>(fx->reserved2) : nullptr);
        switch (op) {
        case 1: return 2400;
        case 15:
            if (!self || !self->window) return 0;
            return PostMessageW(self->window, resizeEditor, index, value) ? 1 : 0;
        case 16: return self ? self->rate : 48000;
        case 17: return self ? self->block : 256;
        case 22: return 1;  // replacing
        case 23: return self && self->offlineMode.load(std::memory_order_relaxed) ? 4 : 2;
        case 32: case 33:
            if (ptr) std::memcpy(ptr, "Piano Host", 11);
            return ptr ? 1 : 0;
        case 34: return 1;
        case 37:
            if (!ptr) return 0;
            return !std::strcmp(static_cast<const char*>(ptr), "sizeWindow") ||
                   !std::strcmp(static_cast<const char*>(ptr), "sendVstEvents") ||
                   !std::strcmp(static_cast<const char*>(ptr), "sendVstMidiEvent");
        default: return 0;
        }
    }
    void idle(bool runMessageLoop = true) {
        // The live GUI already owns the Windows message loop. Never pump its
        // controls recursively from a timer: closing the piano could otherwise
        // destroy this instance in the middle of idle(). The command-line
        // renderer and the blocking sample-load phase need their own pump.
        if (runMessageLoop) {
            MSG message;
            while (PeekMessageW(&message, nullptr, 0, 0, PM_REMOVE)) {
                if (message.message == WM_QUIT) { PostQuitMessage(static_cast<int>(message.wParam)); break; }
                TranslateMessage(&message);
                DispatchMessageW(&message);
            }
        }
        if (editorOpened) call(19);  // effEditIdle
    }
    void wait(double seconds) {
        auto deadline = Clock::now() + std::chrono::duration<double>(seconds);
        do { idle(); Sleep(10); } while (Clock::now() < deadline);
    }
    void load(const wchar_t* dll, const wchar_t* preset) {
        if (preset && !_wcsicmp(std::filesystem::path(preset).extension().c_str(), L".sf2"))
            return loadSoundFont(preset);
        auto state = preset ? readPreset(preset) : std::vector<char>{};
        if (!dll || !*dll) throw std::runtime_error("Missing Synchron Pianos instrument");
        if (!_wcsicmp(std::filesystem::path(dll).extension().c_str(), L".vst3")) {
            window = makeEditor();
            vst3 = std::make_unique<Vst3Host>(dll, window, rate, block);
            wait(4);
            vst3->loadState(state);
            vst3->prepare(false);
            return;
        }
        library = LoadLibraryExW(dll, nullptr, LOAD_WITH_ALTERED_SEARCH_PATH);
        if (!library) throw PluginIncompatible("Cannot load the x64 Synchron Pianos VST2 instrument");
        using Entry = Effect* (*)(Dispatch);
        auto proc = GetProcAddress(library, "VSTPluginMain");
        Entry entry;
        static_assert(sizeof(entry) == sizeof(proc));
        std::memcpy(&entry, &proc, sizeof(entry));
        if (!entry) throw PluginIncompatible("Missing VSTPluginMain");
        struct CreationScope {
            explicit CreationScope(Impl* self) { creating = self; }
            ~CreationScope() { creating = nullptr; }
        };
        { CreationScope scope(this); fx = entry(host); }
        if (!fx || fx->magic != 0x56737450 || !fx->dispatch || !fx->replacing ||
            fx->inputs != 0 || fx->outputs < 2 || fx->outputs > 256)
            throw PluginIncompatible("Expected a stereo-output VST2 instrument");
        fx->reserved2 = this;
        call(0); opened = true;
        call(10, 0, 0, nullptr, static_cast<float>(rate));
        call(11, 0, block);
        window = makeEditor();
        if (!call(14, 0, 0, window)) throw PluginIncompatible("VSL editor initialization failed");
        editorOpened = true;
        EditorRect* rect = nullptr;
        if (call(13, 0, 0, &rect) && rect)
            resizeClient(window, rect->right - rect->left, rect->bottom - rect->top);
        wait(4);  // Synchron 1.3 starts library discovery when its editor is opened.
        if (preset) call(24, 1, static_cast<Word>(state.size()), state.data());
        call(12, 0, 1);
        call(71);
        active = true;
    }
    void process(float** channels, int frames, const MidiPacket* events, int count) {
        if (sf) return processSoundFont(channels, frames, events, count);
        if (vst3) return vst3->process(channels, frames, events, count);
        for (int base = 0; base < count; ) {
            batch.count = std::min(batchSize, count - base);
            for (int i = 0; i < batch.count; ++i) {
                const auto& e = events[base + i];
                midi[i].delta = e.offset;
                midi[i].data[0] = e.status;
                midi[i].data[1] = e.a;
                midi[i].data[2] = e.b;
            }
            call(25, 0, 0, &batch);
            base += batch.count;
        }
        fx->replacing(fx, nullptr, channels, frames);
    }
    void warmUp() {
        std::vector<float> buffer(static_cast<size_t>(outputs()) * block);
        std::vector<float*> channels(outputs());
        for (int i = 0; i < outputs(); ++i) channels[i] = buffer.data() + static_cast<size_t>(i) * block;
        auto probe = [&](bool note) {
            float peak = 0;
            for (int t = 0; t < rate / 2; t += block) {
                const int n = std::min(block, rate / 2 - t);
                MidiPacket msgs[2]{};
                int count = 0;
                if (note && !t) msgs[count++] = {0, 0x90, 60, 90};
                if (note && t <= rate / 4 && rate / 4 < t + n)
                    msgs[count++] = {rate / 4 - t, 0x80, 60, 64};
                process(channels.data(), n, msgs, count);
                for (int ch = 0; ch < 2; ++ch) for (int j = 0; j < n; ++j) {
                    const float sample = channels[ch][j];
                    if (!std::isfinite(sample)) throw std::runtime_error("VSL returned invalid samples");
                    peak = std::max(peak, std::fabs(sample));
                }
                if (!(t % (64 * block))) idle();
            }
            return peak;
        };
        auto timeout = Clock::now() + std::chrono::seconds(60);
        do {
            wait(0.5);
            if (probe(true) <= 1e-5f) continue;
            wait(3);
            for (int i = 0; i < 60; ++i)
                if (probe(false) < 1e-6f) return;
            throw std::runtime_error("VSL test note did not decay");
        } while (Clock::now() < timeout);
        throw std::runtime_error("VSL produced no sound. Check preset, sample library and activation");
    }
};
thread_local Synth::Impl* Synth::Impl::creating = nullptr;

Synth::Synth(const wchar_t* dll, const wchar_t* preset, int rate, int block, bool warmUp)
    : impl(std::make_unique<Impl>(rate, block)) {
    impl->load(dll, preset);
    if (!impl->sf && preset && warmUp) impl->warmUp();
    offline(false);
}
Synth::~Synth() = default;
int Synth::outputs() const noexcept { return impl->outputs(); }
bool Synth::isSoundFont() const noexcept { return bool(impl->sf); }
int Synth::blockSize() const noexcept { return impl->block; }
void Synth::process(float** buffers, int frames, const MidiPacket* events, int count) {
    impl->process(buffers, frames, events, count);
}
void Synth::idle() { impl->idle(impl->offlineMode.load(std::memory_order_relaxed)); }
bool Synth::editorVisible() const { return impl->window && IsWindowVisible(impl->window); }
void Synth::editor(bool show) {
    if (!impl->window) return;
    ShowWindow(impl->window, show ? SW_SHOWNORMAL : SW_HIDE);
    if (show) SetForegroundWindow(impl->window);
}
void Synth::offline(bool enabled) {
    if (impl->vst3) impl->vst3->prepare(enabled);
    impl->offlineMode.store(enabled, std::memory_order_relaxed);
}
void Synth::saveState(const wchar_t* path) {
    if (impl->sf) throw std::runtime_error("SF2 has no VSL preset state");
    if (impl->vst3) {
        auto bytes = impl->vst3->state();
        saveNewFile(path, bytes.data(), static_cast<DWORD>(bytes.size()));
        return;
    }
    void* data = nullptr;
    Word size = impl->call(23, 1, 0, &data);
    if (!data || size <= 0 || size > 64 * 1024 * 1024) throw std::runtime_error("VSL returned no valid preset state");
    saveNewFile(path, data, static_cast<DWORD>(size));
}

static void* createSynth(const wchar_t* dll, const wchar_t* preset, int rate, int block, bool warmUp) {
    loadError = LoadOk;
    try { lastError.clear(); return new Synth(dll, preset, rate, block, warmUp); }
    catch (const PluginIncompatible& e) { loadError = IncompatiblePlugin; lastError = e.what(); return nullptr; }
    catch (const std::exception& e) { loadError = InstrumentError; lastError = e.what(); return nullptr; }
}
extern "C" {
void* synth_create(const wchar_t* dll, const wchar_t* preset, int rate, int block) {
    return createSynth(dll, preset, rate, block, true);
}
void* synth_create_browser(const wchar_t* dll, const wchar_t* preset, int rate, int block) {
    return createSynth(dll, preset, rate, block, false);
}
int synth_editor_visible(void* synth) { return synth && static_cast<Synth*>(synth)->editorVisible(); }
void synth_destroy(void* synth) { delete static_cast<Synth*>(synth); }
int synth_load_error_kind() { return loadError; }
const char* synth_error() { return lastError.c_str(); }
int synth_outputs(void* synth) { return synth ? static_cast<Synth*>(synth)->outputs() : 0; }
int synth_process(void* synth, float** outputs, int frames, const MidiPacket* events, int count) {
    auto* s = static_cast<Synth*>(synth);
    if (!s || !outputs || frames < 1 || frames > s->blockSize() || count < 0 || (count && !events)) {
        lastError = "Invalid VSL process block"; return 0;
    }
    for (int i = 0; i < s->outputs(); ++i) if (!outputs[i]) { lastError = "Missing VSL output buffer"; return 0; }
    for (int i = 0; i < count; ++i) if (events[i].offset < 0 || events[i].offset >= frames) {
        lastError = "MIDI event lies outside this audio block"; return 0;
    }
    try { s->process(outputs, frames, events, count); return 1; }
    catch (const std::exception& e) { lastError = e.what(); return 0; }
}
void synth_idle(void* synth) { if (synth) static_cast<Synth*>(synth)->idle(); }
void synth_editor(void* synth, int show) { if (synth) static_cast<Synth*>(synth)->editor(show != 0); }
int synth_offline(void* synth, int enabled) {
    try {
        if (!synth) throw std::runtime_error("No loaded VSL instance");
        static_cast<Synth*>(synth)->offline(enabled != 0);
        return 1;
    } catch (const std::exception& e) { lastError = e.what(); return 0; }
}
int synth_state(void* synth, const wchar_t* path) {
    try {
        if (!synth) throw std::runtime_error("No loaded VSL instance");
        static_cast<Synth*>(synth)->saveState(path);
        return 1;
    } catch (const std::exception& e) { lastError = e.what(); return 0; }
}
}
