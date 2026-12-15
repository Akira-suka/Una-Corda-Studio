#include "live.h"
#include "wasapi.h"
#include "synth.h"

#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <objbase.h>
#include <mmsystem.h>
#include <asiosys.h>
// Steinberg's Windows ABI uses four-byte packing, including in MinGW builds.
#pragma pack(push, 4)
#include <asio.h>
#pragma pack(pop)
#include <iasiodrv.h>

#include <algorithm>
#include <array>
#include <atomic>
#include <bitset>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <cstdio>
#include <deque>
#include <memory>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

namespace {
static_assert(sizeof(void*) == 8 && sizeof(ASIOBufferInfo) == 24 && alignof(ASIOTime) == 4);
using Clock = std::chrono::steady_clock;
using u8 = unsigned char;

std::string utf8(const wchar_t* src) {
    int size = WideCharToMultiByte(CP_UTF8, 0, src, -1, nullptr, 0, nullptr, nullptr);
    if (!size) return {};
    std::string out(size, 0);
    WideCharToMultiByte(CP_UTF8, 0, src, -1, out.data(), size, nullptr, nullptr);
    out.pop_back();
    return out;
}
std::string quoted(const std::string& src) {
    static constexpr char hex[] = "0123456789abcdef";
    std::string out = "\"";
    for (unsigned char c : src) {
        if (c == '"' || c == '\\') out += '\\';
        if (c < 32) {
            out += "\\u00";
            out += hex[c >> 4];
            out += hex[c & 15];
        } else out += static_cast<char>(c);
    }
    return out + '"';
}

struct Registration { std::string name; CLSID clsid; };
std::vector<Registration> drivers() {
    HKEY key{};
    auto rc = RegOpenKeyExW(HKEY_LOCAL_MACHINE, L"SOFTWARE\\ASIO", 0, KEY_READ, &key);
    if (rc == ERROR_FILE_NOT_FOUND || rc == ERROR_PATH_NOT_FOUND) return {};
    if (rc != ERROR_SUCCESS) throw std::runtime_error("Cannot read registered ASIO drivers");
    struct Closer { HKEY key; ~Closer() { RegCloseKey(key); } } closer{key};
    std::vector<Registration> result;
    for (DWORD i = 0; ; ++i) {
        wchar_t name[256]{}, value[64]{};
        DWORD n = 256, bytes = sizeof(value);
        rc = RegEnumKeyExW(key, i, name, &n, nullptr, nullptr, nullptr, nullptr);
        if (rc == ERROR_NO_MORE_ITEMS) break;
        if (rc != ERROR_SUCCESS) throw std::runtime_error("ASIO registry enumeration failed");
        if (RegGetValueW(key, name, L"CLSID", RRF_RT_REG_SZ, nullptr, value, &bytes) != ERROR_SUCCESS) continue;
        CLSID id{};
        if (SUCCEEDED(CLSIDFromString(value, &id))) result.push_back({utf8(name), id});
    }
    return result;
}
void checkMidi(MMRESULT rc, const char* op) {
    if (rc == MMSYSERR_NOERROR) return;
    wchar_t why[MAXERRORLENGTH]{};
    midiInGetErrorTextW(rc, why, MAXERRORLENGTH);
    throw std::runtime_error(std::string(op) + ": " + utf8(why));
}
std::string midiName(UINT i) {
    MIDIINCAPSW caps{};
    checkMidi(midiInGetDevCapsW(i, &caps, sizeof(caps)), "WinMM MIDI input");
    return utf8(caps.szPname);
}

// Channel conversion follows the CordaFlow ASIO probe (right-aligned signed
// PCM for the *32LSB16/18/20/24 variants). The driver's own buffer is filled.
struct Format { int bytes, bits; bool fp, big; };
Format format(ASIOSampleType t) {
    switch (t) {
        case ASIOSTInt16LSB: return {2,16,false,false};
        case ASIOSTInt24LSB: return {3,24,false,false};
        case ASIOSTInt32LSB: return {4,32,false,false};
        case ASIOSTInt32LSB16: return {4,16,false,false};
        case ASIOSTInt32LSB18: return {4,18,false,false};
        case ASIOSTInt32LSB20: return {4,20,false,false};
        case ASIOSTInt32LSB24: return {4,24,false,false};
        case ASIOSTFloat32LSB: return {4,32,true,false};
        case ASIOSTFloat64LSB: return {8,64,true,false};
        case ASIOSTInt16MSB: return {2,16,false,true};
        case ASIOSTInt24MSB: return {3,24,false,true};
        case ASIOSTInt32MSB: return {4,32,false,true};
        case ASIOSTInt32MSB16: return {4,16,false,true};
        case ASIOSTInt32MSB18: return {4,18,false,true};
        case ASIOSTInt32MSB20: return {4,20,false,true};
        case ASIOSTInt32MSB24: return {4,24,false,true};
        case ASIOSTFloat32MSB: return {4,32,true,true};
        case ASIOSTFloat64MSB: return {8,64,true,true};
        default: throw std::runtime_error("Unsupported ASIO output format: " + std::to_string(t));
    }
}
bool copyChannel(u8* dest, Format f, const float* src, int frames,
                 float gain = 1.f, float gainStep = 0.f) noexcept {
    bool clipped = false;
    for (int i = 0; i < frames; ++i, dest += f.bytes) {
        const float raw = src[i] * (gain + (i + 1) * gainStep);
        const float v = std::isfinite(raw) ? std::clamp(raw, -1.f, 1.f) : 0.f;
        clipped |= v != raw; // Includes NaN/Inf replaced with silence.
        if (f.fp && f.bytes == 4) std::memcpy(dest, &v, 4);
        else if (f.fp) { double d = v; std::memcpy(dest, &d, 8); }
        else {
            const auto scale = std::int64_t{1} << (f.bits - 1);
            const auto pcm = static_cast<std::int32_t>(std::clamp<std::int64_t>(
                std::llround(double(v) * scale), -scale, scale - 1));
            std::memcpy(dest, &pcm, f.bytes);
        }
        if (f.big) std::reverse(dest, dest + f.bytes);
    }
    return clipped;
}

// One producer and one consumer; both counters wrap modulo 2^32.
template<typename T, unsigned N> struct Ring {
    static_assert(N && !(N & (N-1)));
    std::array<T,N> data{};
    std::atomic<unsigned> head{0}, tail{0};
    bool push(T item) noexcept {
        const auto w = head.load(std::memory_order_relaxed);
        if (w - tail.load(std::memory_order_acquire) == N) return false;
        data[w % N] = item;
        head.store(w+1, std::memory_order_release);
        return true;
    }
    unsigned available() const noexcept {
        return head.load(std::memory_order_acquire) - tail.load(std::memory_order_relaxed);
    }
    T pop() noexcept {
        const auto r = tail.load(std::memory_order_relaxed);
        auto item = data[r % N];
        tail.store(r+1, std::memory_order_release);
        return item;
    }
    const T& front() const noexcept { return data[tail.load(std::memory_order_relaxed) % N]; }
    void discard() noexcept { tail.store(head.load(std::memory_order_acquire), std::memory_order_release); }
};

struct Bytes { u8 status, a, b; };
struct RecordEvent { double deviceSeconds; std::uint64_t revision; Bytes msg; };
struct PracticeEvent { std::uint64_t revision; DWORD milliseconds; Bytes msg; };
struct ScreenEvent { double seconds; Bytes msg; };
constexpr unsigned screenCapacity = 256;
// The engine's control thread owns the capture buffers and held velocities.
// Only the small sound queue crosses into ASIO, with exactly one producer.
struct ScreenInput {
    Ring<Bytes,screenCapacity> incoming;
    std::array<u8,128> held{};
    std::array<DWORD,128> pressedAt{};
    std::deque<ScreenEvent> visual, captured;
    std::atomic<bool> resetSound{false};
};
constexpr std::array<u8,4> pedalControllers{64,66,67,69};
// A monotonically versioned, read-only snapshot for the GUI at Record. Atomic
// cells permit a consistent retry even if a WinMM callback changes one cell
// during the copy. No snapshot, copy or synchronization runs on the audio thread.
struct InputState {
    std::atomic<std::uint64_t> revision{0};
    std::array<std::array<std::atomic<u8>,128>,16> keys{};
    std::array<std::array<std::atomic<bool>,128>,16> latched{};
    std::array<std::array<std::atomic<u8>,4>,16> pedals{};
    std::atomic<DWORD> screenChannelSostenutoStamp{0};
    InputState() { reset(); }
    std::uint64_t update(Bytes m, DWORD stamp) noexcept {
        revision.fetch_add(1);
        auto channel = m.status & 15;
        const auto cmd = m.status & 0xf0;
        if (cmd == 0x90 || cmd == 0x80)
            keys[channel][m.a].store(cmd == 0x90 ? m.b : 0);
        if (cmd == 0xb0) {
            auto it = std::find(pedalControllers.begin(),pedalControllers.end(),m.a);
            if (it != pedalControllers.end()) {
                auto old = pedals[channel][it-pedalControllers.begin()].exchange(m.b);
                if (m.a == 66 && old < 64 && m.b >= 64) {
                    if (channel == 0) screenChannelSostenutoStamp.store(stamp);
                    for (int k=0; k<128; ++k) latched[channel][k].store(keys[channel][k].load()!=0);
                }
            }
            if (m.a == 120 || m.a >= 123)
                for (auto& key : keys[channel]) key.store(0);
            if (m.a == 121)
                for (auto& pedal : pedals[channel]) pedal.store(0);
        }
        return revision.fetch_add(1) + 1;
    }
    void reset() noexcept {
        revision.fetch_add(1);
        for (auto& ch : keys) for (auto& k : ch) k.store(0);
        for (auto& ch : latched) for (auto& k : ch) k.store(false);
        for (auto& ch : pedals) for (auto& p : ch) p.store(0);
        revision.fetch_add(1);
    }
    std::uint64_t snapshot(std::vector<Bytes>& seed, Clock::time_point& origin, const ScreenInput& screen) const {
        for (;;) {
            const auto before = revision.load();
            if (before & 1) { std::this_thread::yield(); continue; }
            seed.clear();
            for (int c=0; c<16; ++c) {
                auto cc = [&](int i) {
                    if (auto v = pedals[c][i].load()) seed.push_back({u8(0xb0|c),pedalControllers[i],v});
                };
                cc(0); cc(2); cc(3);
                const bool sostenuto = pedals[c][1].load() >= 64;
                const DWORD pedalStamp = c == 0 && sostenuto ? screenChannelSostenutoStamp.load() : 0;
                auto emitKeys = [&](bool beforePedal) {
                    for (int k=0; k<128; ++k) {
                        if (auto v=keys[c][k].load(); v && ((sostenuto && latched[c][k].load()) == beforePedal))
                            seed.push_back({u8(0x90|c),u8(k),v});
                        if (c == 0 && screen.held[k]) {
                            const bool latchedScreen = sostenuto && std::int32_t(pedalStamp-screen.pressedAt[k]) >= 0;
                            if (latchedScreen == beforePedal) seed.push_back({0x90,u8(k),screen.held[k]});
                        }
                    }
                };
                if (sostenuto) emitKeys(true);
                cc(1); // Keys struck after the sostenuto pedal must not latch.
                emitKeys(false);
            }
            origin = Clock::now();
            if (revision.load() == before) return before;
        }
    }
};
struct Scheduled { std::int64_t frame; Bytes msg; };
// The WinMM thread publishes to the audio queue first. This independent GUI
// tap copies only the device's existing timestamp and piano display messages.
// A stalled window can lose visual history without losing recorded events.
struct PracticeFeed {
    Ring<PracticeEvent,2048> events;
    std::atomic<bool> resync{false};
    std::vector<Bytes> seed;
    std::size_t seedCursor = 0;
    std::uint64_t seedRevision = 0;
    unsigned resetCursor = 32;
    double seedSeconds = 0.;

    PracticeFeed() { seed.reserve(16 * (128 + 4)); }
    void push(Bytes m, DWORD milliseconds, std::uint64_t revision) noexcept {
        const auto cmd = m.status & 0xf0;
        if (cmd != 0x80 && cmd != 0x90 &&
            !(cmd == 0xb0 && (m.a == 64 || m.a == 120 || m.a == 121 || m.a >= 123))) return;
        if (!events.push({revision,milliseconds,m})) resync.store(true,std::memory_order_release);
    }
    int read(const InputState& state, ScreenInput& screen, Clock::time_point origin, double* seconds, u8* triples, int capacity) {
        if (resync.exchange(false,std::memory_order_acq_rel)) {
            // Discard old history before snapshotting. Concurrent events newer
            // than the snapshot stay in the ring. Older ones are skipped below.
            events.discard();
            Clock::time_point snap;
            seedRevision = state.snapshot(seed,snap,screen);
            screen.visual.clear();
            seedSeconds = std::chrono::duration<double>(snap-origin).count();
            resetCursor = 0;
            seedCursor = 0;
        }
        int n = 0;
        auto write = [&](double time,Bytes m) {
            seconds[n] = time;
            triples[3*n] = m.status; triples[3*n+1] = m.a; triples[3*n+2] = m.b;
            ++n;
        };
        while (resetCursor < 32 && n < capacity) {
            write(seedSeconds,{u8(0xb0 | (resetCursor / 2)),u8(resetCursor % 2 ? 121 : 123),0});
            ++resetCursor;
        }
        while (seedCursor < seed.size() && n < capacity) write(seedSeconds,seed[seedCursor++]);
        auto available = events.available();
        if ((!available && screen.visual.empty()) || n == capacity) return n;
        const auto elapsed = std::chrono::duration_cast<std::chrono::milliseconds>(Clock::now()-origin).count();
        while ((available || !screen.visual.empty()) && n<capacity) {
            double hardwareTime = 0.;
            if (available) {
                const auto& e = events.front();
                if (e.revision <= seedRevision) { events.pop(); --available; continue; }
                hardwareTime = std::max(0.,(elapsed + std::int32_t(e.milliseconds-static_cast<DWORD>(elapsed))) * .001);
            }
            if (!screen.visual.empty() && (!available || screen.visual.front().seconds < hardwareTime)) {
                const auto e = screen.visual.front();
                screen.visual.pop_front();
                write(e.seconds,e.msg);
            } else {
                write(hardwareTime,events.pop().msg);
                --available;
            }
        }
        return n;
    }
};
struct Playback {
    std::vector<Scheduled> events;
    std::size_t cursor = 0;
    std::int64_t position = 0;
    std::uint16_t channels = 0;
};
constexpr unsigned inputCapacity = 2048, playPerBlock = 4096;
// TinySoundFont starts with both halves of volume and expression at 127.
constexpr std::array<u8,4> levelControllers{7,39,11,43};
constexpr int transportResetEvents = 16 * (128 + 4 + levelControllers.size());
void sendReset(MidiPacket* packets, int& n, bool hard, int offset, std::uint16_t channels) {
    for (int c=0; c<16; ++c) if (channels & (1u<<c)) {
        for (u8 cc : {64,66,67,123}) packets[n++] = {offset, u8(0xb0 | c), cc, 0};
        if (hard) packets[n++] = {offset, u8(0xb0 | c), 120, 0};
    }
}

// Owned solely by the ASIO callback. This reflects what the synth actually
// received, so an input arriving while a transport change is pending is never
// mistaken for a previously delivered key or pedal.
struct ChannelHands {
    std::bitset<128> keys;
    std::array<u8,4> pedals{};
    std::array<u8,4> levels{127,127,127,127};
    std::bitset<4> changedLevels;
    void receive(Bytes m) noexcept {
        switch (m.status & 0xf0) {
            case 0x80: keys.reset(m.a); break;
            case 0x90: keys.set(m.a, m.b != 0); break;
            case 0xb0:
                if (m.a == 120 || m.a >= 123) keys.reset();
                else if (m.a == 121) {
                    pedals.fill(0);
                    levels.fill(127);
                    changedLevels.set();
                }
                else {
                    auto it = std::find(pedalControllers.begin(), pedalControllers.end(), m.a);
                    if (it != pedalControllers.end()) pedals[it-pedalControllers.begin()] = m.b;
                    auto level = std::find(levelControllers.begin(), levelControllers.end(), m.a);
                    if (level != levelControllers.end()) {
                        auto index = level - levelControllers.begin();
                        levels[index] = m.b;
                        changedLevels.set(index);
                    }
                }
                break;
        }
    }
};

struct BufferSizes {
    long min = 0, max = 0, preferred = 0, step = 0;

    int choose(int requested) const {
        if (min < 1 || max < min || preferred < min || preferred > max || step < -1)
            throw std::runtime_error("Invalid ASIO buffer size range");
        const long frames = requested ? requested : preferred;
        // Synchron's native host accepts blocks up to 32768 frames.
        if (frames >= min && frames <= max && frames <= 32768) {
            if (frames == preferred) return frames;
            if (step > 0 && (frames - min) % step == 0) return frames;
            if (step == -1 && frames % min == 0) {
                const long ratio = frames / min;
                if (!(ratio & (ratio-1))) return frames;
            }
        }
        throw std::runtime_error("Unsupported ASIO buffer: " + std::to_string(frames)
            + " frames (min/max/preferred/step " + std::to_string(min) + "/" + std::to_string(max)
            + "/" + std::to_string(preferred) + "/" + std::to_string(step) + ")");
    }
};

struct Stream {
    std::unique_ptr<WasapiOutput> wasapi;
    std::vector<float> wasapiPlanes;
    IASIO* driver = nullptr;
    HMIDIIN input = nullptr;
    Synth* synth = nullptr;
    HWND ownedWindow = nullptr;
    bool com = false, created = false, started = false, midiStarted = false, ready = false;
    int rate = 0, frames = 0, latency = -1;
    BufferSizes sizes;
    ASIOSampleRate rollbackRate = 0.;
    ASIOCallbacks callbacks{};
    std::array<ASIOBufferInfo,2> buffers{};
    std::array<Format,2> formats{};
    std::vector<float> samples;
    std::vector<float*> channels;
    // A cancelled plan and the end of its replacement can share one block.
    // A hard input panic supersedes the cancelled plan's cleanup.
    std::array<MidiPacket, inputCapacity + playPerBlock + 2*transportResetEvents + screenCapacity + 128> packets{};
    std::array<ChannelHands,16> physical{}, audition{};
    std::atomic<unsigned> cancelledChannels{0};

    std::atomic<bool> enabled{false}, panic{false}, record{false}, playing{false};
    std::atomic<int> fault{0}, overloads{0}, overruns{0}, dropped{0};
    std::atomic<int> clippedBlocks{0};
    std::atomic<float> monitorGain{1.f};
    float previousGain = 1.f;
    std::atomic<unsigned> writers{0};
    std::atomic_flag writing = ATOMIC_FLAG_INIT, rendering = ATOMIC_FLAG_INIT;
    Ring<Bytes,inputCapacity> incoming;
    Ring<RecordEvent,65536> recorded;
    InputState inputState;
    ScreenInput screen;
    std::bitset<128> soundingScreen; // ASIO thread only
    PracticeFeed practice;
    std::vector<Bytes> seed;
    std::size_t seedCursor = 0;
    std::uint64_t seedRevision = 0;
    Clock::time_point midiOrigin{}, recordOrigin{};
    double completedSeconds = 0., recordDeviceOrigin = 0.;
    std::atomic<Playback*> schedule{nullptr};
    std::unique_ptr<Playback> scheduleOwner; // Reclaimed on GUI thread after the current reader exits.
    std::atomic<unsigned> scheduleReaders{0};
    std::atomic<std::int64_t> playPosition{0};

    void check(ASIOError e, const char* op) {
        if (e == ASE_OK) return;
        char why[128]{};
        driver->getErrorMessage(why);
        why[127] = 0;
        throw std::runtime_error(std::string(op) + " (" + std::to_string(e) + "): " + why);
    }
    void silence(int slot) noexcept {
        for (int c=0; c<2; ++c) std::memset(buffers[c].buffers[slot], 0, frames * formats[c].bytes);
    }
    void finishAudition(int& n, int offset, unsigned mask, bool hard) noexcept {
        for (int c=0; c<16; ++c) if (mask & (1u<<c)) {
            auto& live = physical[c];
            auto& recorded = audition[c];
            auto liveKeys = live.keys;
            if (c == 0) liveKeys |= soundingScreen;
            const bool shared = liveKeys.any() || std::any_of(live.pedals.begin(), live.pedals.end(), [](u8 v){return v != 0;});
            if (shared) {
                const auto exclusive = recorded.keys & ~liveKeys;
                for (int k=0; k<128; ++k) if (exclusive[k])
                    packets[n++] = {offset,u8(0x80|c),u8(k),0};
                // A held physical pedal may have been overridden by a recording.
                // Keep its continuous depth, without retriggering any physical key.
                for (std::size_t i=0; i<pedalControllers.size(); ++i)
                    if (live.pedals[i] || recorded.pedals[i])
                        packets[n++] = {offset, u8(0xb0|c), pedalControllers[i], live.pedals[i]};
            } else {
                sendReset(packets.data(), n, hard, offset, 1u<<c);
                if (recorded.pedals[3]) packets[n++] = {offset, u8(0xb0|c), 69, 0};
            }
            if (synth->isSoundFont()) {
                for (std::size_t i=0; i<levelControllers.size(); ++i)
                    if (recorded.changedLevels[i])
                        packets[n++] = {offset, u8(0xb0|c), levelControllers[i], live.levels[i]};
            }
            recorded = {};
        }
    }
    void fill(long slot) noexcept {
        if (!enabled.load(std::memory_order_acquire)) return;
        if (slot < 0 || slot > 1) { fault.store(1); return; }
        if (rendering.test_and_set(std::memory_order_acquire)) { fault.store(2); return; }
        if (fault.load()) {
            silence(slot);
        } else {
            const auto begin = Clock::now();
            int n = 0;
            // Capture the plan *before* consuming cancellation. A replacement
            // is published after its predecessor's pending cleanup, so it can
            // never play a block before that cleanup reaches the instrument.
            scheduleReaders.fetch_add(1);
            auto* p = schedule.load();
            const auto cancelled = cancelledChannels.exchange(0);
            if (panic.exchange(false)) {
                incoming.discard();
                sendReset(packets.data(), n, true, 0, 0xffff);
                physical = {};
                audition = {};
                soundingScreen.reset();
            } else if (cancelled) {
                finishAudition(n, 0, cancelled, true);
            }
            const auto count = incoming.available();
            for (unsigned i=0; i<count; ++i) {
                auto m = incoming.pop();
                // First available hardware block, no timestamp look-ahead.
                packets[n++] = {0, m.status, m.a, m.b};
                physical[m.status & 15].receive(m);
            }
            if (screen.resetSound.load(std::memory_order_acquire)) {
                screen.incoming.discard();
                const auto exclusive = soundingScreen & ~physical[0].keys;
                for (int k=0; k<128; ++k) if (exclusive[k]) packets[n++] = {0,0x80,u8(k),0};
                soundingScreen.reset();
                screen.resetSound.store(false,std::memory_order_release);
            }
            const auto screenCount = screen.incoming.available();
            for (unsigned i=0; i<screenCount; ++i) {
                const auto m = screen.incoming.pop();
                soundingScreen.set(m.a,m.b != 0);
                packets[n++] = {0,m.status,m.a,m.b};
            }
            if (p && playing.load()) {
                auto end = p->position + frames;
                int last = 0;
                while (p->cursor < p->events.size() && p->events[p->cursor].frame < end) {
                    const auto& e = p->events[p->cursor++];
                    last = int(e.frame - p->position);
                    packets[n++] = {last, e.msg.status, e.msg.a, e.msg.b};
                    audition[e.msg.status & 15].receive(e.msg);
                }
                p->position = end;
                playPosition.store(end);
                if (p->cursor == p->events.size()) {
                    finishAudition(n, last, p->channels, false);
                    playing.store(false);
                }
            }
            scheduleReaders.fetch_sub(1);
            try {
                synth->process(channels.data(), frames, packets.data(), n);
                bool clipped = false;
                const float gain = monitorGain.load(std::memory_order_relaxed);
                const float step = (gain - previousGain) / frames;
                for (int c=0; c<2; ++c)
                    clipped |= copyChannel(static_cast<u8*>(buffers[c].buffers[slot]), formats[c],
                                           channels[c], frames, previousGain, step);
                previousGain = gain;
                if (clipped) clippedBlocks.fetch_add(1, std::memory_order_relaxed);
            } catch (...) { fault.store(3); silence(slot); }
            if (std::chrono::duration<double>(Clock::now() - begin).count() * rate > frames) ++overruns;
        }
        if (ready) driver->outputReady();
        rendering.clear(std::memory_order_release);
    }
    void receive(UINT message, DWORD packed, DWORD stamp) noexcept {
        const Bytes m = {u8(packed), u8((packed >> 8) & 127), u8((packed >> 16) & 127)};
        const bool data = message == MIM_DATA || message == MIM_MOREDATA;
        const bool reset = (data && m.status == 0xff) || message == MIM_ERROR || message == MIM_CLOSE;
        if (!reset && (!data || m.status < 0x80 || m.status >= 0xf0)) return;
        // WinMM normally serializes callbacks. On a broken driver never block
        // the MIDI thread; mark the affected recording and release held keys.
        ++writers;
        if (!enabled.load(std::memory_order_acquire)) { --writers; return; }
        if (writing.test_and_set(std::memory_order_acquire)) {
            panic.store(true);
            if (record.load()) ++dropped;
            --writers;
            return;
        }
        if (reset) {
            panic.store(true);
            inputState.reset();
            practice.resync.store(true,std::memory_order_release);
            if (record.load()) ++dropped;
            writing.clear(std::memory_order_release);
            --writers;
            return;
        }
        const bool capture = record.load();
        if (!incoming.push(m)) panic.store(true);
        const auto revision = inputState.update(m,stamp);
        if (capture || record.load()) {
            // WinMM's device timestamp is relative to midiInStart, with a
            // 32-bit millisecond wrap. Unwrap near the current device epoch.
            auto elapsed = std::chrono::duration_cast<std::chrono::milliseconds>(Clock::now()-midiOrigin).count();
            std::int64_t millis = elapsed + std::int32_t(stamp - static_cast<DWORD>(elapsed));
            if (!recorded.push({millis*.001,revision,m})) ++dropped;
        }
        practice.push(m,stamp,revision);
        writing.clear(std::memory_order_release);
        --writers;
    }
    void stopRecording() {
        if (record.exchange(false)) {
            completedSeconds = std::chrono::duration<double>(Clock::now()-recordOrigin).count();
            while (writers.load()) std::this_thread::yield();
        }
    }
    void captureScreen(Bytes m, double seconds) {
        screen.held[m.a] = m.b;
        if (m.b) screen.pressedAt[m.a] = static_cast<DWORD>(std::uint64_t(seconds * 1000.));
        if (screen.visual.size() < 2048) screen.visual.push_back({seconds,m});
        else practice.resync.store(true,std::memory_order_release);
        if (record.load()) {
            if (screen.captured.size() < 65536) screen.captured.push_back({seconds,m});
            else ++dropped;
        }
    }
    void screenKey(int pitch,int velocity,double age) {
        if (!started || !enabled.load() || fault.load())
            throw std::runtime_error("Screen keyboard needs active ASIO monitoring");
        if (pitch<0 || pitch>=128 || velocity<0 || velocity>=128 || !std::isfinite(age))
            throw std::runtime_error("Invalid screen keyboard event");
        if (!velocity && !screen.held[pitch]) return;
        const double elapsed = std::chrono::duration<double>(Clock::now()-midiOrigin).count();
        const double seconds = std::max(0.,elapsed-std::max(0.,age));
        const Bytes m{u8(velocity ? 0x90 : 0x80),u8(pitch),u8(velocity)};
        if (!screen.resetSound.load(std::memory_order_acquire) && screen.incoming.push(m)) {
            captureScreen(m,seconds);
            return;
        }
        // A stalled driver cannot leave a virtual key latched. Only the screen
        // queue is flushed; a concurrent hardware performance keeps its input.
        for (int k=0; k<128; ++k)
            if (screen.held[k]) captureScreen({0x80,u8(k),0},seconds);
        screen.resetSound.store(true,std::memory_order_release);
        throw std::runtime_error("Screen keyboard queue full");
    }
    void clearSchedule() {
        playing.store(false);
        schedule.store(nullptr);
        while (scheduleReaders.load()) std::this_thread::yield();
        scheduleOwner.reset();
    }
    void close() noexcept {
        enabled.store(false);
        stopRecording();
        if (midiStarted) midiInStop(input);
        if (input) { midiInReset(input); midiInClose(input); }
        if (wasapi) wasapi.reset();
        else if (started) driver->stop();
        if (created) driver->disposeBuffers();
        // A failed buffer negotiation, VST load or start must not leave the
        // physical interface at the rate of an abandoned connection attempt.
        if (rollbackRate) {
            ASIOSampleRate actual = 0.;
            if (driver->getSampleRate(&actual) != ASE_OK || !std::isfinite(actual) || std::abs(actual-rollbackRate) > .01)
                driver->setSampleRate(rollbackRate);
        }
        if (driver) driver->Release();
        if (ownedWindow) DestroyWindow(ownedWindow);
        if (com) CoUninitialize();
    }
};

std::unique_ptr<Stream> current;
HWND appWindow = nullptr;
std::atomic<Stream*> callbackTarget{nullptr};
std::string errorMessage, deviceJson;
void bufferSwitch(long slot, ASIOBool) {
    if (auto* s = callbackTarget.load()) s->fill(slot);
}
ASIOTime* timeSwitch(ASIOTime* t, long slot, ASIOBool direct) {
    bufferSwitch(slot, direct);
    return t;
}
void rateChanged(ASIOSampleRate rate) {
    if (auto* s = callbackTarget.load(); s && s->rate && std::abs(rate - s->rate) > .01) s->fault.store(4);
}
long hostMessage(long selector, long v, void*, double*) {
    if (selector == kAsioSelectorSupported) return v == kAsioEngineVersion || v == kAsioSupportsTimeInfo ||
        v == kAsioOverload || v == kAsioResetRequest || v == kAsioResyncRequest ||
        v == kAsioBufferSizeChange || v == kAsioLatenciesChanged;
    if (selector == kAsioEngineVersion) return 2;
    if (selector == kAsioSupportsTimeInfo) return 1;
    if (auto* s = callbackTarget.load()) {
        if (selector == kAsioOverload) { ++s->overloads; return 1; }
        if (selector == kAsioResetRequest || selector == kAsioResyncRequest ||
            selector == kAsioBufferSizeChange || selector == kAsioLatenciesChanged) {
            if (s->enabled.load()) s->fault.store(4);
            return 1;
        }
    }
    return 0;
}
void CALLBACK midiCallback(HMIDIIN, UINT msg, DWORD_PTR ctx, DWORD_PTR packed, DWORD_PTR stamp) noexcept {
    reinterpret_cast<Stream*>(ctx)->receive(msg, static_cast<DWORD>(packed), static_cast<DWORD>(stamp));
}
template<typename F> int attempt(F action) {
    try { action(); errorMessage.clear(); return 1; }
    catch (const std::exception& e) { errorMessage = e.what(); return 0; }
    catch (...) { errorMessage = "Unexpected native audio error"; return 0; }
}
Stream& stream() {
    if (!current) throw std::runtime_error("Open the ASIO device first");
    return *current;
}
void configureAudio(Stream& s, int requestedRate, int requestedFrames) {
    ASIOSampleRate rate = 0.;
    s.check(s.driver->getSampleRate(&rate), "ASIO sample rate");
    if (!std::isfinite(rate) || rate <= 0.)
        throw std::runtime_error("Invalid ASIO sample rate");
    if (requestedRate && std::abs(rate - requestedRate) > .01) {
        if (requestedRate < 8000 || requestedRate > 384000)
            throw std::runtime_error("Unsupported requested sample rate: " + std::to_string(requestedRate));
        s.check(s.driver->canSampleRate(requestedRate), "ASIO requested sample rate is unavailable");
        s.rollbackRate = rate;
        s.check(s.driver->setSampleRate(requestedRate), "ASIO set sample rate");
        s.check(s.driver->getSampleRate(&rate), "ASIO verify sample rate");
        if (!std::isfinite(rate) || std::abs(rate - requestedRate) > .01)
            throw std::runtime_error("ASIO did not apply requested sample rate: " + std::to_string(requestedRate));
    }
    if (rate < 8000 || rate > 384000 || std::abs(rate - std::round(rate)) > .01)
        throw std::runtime_error("Unsupported ASIO sample rate");
    s.rate = int(std::round(rate));
    long ins, outs;
    s.check(s.driver->getChannels(&ins,&outs),"ASIO channels");
    if (outs < 2) throw std::runtime_error("The selected ASIO driver needs two output channels");
    auto& sizes = s.sizes;
    s.check(s.driver->getBufferSize(&sizes.min,&sizes.max,&sizes.preferred,&sizes.step),"ASIO buffer sizes");
    s.frames = sizes.choose(requestedFrames);
    for (int c=0; c<2; ++c) {
        ASIOChannelInfo info{};
        info.channel = c;
        s.check(s.driver->getChannelInfo(&info), "ASIO channel info");
        s.formats[c] = format(info.type);
        s.buffers[c].channelNum = c;
    }
    s.callbacks.bufferSwitch = bufferSwitch;
    s.callbacks.bufferSwitchTimeInfo = timeSwitch;
    s.callbacks.sampleRateDidChange = rateChanged;
    s.callbacks.asioMessage = hostMessage;
    s.check(s.driver->createBuffers(s.buffers.data(),2,s.frames,&s.callbacks),"ASIO create buffers");
    s.created = true;
    for (const auto& b : s.buffers)
        if (!b.buffers[0] || !b.buffers[1]) throw std::runtime_error("ASIO returned an empty output buffer");
    s.silence(0); s.silence(1);
    s.ready = s.driver->outputReady() == ASE_OK;
    long inputLatency = 0, outputLatency = -1;
    if (s.driver->getLatencies(&inputLatency,&outputLatency) == ASE_OK) s.latency = outputLatency;
}

void initializeAsio(Stream& s, const std::string& asio, int requestedRate, int requestedFrames) {
    auto available = drivers();
    auto it = std::find_if(available.begin(), available.end(), [&](auto& d){ return d.name == asio; });
    if (it == available.end()) throw std::runtime_error("ASIO driver not found: " + asio);
    HRESULT hr = CoCreateInstance(it->clsid,nullptr,CLSCTX_INPROC_SERVER,it->clsid,reinterpret_cast<void**>(&s.driver));
    if (FAILED(hr)) {
        wchar_t guid[40]{};
        StringFromGUID2(it->clsid, guid, 40);
        const std::wstring key = std::wstring(L"CLSID\\") + guid + L"\\InprocServer32";
        wchar_t module[32768]{};
        DWORD bytes = sizeof(module);
        if (RegGetValueW(HKEY_CLASSES_ROOT, key.c_str(), nullptr, RRF_RT_REG_SZ | RRF_RT_REG_EXPAND_SZ,
                         nullptr, module, &bytes) == ERROR_SUCCESS &&
            GetFileAttributesW(module) == INVALID_FILE_ATTRIBUTES &&
            (GetLastError() == ERROR_FILE_NOT_FOUND || GetLastError() == ERROR_PATH_NOT_FOUND))
            throw std::runtime_error(asio + ": reinstall the x64 ASIO driver. Missing module: " + utf8(module));
        char code[16]{};
        std::snprintf(code, sizeof(code), "0x%08lx", static_cast<unsigned long>(hr));
        throw std::runtime_error(asio + ": cannot open registered x64 ASIO driver (" + code + ")");
    }
    HWND sysRef = appWindow;
    DWORD ownerPid = 0;
    if (sysRef) GetWindowThreadProcessId(sysRef,&ownerPid);
    if (!IsWindow(sysRef) || ownerPid != GetCurrentProcessId()) {
        s.ownedWindow = CreateWindowExW(WS_EX_TOOLWINDOW,L"STATIC",L"Una Corda ASIO",WS_POPUP,
            0,0,1,1,nullptr,nullptr,GetModuleHandleW(nullptr),nullptr);
        sysRef = s.ownedWindow ? s.ownedWindow : GetConsoleWindow();
        if (!sysRef) throw std::runtime_error("Cannot create an ASIO host window");
    }
    if (!s.driver->init(sysRef)) {
        char why[128]{};
        s.driver->getErrorMessage(why);
        why[127] = 0;
        throw std::runtime_error(asio + ": " + why);
    }
    configureAudio(s, requestedRate, requestedFrames);
}

void initialize(Stream& s, std::string asio, std::string midi, int requestedRate, int requestedFrames) {
    if (FAILED(CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED)))
        throw std::runtime_error("Audio requires an STA control thread");
    s.com = true;
    if (asio.rfind("WASAPI: ", 0) == 0) {
        auto render = [](void* owner, float* dest, unsigned count) {
            auto& stream = *static_cast<Stream*>(owner);
            if (count != unsigned(stream.frames) || !stream.enabled.load()) {
                std::fill_n(dest, 2 * count, 0.f);
                if (count != unsigned(stream.frames)) stream.fault.store(5);
                return;
            }
            stream.fill(0);
            for (unsigned i = 0; i < count; ++i) {
                dest[2*i] = stream.wasapiPlanes[i];
                dest[2*i+1] = stream.wasapiPlanes[count+i];
            }
        };
        s.wasapi = std::make_unique<WasapiOutput>(asio, requestedRate, requestedFrames, &s, render,
            [](void* owner){ static_cast<Stream*>(owner)->fault.store(5); });
        s.rate = s.wasapi->rate();
        s.frames = s.wasapi->frames();
        if (s.frames < 1 || s.frames > 32768) throw std::runtime_error("Unsupported WASAPI period size");
        s.sizes = {1,32768,s.frames,1};
        s.wasapiPlanes.resize(2*s.frames);
        for (int c=0; c<2; ++c) {
            s.formats[c] = format(ASIOSTFloat32LSB);
            s.buffers[c].buffers[0] = s.wasapiPlanes.data() + c*s.frames;
        }
    } else {
        initializeAsio(s, asio, requestedRate, requestedFrames);
    }
    if (!midi.empty()) {
        UINT n = midiInGetNumDevs(), id = 0;
        while (id < n && midiName(id) != midi) ++id;
        if (id == n) throw std::runtime_error("MIDI input not connected: " + midi);
        checkMidi(midiInOpen(&s.input,id,reinterpret_cast<DWORD_PTR>(midiCallback),
                            reinterpret_cast<DWORD_PTR>(&s), CALLBACK_FUNCTION | MIDI_IO_STATUS), "Open MIDI input");
    }
}
void start(Stream& s) {
    if (s.started || !s.synth) throw std::runtime_error("Unexpected monitor start state");
    if (s.fault.load()) throw std::runtime_error("ASIO configuration changed; reconnect the device");
    if (s.midiOrigin == Clock::time_point{}) s.midiOrigin = Clock::now();
    s.enabled.store(true);
    try {
        if (s.input && !s.midiStarted) {
            checkMidi(midiInStart(s.input), "Start MIDI input");
            s.midiStarted = true;
        }
        if (s.wasapi) s.wasapi->start();
        else s.check(s.driver->start(), "ASIO start");
        s.started = true;
        s.rollbackRate = 0.;
    } catch (...) { s.enabled.store(false); throw; }
}
} // namespace

const char* live_devices() {
    if (!attempt([] {
        deviceJson = "{\"asio\":[";
        bool comma = false;
        for (auto& name : WasapiOutput::devices()) {
            if (comma) deviceJson += ',';
            deviceJson += quoted(name);
            comma = true;
        }
        for (auto& d : drivers()) {
            if (comma) deviceJson += ',';
            deviceJson += quoted(d.name);
            comma = true;
        }
        deviceJson += "],\"midi\":[";
        for (UINT i=0, n=midiInGetNumDevs(); i<n; ++i) {
            if (i) deviceJson += ',';
            deviceJson += quoted(midiName(i));
        }
        deviceJson += "]}";
    })) return "{\"asio\":[],\"midi\":[]}";
    return deviceJson.c_str();
}
void live_set_window(std::uintptr_t hwnd) { appWindow = reinterpret_cast<HWND>(hwnd); }
int live_open(const char* asio, const char* midi) {
    return live_open_config(asio, midi, 0, 0);
}
int live_open_config(const char* asio, const char* midi, int rate, int frames) {
    return attempt([&] {
        if (current) throw std::runtime_error("An ASIO device is already open");
        current = std::make_unique<Stream>();
        callbackTarget.store(current.get());
        try { initialize(*current, asio ? asio : "", midi ? midi : "", rate, frames); }
        catch (...) { live_stop(); throw; }
    });
}
int live_rate() { return current ? current->rate : 0; }
int live_block() { return current ? current->frames : 0; }
int live_buffer_min() { return current ? current->sizes.min : 0; }
int live_buffer_max() { return current ? current->sizes.max : 0; }
int live_buffer_step() { return current ? current->sizes.step : 0; }
int live_buffer_preferred() { return current ? current->sizes.preferred : 0; }
int live_latency() { return current ? current->latency : -1; }
int live_overloads() { return current ? current->overloads.load() : 0; }
int live_overruns() { return current ? current->overruns.load() : 0; }
int live_clipped_blocks() { return current ? current->clippedBlocks.load(std::memory_order_relaxed) : 0; }
int live_monitor_db(int db) {
    return attempt([&] {
        if (db < -12 || db > 0) throw std::runtime_error("Invalid monitor gain");
        auto& s = stream();
        const float gain = std::pow(10.f, db / 20.f);
        if (!s.started) s.previousGain = gain;
        s.monitorGain.store(gain, std::memory_order_relaxed);
    });
}
int live_fault() { return current ? current->fault.load() : 0; }
const char* live_error() {
    switch (live_fault()) {
        case 1: return "ASIO returned an invalid double-buffer index";
        case 2: return "Overlapping ASIO callbacks; reconnect the device";
        case 3: return "The instrument failed in the ASIO callback";
        case 5: return "WASAPI output changed or disconnected; reconnect the device";
        case 4: return "ASIO settings changed; reconnect the device";
        default: return errorMessage.c_str();
    }
}
int live_start(void* synth) {
    return attempt([&] {
        auto& s = stream();
        if (s.synth || !synth) throw std::runtime_error("Invalid instrument or already monitoring");
        auto* inst = static_cast<Synth*>(synth);
        int outs = inst->outputs();
        if (outs < 2 || outs > 256) throw std::runtime_error("Invalid instrument output channel count");
        if (inst->blockSize() != s.frames) throw std::runtime_error("The instrument must use the ASIO buffer size");
        s.samples.assign(std::size_t(outs)*s.frames,0.f);
        for (int i=0; i<outs; ++i) s.channels.push_back(s.samples.data()+i*s.frames);
        s.synth = inst;
        start(s);
    });
}
int live_suspend() {
    return attempt([] {
        auto& s = stream();
        if (!s.started || s.record.load() || s.playing.load()) throw std::runtime_error("Stop recording or playback first");
        if (s.wasapi) s.wasapi->stop();
        else s.check(s.driver->stop(),"ASIO suspend");
        s.started = false;
        s.enabled.store(false);
        while (s.writers.load()) std::this_thread::yield();
        s.incoming.discard();
        s.screen.incoming.discard();
        s.screen.held.fill(0);
        s.screen.visual.clear();
        s.inputState.reset();
        s.practice.resync.store(true,std::memory_order_release);
    });
}
int live_resume() {
    return attempt([] { auto& s=stream(); s.panic.store(true); start(s); });
}
void live_stop() {
    if (!current) return;
    current->close();
    callbackTarget.store(nullptr);
    current.reset();
}
int live_virtual_key(int pitch,int velocity,double age) {
    return attempt([&]{ stream().screenKey(pitch,velocity,age); });
}
int live_record(int enabled) {
    return attempt([&] {
        auto& s = stream();
        if (!enabled) { s.stopRecording(); return; }
        if (s.record.load() || !s.started || s.playing.load() || s.fault.load())
            throw std::runtime_error("Recording needs active ASIO monitoring and a stopped transport");
        s.recorded.discard();
        s.screen.captured.clear();
        s.dropped.store(0);
        s.completedSeconds = 0.;
        s.seed.reserve(16*(128+4));
        s.seedCursor = 0;
        s.record.store(true);
        s.seedRevision = s.inputState.snapshot(s.seed,s.recordOrigin,s.screen);
        s.recordDeviceOrigin = std::chrono::duration<double>(s.recordOrigin-s.midiOrigin).count();
    });
}
double live_record_seconds() {
    if (!current) return 0.;
    return current->record.load() ? std::chrono::duration<double>(Clock::now()-current->recordOrigin).count()
                                  : current->completedSeconds;
}
int live_dropped() { return current ? current->dropped.load() : 0; }
double live_practice_seconds() {
    if (!current || current->midiOrigin == Clock::time_point{}) return 0.;
    return std::chrono::duration<double>(Clock::now()-current->midiOrigin).count();
}
int live_read_practice(double* seconds, unsigned char* triples, int capacity) {
    if (!current || !seconds || !triples || capacity <= 0) return 0;
    return current->practice.read(current->inputState,current->screen,current->midiOrigin,seconds,triples,capacity);
}
int live_read(double* seconds, unsigned char* triples, int capacity) {
    if (!current || !seconds || !triples || capacity <= 0) return 0;
    auto& s = *current;
    int n = 0;
    auto write = [&](double t, Bytes m) {
        seconds[n] = t;
        triples[3*n] = m.status;
        triples[3*n+1] = m.a;
        triples[3*n+2] = m.b;
        ++n;
    };
    while (s.seedCursor < s.seed.size() && n < capacity) write(0.,s.seed[s.seedCursor++]);
    auto available = s.recorded.available();
    auto& clicks = s.screen.captured;
    while ((available || !clicks.empty()) && n<capacity) {
        if (available && s.recorded.front().revision <= s.seedRevision) {
            s.recorded.pop(); --available; continue;
        }
        if (!clicks.empty() && (!available || clicks.front().seconds < s.recorded.front().deviceSeconds)) {
            const auto e = clicks.front();
            clicks.pop_front();
            write(std::max(0.,e.seconds-s.recordDeviceOrigin),e.msg);
        } else {
            const auto e = s.recorded.pop();
            --available;
            write(std::max(0.,e.deviceSeconds-s.recordDeviceOrigin),e.msg);
        }
    }
    return n;
}
int live_play(const double* seconds, const unsigned char* triples, int count) {
    return attempt([&] {
        auto& s = stream();
        if (!s.started || s.record.load() || s.playing.load() || s.fault.load())
            throw std::runtime_error("Playback needs active ASIO monitoring and a stopped transport");
        if (!seconds || !triples || count < 1 || count > 10000000) throw std::runtime_error("Empty or oversized performance");
        auto next = std::make_unique<Playback>();
        next->events.reserve(count);
        for (int i=0; i<count; ++i) {
            Bytes m{triples[3*i],triples[3*i+1],triples[3*i+2]};
            if (!std::isfinite(seconds[i]) || seconds[i] < 0 || seconds[i] > 2.e9 ||
                (i && seconds[i] < seconds[i-1]) || m.status < 0x80 || m.status >= 0xf0 || m.a >=128 || m.b >=128)
                throw std::runtime_error("Invalid sorted playback events");
            auto frame = std::llround(seconds[i]*s.rate);
            if (i >= int(playPerBlock) && frame - next->events[i-playPerBlock].frame < s.frames)
                throw std::runtime_error("MIDI event density exceeds the live playback capacity");
            next->events.push_back({frame,m});
            next->channels |= 1u << (m.status & 15);
        }
        s.clearSchedule();
        s.scheduleOwner = std::move(next);
        s.playPosition.store(0);
        s.schedule.store(s.scheduleOwner.get());
        s.playing.store(true);
    });
}
void live_cancel_play() {
    if (!current || !current->playing.load()) return;
    auto channels = current->scheduleOwner->channels;
    current->clearSchedule();
    current->cancelledChannels.fetch_or(channels);
}
int live_playing() { return current && current->playing.load(); }
double live_position() { return current && current->rate ? double(current->playPosition.load())/current->rate : 0.; }
