// Optional waterfall renderer. Only the Tk thread owns these HWNDs and D2D
// objects. Nothing here is linked to the audio engine or calls into Python.
#ifndef NOMINMAX
#define NOMINMAX
#endif
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <d2d1.h>
#include <wrl/client.h>
#include <algorithm>
#include <array>
#include <memory>
#include <unordered_map>
#include <vector>

namespace {
using Microsoft::WRL::ComPtr;
using Byte = unsigned char;
constexpr wchar_t className[] = L"UnaCorda.InkPlane.1";
constexpr int period = 24, body = 4 * period;
constexpr int maxCommands = 1024, maxTiles = 4096;
constexpr size_t maxTileBytes = 64u << 20;

// Each ribbon texture has transparent outer rows, a repeated body with one
// wraparound sample, then row pairs for the possible body/bottom-cap joins.
constexpr int bottomRow(int cap) { return 2 + cap + body; }
constexpr int joinRow(int cap, int phase) { return bottomRow(cap) + cap + 1 + 2 * phase; }
constexpr int tileHeight(int cap) { return joinRow(cap, period + 1); }

bool validPaper(int w, int h, const Byte* rgb) {
    return rgb && w > 0 && h > 0 && w <= 8192 && h <= 8192 && w * h <= (32 << 20);
}
HRESULT windowError() {
    const auto error = GetLastError();
    return error ? HRESULT_FROM_WIN32(error) : E_FAIL;
}

struct Tile {
    ComPtr<ID2D1Bitmap> image;
    int width, cap;
};
struct Command {
    const Tile* tile;
    int x, y, height;
    float opacity;
};
struct Device;
// Do not dereference a handle after teardown or from another thread. Tk
// destroys native children automatically if it closes their parent first.
thread_local Device* devices = nullptr;
LRESULT CALLBACK paintProc(HWND, UINT, WPARAM, LPARAM) noexcept;

struct Device {
    Device* next = nullptr;
    HINSTANCE instance{};
    HWND child{};
    HRESULT fault = S_OK;
    bool busy = false, closing = false;
    int width = 0, height = 0, count = 0;
    float shift = 0.f;
    ComPtr<ID2D1Factory> factory;
    ComPtr<ID2D1HwndRenderTarget> target;
    ComPtr<ID2D1Bitmap> paper;
    std::unordered_map<int, Tile> tiles;
    size_t tileBytes = 0;
    // Map entries stay at fixed addresses until the next layout. Retain the
    // latest complete frame, including when animation has stopped.
    std::array<Command, maxCommands> frame{};

    ~Device() {
        if (child) SetWindowLongPtrW(child, GWLP_USERDATA, 0);
        tiles.clear();
        paper.Reset();
        target.Reset();
        factory.Reset();
        if (child) DestroyWindow(child);
        // Fails harmlessly when another plane still uses this window class.
        if (instance) UnregisterClassW(className, instance);
    }

    // Caller supplies tightly packed RGB rows. A ribbon has two caps and one
    // period. Repeat its body on upload to reduce draw calls for long notes.
    HRESULT bitmap(int w, int h, const Byte* rgb, ID2D1Bitmap** out, int cap = -1) {
        if (UINT(std::max(w, h)) > target->GetMaximumBitmapSize()) return E_INVALIDARG;
        std::vector<Byte> data(size_t(w) * h * 4);
        auto copyRow = [&](int y, int row) {
            auto* dst = data.data() + 4 * y * w;
            const auto* src = rgb + 3 * row * w;
            for (int x = 0; x < w; ++x, dst += 4, src += 3) {
                dst[0] = src[2]; dst[1] = src[1]; dst[2] = src[0]; dst[3] = 255;
            }
        };
        if (cap < 0) {
            for (int y = 0; y < h; ++y) copyRow(y,y);
        } else {
            // Unwritten rows stay transparent black (premultiplied BGRA).
            for (int i = 0; i < cap; ++i) {
                copyRow(1+i,i);
                copyRow(bottomRow(cap)+i,cap+period+i);
            }
            for (int i = 0; i <= body; ++i) copyRow(1+cap+i,cap+i%period);
            // The last body row can be any of 24 phases. A very short ribbon
            // has no body, in which case the two caps meet directly.
            for (int i = 0; i < period; ++i) {
                copyRow(joinRow(cap,i),cap+i);
                if (cap) copyRow(joinRow(cap,i)+1,cap+period);
            }
            if (cap) {
                copyRow(joinRow(cap,period),cap-1);
                copyRow(joinRow(cap,period)+1,cap+period);
            }
        }
        const auto format = D2D1::PixelFormat(DXGI_FORMAT_B8G8R8A8_UNORM, D2D1_ALPHA_MODE_PREMULTIPLIED);
        return target->CreateBitmap(D2D1::SizeU(w,h), data.data(), 4*w,
                                    D2D1::BitmapProperties(format,96,96), out);
    }

    HRESULT present() noexcept {
        if (FAILED(fault)) return fault;
        target->BeginDraw();
        target->DrawBitmap(paper.Get());
        for (int i = 0; i < count; ++i) {
            const auto& cmd = frame[i];
            const auto& tile = *cmd.tile;
            // Keep destination rectangles disjoint on integer pixels. Moving
            // only the source samples avoids cracks or double blending where
            // a repeating body meets the next piece. A clipped top and a
            // pressed key's bottom stay on their respective viewport edges.
            const bool top = cmd.y == 0, bottom = cmd.y+cmd.height == height;
            // Waterfall keeps at least four pixels visible. While pinned to
            // that minimum, moving one edge would make a new attack pulse.
            const float phase = cmd.height == 4 && (top || bottom) ? 0.f : shift;
            const float up = top ? 0.f : phase;
            const float down = bottom ? 0.f : phase;
            const int pad = up > 0.f ? 1 : 0;
            int y = cmd.y - pad;
            auto part = [&](int start, int length, float offset) {
                if (length <= 0) return;
                const auto src = D2D1::RectF(0,start+offset,tile.width,start+length+offset);
                const auto dst = D2D1::RectF(cmd.x,y,cmd.x+tile.width,y+length);
                const auto mode = offset > 0.f ? D2D1_BITMAP_INTERPOLATION_MODE_LINEAR
                                               : D2D1_BITMAP_INTERPOLATION_MODE_NEAREST_NEIGHBOR;
                target->DrawBitmap(tile.image.Get(), &dst, cmd.opacity, mode, &src);
                y += length;
            };
            const int cap = tile.cap, middle = cmd.height - 2*cap;
            const int prefix = cap + middle - (down > 0.f ? 1 : 0);
            part(1-pad, pad + std::min(prefix,cap+body), up);
            for (int at = cap+body; at < prefix; at += body)
                part(1+cap, std::min(body,prefix-at), up);
            if (down > 0.f)
                part(joinRow(cap,middle ? (middle-1)%period : period), 1, down);
            part(bottomRow(cap), cap, down);
        }
        // Includes D2DERR_RECREATE_TARGET. The owner can switch to the CPU
        // renderer even if the loss happened during an unsolicited WM_PAINT.
        fault = target->EndDraw();
        return fault;
    }

    HRESULT layout(int w, int h, const Byte* rgb) {
        if (width && (w != width || h != height)) {
            fault = target->Resize(D2D1::SizeU(w,h));
            if (FAILED(fault)) return fault;
            if (!SetWindowPos(child, nullptr, 0,0,w,h, SWP_NOACTIVATE | SWP_NOZORDER | SWP_NOCOPYBITS))
                return fault = windowError();
        }
        count = 0;
        shift = 0.f;
        tiles.clear();
        tileBytes = 0;
        paper.Reset();
        width = w; height = h;
        fault = bitmap(w,h,rgb,paper.GetAddressOf());
        return FAILED(fault) ? fault : present();
    }

    HRESULT start(HWND parent, int w, int h, const Byte* rgb) {
        if (!GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
                                className, &instance)) return windowError();
        WNDCLASSW wc{};
        wc.lpfnWndProc = paintProc;
        wc.hInstance = instance;
        wc.lpszClassName = className;
        if (!RegisterClassW(&wc)) {
            if (GetLastError() != ERROR_CLASS_ALREADY_EXISTS) return windowError();
            if (!GetClassInfoW(instance,className,&wc) || wc.lpfnWndProc != paintProc) return E_FAIL;
        }
        child = CreateWindowExW(WS_EX_NOACTIVATE | WS_EX_NOPARENTNOTIFY, className, L"",
                                WS_CHILD | WS_CLIPSIBLINGS, 0,0,w,h, parent, nullptr, instance, this);
        if (!child) return windowError();
        auto hr = D2D1CreateFactory(D2D1_FACTORY_TYPE_SINGLE_THREADED, factory.GetAddressOf());
        if (FAILED(hr)) return hr;
        // Tk layout and the RGB paper are already in client pixels, including
        // DPI scaling. At 96 DPI one D2D unit maps to one such pixel.
        const auto props = D2D1::RenderTargetProperties(D2D1_RENDER_TARGET_TYPE_HARDWARE,
            D2D1::PixelFormat(DXGI_FORMAT_B8G8R8A8_UNORM,D2D1_ALPHA_MODE_IGNORE),96,96);
        const auto hwndProps = D2D1::HwndRenderTargetProperties(child,D2D1::SizeU(w,h),
                                                               D2D1_PRESENT_OPTIONS_IMMEDIATELY);
        hr = factory->CreateHwndRenderTarget(props,hwndProps,target.GetAddressOf());
        if (FAILED(hr)) return hr;
        target->SetAntialiasMode(D2D1_ANTIALIAS_MODE_ALIASED);
        hr = layout(w,h,rgb);
        if (FAILED(hr)) return hr;
        ShowWindow(child,SW_SHOWNOACTIVATE);
        if (!child) return E_HANDLE;
        InvalidateRect(child,nullptr,FALSE);
        return S_OK;
    }

    HRESULT add(int key, int w, int cap, const Byte* rgb) {
        if (key < 0 || !rgb || w < 1 || w > width || cap < 0 || cap > 4 || 2*cap > w) return E_INVALIDARG;
        const auto found = tiles.find(key);
        if (found != tiles.end())
            return found->second.width == w && found->second.cap == cap ? S_OK : E_INVALIDARG;
        const int h = tileHeight(cap);
        const size_t bytes = size_t(w) * h * 4;
        if (tiles.size() >= maxTiles || tileBytes + bytes > maxTileBytes) return E_OUTOFMEMORY;
        Tile tile{{},w,cap};
        const auto hr = bitmap(w,h,rgb,tile.image.GetAddressOf(),cap);
        if (FAILED(hr)) return fault = hr;
        tiles.emplace(key,std::move(tile));
        tileBytes += bytes;
        return S_OK;
    }

    HRESULT paint(const int* commands, int n, float offset) {
        if (n < 0 || n > maxCommands || (n && !commands) ||
            !(offset >= 0.f && offset < 1.f)) return E_INVALIDARG;
        std::array<Command, maxCommands> pending;
        for (int i = 0; i < n; ++i, commands += 5) {
            const auto it = tiles.find(commands[0]);
            if (it == tiles.end()) return E_INVALIDARG;
            const auto& tile = it->second;
            const int x = commands[1], y = commands[2], h = commands[3], alpha = commands[4];
            if (x < 0 || x > width - tile.width || y < 0 || h <= 0 || h < 2*tile.cap ||
                    h > height - y || alpha < 0 || alpha > 256) return E_INVALIDARG;
            pending[i] = {&tile,x,y,h,alpha/256.f};
        }
        std::copy_n(pending.begin(),n,frame.begin());
        count = n;
        shift = offset;
        return present();
    }
};

Device* lookup(Device* d) noexcept {
    for (auto* current = devices; current; current = current->next)
        if (current == d) return current;
    return nullptr;
}
void dispose(Device* d) noexcept {
    Device** link = &devices;
    while (*link && *link != d) link = &(*link)->next;
    if (*link) {
        *link = d->next;
        delete d;
    }
}
struct Operation {
    Device* d;
    explicit Operation(Device* owner) : d(owner) { d->busy = true; }
    ~Operation() {
        d->busy = false;
        if (d->closing) dispose(d);
    }
};

LRESULT CALLBACK paintProc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) noexcept {
    auto* d = reinterpret_cast<Device*>(GetWindowLongPtrW(hwnd,GWLP_USERDATA));
    switch (msg) {
        case WM_NCCREATE:
            d = static_cast<Device*>(reinterpret_cast<CREATESTRUCTW*>(lp)->lpCreateParams);
            SetWindowLongPtrW(hwnd,GWLP_USERDATA,reinterpret_cast<LONG_PTR>(d));
            d->child = hwnd;
            return TRUE;
        case WM_NCDESTROY:
            SetWindowLongPtrW(hwnd,GWLP_USERDATA,0);
            if (d) d->child = nullptr;
            break;
        case WM_NCHITTEST: return HTTRANSPARENT;
        case WM_MOUSEACTIVATE: return MA_NOACTIVATE;
        case WM_ERASEBKGND: return 1;
        case WM_SHOWWINDOW:
        case WM_DISPLAYCHANGE:
        case WM_DPICHANGED:
        case WM_DPICHANGED_AFTERPARENT:
            InvalidateRect(hwnd,nullptr,FALSE);
            break;
        case WM_PAINT: {
            PAINTSTRUCT ps{};
            BeginPaint(hwnd,&ps);
            if (d && !d->busy && d->paper && SUCCEEDED(d->fault)) {
                Operation guard(d);
                d->present();
            }
            EndPaint(hwnd,&ps);
            return 0;
        }
    }
    return DefWindowProcW(hwnd,msg,wp,lp);
}
template<class F>
HRESULT invoke(Device* d, F action) noexcept {
    if (!lookup(d) || !d->child || d->closing) return E_HANDLE;
    if (d->busy) return E_PENDING;
    if (FAILED(d->fault)) return d->fault;
    Operation guard(d);
    try { return action(); }
    catch (const std::bad_alloc&) { return d->fault = E_OUTOFMEMORY; }
    catch (...) { return d->fault = E_UNEXPECTED; }
}
}

// Synchronous C ABI. RGB buffers and command arrays are borrowed for the
// duration of their call. The owner checks byte lengths before crossing FFI.
#define API extern "C" __declspec(dllexport)
API HRESULT boot(Device** out, HWND parent, int w, int h, const Byte* rgb, int immediate) noexcept {
    if (!out) return E_POINTER;
    *out = nullptr;
    if (!validPaper(w,h,rgb) || (immediate != 0 && immediate != 1)) return E_INVALIDARG;
    if (!parent || GetWindowThreadProcessId(parent,nullptr) != GetCurrentThreadId()) return E_HANDLE;
    try {
        auto d = std::make_unique<Device>();
        // The immediate parameter remains for ABI compatibility. All presets
        // use immediate presentation so the Tk thread doesn't wait for vsync.
        const auto hr = d->start(parent,w,h,rgb);
        if (FAILED(hr)) return hr;
        d->next = devices;
        *out = devices = d.release();
        return S_OK;
    } catch (const std::bad_alloc&) { return E_OUTOFMEMORY; }
      catch (...) { return E_UNEXPECTED; }
}
API HWND handle(Device* d) noexcept { return lookup(d) ? d->child : nullptr; }
API HRESULT status(Device* d) noexcept { return lookup(d) && d->child ? d->fault : E_HANDLE; }
API void finish(Device* d) noexcept {
    if (!lookup(d)) return;
    if (d->busy) d->closing = true;
    else dispose(d);
}
API HRESULT resize(Device* d, int w, int h, const Byte* rgb) noexcept {
    if (!validPaper(w,h,rgb)) return E_INVALIDARG;
    return invoke(d,[&] { return d->layout(w,h,rgb); });
}
API HRESULT upload(Device* d, int key, int w, int cap, const Byte* rgb) noexcept {
    return invoke(d,[&] { return d->add(key,w,cap,rgb); });
}
API HRESULT draw(Device* d, const int* commands, int n) noexcept {
    return invoke(d,[&] { return d->paint(commands,n,0.f); });
}
API HRESULT draw_smooth(Device* d, const int* commands, int n, float shift) noexcept {
    return invoke(d,[&] { return d->paint(commands,n,shift); });
}
