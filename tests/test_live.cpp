// Test the production WinMM receiver and ASIO buffer callback without taking
// a hardware driver. Link this translation unit alone; Synth is a test double.
#include "../native/live.cpp"
#include <cassert>
#include <iostream>
#include <limits>

struct Synth::Impl {};
Synth::Synth(const wchar_t*,const wchar_t*,int,int,bool) {}
Synth::~Synth() = default;
int Synth::outputs() const noexcept { return 2; }
bool Synth::isSoundFont() const noexcept { return true; }
int Synth::blockSize() const noexcept { return 64; }
namespace {
std::vector<MidiPacket> observed;
std::array<float,2> synthLevel{};
int calls = 0;
}
void Synth::process(float** dest,int frames,const MidiPacket* events,int count) {
    ++calls;
    observed.insert(observed.end(),events,events+count);
    std::fill_n(dest[0],frames,synthLevel[0]);
    std::fill_n(dest[1],frames,synthLevel[1]);
    for (int i=0; i<count; ++i) if ((events[i].status & 0xf0) == 0x90 && events[i].b) {
        dest[0][events[i].offset] = events[i].b / 128.f;
        dest[1][events[i].offset] = -dest[0][events[i].offset];
    }
}
namespace {
// Test control-thread negotiation without opening an installed ASIO device.
struct ConfigDriver : IASIO {
    double rate = 44100;
    int rateWrites = 0, createdFrames = 0;
    bool rejectBuffers = false, ignoreRate = false, rejectStart = false;
    std::array<std::array<std::array<float,256>,2>,2> outputs{};
    HRESULT STDMETHODCALLTYPE QueryInterface(REFIID, void**) override { return E_NOINTERFACE; }
    ULONG STDMETHODCALLTYPE AddRef() override { return 1; }
    ULONG STDMETHODCALLTYPE Release() override { return 1; }
    ASIOBool init(void*) override { return ASIOTrue; }
    void getDriverName(char* name) override { *name = 0; }
    long getDriverVersion() override { return 1; }
    void getErrorMessage(char* text) override { *text = 0; }
    ASIOError start() override { return rejectStart ? ASE_HWMalfunction : ASE_OK; }
    ASIOError stop() override { return ASE_OK; }
    ASIOError getChannels(long* in, long* out) override { *in = 0; *out = 2; return ASE_OK; }
    ASIOError getLatencies(long* in, long* out) override { *in = 0; *out = createdFrames; return ASE_OK; }
    ASIOError getBufferSize(long* lo, long* hi, long* preferred, long* step) override {
        *lo = 32; *hi = 256; *preferred = 128; *step = -1; return ASE_OK;
    }
    ASIOError canSampleRate(ASIOSampleRate value) override {
        return value == 44100 || value == 48000 ? ASE_OK : ASE_NoClock;
    }
    ASIOError getSampleRate(ASIOSampleRate* value) override { *value = rate; return ASE_OK; }
    ASIOError setSampleRate(ASIOSampleRate value) override {
        // Buffer disposal must precede rollback.
        if (createdFrames) return ASE_InvalidMode;
        ++rateWrites;
        if (!ignoreRate) rate = value;
        return ASE_OK;
    }
    ASIOError getClockSources(ASIOClockSource*, long*) override { return ASE_NotPresent; }
    ASIOError setClockSource(long) override { return ASE_NotPresent; }
    ASIOError getSamplePosition(ASIOSamples*, ASIOTimeStamp*) override { return ASE_NotPresent; }
    ASIOError getChannelInfo(ASIOChannelInfo* info) override { info->type = ASIOSTFloat32LSB; return ASE_OK; }
    ASIOError createBuffers(ASIOBufferInfo* buffers, long channels, long frames, ASIOCallbacks*) override {
        if (rejectBuffers) return ASE_InvalidMode;
        assert(channels == 2 && frames <= 256);
        for (int ch=0; ch<2; ++ch) for (int i=0; i<2; ++i)
            buffers[ch].buffers[i] = outputs[ch][i].data();
        createdFrames = frames;
        return ASE_OK;
    }
    ASIOError disposeBuffers() override { createdFrames = 0; return ASE_OK; }
    ASIOError controlPanel() override { return ASE_NotPresent; }
    ASIOError future(long, void*) override { return ASE_NotPresent; }
    ASIOError outputReady() override { return ASE_NotPresent; }
};

void audioConfiguration() {
    const BufferSizes fixed{64,64,64,0}, stepped{32,256,64,16}, doubled{48,384,96,-1};
    assert(fixed.choose(0)==64 && stepped.choose(80)==80 && doubled.choose(192)==192);
    assert(!attempt([&]{ fixed.choose(128); }) && !attempt([&]{ stepped.choose(78); })
        && !attempt([&]{ doubled.choose(144); }) && !attempt([&]{ fixed.choose(-1); }));
    ConfigDriver driver;
    auto open = [&](int rate, int frames) {
        current = std::make_unique<Stream>();
        current->driver = &driver;
        return attempt([&]{ configureAudio(*current, rate, frames); });
    };
    Synth synth(nullptr,nullptr,48000,64);
    assert(open(0,0) && live_rate()==44100 && live_block()==128 && driver.createdFrames==128);
    assert(live_buffer_min()==32 && live_buffer_max()==256 && live_buffer_preferred()==128 && live_buffer_step()==-1);
    live_stop();
    assert(driver.rateWrites==0 && live_buffer_min()==0);
    assert(!open(96000,64)); // Unsupported clock, no rate write.
    live_stop();
    assert(driver.rateWrites==0);
    driver.ignoreRate = true;
    assert(!open(48000,64)); // A driver can acknowledge a setting it didn't apply.
    live_stop();
    assert(driver.rate==44100 && driver.rateWrites==1);
    driver.ignoreRate = false;
    driver.rejectBuffers = true;
    assert(!open(48000,64) && driver.rate==48000);
    live_stop();
    assert(driver.rate==44100);
    driver.rejectBuffers = false;
    assert(open(48000,64) && live_latency()==64);
    live_stop(); // The VST loader failed before live_start.
    assert(driver.rate==44100);
    driver.rejectStart = true;
    assert(open(48000,64) && !live_start(&synth));
    live_stop();
    assert(driver.rate==44100);
    driver.rejectStart = false;
    assert(open(48000,64) && driver.createdFrames==64 && live_start(&synth));
    live_stop();
    assert(driver.rate==48000);
}

struct Fixture {
    Synth synth{nullptr,nullptr,48000,64};
    std::array<std::array<float,64>,2> work{};
    std::array<std::array<std::array<float,64>,2>,2> output{};
    Fixture() {
        current = std::make_unique<Stream>();
        auto& s = *current;
        s.synth = &synth;
        s.enabled.store(true);
        s.started = true;
        s.rate = 48000;
        s.frames = 64;
        s.input = reinterpret_cast<HMIDIIN>(1); // Flag only; no native device opened.
        s.midiOrigin = Clock::now() - std::chrono::milliseconds(100);
        for (int c=0; c<2; ++c) {
            s.channels.push_back(work[c].data());
            s.formats[c] = format(ASIOSTFloat32LSB);
            for (int slot=0; slot<2; ++slot) s.buffers[c].buffers[slot] = output[c][slot].data();
        }
        observed.clear();
        synthLevel.fill(0.f);
        calls = 0;
    }
    ~Fixture() {
        current.reset();
    }
    void receive(u8 status,u8 a,u8 b,DWORD timestamp) {
        current->receive(MIM_DATA,DWORD(status) | (DWORD(a)<<8) | (DWORD(b)<<16),timestamp);
    }
};
void outputClipping() {
    Fixture f;
    synthLevel = {1.f,-1.f};
    current->fill(0);
    assert(live_clipped_blocks()==0 && f.output[0][0][0]==1.f && f.output[1][0][0]==-1.f);
    synthLevel = {1.25f,-1.5f};
    current->fill(1);
    assert(live_clipped_blocks()==1 && f.output[0][1][63]==1.f && f.output[1][1][63]==-1.f);
    synthLevel = {.25f,std::numeric_limits<float>::quiet_NaN()};
    current->fill(0);
    assert(live_clipped_blocks()==2 && f.output[0][0][0]==.25f && f.output[1][0][0]==0.f);
    synthLevel = {0.f,.25f};
    current->fill(1);
    assert(live_clipped_blocks()==2 && f.output[0][1][0]==0.f && f.output[1][1][0]==.25f);

    // Check the integer path too, including rounding at full scale and non-finite input.
    const float samples[] = {-2.f,-1.f,-.5f,0.f,.5f,1.f,1.5f,std::numeric_limits<float>::infinity()};
    std::array<int16_t,8> pcm{};
    assert(copyChannel(reinterpret_cast<u8*>(pcm.data()), format(ASIOSTInt16LSB), samples, pcm.size()));
    const std::array<int16_t,8> expected = {-32768,-32768,-16384,0,16384,32767,32767,0};
    assert(pcm==expected);

    // Ramp once on both channels, then apply headroom before the output meter and clamp.
    synthLevel = {1.13365f, -1.13365f};
    assert(live_monitor_db(-3));
    current->fill(0);
    const float peak = 1.13365f * std::pow(10.f, -3.f / 20.f);
    assert(f.output[0][0][0] == 1.f && std::abs(f.output[1][0][63] + peak) < 1e-6f);
    const int clipped = live_clipped_blocks();
    current->fill(1);
    assert(live_clipped_blocks() == clipped && std::abs(f.output[0][1][0] - peak) < 1e-6f);
    assert(!live_monitor_db(1));
}
struct Run { int firstBlock, firstFrame; std::array<float,64> left,right; };
Run runInput(bool recording) {
    Fixture f;
    if (recording) {
        assert(live_record(1));
        // A known MIDI-start epoch allows millisecond timestamp assertions.
        current->recordOrigin = current->midiOrigin + std::chrono::milliseconds(100);
        current->recordDeviceOrigin = .100;
    }
    current->fill(0);
    assert(std::all_of(f.output[0][0].begin(),f.output[0][0].end(),[](float v){return v==0;}));
    f.receive(0x92,61,88,111);
    f.receive(0xb2,64,85,112);
    f.receive(0x82,61,45,116);
    f.receive(0xb2,64,0,119);
    current->fill(1);
    assert(calls==2 && observed.size()==4 && observed[2].b==45);
    assert(observed[0].offset==0 && observed[3].status==0xb2 && observed[3].b==0);
    double seconds[8]{};
    u8 bytes[24]{};
    assert(live_read(seconds,bytes,2)==(recording ? 2 : 0));
    assert(live_record(0));
    f.receive(0x90,60,100,126);
    if (recording) {
        assert(std::abs(seconds[0]-.011)<1e-7 && bytes[2]==88 && bytes[5]==85);
        assert(live_read(seconds,bytes,8)==2);
        assert(std::abs(seconds[1]-.019)<1e-7 && bytes[0]==0x82 && bytes[2]==45 && bytes[3]==0xb2);
    }
    assert(live_read(seconds,bytes,8)==0 && live_dropped()==0);
    auto& left = f.output[0][1];
    int initial = int(std::find_if(left.begin(),left.end(),[](float v){return v!=0;}) - left.begin());
    return {1,initial,left,f.output[1][1]};
}
void playback() {
    Fixture f;
    const double times[] = {0.,63./48000,64./48000,75./48000};
    const u8 bytes[] = {0x90,60,80,0xb0,64,50,0x80,60,20,0xb0,64,0};
    assert(live_play(times,bytes,4) && live_playing());
    assert(!live_record(1));
    current->fill(0);
    assert(live_playing() && observed.size()==2 && observed[1].offset==63);
    current->fill(1);
    assert(!live_playing() && observed[2].offset==0 && observed[3].offset==11);
    assert(observed[4].a==64 && observed.back().a==123); // natural note release and tails
    assert(live_play(times,bytes,4));
    live_cancel_play();
    observed.clear();
    current->fill(0);
    assert(!live_playing() && observed.size()==5 && observed.back().a==120);
}
void playbackLevels() {
    for (bool cancel : {false, true}) {
        Fixture f;
        f.receive(0xb2,7,86,100);
        f.receive(0x92,67,90,101);
        const double times[] = {0.,0.,0.,cancel ? 1. : 0.};
        const u8 events[] = {0xb2,7,0,0xb2,11,0,0xb2,43,20,0xb2,11,0};
        assert(live_play(times,events,4));
        current->fill(0);
        if (cancel) {
            live_cancel_play();
            current->fill(1);
        }
        const int firstReset = cancel ? 5 : 6; // Cancellation skips the last scheduled event.
        assert(observed.size()==std::size_t(firstReset+3));
        const auto* reset = observed.data()+firstReset;
        assert(reset[0].status==0xb2 && reset[0].a==7 && reset[0].b==86);
        assert(reset[1].a==11 && reset[1].b==127);
        assert(reset[2].a==43 && reset[2].b==127);
    }
}
void liveInputDuringTransportChange() {
    Fixture f;
    const double t[] = {0., 0., 1.};
    const u8 m[] = {0x90,48,80,0xb0,64,0,0x80,48,0};
    f.receive(0x90,67,90,100);
    f.receive(0xb0,64,87,101);
    assert(live_play(t,m,3));
    current->fill(0);
    live_cancel_play();
    f.receive(0x90,69,89,102);
    f.receive(0x92,71,75,103);
    observed.clear();
    current->fill(1);
    assert(observed.size()==4);
    assert(observed[0].status==0x80 && observed[0].a==48);
    assert(observed[1].status==0xb0 && observed[1].a==64 && observed[1].b==87);
    assert(observed[2].status==0x90 && observed[2].a==69 && observed[2].offset==0);
    assert(observed[3].status==0x92 && observed[3].a==71 && observed[3].offset==0);
    assert(f.output[0][1][0]==75/128.f);
    // A normal cancellation leaves the physical queue intact. A genuine input
    // error still discards stale events and sends all-sound-off on all channels.
    f.receive(0x90,60,91,104);
    current->receive(MIM_ERROR,0,105);
    observed.clear();
    current->fill(0);
    assert(observed.size()==80 && observed.back().status==0xbf && observed.back().a==120);
}
void screenKeyboard() {
    Fixture f;
    current->input = nullptr;
    current->midiOrigin = Clock::now() - std::chrono::seconds(1);
    auto clickAt = [&](int pitch,int velocity,double seconds) {
        const auto now = std::chrono::duration<double>(Clock::now()-current->midiOrigin).count();
        assert(live_virtual_key(pitch,velocity,now-seconds));
    };
    double times[8]{};
    u8 msg[24]{};
    clickAt(60,80,.2);
    current->fill(0);
    assert(observed.size()==1 && observed[0].offset==0 && f.output[0][0][0]==80/128.f);
    assert(live_record(1)); // No WinMM device, key held across Record.
    assert(live_read(times,msg,8)==1 && times[0]==0 && msg[1]==60 && msg[2]==80);
    current->recordDeviceOrigin=.2; // Known shared device time base.
    observed.clear();
    f.receive(0x92,65,92,250);
    clickAt(60,0,.3);
    f.receive(0x82,65,42,350);
    clickAt(64,96,.4);
    clickAt(64,0,.45);
    current->fill(1);
    assert(observed.size()==5);
    for (const auto& e : observed) assert(e.offset==0);
    assert(f.output[0][1][0]==96/128.f);
    assert(live_record(0) && live_dropped()==0);
    assert(live_read(times,msg,1)==1 && msg[0]==0x92 && msg[1]==65);
    assert(live_read(times,msg,8)==4);
    assert(msg[0]==0x80 && msg[1]==60 && msg[3]==0x82 && msg[5]==42);
    assert(msg[6]==0x90 && msg[7]==64 && msg[8]==96 && msg[9]==0x80);
    assert(std::abs(times[0]-.10)<.002 && std::abs(times[3]-.25)<.002);
    assert(live_read_practice(times,msg,3)==3 && msg[1]==60 && msg[4]==65 && msg[7]==60);
    assert(live_read_practice(times,msg,8)==3 && msg[0]==0x82 && msg[3]==0x90 && msg[6]==0x80);
    assert(live_read_practice(times,msg,8)==0);
    assert(!live_virtual_key(-1,80,0.) && !live_virtual_key(60,128,0.));
    clickAt(60,70,.5);
    f.receive(0xb0,66,127,600);
    clickAt(67,75,.7);
    assert(live_record(1));
    assert(live_read(times,msg,8)==3);
    assert(msg[0]==0x90 && msg[1]==60 && msg[3]==0xb0 && msg[4]==66 && msg[6]==0x90 && msg[7]==67);
    assert(live_record(0));
}
void simultaneousKeyboards() {
    Fixture f;
    assert(live_record(1));
    std::thread winmm([&] {
        for (int i=0; i<100; ++i) {
            f.receive(0x92,71,90,101+i);
            f.receive(0x82,71,22,101+i);
        }
    });
    for (int i=0; i<100; ++i) {
        assert(live_virtual_key(65,84,0.));
        assert(live_virtual_key(65,0,0.));
    }
    winmm.join();
    current->fill(0);
    assert(live_record(0) && live_dropped()==0);
    assert(observed.size()==400);
    double times[41]{};
    u8 msg[123]{};
    int n, physical=0, screen=0;
    double last=0.;
    while ((n=live_read(times,msg,41))>0) for (int i=0; i<n; ++i) {
        assert(times[i]>=last);
        last=times[i];
        if (msg[3*i+1]==71) ++physical;
        if (msg[3*i+1]==65) ++screen;
    }
    assert(physical==200 && screen==200);
}
void heldAtRecordStart() {
    Fixture f;
    f.receive(0xb1,64,92,10);
    f.receive(0xb1,67,32,11);
    f.receive(0x91,68,51,12);
    f.receive(0xb1,66,100,13);
    f.receive(0x91,70,65,14); // This key was struck after sostenuto latched.
    current->fill(0);
    assert(live_record(1));
    observed.clear();
    current->fill(1);
    assert(observed.empty()); // No duplicate attacks or pedal messages on the monitor.
    double times[8]{};
    u8 msg[24]{};
    assert(live_read(times,msg,1)==1 && times[0]==0 && msg[0]==0xb1 && msg[1]==64 && msg[2]==92);
    f.receive(0x81,68,44,127);
    assert(live_record(0));
    assert(live_read(times,msg,8)==5);
    assert(msg[1]==67 && msg[2]==32 && msg[3]==0x91 && msg[4]==68 && msg[5]==51);
    assert(msg[7]==66 && msg[8]==100 && times[2]==0 && msg[9]==0x91 && msg[10]==70 && times[3]==0);
    assert(msg[12]==0x81 && msg[14]==44 && times[4]>0);
}
void practiceAcrossTakes() {
    Fixture f;
    double times[12]{};
    u8 msg[36]{};
    f.receive(0x91,60,84,22);
    f.receive(0x81,60,42,23); // A complete quick tap between two GUI polls.
    assert(live_read(times,msg,12)==0);
    assert(live_record(1));
    f.receive(0xb1,64,79,108);
    f.receive(0x91,62,99,109);
    assert(live_record(0));
    f.receive(0x81,62,37,112);
    f.receive(0xb1,64,0,113);
    assert(live_read_practice(times,msg,12)==6);
    assert(std::abs(times[0]-.022)<1e-8 && std::abs(times[5]-.113)<1e-8);
    assert(msg[2]==84 && msg[5]==42 && msg[8]==79 && msg[14]==37);
    assert(live_read_practice(times,msg,12)==0 && live_practice_seconds()>=.1);
    assert(live_read(times,msg,12)==2 && msg[0]==0xb1 && msg[3]==0x91);
    current->midiOrigin = Clock::now() - std::chrono::milliseconds((1ll<<32)+200);
    f.receive(0x91,68,66,205);
    assert(live_read_practice(times,msg,12)==1);
    assert(std::abs(times[0]-double((1ll<<32)+205)*.001)<1e-7);
}
void stalledPracticeWindow() {
    Fixture f;
    assert(live_record(1));
    f.receive(0x91,44,75,104);
    for (int i=0;i<5000;++i) {
        f.receive(0xb1,64,static_cast<u8>(i%128),105+i/1000);
        if (i%512==0) current->fill(0);
    }
    f.receive(0x81,44,0,112);
    f.receive(0x95,51,85,113);
    assert(live_record(0));
    double times[256]{};
    u8 msg[768]{};
    // Resynchronise across partial reads. New input during the reseed is delivered after it.
    assert(live_read_practice(times,msg,7)==7);
    f.receive(0x85,51,48,115);
    auto count = live_read_practice(times,msg,256);
    assert(count==28); // Remaining 25 reset events, pedal, held key, then the new key release.
    assert(msg[3*25]==0xb1 && msg[3*25+1]==64 && msg[3*25+2]==4999%128);
    assert(msg[3*26]==0x95 && msg[3*26+1]==51 && msg[3*26+2]==85);
    assert(msg[3*27]==0x85 && msg[3*27+2]==48 && live_read_practice(times,msg,256)==0);
    int recorded = 0;
    while ((count=live_read(times,msg,256))>0) recorded+=count;
    assert(recorded==5003 && live_dropped()==0);
    current->receive(MIM_ERROR,0,116);
    assert(live_read_practice(times,msg,256)==32); // All displayed keys and pedals released.
}
}
int main() {
    audioConfiguration();
    outputClipping();
    const auto monitor = runInput(false), record = runInput(true);
    assert(monitor.firstBlock==record.firstBlock && monitor.firstFrame==0 && record.firstFrame==0);
    assert(monitor.left==record.left && monitor.right==record.right && monitor.left[0]!=0.f);
    playback();
    playbackLevels();
    liveInputDuringTransportChange();
    screenKeyboard();
    simultaneousKeyboards();
    heldAtRecordStart();
    practiceAcrossTakes();
    stalledPracticeWindow();
    std::cout << "ASIO configuration fixture OK: buffer negotiation, rate readback and failed-start rollback.\n"
                 "Stereo clip meter OK: output boundaries, non-finite samples and unchanged PCM.\n"
                 "ASIO callback fixture OK: record off/on same first block 1 frame 0; stereo samples identical.\n"
                 "Transport seek kept new physical keys at frame 0 and held keys and pedal state intact.\n"
                 "Screen MIDI: first available block frame 0, taps, held-at-record, shared device timestamps and capture without a hardware MIDI input passed.\n"
                 "Practice capture across takes, timestamp wrap, visual overload recovery and independent recording passed.\n";
}
