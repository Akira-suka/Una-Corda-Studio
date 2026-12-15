#pragma once
#include <memory>
#include <string>
#include <vector>

class WasapiOutput {
public:
    using Render = void (*)(void*, float*, unsigned);
    using Lost = void (*)(void*);
    static std::vector<std::string> devices();
    WasapiOutput(const std::string& name, int rate, int frames, void* owner, Render render, Lost lost);
    ~WasapiOutput();
    int rate() const;
    int frames() const;
    void start();
    void stop();
private:
    struct Impl;
    std::unique_ptr<Impl> impl;
};
