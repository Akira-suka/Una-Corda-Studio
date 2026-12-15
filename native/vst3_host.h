#pragma once
#include "synth.h"
#include <vector>

class Vst3Host {
public:
    Vst3Host(const wchar_t* module, void* window, int rate, int block);
    ~Vst3Host();
    void loadState(const std::vector<char>& state);
    std::vector<char> state();
    void prepare(bool offline);
    void process(float** channels, int frames, const MidiPacket* packets, int count);
private:
    struct Impl;
    std::unique_ptr<Impl> impl;
};
