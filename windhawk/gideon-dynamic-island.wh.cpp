// ==WindhawkMod==
// @id              gideon-dynamic-island
// @name            GIDEON Voice Island
// @description     Top-center Direct2D voice status pill for GIDEON (listening, thinking, speaking, error) synced via state.json.
// @version         1.0.0
// @author          GIDEON
// @include         windhawk.exe
// @compilerOptions -lole32 -ld2d1 -ldwrite -ldwmapi -lgdi32 -luser32 -lshell32 -lwinmm
// @license         MIT
// ==/WindhawkMod==

// ==WindhawkModReadme==
/*
# GIDEON Voice Island

A lightweight, hardware-accelerated Direct2D + DirectWrite overlay pill for
**GIDEON Windows**, designed to sit cleanly underneath *Dynamic Island for Windows*
at top-center without stealing focus or overlapping fullscreen apps/games.

## How It Works
- Watches `%LOCALAPPDATA%\gideon-win\state.json` via lightweight file-mtime checks
  (~0% CPU when idle and hidden).
- Renders pure jet-black (`#000000`) Apple Dynamic Island pill states with SF Pro typography and the 2-strand Direct2D Plasma Thread:
  - **Listening** (`#38BDF8` cyan): localized radial glow + live-audio Plasma Thread (`HOT MIC` badge only when hot-mic is active).
  - **Thinking** (`#FBBF24` amber): shimmering amber Plasma Thread + Thinking or active tool status.
  - **Speaking** (`#34D399` emerald): reactive Plasma Thread + reply preview + engine tag.
  - **Error** (`#FB7185` coral): coral Plasma Thread + brief error notice.
  - **Idle**: holds briefly after speaking finishes, smoothly fades & slides out, and hides.
*/
// ==/WindhawkModReadme==

// ==WindhawkModSettings==
/*
- OffsetY: 58
  $name: Vertical offset (px)
  $description: Distance from top of monitor. Default 58 sits cleanly below Dynamic Island.
- OffsetX: 0
  $name: Horizontal offset (px)
  $description: Horizontal adjustment from top-center in pixels.
- TargetMonitor: primary
  $name: Target monitor
  $description: Which monitor displays the GIDEON Voice Island pill.
  $options:
    - primary: Primary Monitor
    - follow: Follow Mouse Cursor
- IdleHoldMs: 2200
  $name: Idle hold duration (ms)
  $description: How long to keep the reply pill visible after GIDEON returns to idle before fading out.
- HideInFullscreen: false
  $name: Hide in fullscreen apps/games
  $description: Automatically suppress the overlay whenever a fullscreen window is foregrounded (disabled by default to stay visible over fullscreen apps like Dynamic Island).
- BackgroundOpacity: 96
  $name: Background opacity (%)
  $description: Jet-black pill opacity (50 to 100).
- FontFamily: "SF Pro Display"
  $name: Font family
  $description: Primary UI font family (SF Pro Display, SF Pro Text, SF Pro, or Segoe UI).
- AccentListening: "#38BDF8"
  $name: Listening accent hex
- AccentThinking: "#FBBF24"
  $name: Thinking accent hex
- AccentSpeaking: "#34D399"
  $name: Speaking accent hex
- AccentError: "#FB7185"
  $name: Error accent hex
*/
// ==/WindhawkModSettings==

#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#ifndef UNICODE
#define UNICODE
#endif
#ifndef _UNICODE
#define _UNICODE
#endif

#include <windows.h>
#include <d2d1.h>
#include <dwrite.h>
#include <dwmapi.h>
#include <mmsystem.h>
#include <objbase.h>
#include <shellapi.h>
#include <wrl/client.h>

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <cwctype>
#include <initializer_list>
#include <mutex>
#include <string>

using Microsoft::WRL::ComPtr;

namespace {

constexpr UINT WM_APP_RELOAD_SETTINGS = WM_APP + 101;
constexpr UINT_PTR TIMER_ID_TICK = 1;
constexpr UINT IDLE_POLL_MS = 100;
constexpr UINT ACTIVE_FRAME_MS = 16;  // Locked 60 FPS while active/animating/fading
constexpr UINT FADE_DURATION_MS = 260;
constexpr float APPEAR_FADE_S = 0.14f;
constexpr float EXIT_FADE_S = 0.26f;
constexpr float PLASMA_IGNITE_DURATION_S = 0.85f;
constexpr double AUDIO_LEVEL_FRESH_S = 0.35;
constexpr float AUDIO_SILENCE_THRESHOLD = 0.03f;
constexpr double STALE_LISTENING_HOT_MIC_S = 15.0;
constexpr double STALE_LISTENING_PTT_S = 35.0;
constexpr double STALE_GENERAL_S = 60.0;

constexpr int PILL_HEIGHT_PX = 42;
constexpr int MAX_PILL_WIDTH_PX = 540;
constexpr int SHADOW_PAD_X = 14;
constexpr int SHADOW_PAD_TOP = 10;
constexpr int SHADOW_PAD_BOTTOM = 18;
constexpr float PLASMA_WIDTH_PX = 56.0f;
constexpr float PLASMA_HEIGHT_PX = 24.0f;
constexpr float MARQUEE_HOLD_START_S = 0.45f;
constexpr float MARQUEE_SPEED_PX_S = 92.0f;
constexpr float MARQUEE_FEATHER_PX = 14.0f;

struct Settings {
    int offsetY = 58;
    int offsetX = 0;
    bool followMouse = false;
    int idleHoldMs = 2200;
    bool hideInFullscreen = false;
    int backgroundOpacity = 96;
    std::wstring fontFamily = L"SF Pro Display";
    D2D1_COLOR_F accentListening = D2D1::ColorF(0x38BDF8);
    D2D1_COLOR_F accentThinking = D2D1::ColorF(0xFBBF24);
    D2D1_COLOR_F accentSpeaking = D2D1::ColorF(0x34D399);
    D2D1_COLOR_F accentError = D2D1::ColorF(0xFB7185);
};

enum class GideonState {
    Idle,
    Listening,
    Thinking,
    Speaking,
    Error,
};

struct GideonSnapshot {
    GideonState state = GideonState::Idle;
    std::wstring detail;
    std::wstring transcript;
    std::wstring reply;
    std::wstring engine;
    std::wstring model;
    bool hotMic = false;
    double ts = 0.0;
    DWORD pid = 0;
};

std::mutex g_settingsMutex;
Settings g_settings;
std::atomic<bool> g_running{false};
std::atomic<HWND> g_hwnd{nullptr};
HANDLE g_renderThread = nullptr;
HANDLE g_stopEvent = nullptr;

D2D1_COLOR_F ParseHexColor(PCWSTR raw, D2D1_COLOR_F fallback) {
    if (!raw || !*raw) {
        return fallback;
    }
    std::wstring s(raw);
    if (!s.empty() && s[0] == L'#') {
        s.erase(0, 1);
    }
    if (s.size() != 6) {
        return fallback;
    }
    wchar_t* endPtr = nullptr;
    unsigned long rgb = wcstoul(s.c_str(), &endPtr, 16);
    if (!endPtr || *endPtr != L'\0') {
        return fallback;
    }
    return D2D1::ColorF(static_cast<UINT32>(rgb), 1.0f);
}

void LoadSettings() {
    Settings next;
    next.offsetY = Wh_GetIntSetting(L"OffsetY");
    next.offsetX = Wh_GetIntSetting(L"OffsetX");

    PCWSTR monitor = Wh_GetStringSetting(L"TargetMonitor");
    next.followMouse = monitor && wcscmp(monitor, L"follow") == 0;
    if (monitor) {
        Wh_FreeStringSetting(monitor);
    }

    int hold = Wh_GetIntSetting(L"IdleHoldMs");
    next.idleHoldMs = std::clamp(hold, 0, 15000);
    next.hideInFullscreen = Wh_GetIntSetting(L"HideInFullscreen") != 0;

    int bgOp = Wh_GetIntSetting(L"BackgroundOpacity");
    next.backgroundOpacity = std::clamp(bgOp, 50, 100);

    PCWSTR ff = Wh_GetStringSetting(L"FontFamily");
    if (ff && *ff) {
        next.fontFamily = ff;
    }
    if (ff) {
        Wh_FreeStringSetting(ff);
    }

    auto loadColor = [](PCWSTR key, D2D1_COLOR_F fallback) {
        PCWSTR val = Wh_GetStringSetting(key);
        D2D1_COLOR_F c = ParseHexColor(val, fallback);
        if (val) {
            Wh_FreeStringSetting(val);
        }
        return c;
    };
    next.accentListening = loadColor(L"AccentListening", D2D1::ColorF(0x38BDF8));
    next.accentThinking = loadColor(L"AccentThinking", D2D1::ColorF(0xFBBF24));
    next.accentSpeaking = loadColor(L"AccentSpeaking", D2D1::ColorF(0x34D399));
    next.accentError = loadColor(L"AccentError", D2D1::ColorF(0xFB7185));

    std::lock_guard<std::mutex> lock(g_settingsMutex);
    g_settings = next;
}

Settings GetSettingsCopy() {
    std::lock_guard<std::mutex> lock(g_settingsMutex);
    return g_settings;
}

std::wstring GetStateFilePath() {
    wchar_t buf[MAX_PATH] = {};
    DWORD len = GetEnvironmentVariableW(L"LOCALAPPDATA", buf, MAX_PATH);
    if (len == 0 || len >= MAX_PATH) {
        return L"";
    }
    std::wstring path(buf, len);
    path += L"\\gideon-win\\state.json";
    return path;
}

std::wstring GetAudioLevelFilePath() {
    wchar_t overrideBuf[MAX_PATH] = {};
    DWORD overrideLen = GetEnvironmentVariableW(L"GIDEON_AUDIO_LEVEL_FILE", overrideBuf, MAX_PATH);
    if (overrideLen > 0 && overrideLen < MAX_PATH) {
        return std::wstring(overrideBuf, overrideLen);
    }
    wchar_t buf[MAX_PATH] = {};
    DWORD len = GetEnvironmentVariableW(L"LOCALAPPDATA", buf, MAX_PATH);
    if (len == 0 || len >= MAX_PATH) {
        return L"";
    }
    std::wstring path(buf, len);
    path += L"\\gideon-win\\audio_level.bin";
    return path;
}

float ReadLiveAudioLevel(const std::wstring& audioPath, double nowUnix) {
    if (audioPath.empty()) {
        return -1.0f;
    }
    HANDLE hFile = CreateFileW(
        audioPath.c_str(), GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        nullptr, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (hFile == INVALID_HANDLE_VALUE) {
        return -1.0f;
    }
    double payload[2] = {0.0, 0.0};
    DWORD bytesRead = 0;
    BOOL ok = ReadFile(hFile, payload, sizeof(payload), &bytesRead, nullptr);
    CloseHandle(hFile);
    if (!ok || bytesRead != sizeof(payload)) {
        return -1.0f;
    }
    double level = payload[0];
    double unixTs = payload[1];
    if (!std::isfinite(level) || !std::isfinite(unixTs)) {
        return -1.0f;
    }
    if (nowUnix > 0.0 && std::abs(nowUnix - unixTs) > AUDIO_LEVEL_FRESH_S) {
        return -1.0f;
    }
    return std::clamp(static_cast<float>(level), 0.0f, 1.0f);
}

float OrganicFallbackLevel(GideonState state, float phase) {
    (void)state;
    (void)phase;
    return 0.0f;
}

void StepCriticallyDampedSpring(
    float* current,
    float* velocity,
    float target,
    float dt,
    float omega,
    float snapEps) {
    if (dt <= 0.0f) {
        return;
    }
    float x = *current - target;
    float v = *velocity;
    if (std::abs(x) <= snapEps && std::abs(v) <= snapEps * 2.0f) {
        *current = target;
        *velocity = 0.0f;
        return;
    }
    float expTerm = std::exp(-omega * dt);
    float newX = (x + (v + omega * x) * dt) * expTerm;
    float newV = (v - (v + omega * x) * omega * dt) * expTerm;
    if (std::abs(newX) <= snapEps && std::abs(newV) <= snapEps * 2.0f) {
        *current = target;
        *velocity = 0.0f;
        return;
    }
    *current = target + newX;
    *velocity = newV;
}

std::wstring Utf8ToWide(const std::string& utf8) {
    if (utf8.empty()) {
        return L"";
    }
    int needed = MultiByteToWideChar(CP_UTF8, 0, utf8.data(), static_cast<int>(utf8.size()), nullptr, 0);
    if (needed <= 0) {
        return L"";
    }
    std::wstring out(needed, L'\0');
    MultiByteToWideChar(CP_UTF8, 0, utf8.data(), static_cast<int>(utf8.size()), out.data(), needed);
    return out;
}

std::wstring TruncateText(const std::wstring& input, size_t maxChars) {
    std::wstring clean;
    clean.reserve(input.size());
    bool prevSpace = false;
    for (wchar_t ch : input) {
        if (ch == L'\r' || ch == L'\n' || ch == L'\t' || ch == L' ') {
            if (!clean.empty() && !prevSpace) {
                clean.push_back(L' ');
                prevSpace = true;
            }
        } else {
            clean.push_back(ch);
            prevSpace = false;
        }
    }
    while (!clean.empty() && clean.back() == L' ') {
        clean.pop_back();
    }
    if (clean.size() <= maxChars) {
        return clean;
    }
    if (maxChars <= 3) {
        return clean.substr(0, maxChars);
    }
    clean.resize(maxChars - 3);
    while (!clean.empty() && clean.back() == L' ') {
        clean.pop_back();
    }
    clean += L"...";
    return clean;
}

// Lightweight zero-dependency flat JSON field extractor for state.json.
bool FindJsonValueStart(const std::string& json, const char* key, size_t* outPos) {
    std::string pattern = std::string("\"") + key + "\"";
    size_t pos = 0;
    while ((pos = json.find(pattern, pos)) != std::string::npos) {
        size_t p = pos + pattern.size();
        while (p < json.size() && (json[p] == ' ' || json[p] == '\t' || json[p] == '\r' || json[p] == '\n')) {
            ++p;
        }
        if (p < json.size() && json[p] == ':') {
            ++p;
            while (p < json.size() && (json[p] == ' ' || json[p] == '\t' || json[p] == '\r' || json[p] == '\n')) {
                ++p;
            }
            *outPos = p;
            return true;
        }
        pos += pattern.size();
    }
    return false;
}

std::wstring ExtractJsonString(const std::string& json, const char* key) {
    size_t p = 0;
    if (!FindJsonValueStart(json, key, &p) || p >= json.size() || json[p] != '"') {
        return L"";
    }
    ++p;
    std::string raw;
    while (p < json.size()) {
        char c = json[p++];
        if (c == '"') {
            break;
        }
        if (c == '\\' && p < json.size()) {
            char esc = json[p++];
            switch (esc) {
                case '"': raw.push_back('"'); break;
                case '\\': raw.push_back('\\'); break;
                case '/': raw.push_back('/'); break;
                case 'b': raw.push_back('\b'); break;
                case 'f': raw.push_back('\f'); break;
                case 'n': raw.push_back(' '); break;
                case 'r': break;
                case 't': raw.push_back(' '); break;
                case 'u': {
                    if (p + 4 <= json.size()) {
                        unsigned int cp = 0;
                        bool ok = true;
                        for (int i = 0; i < 4; ++i) {
                            char h = json[p + i];
                            cp <<= 4;
                            if (h >= '0' && h <= '9') cp |= (h - '0');
                            else if (h >= 'a' && h <= 'f') cp |= (h - 'a' + 10);
                            else if (h >= 'A' && h <= 'F') cp |= (h - 'A' + 10);
                            else { ok = false; break; }
                        }
                        p += 4;
                        if (ok && cp > 0) {
                            if (cp < 0x80) {
                                raw.push_back(static_cast<char>(cp));
                            } else if (cp < 0x800) {
                                raw.push_back(static_cast<char>(0xC0 | (cp >> 6)));
                                raw.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
                            } else {
                                raw.push_back(static_cast<char>(0xE0 | (cp >> 12)));
                                raw.push_back(static_cast<char>(0x80 | ((cp >> 6) & 0x3F)));
                                raw.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
                            }
                        }
                    }
                    break;
                }
                default:
                    raw.push_back(esc);
                    break;
            }
        } else {
            raw.push_back(c);
        }
    }
    return Utf8ToWide(raw);
}

bool ExtractJsonBool(const std::string& json, const char* key, bool fallback = false) {
    size_t p = 0;
    if (!FindJsonValueStart(json, key, &p)) {
        return fallback;
    }
    if (json.compare(p, 4, "true") == 0) return true;
    if (json.compare(p, 5, "false") == 0) return false;
    return fallback;
}

double ExtractJsonDouble(const std::string& json, const char* key, double fallback = 0.0) {
    size_t p = 0;
    if (!FindJsonValueStart(json, key, &p) || p >= json.size()) {
        return fallback;
    }
    char* endPtr = nullptr;
    double val = std::strtod(json.c_str() + p, &endPtr);
    if (endPtr == json.c_str() + p) {
        return fallback;
    }
    return val;
}

GideonState ParseStateName(const std::wstring& s) {
    if (s == L"listening") return GideonState::Listening;
    if (s == L"thinking") return GideonState::Thinking;
    if (s == L"speaking") return GideonState::Speaking;
    if (s == L"error") return GideonState::Error;
    return GideonState::Idle;
}

bool IsPidAlive(DWORD pid) {
    if (pid == 0) return true;
    HANDLE h = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, pid);
    if (!h) {
        return GetLastError() == ERROR_ACCESS_DENIED;
    }
    DWORD code = 0;
    BOOL ok = GetExitCodeProcess(h, &code);
    CloseHandle(h);
    return ok && code == STILL_ACTIVE;
}

bool IsFullscreenActive() {
    HWND fg = GetForegroundWindow();
    if (!fg) {
        return false;
    }
    wchar_t cls[64] = {};
    if (GetClassNameW(fg, cls, ARRAYSIZE(cls)) > 0) {
        if (_wcsicmp(cls, L"Progman") == 0 ||
            _wcsicmp(cls, L"WorkerW") == 0 ||
            _wcsicmp(cls, L"Shell_TrayWnd") == 0 ||
            _wcsicmp(cls, L"Shell_SecondaryTrayWnd") == 0) {
            return false;
        }
    }

    RECT wr{};
    if (!GetWindowRect(fg, &wr)) {
        return false;
    }
    HMONITOR hmon = MonitorFromWindow(fg, MONITOR_DEFAULTTONEAREST);
    if (!hmon) {
        return false;
    }
    MONITORINFO mi{};
    mi.cbSize = sizeof(mi);
    if (!GetMonitorInfoW(hmon, &mi)) {
        return false;
    }
    constexpr LONG tol = 2;
    return wr.left <= mi.rcMonitor.left + tol &&
           wr.top <= mi.rcMonitor.top + tol &&
           wr.right >= mi.rcMonitor.right - tol &&
           wr.bottom >= mi.rcMonitor.bottom - tol;
}

class PillRenderer {
public:
    bool Init(HWND hwnd, const std::wstring& fontFamily) {
        hwnd_ = hwnd;
        HRESULT hr = D2D1CreateFactory(
            D2D1_FACTORY_TYPE_SINGLE_THREADED,
            __uuidof(ID2D1Factory),
            reinterpret_cast<void**>(d2dFactory_.GetAddressOf()));
        if (FAILED(hr)) {
            return false;
        }

        hr = DWriteCreateFactory(
            DWRITE_FACTORY_TYPE_SHARED,
            __uuidof(IDWriteFactory),
            reinterpret_cast<IUnknown**>(dwriteFactory_.GetAddressOf()));
        if (FAILED(hr)) {
            return false;
        }

        D2D1_RENDER_TARGET_PROPERTIES props = D2D1::RenderTargetProperties(
            D2D1_RENDER_TARGET_TYPE_DEFAULT,
            D2D1::PixelFormat(DXGI_FORMAT_B8G8R8A8_UNORM, D2D1_ALPHA_MODE_PREMULTIPLIED),
            0.0f, 0.0f,
            D2D1_RENDER_TARGET_USAGE_GDI_COMPATIBLE);

        hr = d2dFactory_->CreateDCRenderTarget(&props, &target_);
        if (FAILED(hr)) {
            return false;
        }
        target_->SetTextAntialiasMode(D2D1_TEXT_ANTIALIAS_MODE_GRAYSCALE);

        return EnsureTextFormats(fontFamily);
    }

    bool EnsureTextFormats(const std::wstring& preferredFamily) {
        if (!dwriteFactory_) {
            return false;
        }
        if (textFormat_ && badgeFormat_ && activeFontSetting_ == preferredFamily) {
            return true;
        }

        std::wstring primaryFamily = ResolveFontFamily(preferredFamily, {
            L"SF Pro Display",
            L"SF Pro Text",
            L"SF Pro",
            L"Segoe UI Variable Text",
            L"Segoe UI",
        });
        std::wstring badgeFamily = ResolveFontFamily(L"SF Pro Text", {
            preferredFamily.c_str(),
            L"SF Pro Display",
            L"SF Pro",
            L"Segoe UI Variable Text",
            L"Segoe UI",
        });

        ComPtr<IDWriteTextFormat> nextText;
        HRESULT hr = dwriteFactory_->CreateTextFormat(
            primaryFamily.c_str(),
            nullptr,
            DWRITE_FONT_WEIGHT_SEMI_BOLD,
            DWRITE_FONT_STYLE_NORMAL,
            DWRITE_FONT_STRETCH_NORMAL,
            15.5f,
            L"en-us",
            &nextText);
        if (FAILED(hr)) {
            return false;
        }
        nextText->SetParagraphAlignment(DWRITE_PARAGRAPH_ALIGNMENT_CENTER);
        nextText->SetWordWrapping(DWRITE_WORD_WRAPPING_NO_WRAP);
        DWRITE_TRIMMING trimming{DWRITE_TRIMMING_GRANULARITY_CHARACTER, 0, 0};
        ComPtr<IDWriteInlineObject> ellipsis;
        if (SUCCEEDED(dwriteFactory_->CreateEllipsisTrimmingSign(nextText.Get(), &ellipsis))) {
            nextText->SetTrimming(&trimming, ellipsis.Get());
        }

        ComPtr<IDWriteTextFormat> nextBadge;
        hr = dwriteFactory_->CreateTextFormat(
            badgeFamily.c_str(),
            nullptr,
            DWRITE_FONT_WEIGHT_BOLD,
            DWRITE_FONT_STYLE_NORMAL,
            DWRITE_FONT_STRETCH_NORMAL,
            11.5f,
            L"en-us",
            &nextBadge);
        if (FAILED(hr)) {
            return false;
        }
        nextBadge->SetTextAlignment(DWRITE_TEXT_ALIGNMENT_CENTER);
        nextBadge->SetParagraphAlignment(DWRITE_PARAGRAPH_ALIGNMENT_CENTER);
        nextBadge->SetWordWrapping(DWRITE_WORD_WRAPPING_NO_WRAP);

        textFormat_ = nextText;
        badgeFormat_ = nextBadge;
        activeFontSetting_ = preferredFamily;
        return true;
    }

    float MeasureTextWidth(const std::wstring& text, bool isBadge) const {
        if (text.empty()) {
            return 0.0f;
        }
        IDWriteTextFormat* fmt = isBadge ? badgeFormat_.Get() : textFormat_.Get();
        if (dwriteFactory_ && fmt) {
            ComPtr<IDWriteTextLayout> layout;
            if (SUCCEEDED(dwriteFactory_->CreateTextLayout(
                    text.c_str(),
                    static_cast<UINT32>(text.size()),
                    fmt,
                    8192.0f,
                    64.0f,
                    &layout))) {
                DWRITE_TEXT_METRICS metrics{};
                if (SUCCEEDED(layout->GetMetrics(&metrics))) {
                    return metrics.widthIncludingTrailingWhitespace;
                }
            }
        }
        return static_cast<float>(text.size()) * (isBadge ? 7.0f : 8.2f);
    }

    void Shutdown() {
        ReleaseDib();
        roundJoinStyle_.Reset();
        badgeFormat_.Reset();
        textFormat_.Reset();
        target_.Reset();
        dwriteFactory_.Reset();
        d2dFactory_.Reset();
        hwnd_ = nullptr;
    }

    static float MixScalar(float a, float b, float t) {
        return a + (b - a) * t;
    }

    static D2D1_COLOR_F MixColor(const D2D1_COLOR_F& a, const D2D1_COLOR_F& b, float t) {
        return D2D1::ColorF(
            MixScalar(a.r, b.r, t),
            MixScalar(a.g, b.g, t),
            MixScalar(a.b, b.b, t),
            MixScalar(a.a, b.a, t));
    }

    static float SkipSmooth(float x) {
        x = std::clamp(x, 0.0f, 1.0f);
        return x * x * (3.0f - 2.0f * x);
    }

    static float SkipEaseInOut(float x) {
        x = std::clamp(x, 0.0f, 1.0f);
        return x < 0.5f ? 4.0f * x * x * x : 1.0f - std::pow(-2.0f * x + 2.0f, 3.0f) / 2.0f;
    }

    bool EnsureRoundJoinStyle() {
        if (roundJoinStyle_) return true;
        if (!d2dFactory_) return false;
        return SUCCEEDED(d2dFactory_->CreateStrokeStyle(
                   D2D1::StrokeStyleProperties(D2D1_CAP_STYLE_ROUND, D2D1_CAP_STYLE_ROUND,
                                               D2D1_CAP_STYLE_ROUND, D2D1_LINE_JOIN_ROUND, 10.0f,
                                               D2D1_DASH_STYLE_SOLID, 0.0f),
                   nullptr, 0, &roundJoinStyle_)) && roundJoinStyle_;
    }

    void DrawPlasmaThread(
        D2D1_RECT_F rect,
        GideonState state,
        D2D1_COLOR_F accent,
        float phase,
        float audioLevel,
        float kick,
        float igniteT) {
        constexpr int kPts = 34;
        const float w = rect.right - rect.left;
        const float h = rect.bottom - rect.top;
        const float cy = (rect.top + rect.bottom) * 0.5f;
        const float maxA = h * 0.46f;
        const float t = igniteT;
        const bool hasAudio =
            (state == GideonState::Listening || state == GideonState::Speaking) && audioLevel >= 0.005f;
        const float activeLevel = hasAudio ? std::clamp(audioLevel, 0.0f, 1.0f) : 0.0f;
        const float activeKick = hasAudio ? std::clamp(kick, 0.0f, 1.0f) : 0.0f;

        EnsureRoundJoinStyle();
        ComPtr<ID2D1SolidColorBrush> accentBrush;
        ComPtr<ID2D1SolidColorBrush> hot;
        if (FAILED(target_->CreateSolidColorBrush(accent, &accentBrush)) || !accentBrush) {
            return;
        }
        target_->CreateSolidColorBrush(MixColor(accent, D2D1::ColorF(1.0f, 1.0f, 1.0f, 1.0f), 0.6f), &hot);

        const float front = t < 0.15f ? -0.4f : -0.4f + 1.9f * SkipEaseInOut((t - 0.15f) / 0.78f);

        for (int strand = 0; strand < 2; ++strand) {
            D2D1_POINT_2F pts[kPts];
            for (int i = 0; i < kPts; ++i) {
                const float xn = static_cast<float>(i) / static_cast<float>(kPts - 1);
                const float xd = xn;
                const float env = std::pow(std::max(0.0f, std::sin(3.14159265f * xn)), 0.7f);
                const float spatial = 0.5f + 0.5f * std::sin(xn * 4.6f - phase * 0.75f) * std::cos(xn * 2.4f + phase * 0.40f);
                const float band = std::clamp(activeLevel * (0.65f + 0.50f * spatial) + 0.16f * activeKick, 0.0f, 1.15f);

                float ignite = 1.0f;
                float boost = 0.0f;
                if (t >= 0.0f && t < 1.0f) {
                    if (t < 0.15f) {
                        ignite = 1.0f - SkipSmooth(t / 0.15f);
                    } else {
                        ignite = SkipSmooth((front - xd) / 0.22f + 0.15f);
                        const float g = (xd - front) / 0.16f;
                        boost = (0.35f * std::min(1.0f, activeLevel * 3.0f)) * std::exp(-g * g);
                    }
                }
                const float ph = phase + (strand ? 3.14159265f : 0.0f);
                const float wave = std::sin(xn * 5.8f - ph) * 0.72f +
                                   std::sin(xn * 9.5f + ph * 0.45f) * 0.28f;
                const float A = maxA * env * (band * ignite + boost * env);
                pts[i] = D2D1::Point2F(rect.left + xn * w, cy + wave * A * (strand ? -1.0f : 1.0f));
            }
            ComPtr<ID2D1PathGeometry> path;
            if (FAILED(d2dFactory_->CreatePathGeometry(&path)) || !path) continue;
            ComPtr<ID2D1GeometrySink> sink;
            if (FAILED(path->Open(&sink)) || !sink) continue;
            sink->BeginFigure(pts[0], D2D1_FIGURE_BEGIN_HOLLOW);
            sink->AddLines(pts + 1, kPts - 1);
            sink->EndFigure(D2D1_FIGURE_END_OPEN);
            if (FAILED(sink->Close())) continue;

            // Glow underlay, vivid body, white-hot center filament
            accentBrush->SetOpacity(strand ? 0.16f : 0.22f);
            target_->DrawGeometry(path.Get(), accentBrush.Get(), 4.2f, roundJoinStyle_.Get());
            accentBrush->SetOpacity(strand ? 0.62f : 0.95f);
            target_->DrawGeometry(path.Get(), accentBrush.Get(), strand ? 1.1f : 1.6f, roundJoinStyle_.Get());
            if (hot && !strand) {
                hot->SetOpacity(0.40f + 0.40f * activeKick);
                target_->DrawGeometry(path.Get(), hot.Get(), 0.7f, roundJoinStyle_.Get());
            }
        }

        // Riding ignition spark OR subtle thinking glint along the straight filament
        if (t >= 0.15f && t < 1.0f && hot) {
            const float xd = std::clamp(front, 0.0f, 1.0f);
            const float a = 1.0f - std::clamp((t - 0.80f) / 0.20f, 0.0f, 1.0f);
            if (front > -0.1f && front < 1.15f) {
                hot->SetOpacity(0.85f * a);
                target_->FillEllipse(D2D1::Ellipse(D2D1::Point2F(rect.left + xd * w, cy), 2.2f, 2.2f), hot.Get());
                accentBrush->SetOpacity(0.28f * a);
                target_->FillEllipse(D2D1::Ellipse(D2D1::Point2F(rect.left + xd * w, cy), 5.5f, 5.5f), accentBrush.Get());
            }
        } else if (state == GideonState::Thinking && hot) {
            const float glintXd = std::fmod(phase * 0.18f, 1.4f) - 0.2f;
            if (glintXd >= 0.0f && glintXd <= 1.0f) {
                const float a = 0.58f * std::sin(3.14159265f * glintXd);
                if (a > 0.02f) {
                    hot->SetOpacity(0.85f * a);
                    target_->FillEllipse(D2D1::Ellipse(D2D1::Point2F(rect.left + glintXd * w, cy), 1.8f, 1.8f), hot.Get());
                    accentBrush->SetOpacity(0.28f * a);
                    target_->FillEllipse(D2D1::Ellipse(D2D1::Point2F(rect.left + glintXd * w, cy), 4.8f, 4.8f), accentBrush.Get());
                }
            }
        }
    }

    void Render(
        int x,
        int y,
        int width,
        int height,
        float masterOpacity,
        float phase,
        float audioLevel,
        float kick,
        float igniteT,
        GideonState state,
        D2D1_COLOR_F accent,
        const std::wstring& primaryText,
        const std::wstring& engineBadge,
        int bgOpacityPct,
        const std::wstring& fontFamily,
        float marqueeScrollX,
        float marqueeOverflowPx) {
        if (!target_ || !hwnd_ || width <= 0 || height <= 0) {
            return;
        }
        EnsureTextFormats(fontFamily);
        if (!EnsureDib(width, height)) {
            return;
        }

        RECT bindRect{0, 0, width, height};
        if (FAILED(target_->BindDC(memDC_, &bindRect))) {
            return;
        }

        target_->BeginDraw();
        target_->SetTextAntialiasMode(D2D1_TEXT_ANTIALIAS_MODE_GRAYSCALE);
        target_->Clear(D2D1::ColorF(0.0f, 0.0f, 0.0f, 0.0f));

        const float padX = static_cast<float>(SHADOW_PAD_X);
        const float padTop = static_cast<float>(SHADOW_PAD_TOP);
        const float padBottom = static_cast<float>(SHADOW_PAD_BOTTOM);
        const float pillW = std::max(24.0f, static_cast<float>(width) - padX * 2.0f);
        const float pillH = std::max(20.0f, static_cast<float>(height) - padTop - padBottom);
        const float radius = pillH * 0.5f;
        const D2D1_ROUNDED_RECT pillRect = D2D1::RoundedRect(
            D2D1::RectF(padX, padTop, padX + pillW, padTop + pillH), radius, radius);

        ComPtr<ID2D1SolidColorBrush> brush;

        // 1. Soft multi-ring Gaussian-approximated drop shadow inside layered window padding
        struct ShadowRing {
            float expand;
            float dy;
            float alpha;
        };
        static constexpr ShadowRing kShadowRings[] = {
            {7.0f, 2.5f, 0.014f},
            {5.0f, 2.2f, 0.028f},
            {3.5f, 2.0f, 0.048f},
            {2.0f, 1.8f, 0.072f},
            {1.0f, 1.5f, 0.095f},
        };
        for (const auto& ring : kShadowRings) {
            D2D1_ROUNDED_RECT sr = D2D1::RoundedRect(
                D2D1::RectF(
                    padX - ring.expand,
                    padTop + ring.dy - ring.expand * 0.65f,
                    padX + pillW + ring.expand,
                    padTop + pillH + ring.dy + ring.expand),
                radius + ring.expand,
                radius + ring.expand);
            if (SUCCEEDED(target_->CreateSolidColorBrush(D2D1::ColorF(0.0f, 0.0f, 0.0f, ring.alpha), &brush))) {
                target_->FillRoundedRectangle(sr, brush.Get());
                brush.Reset();
            }
        }

        // 2. Pure jet-black Apple Dynamic Island fill (#000000 @ ~96% opacity)
        float bgAlpha = std::clamp(bgOpacityPct / 100.0f, 0.50f, 1.0f);
        if (SUCCEEDED(target_->CreateSolidColorBrush(D2D1::ColorF(0.0f, 0.0f, 0.0f, bgAlpha), &brush))) {
            target_->FillRoundedRectangle(pillRect, brush.Get());
            brush.Reset();
        }

        // 3. Localized soft radial ambient glow ONLY behind the Plasma Thread (clipped to pill)
        const float centerY = padTop + pillH * 0.5f;
        const float glowCx = padX + 14.0f + PLASMA_WIDTH_PX * 0.5f;
        ComPtr<ID2D1RoundedRectangleGeometry> pillGeo;
        ComPtr<ID2D1Layer> clipLayer;
        if (SUCCEEDED(d2dFactory_->CreateRoundedRectangleGeometry(pillRect, &pillGeo)) &&
            SUCCEEDED(target_->CreateLayer(nullptr, &clipLayer))) {
            target_->PushLayer(
                D2D1::LayerParameters(D2D1::InfiniteRect(), pillGeo.Get()),
                clipLayer.Get());

            const D2D1_GRADIENT_STOP stops[] = {
                {0.0f, D2D1::ColorF(accent.r, accent.g, accent.b, 0.30f)},
                {0.55f, D2D1::ColorF(accent.r, accent.g, accent.b, 0.11f)},
                {1.0f, D2D1::ColorF(accent.r, accent.g, accent.b, 0.0f)},
            };
            ComPtr<ID2D1GradientStopCollection> stopCollection;
            if (SUCCEEDED(target_->CreateGradientStopCollection(stops, ARRAYSIZE(stops), &stopCollection))) {
                ComPtr<ID2D1RadialGradientBrush> radialBrush;
                D2D1_RADIAL_GRADIENT_BRUSH_PROPERTIES rprops = D2D1::RadialGradientBrushProperties(
                    D2D1::Point2F(glowCx, centerY),
                    D2D1::Point2F(0.0f, 0.0f),
                    34.0f,
                    22.0f);
                if (SUCCEEDED(target_->CreateRadialGradientBrush(rprops, stopCollection.Get(), &radialBrush))) {
                    target_->FillEllipse(D2D1::Ellipse(D2D1::Point2F(glowCx, centerY), 34.0f, 22.0f), radialBrush.Get());
                }
            }
            target_->PopLayer();
        }

        // 4. Razor-thin 1px specular inner hairline rim (rgba(255,255,255,0.14))
        const D2D1_ROUNDED_RECT innerRim = D2D1::RoundedRect(
            D2D1::RectF(padX + 0.5f, padTop + 0.5f, padX + pillW - 0.5f, padTop + pillH - 0.5f),
            std::max(1.0f, radius - 0.5f),
            std::max(1.0f, radius - 0.5f));
        if (SUCCEEDED(target_->CreateSolidColorBrush(D2D1::ColorF(1.0f, 1.0f, 1.0f, 0.14f), &brush))) {
            target_->DrawRoundedRectangle(innerRim, brush.Get(), 1.0f);
            brush.Reset();
        }

        // 5. Left state indicator: Dynamic Island Plasma Thread
        float cursorX = padX + 18.0f;
        if (state != GideonState::Idle) {
            D2D1_RECT_F plasmaRect = D2D1::RectF(
                padX + 14.0f,
                centerY - PLASMA_HEIGHT_PX * 0.5f,
                padX + 14.0f + PLASMA_WIDTH_PX,
                centerY + PLASMA_HEIGHT_PX * 0.5f);
            DrawPlasmaThread(plasmaRect, state, accent, phase, audioLevel, kick, igniteT);
            cursorX = padX + 14.0f + PLASMA_WIDTH_PX + 10.0f;
        }

        // 6. Optional right-side pill badge
        float rightReserved = 17.0f;
        if (!engineBadge.empty()) {
            float badgeTextW = MeasureTextWidth(engineBadge, true);
            float badgeW = std::max(46.0f, badgeTextW + 18.0f);
            float badgeH = 21.0f;
            float badgeX = padX + pillW - badgeW - 11.0f;
            float badgeY = centerY - badgeH * 0.5f;
            D2D1_ROUNDED_RECT bRect = D2D1::RoundedRect(
                D2D1::RectF(badgeX, badgeY, badgeX + badgeW, badgeY + badgeH), badgeH * 0.5f, badgeH * 0.5f);

            if (SUCCEEDED(target_->CreateSolidColorBrush(D2D1::ColorF(accent.r, accent.g, accent.b, 0.17f), &brush))) {
                target_->FillRoundedRectangle(bRect, brush.Get());
                brush.Reset();
            }
            if (SUCCEEDED(target_->CreateSolidColorBrush(D2D1::ColorF(accent.r, accent.g, accent.b, 0.44f), &brush))) {
                target_->DrawRoundedRectangle(bRect, brush.Get(), 1.0f);
                brush.Reset();
            }
            D2D1_COLOR_F badgeFg = D2D1::ColorF(
                std::min(1.0f, accent.r + 0.23f),
                std::min(1.0f, accent.g + 0.23f),
                std::min(1.0f, accent.b + 0.23f),
                1.0f);
            if (SUCCEEDED(target_->CreateSolidColorBrush(badgeFg, &brush))) {
                target_->DrawTextW(
                    engineBadge.c_str(),
                    static_cast<UINT32>(engineBadge.size()),
                    badgeFormat_.Get(),
                    D2D1::RectF(badgeX, badgeY, badgeX + badgeW, badgeY + badgeH),
                    brush.Get());
                brush.Reset();
            }
            rightReserved = badgeW + 21.0f;
        }

        // 7. Crisp pure white SF Pro Semibold primary text (with clipped 60 FPS feathered marquee)
        float textRight = std::max(cursorX + 24.0f, padX + pillW - rightReserved);
        float textViewportW = std::max(24.0f, textRight - cursorX);
        D2D1_RECT_F textClipRect = D2D1::RectF(cursorX, padTop, textRight, padTop + pillH);
        target_->PushAxisAlignedClip(textClipRect, D2D1_ANTIALIAS_MODE_PER_PRIMITIVE);
        if (SUCCEEDED(target_->CreateSolidColorBrush(D2D1::ColorF(1.0f, 1.0f, 1.0f, 1.0f), &brush))) {
            float drawLeft = cursorX - marqueeScrollX;
            float drawRight = (marqueeOverflowPx > 2.0f)
                ? std::max(textRight, drawLeft + textViewportW + marqueeScrollX + marqueeOverflowPx + 64.0f)
                : textRight;
            target_->DrawTextW(
                primaryText.c_str(),
                static_cast<UINT32>(primaryText.size()),
                textFormat_.Get(),
                D2D1::RectF(drawLeft, padTop, drawRight, padTop + pillH),
                brush.Get());
            brush.Reset();
        }
        if (marqueeOverflowPx > 2.0f) {
            float featherW = std::min(MARQUEE_FEATHER_PX, textViewportW * 0.4f);
            if (marqueeScrollX > 1.0f && featherW > 1.0f) {
                const D2D1_GRADIENT_STOP leftStops[] = {
                    {0.0f, D2D1::ColorF(0.0f, 0.0f, 0.0f, bgAlpha)},
                    {1.0f, D2D1::ColorF(0.0f, 0.0f, 0.0f, 0.0f)},
                };
                ComPtr<ID2D1GradientStopCollection> leftStopCol;
                if (SUCCEEDED(target_->CreateGradientStopCollection(leftStops, ARRAYSIZE(leftStops), &leftStopCol))) {
                    ComPtr<ID2D1LinearGradientBrush> leftFade;
                    D2D1_LINEAR_GRADIENT_BRUSH_PROPERTIES lgProps = D2D1::LinearGradientBrushProperties(
                        D2D1::Point2F(cursorX, 0.0f),
                        D2D1::Point2F(cursorX + featherW, 0.0f));
                    if (SUCCEEDED(target_->CreateLinearGradientBrush(lgProps, leftStopCol.Get(), &leftFade))) {
                        target_->FillRectangle(
                            D2D1::RectF(cursorX, padTop + 1.0f, cursorX + featherW, padTop + pillH - 1.0f),
                            leftFade.Get());
                    }
                }
            }
            if (marqueeScrollX < (marqueeOverflowPx - 2.0f) && featherW > 1.0f) {
                const D2D1_GRADIENT_STOP rightStops[] = {
                    {0.0f, D2D1::ColorF(0.0f, 0.0f, 0.0f, 0.0f)},
                    {1.0f, D2D1::ColorF(0.0f, 0.0f, 0.0f, bgAlpha)},
                };
                ComPtr<ID2D1GradientStopCollection> rightStopCol;
                if (SUCCEEDED(target_->CreateGradientStopCollection(rightStops, ARRAYSIZE(rightStops), &rightStopCol))) {
                    ComPtr<ID2D1LinearGradientBrush> rightFade;
                    D2D1_LINEAR_GRADIENT_BRUSH_PROPERTIES lgProps = D2D1::LinearGradientBrushProperties(
                        D2D1::Point2F(textRight - featherW, 0.0f),
                        D2D1::Point2F(textRight, 0.0f));
                    if (SUCCEEDED(target_->CreateLinearGradientBrush(lgProps, rightStopCol.Get(), &rightFade))) {
                        target_->FillRectangle(
                            D2D1::RectF(textRight - featherW, padTop + 1.0f, textRight, padTop + pillH - 1.0f),
                            rightFade.Get());
                    }
                }
            }
        }
        target_->PopAxisAlignedClip();

        HRESULT hr = target_->EndDraw();
        if (hr == D2DERR_RECREATE_TARGET) {
            return;
        }

        HDC screenDC = GetDC(nullptr);
        POINT ptDst{x, y};
        SIZE sz{width, height};
        POINT ptSrc{0, 0};
        BYTE alphaByte = static_cast<BYTE>(std::clamp(static_cast<int>(std::lround(masterOpacity * 255.0f)), 0, 255));
        BLENDFUNCTION blend{AC_SRC_OVER, 0, alphaByte, AC_SRC_ALPHA};
        UpdateLayeredWindow(hwnd_, screenDC, &ptDst, &sz, memDC_, &ptSrc, 0, &blend, ULW_ALPHA);
        ReleaseDC(nullptr, screenDC);
        lastX_ = x;
        lastY_ = y;
        lastW_ = width;
        lastH_ = height;
        lastAlpha_ = alphaByte;
        lastState_ = state;
        lastPrimary_ = primaryText;
        lastBadge_ = engineBadge;
        lastBgOpacity_ = bgOpacityPct;
        lastFont_ = fontFamily;
        lastScrollKey_ = static_cast<int>(std::lround(marqueeScrollX * 4.0f));
        lastOverflowKey_ = static_cast<int>(std::lround(marqueeOverflowPx));
        hasLastFrame_ = true;
    }

    bool ShouldSkipRender(
        int x,
        int y,
        int width,
        int height,
        float masterOpacity,
        float audioLevel,
        float igniteT,
        GideonState state,
        const std::wstring& primaryText,
        const std::wstring& engineBadge,
        int bgOpacityPct,
        const std::wstring& fontFamily,
        float marqueeScrollX,
        float marqueeOverflowPx) const {
        if (!hasLastFrame_) return false;
        const bool hasAudio =
            (state == GideonState::Listening || state == GideonState::Speaking) && audioLevel >= 0.005f;
        const bool igniting = (igniteT >= 0.0f && igniteT < 1.0f);
        if (hasAudio || igniting || state == GideonState::Thinking) {
            return false;
        }
        BYTE alphaByte = static_cast<BYTE>(std::clamp(static_cast<int>(std::lround(masterOpacity * 255.0f)), 0, 255));
        int scrollKey = static_cast<int>(std::lround(marqueeScrollX * 4.0f));
        int overflowKey = static_cast<int>(std::lround(marqueeOverflowPx));
        return x == lastX_ && y == lastY_ && width == lastW_ && height == lastH_ &&
               alphaByte == lastAlpha_ && state == lastState_ &&
               primaryText == lastPrimary_ && engineBadge == lastBadge_ &&
               bgOpacityPct == lastBgOpacity_ && fontFamily == lastFont_ &&
               scrollKey == lastScrollKey_ && overflowKey == lastOverflowKey_;
    }

    void ResetFrameCache() {
        hasLastFrame_ = false;
    }

private:
    std::wstring ResolveFontFamily(const std::wstring& preferred, std::initializer_list<const wchar_t*> fallbacks) const {
        if (!dwriteFactory_) {
            return !preferred.empty() ? preferred : L"Segoe UI";
        }
        ComPtr<IDWriteFontCollection> collection;
        if (FAILED(dwriteFactory_->GetSystemFontCollection(&collection)) || !collection) {
            return !preferred.empty() ? preferred : L"Segoe UI";
        }
        auto hasFamily = [&](const std::wstring& name) -> bool {
            if (name.empty()) return false;
            UINT32 idx = 0;
            BOOL exists = FALSE;
            return SUCCEEDED(collection->FindFamilyName(name.c_str(), &idx, &exists)) && exists;
        };
        if (hasFamily(preferred)) {
            return preferred;
        }
        for (const wchar_t* cand : fallbacks) {
            if (cand && hasFamily(cand)) {
                return cand;
            }
        }
        return L"Segoe UI";
    }
    bool EnsureDib(int w, int h) {
        if (memDC_ && dibW_ == w && dibH_ == h) {
            return true;
        }
        ReleaseDib();

        HDC screenDC = GetDC(nullptr);
        memDC_ = CreateCompatibleDC(screenDC);
        BITMAPINFO bmi{};
        bmi.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
        bmi.bmiHeader.biWidth = w;
        bmi.bmiHeader.biHeight = -h;
        bmi.bmiHeader.biPlanes = 1;
        bmi.bmiHeader.biBitCount = 32;
        bmi.bmiHeader.biCompression = BI_RGB;
        void* bits = nullptr;
        hbmp_ = CreateDIBSection(screenDC, &bmi, DIB_RGB_COLORS, &bits, nullptr, 0);
        ReleaseDC(nullptr, screenDC);

        if (!memDC_ || !hbmp_) {
            ReleaseDib();
            return false;
        }
        oldBmp_ = SelectObject(memDC_, hbmp_);
        dibW_ = w;
        dibH_ = h;
        return true;
    }

    void ReleaseDib() {
        if (memDC_ && oldBmp_) {
            SelectObject(memDC_, oldBmp_);
            oldBmp_ = nullptr;
        }
        if (hbmp_) {
            DeleteObject(hbmp_);
            hbmp_ = nullptr;
        }
        if (memDC_) {
            DeleteDC(memDC_);
            memDC_ = nullptr;
        }
        dibW_ = 0;
        dibH_ = 0;
    }

    HWND hwnd_ = nullptr;
    ComPtr<ID2D1Factory> d2dFactory_;
    ComPtr<IDWriteFactory> dwriteFactory_;
    ComPtr<ID2D1DCRenderTarget> target_;
    ComPtr<ID2D1StrokeStyle> roundJoinStyle_;
    ComPtr<IDWriteTextFormat> textFormat_;
    ComPtr<IDWriteTextFormat> badgeFormat_;
    std::wstring activeFontSetting_;
    HDC memDC_ = nullptr;
    HBITMAP hbmp_ = nullptr;
    HGDIOBJ oldBmp_ = nullptr;
    int dibW_ = 0;
    int dibH_ = 0;
    bool hasLastFrame_ = false;
    int lastX_ = 0;
    int lastY_ = 0;
    int lastW_ = 0;
    int lastH_ = 0;
    BYTE lastAlpha_ = 0;
    GideonState lastState_ = GideonState::Idle;
    std::wstring lastPrimary_;
    std::wstring lastBadge_;
    int lastBgOpacity_ = 0;
    std::wstring lastFont_;
    int lastScrollKey_ = 0;
    int lastOverflowKey_ = 0;
};

struct OverlayRuntime {
    std::wstring statePath;
    std::wstring audioLevelPath;
    FILETIME lastWriteTime{};
    DWORD lastSizeLow = 0;
    bool hasFileSample = false;

    GideonSnapshot snap;
    GideonSnapshot displaySnap;
    bool hasShownActive = false;
    bool inIdleHold = false;
    std::chrono::steady_clock::time_point idleSince{};
    std::chrono::steady_clock::time_point lastActiveChange = std::chrono::steady_clock::now();
    std::chrono::steady_clock::time_point animOrigin = std::chrono::steady_clock::now();
    std::chrono::steady_clock::time_point lastTick = std::chrono::steady_clock::now();
    bool hasLastTick = false;

    // 60 FPS spring & Plasma Thread state
    bool animActive = false;
    GideonState prevAnimState = GideonState::Idle;
    float currentWidth = 0.0f;
    float widthVel = 0.0f;
    float slideY = -10.0f;
    float slideVel = 0.0f;
    float opacity = 0.0f;
    float audioLevel = 0.0f;
    float audioSlow = 0.0f;
    float kick = 0.0f;
    float plasmaPhase = 0.0f;
    float igniteT = -1.0f;
    std::wstring marqueeText;
    GideonState marqueeState = GideonState::Idle;
    bool liveSpeakingActive = false;
    float marqueeElapsedSec = 0.0f;
    float marqueeScrollX = 0.0f;
    float marqueeOverflowPx = 0.0f;

    bool windowShown = false;
    HWND lastFgHwnd = nullptr;
    int targetWidthHeld = 0;
    UINT currentTimerMs = IDLE_POLL_MS;
    PillRenderer renderer;
};

double GetCurrentUnixSeconds() {
    FILETIME ft{};
    GetSystemTimeAsFileTime(&ft);
    ULARGE_INTEGER uli{};
    uli.LowPart = ft.dwLowDateTime;
    uli.HighPart = ft.dwHighDateTime;
    constexpr unsigned long long kEpochDiff100Ns = 116444736000000000ULL;
    if (uli.QuadPart <= kEpochDiff100Ns) {
        return 0.0;
    }
    return static_cast<double>(uli.QuadPart - kEpochDiff100Ns) / 10000000.0;
}

bool IsGenericThinkingDetail(const std::wstring& detail) {
    return _wcsicmp(detail.c_str(), L"thinking") == 0 ||
           _wcsicmp(detail.c_str(), L"thinking...") == 0 ||
           _wcsicmp(detail.c_str(), L"hot mic") == 0 ||
           _wcsicmp(detail.c_str(), L"hot-mic") == 0 ||
           _wcsicmp(detail.c_str(), L"ptt") == 0;
}

std::wstring ToLowerTrimmed(const std::wstring& input) {
    size_t start = 0;
    while (start < input.size() && iswspace(input[start])) ++start;
    size_t end = input.size();
    while (end > start && iswspace(input[end - 1])) --end;
    std::wstring out;
    out.reserve(end - start);
    for (size_t i = start; i < end; ++i) {
        out.push_back(static_cast<wchar_t>(towlower(input[i])));
    }
    return out;
}

std::wstring FormatModelBadge(const std::wstring& modelRaw, const std::wstring& engineRaw) {
    std::wstring m = ToLowerTrimmed(modelRaw);
    std::wstring e = ToLowerTrimmed(engineRaw);
    if (!m.empty()) {
        if (m == L"gemini-4-hydrogen" || m == L"hydrogen") return L"HYDROGEN";
        if (m == L"gemini-helium" || m == L"helium") return L"HELIUM";
        if (m == L"gemini-4-live" || m == L"models/gemini-4-live") return L"4 LIVE";
        if (m == L"gemini-3.8-live") return L"3.8 LIVE";
        if (m == L"gemini-transcribe-live-1") return L"LIVE STT";
        if (m == L"gemini-2.5-flash") return L"2.5 FLASH";
        if (m == L"gemini-3.5-flash-lite") return L"3.5 LITE";
        if (m == L"gemini-3.5-flash") return L"3.5 FLASH";
        if (m == L"gemini-3-flash-preview" || m == L"gemini-3-flash") return L"3 FLASH";
        if (m == L"gemini-4-neon") return L"NEON";
        if (m == L"gemini-4-carbon") return L"CARBON";
        if (m.rfind(L"gemini-", 0) == 0) {
            std::wstring cleaned = m.substr(7);
            const std::wstring previewSuffix = L"-preview";
            if (cleaned.size() > previewSuffix.size() &&
                cleaned.compare(cleaned.size() - previewSuffix.size(), previewSuffix.size(), previewSuffix) == 0) {
                cleaned.erase(cleaned.size() - previewSuffix.size());
            }
            for (wchar_t& ch : cleaned) {
                if (ch == L'-') ch = L' ';
            }
            std::wstring out;
            bool prevSpace = true;
            for (wchar_t ch : cleaned) {
                if (ch == L' ') {
                    if (!prevSpace) {
                        out.push_back(L' ');
                        prevSpace = true;
                    }
                } else {
                    out.push_back(static_cast<wchar_t>(towupper(ch)));
                    prevSpace = false;
                }
            }
            while (!out.empty() && out.back() == L' ') out.pop_back();
            if (!out.empty()) return out;
        }
        if (m == L"gpt-6.1-terra" || m == L"codex" || m.rfind(L"gpt-", 0) == 0) return L"CODEX";
        if (m == L"agy") return L"AGY";
        if (m == L"local_music") return L"MUSIC";
        if (m == L"win_tools" || m == L"reflex") return L"FAST";
    }
    if (!e.empty()) {
        if (e == L"codex") return L"CODEX";
        if (e == L"hydrogen") return L"HYDROGEN";
        if (e == L"gemini_live") return L"4 LIVE";
        if (e == L"gemini_transcribe_live") return L"LIVE STT";
        if (e == L"agy") return L"AGY";
        if (e == L"local_music") return L"MUSIC";
        if (e == L"win_tools" || e == L"reflex") return L"FAST";
        std::wstring out;
        for (wchar_t ch : e) {
            out.push_back(static_cast<wchar_t>(towupper(ch == L'_' ? L' ' : ch)));
        }
        if (out.size() > 14) out.resize(14);
        return out;
    }
    if (!m.empty()) {
        std::wstring out;
        for (wchar_t ch : m) {
            out.push_back(static_cast<wchar_t>(towupper((ch == L'-' || ch == L'_') ? L' ' : ch)));
        }
        if (out.size() > 14) out.resize(14);
        return out;
    }
    return L"";
}

bool PollStateFile(OverlayRuntime* rt) {
    if (rt->statePath.empty()) {
        return false;
    }
    WIN32_FILE_ATTRIBUTE_DATA fad{};
    if (!GetFileAttributesExW(rt->statePath.c_str(), GetFileExInfoStandard, &fad)) {
        return false;
    }
    if (rt->hasFileSample &&
        CompareFileTime(&fad.ftLastWriteTime, &rt->lastWriteTime) == 0 &&
        fad.nFileSizeLow == rt->lastSizeLow) {
        return false;
    }

    HANDLE hFile = CreateFileW(
        rt->statePath.c_str(), GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        nullptr, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (hFile == INVALID_HANDLE_VALUE) {
        return false;
    }

    std::string content;
    char buf[4096];
    DWORD bytesRead = 0;
    while (ReadFile(hFile, buf, sizeof(buf), &bytesRead, nullptr) && bytesRead > 0) {
        content.append(buf, bytesRead);
        if (content.size() > 65536) {
            break;
        }
    }
    CloseHandle(hFile);

    if (content.empty() || content.find('{') == std::string::npos) {
        return false;
    }

    rt->lastWriteTime = fad.ftLastWriteTime;
    rt->lastSizeLow = fad.nFileSizeLow;
    rt->hasFileSample = true;

    GideonSnapshot next;
    next.state = ParseStateName(ExtractJsonString(content, "state"));
    next.detail = TruncateText(ExtractJsonString(content, "detail"), 96);
    next.transcript = TruncateText(ExtractJsonString(content, "transcript"), 260);
    next.reply = TruncateText(ExtractJsonString(content, "reply"), 420);
    next.engine = ExtractJsonString(content, "engine");
    next.model = ExtractJsonString(content, "model");
    next.hotMic = ExtractJsonBool(content, "hot_mic", false);
    next.ts = ExtractJsonDouble(content, "ts", 0.0);
    next.pid = static_cast<DWORD>(std::max(0.0, ExtractJsonDouble(content, "pid", 0.0)));

    auto now = std::chrono::steady_clock::now();
    GideonSnapshot prevSnap = rt->snap;
    if (next.ts > 0.0 && prevSnap.ts > 0.0 && (next.ts + 1e-6) < prevSnap.ts) {
        return false;
    }
    GideonState prevState = prevSnap.state;
    rt->snap = next;
    if (next.state != GideonState::Idle) {
        rt->displaySnap = next;
        rt->hasShownActive = true;
        rt->inIdleHold = false;
        if (prevState != next.state || prevSnap.hotMic != next.hotMic || prevSnap.ts != next.ts ||
            prevSnap.detail != next.detail || prevSnap.transcript != next.transcript ||
            prevSnap.reply != next.reply || prevSnap.model != next.model || next.ts <= 0.0) {
            rt->lastActiveChange = now;
        }
        if (prevState == GideonState::Idle) {
            rt->animOrigin = now;
        }
    } else if (prevState != GideonState::Idle && rt->hasShownActive) {
        rt->inIdleHold = true;
        rt->idleSince = now;
    }
    return true;
}

RECT GetTargetMonitorRect(const Settings& s) {
    HMONITOR hmon = nullptr;
    if (s.followMouse) {
        POINT pt{};
        if (GetCursorPos(&pt)) {
            hmon = MonitorFromPoint(pt, MONITOR_DEFAULTTONEAREST);
        }
    }
    if (!hmon) {
        hmon = MonitorFromPoint(POINT{0, 0}, MONITOR_DEFAULTTOPRIMARY);
    }
    MONITORINFO mi{};
    mi.cbSize = sizeof(mi);
    if (hmon && GetMonitorInfoW(hmon, &mi)) {
        return mi.rcMonitor;
    }
    return RECT{0, 0, GetSystemMetrics(SM_CXSCREEN), GetSystemMetrics(SM_CYSCREEN)};
}

void TickOverlay(HWND hwnd, OverlayRuntime* rt) {
    PollStateFile(rt);
    Settings s = GetSettingsCopy();
    auto now = std::chrono::steady_clock::now();
    float dt = rt->hasLastTick ? std::chrono::duration<float>(now - rt->lastTick).count() : (1.0f / 60.0f);
    dt = std::clamp(dt, 0.001f, 0.10f);
    rt->lastTick = now;
    rt->hasLastTick = true;

    double nowUnix = GetCurrentUnixSeconds();

    bool staleActive = false;
    if (rt->snap.state != GideonState::Idle) {
        if (rt->snap.pid != 0 && !IsPidAlive(rt->snap.pid)) {
            staleActive = true;
        } else if (rt->snap.ts > 0.0 && nowUnix > 0.0 && (nowUnix - rt->snap.ts) > STALE_GENERAL_S) {
            staleActive = true;
        } else if (rt->snap.state == GideonState::Listening) {
            double maxListenSec = rt->snap.hotMic ? STALE_LISTENING_HOT_MIC_S : STALE_LISTENING_PTT_S;
            double steadyAgeSec = std::chrono::duration<double>(now - rt->lastActiveChange).count();
            if ((rt->snap.ts > 0.0 && nowUnix > 0.0 && (nowUnix - rt->snap.ts) > maxListenSec) ||
                steadyAgeSec > maxListenSec) {
                staleActive = true;
            }
        }
    }

    if (staleActive) {
        rt->snap.state = GideonState::Idle;
        if (rt->hasShownActive && !rt->inIdleHold) {
            rt->inIdleHold = true;
            rt->idleSince = now;
        }
    }

    bool wantVisible = false;
    float targetOpacity = 0.0f;
    if (rt->snap.state != GideonState::Idle) {
        wantVisible = true;
        targetOpacity = 1.0f;
    } else if (rt->hasShownActive && rt->inIdleHold) {
        auto elapsedMs = std::chrono::duration_cast<std::chrono::milliseconds>(now - rt->idleSince).count();
        long long effectiveHoldMs = static_cast<long long>(s.idleHoldMs);
        std::wstring dEngine = ToLowerTrimmed(rt->displaySnap.engine);
        std::wstring dModel = ToLowerTrimmed(rt->displaySnap.model);
        bool isLiveSpeakingTurn =
            (rt->displaySnap.state == GideonState::Speaking) &&
            (dEngine == L"gemini_live" ||
             dModel == L"gemini-4-live" ||
             dModel == L"models/gemini-4-live" ||
             dModel == L"gemini-3.8-live");
        if (isLiveSpeakingTurn) {
            effectiveHoldMs = std::min<long long>(effectiveHoldMs, 650LL);
        }
        if (elapsedMs < effectiveHoldMs) {
            wantVisible = true;
            targetOpacity = 1.0f;
        } else if (elapsedMs < effectiveHoldMs + static_cast<long long>(FADE_DURATION_MS)) {
            wantVisible = true;
            targetOpacity = std::clamp(
                1.0f - static_cast<float>(elapsedMs - effectiveHoldMs) / static_cast<float>(FADE_DURATION_MS),
                0.0f, 1.0f);
        } else {
            wantVisible = false;
            targetOpacity = 0.0f;
            rt->hasShownActive = false;
            rt->inIdleHold = false;
        }
    }

    if (s.hideInFullscreen && IsFullscreenActive()) {
        wantVisible = false;
        targetOpacity = 0.0f;
        rt->animActive = false;
        rt->opacity = 0.0f;
        rt->audioLevel = 0.0f;
        rt->audioSlow = 0.0f;
        rt->kick = 0.0f;
        rt->slideY = -10.0f;
        rt->slideVel = 0.0f;
        rt->widthVel = 0.0f;
        rt->igniteT = -1.0f;
        rt->marqueeText.clear();
        rt->marqueeState = GideonState::Idle;
        rt->liveSpeakingActive = false;
        rt->marqueeElapsedSec = 0.0f;
        rt->marqueeScrollX = 0.0f;
        rt->marqueeOverflowPx = 0.0f;
    }

    const GideonSnapshot& disp = (rt->snap.state != GideonState::Idle) ? rt->snap : rt->displaySnap;
    D2D1_COLOR_F accent = s.accentListening;
    std::wstring primary;
    std::wstring badge = FormatModelBadge(disp.model, disp.engine);

    switch (disp.state) {
        case GideonState::Listening: {
            accent = s.accentListening;
            if (!disp.transcript.empty()) {
                primary = disp.transcript;
            } else {
                primary = L"Listening";
            }
            std::wstring listenBadge;
            if (disp.hotMic) {
                listenBadge = L"HOT MIC";
            } else {
                std::wstring mLower = ToLowerTrimmed(disp.model);
                std::wstring eLower = ToLowerTrimmed(disp.engine);
                if (badge == L"4 LIVE" || eLower == L"gemini_live" ||
                    mLower == L"gemini-4-live" || mLower == L"models/gemini-4-live") {
                    listenBadge = L"4 LIVE";
                }
            }
            badge = listenBadge;
            break;
        }
        case GideonState::Thinking:
            accent = s.accentThinking;
            if (!disp.detail.empty() && !IsGenericThinkingDetail(disp.detail)) {
                primary = disp.detail;
            } else {
                primary = L"Thinking";
            }
            break;
        case GideonState::Speaking:
            accent = s.accentSpeaking;
            primary = !disp.reply.empty()
                ? disp.reply
                : (!disp.detail.empty() ? disp.detail : L"Speaking");
            break;
        case GideonState::Error:
            accent = s.accentError;
            primary = !disp.detail.empty() ? disp.detail : (!disp.reply.empty() ? disp.reply : L"Voice pipeline error");
            if (badge.empty()) {
                badge = L"ERR";
            }
            break;
        default:
            accent = s.accentListening;
            primary = L"Ready";
            break;
    }

    rt->renderer.EnsureTextFormats(s.fontFamily);
    RECT mon = GetTargetMonitorRect(s);
    int monW = std::max(320, static_cast<int>(mon.right - mon.left));
    int pillH = PILL_HEIGHT_PX;
    int maxPillW = std::min(MAX_PILL_WIDTH_PX, std::max(136, monW - 48));
    float primaryW = rt->renderer.MeasureTextWidth(primary, false);
    float leftW = (disp.state != GideonState::Idle) ? (14.0f + PLASMA_WIDTH_PX + 10.0f) : 18.0f;
    float rightW = 17.0f;
    if (!badge.empty()) {
        float badgeTextW = rt->renderer.MeasureTextWidth(badge, true);
        float badgeW = std::max(46.0f, badgeTextW + 18.0f);
        rightW = 10.0f + badgeW + 11.0f;
    }
    int contentW = static_cast<int>(std::ceil(leftW + primaryW + rightW));
    int targetPillW = std::clamp(contentW, 136, maxPillW);
    float textViewportW = std::max(24.0f, static_cast<float>(targetPillW) - leftW - rightW);
    float rawOverflowPx = std::max(0.0f, primaryW - textViewportW);
    float overflowPx = (rawOverflowPx > 2.0f) ? rawOverflowPx : 0.0f;

    if (wantVisible && !rt->animActive) {
        rt->animActive = true;
        rt->currentWidth = static_cast<float>(targetPillW);
        rt->targetWidthHeld = targetPillW;
        rt->widthVel = 0.0f;
        rt->slideY = -10.0f;
        rt->slideVel = 0.0f;
        rt->opacity = 0.0f;
        rt->igniteT = 0.0f;
        rt->prevAnimState = disp.state;
    } else if (wantVisible) {
        if (disp.state != rt->prevAnimState && disp.state != GideonState::Idle) {
            rt->igniteT = 0.0f;
            rt->prevAnimState = disp.state;
        }
        bool widthSettled = std::fabs(rt->currentWidth - static_cast<float>(rt->targetWidthHeld)) <= 0.75f;
        if (!(disp.state == GideonState::Listening && widthSettled && rt->targetWidthHeld > 0 &&
              std::abs(targetPillW - rt->targetWidthHeld) <= 1)) {
            rt->targetWidthHeld = targetPillW;
        }
    }

    if (rt->animActive) {
        bool exiting = (!wantVisible) || (rt->snap.state == GideonState::Idle && targetOpacity < 0.999f);
        float targetSlide = exiting ? -8.0f : 0.0f;
        float desiredOp = wantVisible ? targetOpacity : 0.0f;

        if (desiredOp > rt->opacity) {
            rt->opacity = std::min(desiredOp, rt->opacity + dt / APPEAR_FADE_S);
        } else if (desiredOp < rt->opacity) {
            rt->opacity = std::max(desiredOp, rt->opacity - dt / EXIT_FADE_S);
        }

        StepCriticallyDampedSpring(&rt->currentWidth, &rt->widthVel, static_cast<float>(rt->targetWidthHeld > 0 ? rt->targetWidthHeld : targetPillW), dt, 18.0f, 0.35f);
        StepCriticallyDampedSpring(&rt->slideY, &rt->slideVel, targetSlide, dt, 22.0f, 0.15f);

        if (rt->igniteT >= 0.0f && rt->igniteT < 1.0f) {
            rt->igniteT += dt / PLASMA_IGNITE_DURATION_S;
            if (rt->igniteT >= 1.0f) {
                rt->igniteT = -1.0f;
            }
        }

        float tgtLvl = 0.0f;
        if (disp.state == GideonState::Listening || disp.state == GideonState::Speaking) {
            float liveLvl = ReadLiveAudioLevel(rt->audioLevelPath, nowUnix);
            if (liveLvl >= AUDIO_SILENCE_THRESHOLD) {
                tgtLvl = liveLvl;
            }
        }
        float rate = (tgtLvl >= rt->audioLevel) ? 0.28f : 0.14f;
        float alpha = 1.0f - std::pow(1.0f - rate, std::max(0.25f, dt * 60.0f));
        rt->audioLevel += (tgtLvl - rt->audioLevel) * alpha;
        if (tgtLvl == 0.0f && rt->audioLevel < 0.002f) {
            rt->audioLevel = 0.0f;
        }

        rt->audioSlow += (rt->audioLevel - rt->audioSlow) * (1.0f - std::exp(-dt / 0.45f));
        float beat = std::max(0.0f, rt->audioLevel - rt->audioSlow - 0.05f);
        rt->kick = std::max(rt->kick * std::exp(-dt / 0.18f), std::clamp(beat * 1.8f, 0.0f, 1.0f));
        rt->plasmaPhase += dt * (1.2f + 2.8f * rt->audioLevel + 1.8f * rt->kick);

        bool tailTrackMode = (disp.state == GideonState::Listening);
        bool marqueeAllowed = (disp.state == GideonState::Speaking || disp.state == GideonState::Error);
        bool scrollAllowed = tailTrackMode || marqueeAllowed;
        bool sameState = (disp.state == rt->marqueeState);
        bool isExtension =
            sameState &&
            !rt->marqueeText.empty() &&
            primary.size() > rt->marqueeText.size() &&
            primary.rfind(rt->marqueeText.substr(0, std::min<size_t>(12, rt->marqueeText.size())), 0) == 0;
        if (primary != rt->marqueeText) {
            bool isLiveContinuation =
                (tailTrackMode || disp.state == GideonState::Speaking) &&
                sameState &&
                !rt->marqueeText.empty() &&
                primary.rfind(rt->marqueeText.substr(0, std::min<size_t>(12, rt->marqueeText.size())), 0) == 0;
            rt->marqueeText = primary;
            rt->marqueeState = disp.state;
            if (!isLiveContinuation) {
                rt->marqueeElapsedSec = 0.0f;
                rt->marqueeScrollX = 0.0f;
                rt->liveSpeakingActive = false;
            } else if (disp.state == GideonState::Speaking && isExtension) {
                rt->liveSpeakingActive = true;
            }
        } else if (!sameState) {
            rt->marqueeState = disp.state;
            rt->liveSpeakingActive = false;
        }
        if (disp.state != GideonState::Speaking) {
            rt->liveSpeakingActive = false;
        }
        bool liveSpeakingStream =
            (disp.state == GideonState::Speaking) &&
            (badge == L"4 LIVE" || badge == L"3.8 LIVE" || badge == L"LIVE" ||
             isExtension || rt->liveSpeakingActive);

        if (!scrollAllowed || overflowPx <= 2.0f) {
            rt->marqueeOverflowPx = 0.0f;
            rt->marqueeElapsedSec = 0.0f;
            rt->marqueeScrollX = 0.0f;
        } else if (tailTrackMode) {
            rt->marqueeOverflowPx = overflowPx;
            rt->marqueeScrollX = overflowPx;
        } else if (liveSpeakingStream) {
            rt->marqueeOverflowPx = overflowPx;
            if (dt <= 0.0f) {
                rt->marqueeScrollX = overflowPx;
            } else {
                float ease = 1.0f - std::exp(-dt * 14.0f);
                rt->marqueeScrollX += (overflowPx - rt->marqueeScrollX) * ease;
                if (std::fabs(overflowPx - rt->marqueeScrollX) <= 0.5f) {
                    rt->marqueeScrollX = overflowPx;
                }
            }
            rt->marqueeScrollX = std::clamp(rt->marqueeScrollX, 0.0f, overflowPx);
        } else {
            rt->marqueeOverflowPx = overflowPx;
            rt->marqueeElapsedSec += dt;
            if (rt->marqueeElapsedSec <= MARQUEE_HOLD_START_S) {
                rt->marqueeScrollX = 0.0f;
            } else {
                rt->marqueeScrollX = std::min(
                    overflowPx,
                    (rt->marqueeElapsedSec - MARQUEE_HOLD_START_S) * MARQUEE_SPEED_PX_S);
            }
        }

        if (!wantVisible && rt->opacity <= 0.01f) {
            rt->animActive = false;
            rt->opacity = 0.0f;
            rt->igniteT = -1.0f;
            rt->marqueeText.clear();
            rt->marqueeState = GideonState::Idle;
            rt->liveSpeakingActive = false;
            rt->marqueeElapsedSec = 0.0f;
            rt->marqueeScrollX = 0.0f;
            rt->marqueeOverflowPx = 0.0f;
        }
    }

    bool visible = rt->animActive && rt->opacity > 0.01f;
    UINT desiredTimer = (visible || wantVisible || rt->snap.state != GideonState::Idle) ? ACTIVE_FRAME_MS : IDLE_POLL_MS;
    if (desiredTimer != rt->currentTimerMs) {
        SetTimer(hwnd, TIMER_ID_TICK, desiredTimer, nullptr);
        rt->currentTimerMs = desiredTimer;
    }

    if (!visible) {
        if (rt->windowShown) {
            ShowWindow(hwnd, SW_HIDE);
            rt->windowShown = false;
            rt->lastFgHwnd = nullptr;
            rt->targetWidthHeld = 0;
            rt->renderer.ResetFrameCache();
        }
        return;
    }

    int pillW = std::clamp(static_cast<int>(std::lround(rt->currentWidth)), 136, maxPillW);
    int winW = pillW + SHADOW_PAD_X * 2;
    int winH = pillH + SHADOW_PAD_TOP + SHADOW_PAD_BOTTOM;
    int pillX = mon.left + (monW - pillW) / 2 + s.offsetX;
    int minPillY = static_cast<int>(mon.top) + SHADOW_PAD_TOP;
    int maxPillY = std::max(minPillY, static_cast<int>(mon.bottom) - pillH - 16);
    int basePillY = std::clamp(static_cast<int>(mon.top) + s.offsetY, minPillY, maxPillY);
    int pillY = basePillY + static_cast<int>(std::lround(rt->slideY));
    int winX = pillX - SHADOW_PAD_X;
    int winY = pillY - SHADOW_PAD_TOP;

    if (!rt->windowShown || !rt->renderer.ShouldSkipRender(
            winX, winY, winW, winH, rt->opacity, rt->audioLevel, rt->igniteT,
            disp.state, primary, badge, s.backgroundOpacity, s.fontFamily,
            rt->marqueeScrollX, rt->marqueeOverflowPx)) {
        rt->renderer.Render(
            winX, winY, winW, winH,
            rt->opacity, rt->plasmaPhase, rt->audioLevel, rt->kick, rt->igniteT,
            disp.state, accent, primary, badge, s.backgroundOpacity, s.fontFamily,
            rt->marqueeScrollX, rt->marqueeOverflowPx);
    }

    HWND diHwnd = FindWindowW(L"Windhawk.DynamicIslandForWindows", nullptr);
    bool diTopmost = diHwnd && diHwnd != hwnd && IsWindowVisible(diHwnd) &&
                     ((GetWindowLongW(diHwnd, GWL_EXSTYLE) & WS_EX_TOPMOST) != 0);
    HWND insertAfter = diTopmost ? diHwnd : HWND_TOPMOST;
    HWND fg = GetForegroundWindow();

    if (!rt->windowShown) {
        SetWindowPos(hwnd, insertAfter, 0, 0, 0, 0,
                     SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_NOOWNERZORDER | SWP_SHOWWINDOW);
        rt->windowShown = true;
        rt->lastFgHwnd = fg;
    } else {
        bool selfTopmost = (GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOPMOST) != 0;
        bool fgChanged = (fg != nullptr && fg != rt->lastFgHwnd);
        if (fgChanged) {
            rt->lastFgHwnd = fg;
            bool fgTopmost = (GetWindowLongW(fg, GWL_EXSTYLE) & WS_EX_TOPMOST) != 0;
            if (fg != hwnd && fg != diHwnd && (!selfTopmost || fgTopmost || IsFullscreenActive())) {
                SetWindowPos(hwnd, insertAfter, 0, 0, 0, 0,
                             SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_NOOWNERZORDER);
            }
        } else if (!selfTopmost) {
            SetWindowPos(hwnd, insertAfter, 0, 0, 0, 0,
                         SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_NOOWNERZORDER);
        }
    }
}

LRESULT CALLBACK OverlayWndProc(HWND hwnd, UINT msg, WPARAM wParam, LPARAM lParam) {
    auto* rt = reinterpret_cast<OverlayRuntime*>(GetWindowLongPtrW(hwnd, GWLP_USERDATA));
    switch (msg) {
        case WM_MOUSEACTIVATE:
            return MA_NOACTIVATE;
        case WM_NCHITTEST:
            return HTTRANSPARENT;
        case WM_ERASEBKGND:
            return 1;
        case WM_TIMER:
            if (wParam == TIMER_ID_TICK && rt) {
                TickOverlay(hwnd, rt);
            }
            return 0;
        case WM_APP_RELOAD_SETTINGS:
            if (rt) {
                TickOverlay(hwnd, rt);
            }
            return 0;
        case WM_CLOSE:
            DestroyWindow(hwnd);
            return 0;
        case WM_DESTROY:
            KillTimer(hwnd, TIMER_ID_TICK);
            if (rt) {
                rt->renderer.Shutdown();
            }
            PostQuitMessage(0);
            return 0;
        default:
            return DefWindowProcW(hwnd, msg, wParam, lParam);
    }
}

DWORD WINAPI RenderThreadProc(LPVOID) {
    CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);

    WNDCLASSEXW wc{};
    wc.cbSize = sizeof(wc);
    wc.lpfnWndProc = OverlayWndProc;
    wc.hInstance = GetModuleHandleW(nullptr);
    wc.lpszClassName = L"GideonDynamicIslandOverlay";
    ATOM atom = RegisterClassExW(&wc);

    bool timerPeriodSet = (timeBeginPeriod(1) == TIMERR_NOERROR);

    OverlayRuntime rt;
    rt.statePath = GetStateFilePath();
    rt.audioLevelPath = GetAudioLevelFilePath();

    HWND hwnd = CreateWindowExW(
        WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
        wc.lpszClassName,
        L"GIDEON Voice Island",
        WS_POPUP,
        0, 0, 240, PILL_HEIGHT_PX + SHADOW_PAD_TOP + SHADOW_PAD_BOTTOM,
        nullptr, nullptr, wc.hInstance, nullptr);

    if (hwnd) {
        SetWindowLongPtrW(hwnd, GWLP_USERDATA, reinterpret_cast<LONG_PTR>(&rt));
        Settings initSettings = GetSettingsCopy();
        if (rt.renderer.Init(hwnd, initSettings.fontFamily)) {
            g_hwnd.store(hwnd);
            SetTimer(hwnd, TIMER_ID_TICK, IDLE_POLL_MS, nullptr);

            MSG msg{};
            while (g_running.load() && GetMessageW(&msg, nullptr, 0, 0) > 0) {
                TranslateMessage(&msg);
                DispatchMessageW(&msg);
            }
            g_hwnd.store(nullptr);
        } else {
            DestroyWindow(hwnd);
        }
    }

    if (atom) {
        UnregisterClassW(wc.lpszClassName, wc.hInstance);
    }
    if (timerPeriodSet) {
        timeEndPeriod(1);
    }
    CoUninitialize();
    return 0;
}

}  // namespace

BOOL WhTool_ModInit() {
    LoadSettings();
    g_running.store(true);
    g_stopEvent = CreateEventW(nullptr, TRUE, FALSE, nullptr);
    g_renderThread = CreateThread(nullptr, 0, RenderThreadProc, nullptr, 0, nullptr);
    if (!g_renderThread) {
        g_running.store(false);
        if (g_stopEvent) {
            CloseHandle(g_stopEvent);
            g_stopEvent = nullptr;
        }
        return FALSE;
    }
    Wh_Log(L"GIDEON Voice Island initialized.");
    return TRUE;
}

void WhTool_ModSettingsChanged() {
    LoadSettings();
    HWND hwnd = g_hwnd.load();
    if (hwnd) {
        PostMessageW(hwnd, WM_APP_RELOAD_SETTINGS, 0, 0);
    }
}

void WhTool_ModUninit() {
    g_running.store(false);
    if (g_stopEvent) {
        SetEvent(g_stopEvent);
    }
    HWND hwnd = g_hwnd.load();
    if (hwnd) {
        PostMessageW(hwnd, WM_CLOSE, 0, 0);
    }
    if (g_renderThread) {
        WaitForSingleObject(g_renderThread, 3000);
        CloseHandle(g_renderThread);
        g_renderThread = nullptr;
    }
    if (g_stopEvent) {
        CloseHandle(g_stopEvent);
        g_stopEvent = nullptr;
    }
    Wh_Log(L"GIDEON Voice Island unloaded.");
}

//////////////////////////////////////////////////////////////////////////////////
// Windhawk tool mod launcher boilerplate (runs mod in a dedicated process).
//////////////////////////////////////////////////////////////////////////////////

bool g_isToolModProcessLauncher;
HANDLE g_toolModProcessMutex;

void WINAPI EntryPoint_Hook() {
    Wh_Log(L">");
    ExitThread(0);
}

BOOL Wh_ModInit() {
    DWORD sessionId;
    if (ProcessIdToSessionId(GetCurrentProcessId(), &sessionId) && sessionId == 0) {
        return FALSE;
    }

    bool isExcluded = false;
    bool isToolModProcess = false;
    bool isCurrentToolModProcess = false;
    int argc;
    LPWSTR* argv = CommandLineToArgvW(GetCommandLine(), &argc);
    if (!argv) {
        Wh_Log(L"CommandLineToArgvW failed");
        return FALSE;
    }

    for (int i = 1; i < argc; i++) {
        if (wcscmp(argv[i], L"-service") == 0 ||
            wcscmp(argv[i], L"-service-start") == 0 ||
            wcscmp(argv[i], L"-service-stop") == 0) {
            isExcluded = true;
            break;
        }
    }

    for (int i = 1; i < argc - 1; i++) {
        if (wcscmp(argv[i], L"-tool-mod") == 0) {
            isToolModProcess = true;
            if (wcscmp(argv[i + 1], WH_MOD_ID) == 0) {
                isCurrentToolModProcess = true;
            }
            break;
        }
    }

    LocalFree(argv);

    if (isExcluded) {
        return FALSE;
    }

    if (isCurrentToolModProcess) {
        g_toolModProcessMutex = CreateMutex(nullptr, TRUE, L"windhawk-tool-mod_" WH_MOD_ID);
        if (!g_toolModProcessMutex) {
            Wh_Log(L"CreateMutex failed");
            ExitProcess(1);
        }

        if (GetLastError() == ERROR_ALREADY_EXISTS) {
            Wh_Log(L"Tool mod already running (%s)", WH_MOD_ID);
            ExitProcess(1);
        }

        if (!WhTool_ModInit()) {
            ExitProcess(1);
        }

        IMAGE_DOS_HEADER* dosHeader = (IMAGE_DOS_HEADER*)GetModuleHandle(nullptr);
        IMAGE_NT_HEADERS* ntHeaders = (IMAGE_NT_HEADERS*)((BYTE*)dosHeader + dosHeader->e_lfanew);
        DWORD entryPointRVA = ntHeaders->OptionalHeader.AddressOfEntryPoint;
        void* entryPoint = (BYTE*)dosHeader + entryPointRVA;
        Wh_SetFunctionHook(entryPoint, (void*)EntryPoint_Hook, nullptr);
        return TRUE;
    }

    if (isToolModProcess) {
        return FALSE;
    }

    g_isToolModProcessLauncher = true;
    return TRUE;
}

void Wh_ModAfterInit() {
    if (!g_isToolModProcessLauncher) {
        return;
    }

    WCHAR currentProcessPath[MAX_PATH];
    switch (GetModuleFileName(nullptr, currentProcessPath, ARRAYSIZE(currentProcessPath))) {
        case 0:
        case ARRAYSIZE(currentProcessPath):
            Wh_Log(L"GetModuleFileName failed");
            return;
    }

    WCHAR commandLine[MAX_PATH + 2 + (sizeof(L" -tool-mod \"" WH_MOD_ID "\"") / sizeof(WCHAR)) - 1];
    swprintf_s(commandLine, L"\"%s\" -tool-mod \"%s\"", currentProcessPath, WH_MOD_ID);

    HMODULE kernelModule = GetModuleHandle(L"kernelbase.dll");
    if (!kernelModule) {
        kernelModule = GetModuleHandle(L"kernel32.dll");
        if (!kernelModule) {
            return;
        }
    }

    using CreateProcessInternalW_t = BOOL(WINAPI*)(
        HANDLE hUserToken, LPCWSTR lpApplicationName, LPWSTR lpCommandLine,
        LPSECURITY_ATTRIBUTES lpProcessAttributes, LPSECURITY_ATTRIBUTES lpThreadAttributes,
        WINBOOL bInheritHandles, DWORD dwCreationFlags, LPVOID lpEnvironment,
        LPCWSTR lpCurrentDirectory, LPSTARTUPINFOW lpStartupInfo,
        LPPROCESS_INFORMATION lpProcessInformation, PHANDLE hRestrictedUserToken);
    auto pCreateProcessInternalW = (CreateProcessInternalW_t)GetProcAddress(kernelModule, "CreateProcessInternalW");
    if (!pCreateProcessInternalW) {
        return;
    }

    STARTUPINFO si{.cb = sizeof(STARTUPINFO), .dwFlags = STARTF_FORCEOFFFEEDBACK};
    PROCESS_INFORMATION pi;
    if (!pCreateProcessInternalW(nullptr, currentProcessPath, commandLine,
                                 nullptr, nullptr, FALSE, NORMAL_PRIORITY_CLASS,
                                 nullptr, nullptr, &si, &pi, nullptr)) {
        return;
    }

    CloseHandle(pi.hProcess);
    CloseHandle(pi.hThread);
}

void Wh_ModSettingsChanged() {
    if (g_isToolModProcessLauncher) {
        return;
    }
    WhTool_ModSettingsChanged();
}

void Wh_ModUninit() {
    if (g_isToolModProcessLauncher) {
        return;
    }
    WhTool_ModUninit();
    ExitProcess(0);
}
