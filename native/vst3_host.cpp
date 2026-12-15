#include "vst3_host.h"
#include "steinberg/vst3_c_api.h"
#include <windows.h>
#include <algorithm>
#include <array>
#include <atomic>
#include <bitset>
#include <cstring>
#include <limits>
#include <stdexcept>
#include <string>
#include <unordered_map>

namespace {
using Result = Steinberg_tresult;
using Id = Steinberg_Vst_ParamID;
using Event = Steinberg_Vst_Event;
using View = Steinberg_IPlugView;
using Rect = Steinberg_ViewRect;
constexpr Result ok = Steinberg_kResultOk, invalid = Steinberg_kInvalidArgument;
constexpr Result unsupported = Steinberg_kNotImplemented;
constexpr size_t stateLimit = 64 * 1024 * 1024;
// Larger than the live engine's maximum input + transport-cleanup packet count.
constexpr int liveCapacity = 16384;

void require(Result result, const char* operation) {
    if (result != ok) throw std::runtime_error(std::string("VST3 ") + operation + " failed (" + std::to_string(result) + ")");
}
template<class Function> Function moduleFunction(HMODULE module, const char* name) {
    auto address = GetProcAddress(module, name);
    Function function;
    static_assert(sizeof(function) == sizeof(address));
    std::memcpy(&function, &address, sizeof(function));
    return function;
}
template<class T> void release(T*& p) {
    if (p) { p->lpVtbl->release(p); p = nullptr; }
}
template<class T, class U> T* query(U* p, const char* iid) {
    void* iface = nullptr;
    if (p) p->lpVtbl->queryInterface(p, iid, &iface);
    return static_cast<T*>(iface);
}

// These interfaces are owned by the host, and outlive the plugin objects that
// use them. Streams and event lists are borrowed only during synchronous calls.
uint32_t retain(void*) { return 1; }
template<const char* InterfaceId>
Result identify(void* self, const char* iid, void** out) {
    *out = nullptr;
    if (memcmp(iid, InterfaceId, 16) && memcmp(iid, Steinberg_FUnknown_iid, 16))
        return Steinberg_kNoInterface;
    *out = self;
    return ok;
}

struct Host : Steinberg_Vst_IHostApplication {
    Host() { lpVtbl = &table; }
    inline static Steinberg_Vst_IHostApplicationVtbl table{
        identify<Steinberg_Vst_IHostApplication_iid>, retain, retain,
        [](void*, char16_t* name) -> Result { std::copy_n(u"Una Corda Studio", 16 + 1, name); return ok; },
        [](void*, char*, char*, void** out) -> Result { *out = nullptr; return Steinberg_kNoInterface; }
    };
};

struct Frame : Steinberg_IPlugFrame {
    HWND window{};
    Frame() { lpVtbl = &table; }
    static Result resize(void* p, View* view, Rect* r) {
        if (!view || !r) return invalid;
        const int w = r->right - r->left, h = r->bottom - r->top;
        if (w < 1 || h < 1 || w > 8192 || h > 8192) return invalid;
        HWND hwnd = static_cast<Frame*>(p)->window;
        RECT outer{0, 0, w, h};
        AdjustWindowRectEx(&outer, GetWindowLongW(hwnd, GWL_STYLE), FALSE, GetWindowLongW(hwnd, GWL_EXSTYLE));
        SetWindowPos(hwnd, nullptr, 0, 0, outer.right - outer.left, outer.bottom - outer.top,
                     SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE);
        return view->lpVtbl->onSize(view, r);
    }
    inline static Steinberg_IPlugFrameVtbl table{identify<Steinberg_IPlugFrame_iid>, retain, retain, resize};
};

struct Stream : Steinberg_IBStream {
    std::vector<char> bytes;
    int64_t at = 0;
    Stream() { lpVtbl = &table; }
    static Result read(void* p, void* dst, int32_t n, int32_t* readCount) {
        auto& s = *static_cast<Stream*>(p);
        if (readCount) *readCount = 0;
        if (n < 0 || (!dst && n)) return invalid;
        int count = static_cast<int>(std::min<int64_t>(n, std::max<int64_t>(0, int64_t(s.bytes.size()) - s.at)));
        if (count) std::memcpy(dst, s.bytes.data() + s.at, count);
        s.at += count;
        if (readCount) *readCount = count;
        return count == n ? ok : Steinberg_kResultFalse;
    }
    static Result write(void* p, void* src, int32_t n, int32_t* written) {
        auto& s = *static_cast<Stream*>(p);
        if (written) *written = 0;
        if (n < 0 || (!src && n) || s.at + n > int64_t(stateLimit)) return invalid;
        try {
            if (s.at + n > int64_t(s.bytes.size())) s.bytes.resize(s.at + n);
        } catch (...) { return Steinberg_kOutOfMemory; }
        if (n) std::memcpy(s.bytes.data() + s.at, src, n);
        s.at += n;
        if (written) *written = n;
        return ok;
    }
    static Result seek(void* p, int64_t pos, int32_t mode, int64_t* result) {
        auto& s = *static_cast<Stream*>(p);
        if (mode < 0 || mode > 2) return invalid;
        int64_t base = mode == 0 ? 0 : mode == 1 ? s.at : int64_t(s.bytes.size());
        if (pos < -base || pos > int64_t(stateLimit) - base) return invalid;
        s.at = base + pos;
        if (result) *result = s.at;
        return ok;
    }
    inline static Steinberg_IBStreamVtbl table{identify<Steinberg_IBStream_iid>, retain, retain,
        read, write, seek, [](void* p, int64_t* pos) -> Result {
            if (!pos) return invalid;
            *pos = static_cast<Stream*>(p)->at;
            return ok;
        }};
};

struct Events : Steinberg_Vst_IEventList {
    std::vector<Event> notes;
    Events() { lpVtbl = &table; notes.reserve(liveCapacity + 16*128); }
    inline static Steinberg_Vst_IEventListVtbl table{identify<Steinberg_Vst_IEventList_iid>, retain, retain,
        [](void* p) -> int32_t { return int(static_cast<Events*>(p)->notes.size()); },
        [](void* p, int32_t i, Event* event) -> Result {
            const auto& list = static_cast<Events*>(p)->notes;
            if (!event || i < 0 || size_t(i) >= list.size()) return invalid;
            *event = list[i];
            return ok;
        },
        [](void*, Event*) -> Result { return unsupported; }};
    void append(const MidiPacket& m) {
        Event e{};
        e.sampleOffset = m.offset;
        const auto ch = int16_t(m.status & 15), pitch = int16_t(m.a);
        const float value = m.b / 127.f;
        if ((m.status >> 4) == 9 && m.b) {
            e.type = Steinberg_Vst_Event_EventTypes_kNoteOnEvent;
            e.Steinberg_Vst_Event_noteOn = {ch, pitch, 0.f, value, 0, -1};
        } else if ((m.status >> 4) == 10) {
            e.type = Steinberg_Vst_Event_EventTypes_kPolyPressureEvent;
            e.Steinberg_Vst_Event_polyPressure = {ch, pitch, value, -1};
        } else {
            e.type = Steinberg_Vst_Event_EventTypes_kNoteOffEvent;
            e.Steinberg_Vst_Event_noteOff = {ch, pitch, value, -1, 0.f};
        }
        notes.push_back(e);
    }
};

struct Point { int offset; double value; };
struct Queue : Steinberg_Vst_IParamValueQueue {
    Id id{};
    int count = 0, filled = 0;
    Point* points = nullptr;
    explicit Queue(Id param) : id(param) { lpVtbl = &table; }
    inline static Steinberg_Vst_IParamValueQueueVtbl table{identify<Steinberg_Vst_IParamValueQueue_iid>, retain, retain,
        [](void* p) { return static_cast<Queue*>(p)->id; },
        [](void* p) { return static_cast<Queue*>(p)->count; },
        [](void* p, int32_t i, int32_t* offset, double* value) -> Result {
            auto& q = *static_cast<Queue*>(p);
            if (!offset || !value || i < 0 || i >= q.count) return invalid;
            *offset = q.points[i].offset;
            *value = q.points[i].value;
            return ok;
        },
        [](void*, int32_t, double, int32_t*) -> Result { return unsupported; }};
};

struct Changes : Steinberg_Vst_IParameterChanges {
    struct Change { int slot; Point point; };
    std::vector<Queue> queues;
    std::unordered_map<Id, int> slotById;
    std::vector<int> active;
    std::vector<Change> pending;
    std::vector<Point> grouped;
    Changes() { lpVtbl = &table; pending.reserve(liveCapacity + 1024); grouped.reserve(liveCapacity + 1024); }
    int registerParam(Id id) {
        auto [it, added] = slotById.emplace(id, int(queues.size()));
        if (added) queues.emplace_back(id);
        return it->second;
    }
    void clear() {
        for (auto slot : active) queues[slot].count = queues[slot].filled = 0;
        active.clear();
        pending.clear();
    }
    void add(int slot, int offset, double value) {
        if (slot < 0) return;
        if (queues[slot].count++ == 0) active.push_back(slot);
        pending.push_back({slot, {offset, value}});
    }
    void group() {
        grouped.resize(pending.size());
        size_t begin = 0;
        for (int slot : active) {
            queues[slot].points = grouped.data() + begin;
            begin += queues[slot].count;
        }
        for (auto& c : pending) {
            auto& q = queues[c.slot];
            q.points[q.filled++] = c.point;
        }
    }
    inline static Steinberg_Vst_IParameterChangesVtbl table{identify<Steinberg_Vst_IParameterChanges_iid>, retain, retain,
        [](void* p) -> int32_t { return int(static_cast<Changes*>(p)->active.size()); },
        [](void* p, int32_t i) -> Steinberg_Vst_IParamValueQueue* {
            auto& s = *static_cast<Changes*>(p);
            return i >= 0 && size_t(i) < s.active.size() ? &s.queues[s.active[i]] : nullptr;
        },
        [](void*, const Id*, int32_t*) -> Steinberg_Vst_IParamValueQueue* { return nullptr; }};
};

struct Handler : Steinberg_Vst_IComponentHandler {
    struct Edit { Id id; double value; };
    std::array<Edit, 1024> edits{};
    std::atomic<unsigned> read{0}, written{0};
    Handler() { lpVtbl = &table; }
    static Result perform(void* p, Id id, double value) {
        auto& h = *static_cast<Handler*>(p);
        unsigned end = h.written.load(std::memory_order_relaxed);
        if (end - h.read.load(std::memory_order_acquire) >= h.edits.size()) return Steinberg_kResultFalse;
        h.edits[end % h.edits.size()] = {id, value};
        h.written.store(end + 1, std::memory_order_release);
        return ok;
    }
    void drain(Changes& changes) {
        auto i = read.load(std::memory_order_relaxed), end = written.load(std::memory_order_acquire);
        for (; i != end; ++i) {
            auto edit = edits[i % edits.size()];
            auto it = changes.slotById.find(edit.id);
            if (it != changes.slotById.end()) changes.add(it->second, 0, edit.value);
        }
        read.store(end, std::memory_order_release);
    }
    inline static Steinberg_Vst_IComponentHandlerVtbl table{identify<Steinberg_Vst_IComponentHandler_iid>, retain, retain,
        [](void*, Id) -> Result { return ok; }, perform, [](void*, Id) -> Result { return ok; },
        [](void*, int32_t) -> Result { return unsupported; }};
};
}

struct Vst3Host::Impl {
    HMODULE module{};
    bool moduleReady = false, initialized = false, separateController = false, attached = false;
    bool connectedComponent = false, connectedController = false, active = false, processing = false;
    Steinberg_IPluginFactory* factory{};
    Steinberg_Vst_IComponent* component{};
    Steinberg_Vst_IAudioProcessor* processor{};
    Steinberg_Vst_IEditController* controller{};
    Steinberg_Vst_IConnectionPoint *componentPoint{}, *controllerPoint{};
    View* view{};
    Host host;
    Frame frame;
    Handler handler;
    Events events;
    Changes changes;
    std::array<std::array<int, 131>, 16> mapping{};
    std::array<std::bitset<128>, 16> held{};
    Steinberg_Vst_ProcessData data{};
    Steinberg_Vst_ProcessContext context{};
    Steinberg_Vst_AudioBusBuffers output{};
    int rate, block, mode = -1;

    Impl(int r, int b) : rate(r), block(b) {}
    ~Impl() {
        if (processing) processor->lpVtbl->setProcessing(processor, false);
        if (active) component->lpVtbl->setActive(component, false);
        if (attached) view->lpVtbl->removed(view);
        if (view) view->lpVtbl->setFrame(view, nullptr);
        release(view);
        if (controller) controller->lpVtbl->setComponentHandler(controller, nullptr);
        if (connectedController) controllerPoint->lpVtbl->disconnect(controllerPoint, componentPoint);
        if (connectedComponent) componentPoint->lpVtbl->disconnect(componentPoint, controllerPoint);
        release(controllerPoint);
        release(componentPoint);
        if (separateController) controller->lpVtbl->terminate(controller);
        release(controller);
        release(processor);
        if (initialized) component->lpVtbl->terminate(component);
        release(component);
        release(factory);
        if (moduleReady) {
            auto exit = moduleFunction<bool(*)()>(module, "ExitDll");
            if (exit) exit();
        }
        if (module) FreeLibrary(module);
    }
    void open(const wchar_t* path, HWND window) {
        frame.window = window;
        module = LoadLibraryExW(path, nullptr, LOAD_WITH_ALTERED_SEARCH_PATH);
        if (!module) throw std::runtime_error("Cannot load the x64 Synchron Pianos VST3 module");
        auto init = moduleFunction<bool(*)()>(module, "InitDll");
        if (init && !init()) throw std::runtime_error("VST3 module initialization failed");
        moduleReady = true;
        auto getFactory = moduleFunction<Steinberg_IPluginFactory*(*)()>(module, "GetPluginFactory");
        if (!getFactory || !(factory = getFactory())) throw std::runtime_error("Missing VST3 plugin factory");
        auto* contextHost = reinterpret_cast<Steinberg_FUnknown*>(static_cast<Steinberg_Vst_IHostApplication*>(&host));
        auto* f3 = query<Steinberg_IPluginFactory3>(factory, Steinberg_IPluginFactory3_iid);
        if (f3) { f3->lpVtbl->setHostContext(f3, contextHost); release(f3); }
        for (int i = 0; i < factory->lpVtbl->countClasses(factory); ++i) {
            Steinberg_PClassInfo info{};
            if (factory->lpVtbl->getClassInfo(factory, i, &info) != ok || std::strcmp(info.category, "Audio Module Class")) continue;
            void* ptr{};
            require(factory->lpVtbl->createInstance(factory, info.cid, Steinberg_Vst_IComponent_iid, &ptr), "create component");
            component = static_cast<Steinberg_Vst_IComponent*>(ptr);
            break;
        }
        if (!component) throw std::runtime_error("Missing VST3 instrument component");
        require(component->lpVtbl->initialize(component, contextHost), "initialize component");
        initialized = true;
        processor = query<Steinberg_Vst_IAudioProcessor>(component, Steinberg_Vst_IAudioProcessor_iid);
        if (!processor) throw std::runtime_error("Missing VST3 audio processor");
        controller = query<Steinberg_Vst_IEditController>(component, Steinberg_Vst_IEditController_iid);
        if (!controller) {
            Steinberg_TUID id{};
            require(component->lpVtbl->getControllerClassId(component, id), "controller class");
            void* ptr{};
            require(factory->lpVtbl->createInstance(factory, id, Steinberg_Vst_IEditController_iid, &ptr), "create controller");
            controller = static_cast<Steinberg_Vst_IEditController*>(ptr);
            require(controller->lpVtbl->initialize(controller, contextHost), "initialize controller");
            separateController = true;
        }
        controller->lpVtbl->setComponentHandler(controller, &handler);
        if (separateController) {
            componentPoint = query<Steinberg_Vst_IConnectionPoint>(component, Steinberg_Vst_IConnectionPoint_iid);
            controllerPoint = query<Steinberg_Vst_IConnectionPoint>(controller, Steinberg_Vst_IConnectionPoint_iid);
            if (componentPoint && controllerPoint) {
                connectedComponent = componentPoint->lpVtbl->connect(componentPoint, controllerPoint) == ok;
                connectedController = controllerPoint->lpVtbl->connect(controllerPoint, componentPoint) == ok;
            }
        }
        using namespace std;
        const auto audio = Steinberg_Vst_MediaTypes_kAudio, event = Steinberg_Vst_MediaTypes_kEvent;
        const auto in = Steinberg_Vst_BusDirections_kInput, out = Steinberg_Vst_BusDirections_kOutput;
        int buses = component->lpVtbl->getBusCount(component, audio, out);
        if (buses < 1 || buses > 128 || component->lpVtbl->getBusCount(component, audio, in) != 0)
            throw runtime_error("Expected a VST3 piano with a stereo main output");
        Steinberg_Vst_SpeakerArrangement speakers{};
        require(processor->lpVtbl->getBusArrangement(processor, out, 0, &speakers), "main bus arrangement");
        if (speakers != 3) throw runtime_error("VST3 main output is not stereo");
        require(component->lpVtbl->activateBus(component, audio, out, 0, true), "activate stereo output");
        for (int i = 1; i < buses; ++i) component->lpVtbl->activateBus(component, audio, out, i, false);
        require(component->lpVtbl->activateBus(component, event, in, 0, true), "activate event input");
        require(processor->lpVtbl->canProcessSampleSize(processor, Steinberg_Vst_SymbolicSampleSizes_kSample32), "32-bit audio");
        output.numChannels = 2;
        data.numOutputs = 1;
        data.outputs = &output;
        data.inputEvents = &events;
        data.inputParameterChanges = &changes;
        context.sampleRate = rate;
        data.processContext = &context;

        view = controller->lpVtbl->createView(controller, "editor");
        if (!view) throw runtime_error("VST3 piano editor unavailable");
        view->lpVtbl->setFrame(view, &frame);
        require(view->lpVtbl->attached(view, window, "HWND"), "attach editor");
        attached = true;
        Rect bounds{};
        if (view->lpVtbl->getSize(view, &bounds) == ok) Frame::resize(&frame, view, &bounds);
    }
    void mapParameters() {
        int count = controller->lpVtbl->getParameterCount(controller);
        for (int i = 0; i < count; ++i) {
            Steinberg_Vst_ParameterInfo info{};
            if (controller->lpVtbl->getParameterInfo(controller, i, &info) == ok) changes.registerParam(info.id);
        }
        auto* midi = query<Steinberg_Vst_IMidiMapping>(controller, Steinberg_Vst_IMidiMapping_iid);
        for (int ch = 0; ch < 16; ++ch) {
            mapping[ch].fill(-1);
            for (int cc = 0; midi && cc < int(mapping[ch].size()); ++cc) {
                Id id{};
                if (midi->lpVtbl->getMidiControllerAssignment(midi, 0, ch, cc, &id) == ok)
                    mapping[ch][cc] = changes.registerParam(id);
            }
        }
        release(midi);
        changes.active.reserve(changes.queues.size());
        if (mapping[0][64] < 0) throw PluginIncompatible("VST3 piano does not expose a sustain pedal mapping");
    }
    void prepare(int newMode) {
        if (newMode == mode && processing) return;
        if (processing) { processor->lpVtbl->setProcessing(processor, false); processing = false; }
        if (active) { require(component->lpVtbl->setActive(component, false), "deactivate"); active = false; }
        Steinberg_Vst_ProcessSetup setup{newMode, Steinberg_Vst_SymbolicSampleSizes_kSample32, block, double(rate)};
        require(processor->lpVtbl->setupProcessing(processor, &setup), "processing setup");
        require(component->lpVtbl->setActive(component, true), "activate");
        active = true;
        auto res = processor->lpVtbl->setProcessing(processor, true);
        if (res != unsupported) require(res, "start processing");
        processing = true;
        data.processMode = mode = newMode;
    }
    void render(float** buffers, int frames, const MidiPacket* packets, int count) {
        events.notes.clear();
        changes.clear();
        handler.drain(changes);
        for (int i = 0; i < count; ++i) {
            const auto& m = packets[i];
            if (m.a > 127 || m.b > 127) continue;
            int kind = m.status >> 4, ch = m.status & 15;
            if (kind == 8 || kind == 9 || kind == 10) {
                events.append(m);
                if (kind != 10) held[ch].set(m.a, kind == 9 && m.b != 0);
            } else if (kind >= 11 && kind <= 14) {
                int cc = kind == 11 ? m.a : kind == 12 ? 130 : kind == 13 ? 128 : 129;
                double value = kind == 14 ? (m.a + 128 * m.b) / 16383. : (kind == 11 ? m.b : m.a) / 127.;
                changes.add(mapping[ch][cc], m.offset, value);
                if (kind == 11 && (cc == 120 || cc >= 123)) {
                    for (int k = 0; k < 128; ++k) if (held[ch].test(k))
                        events.append({m.offset, static_cast<unsigned char>(0x80 | ch), static_cast<unsigned char>(k), 0});
                    held[ch].reset();
                }
            }
        }
        changes.group();
        data.numSamples = frames;
        output.Steinberg_Vst_AudioBusBuffers_channelBuffers32 = buffers;
        output.silenceFlags = 0;
        require(processor->lpVtbl->process(processor, &data), "process audio");
        for (int ch = 0; ch < 2; ++ch)
            if (output.silenceFlags & (1u << ch)) std::fill_n(buffers[ch], frames, 0.f);
        context.projectTimeSamples += frames;
    }
};

Vst3Host::Vst3Host(const wchar_t* module, void* hwnd, int rate, int block)
    : impl(std::make_unique<Impl>(rate, block)) {
    try { impl->open(module, static_cast<HWND>(hwnd)); }
    catch (const std::runtime_error& e) { throw PluginIncompatible(e.what()); }
}
Vst3Host::~Vst3Host() = default;
void Vst3Host::loadState(const std::vector<char>& bytes) {
    // A fresh factory browser instance uses the instrument's own initial state.
    if (!bytes.empty()) {
        Stream stream;
        stream.bytes = bytes;
        require(impl->component->lpVtbl->setState(impl->component, &stream), "load Synchron preset");
        stream.at = 0;
        impl->controller->lpVtbl->setComponentState(impl->controller, &stream);
    }
    impl->mapParameters();
}
std::vector<char> Vst3Host::state() {
    Stream stream;
    require(impl->component->lpVtbl->getState(impl->component, &stream), "save Synchron preset");
    // Synchron accepts its native preset when loading, but prepends "Size" and
    // a little-endian payload length when saving through the VST3 component.
    // Strip this envelope for interoperability with the standalone piano and VST2.
    auto& bytes = stream.bytes;
    if (bytes.size() >= 4 && !std::memcmp(bytes.data(), "Size", 4)) {
        uint32_t length = 0;
        if (bytes.size() >= 8) std::memcpy(&length, bytes.data() + 4, sizeof(length));
        if (!length || bytes.size() - 8 != length) throw std::runtime_error("Incomplete VST3 preset state");
        bytes.erase(bytes.begin(), bytes.begin() + 8);
    }
    if (bytes.empty()) throw std::runtime_error("VST3 returned an empty preset");
    return std::move(stream.bytes);
}
void Vst3Host::prepare(bool offline) {
    try { impl->prepare(offline ? Steinberg_Vst_ProcessModes_kOffline : Steinberg_Vst_ProcessModes_kRealtime); }
    catch (const std::runtime_error& e) { throw PluginIncompatible(e.what()); }
}
void Vst3Host::process(float** channels, int frames, const MidiPacket* packets, int count) {
    impl->render(channels, frames, packets, count);
}
