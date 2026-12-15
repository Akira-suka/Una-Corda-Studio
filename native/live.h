#pragma once
#include <cstdint>

// All control calls are serialized on the GUI thread that opened the device.
// UTF-8 strings are owned by the DLL. 1 means success for control operations.
#define LIVE_API extern "C" __declspec(dllexport)
LIVE_API const char* live_devices();
LIVE_API const char* live_error();
LIVE_API void live_set_window(std::uintptr_t hwnd);
LIVE_API int live_open(const char* asio, const char* midi);
// Zero uses the current device sample rate or its recommended buffer length.
LIVE_API int live_open_config(const char* asio, const char* midi, int rate, int frames);
LIVE_API int live_rate();
LIVE_API int live_block();
LIVE_API int live_buffer_min();
LIVE_API int live_buffer_max();
LIVE_API int live_buffer_step();
LIVE_API int live_buffer_preferred();
LIVE_API int live_latency();
LIVE_API int live_start(void* synth);
LIVE_API int live_suspend();
LIVE_API int live_resume();
LIVE_API void live_stop();
LIVE_API int live_fault();
LIVE_API int live_overloads();
LIVE_API int live_overruns();
// Stereo blocks with at least one sample clipped to full scale or replaced due to NaN/Inf.
LIVE_API int live_clipped_blocks();
LIVE_API int live_monitor_db(int db);
LIVE_API int live_record(int enabled);
// Age since the UI received the gesture. Recording uses its original time;
// sound is rendered at offset zero in the first available ASIO block.
LIVE_API int live_virtual_key(int pitch, int velocity, double age);
LIVE_API double live_record_seconds();
LIVE_API int live_read(double* seconds, unsigned char* triples, int capacity);
LIVE_API int live_dropped();
// Display events use the device epoch and span recording start/stop.
LIVE_API double live_practice_seconds();
LIVE_API int live_read_practice(double* seconds, unsigned char* triples, int capacity);
LIVE_API int live_play(const double* seconds, const unsigned char* triples, int count);
LIVE_API void live_cancel_play();
LIVE_API int live_playing();
LIVE_API double live_position();
