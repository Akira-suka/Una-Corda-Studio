// RGB compositing for the Tk window. The caller supplies one cached tile
// containing a top cap, repeating paper texture, and bottom cap.
extern "C" __declspec(dllexport) void ink_blend(unsigned char* dest, int stride, int widthBytes,
                                                int height, const unsigned char* tile, int cap,
                                                int period, int opacity) noexcept {
    const int background = 256 - opacity;
    for (int y = 0; y < height; ++y) {
        int row = y;
        if (y >= height - cap) row = cap + period + y - (height - cap);
        else if (y >= cap) row = cap + (y - cap) % period;
        const unsigned char* ink = tile + row * widthBytes;
        unsigned char* out = dest + static_cast<long long>(y) * stride;
        for (int x = 0; x < widthBytes; ++x) {
            // Complementary rounding keeps a repeated identical colour exact.
            out[x] = ((ink[x] * opacity + 128) >> 8) + ((out[x] * background + 127) >> 8);
        }
    }
}
