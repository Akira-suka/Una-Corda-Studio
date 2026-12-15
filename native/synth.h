#pragma once

#include <memory>
#include <stdexcept>

struct PluginIncompatible : std::runtime_error { using std::runtime_error::runtime_error; };
enum SynthLoadError { LoadOk, IncompatiblePlugin, InstrumentError };

struct MidiPacket {
    int offset;
    unsigned char status, a, b;
};
static_assert(sizeof(MidiPacket) == 8);

class Synth {
public:
    Synth(const wchar_t* dll, const wchar_t* preset, int rate, int block, bool warmUp = true);
    ~Synth();
    Synth(const Synth&) = delete;
    Synth& operator=(const Synth&) = delete;

    int outputs() const noexcept;
    bool isSoundFont() const noexcept;
    int blockSize() const noexcept;
    void process(float** outputs, int frames, const MidiPacket* events, int count);
    void idle();
    void editor(bool show);
    bool editorVisible() const;
    void saveState(const wchar_t* path);
    void offline(bool enabled);
private:
    struct Impl;
    std::unique_ptr<Impl> impl;
};

extern "C" {
__declspec(dllexport) void* synth_create(const wchar_t* dll, const wchar_t* preset, int rate, int block);
__declspec(dllexport) void* synth_create_browser(const wchar_t* dll, const wchar_t* preset, int rate, int block);
__declspec(dllexport) int synth_editor_visible(void* synth);
__declspec(dllexport) void synth_destroy(void* synth);
__declspec(dllexport) const char* synth_error();
__declspec(dllexport) int synth_load_error_kind();
__declspec(dllexport) int synth_outputs(void* synth);
__declspec(dllexport) int synth_process(void* synth, float** outputs, int frames, const MidiPacket* events, int count);
__declspec(dllexport) void synth_idle(void* synth);
__declspec(dllexport) void synth_editor(void* synth, int show);
__declspec(dllexport) int synth_state(void* synth, const wchar_t* newPath);
__declspec(dllexport) int synth_offline(void* synth, int enabled);
}
