#include "StdAfx.h"
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#include <algorithm>
#include <atomic>
#include <chrono>
#include <cctype>
#include <cstdarg>
#include <climits>
#include <cmath>
#include <condition_variable>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <fstream>
#include <functional>
#include <iomanip>
#include <mutex>
#include <optional>
#include <random>
#include <sstream>
#include <string>
#include <thread>
#include <unordered_map>
#include <vector>

#include "obse/PluginAPI.h"
#include "obse/GameAPI.h"
#include "obse/GameActorValues.h"
#include "obse/GameData.h"
#include "obse/GameBSExtraData.h"
#include "obse/GameExtraData.h"
#include "obse/GameForms.h"
#include "obse/GameMenus.h"
#include "obse/GameObjects.h"
#include "obse/GameProcess.h"
#include "obse/GameTiles.h"
#include "obse/ParamInfos.h"
#include "obse/Script.h"
#include "obse/Utilities.h"
#include "obse_common/SafeWrite.h"

#pragma comment(lib, "ws2_32.lib")

namespace {
constexpr UInt32 kOblivionVersion = 0x010201A0;
constexpr UInt32 kOpcodeBase = 0x2F40;
constexpr UInt32 kCosaveRecordTag = 0x4F414943; // 'OAIC'
constexpr UInt32 kCosaveRecordVersion = 1;
constexpr UInt32 kSlotCount = 8;
constexpr UInt32 kLocalSlotGlobal = 0x000800;
constexpr UInt32 kLocalQuest = 0x000801;  // OAIQuest, owner of the OAIReply topic (OblivionAIChat.esp)
constexpr UInt32 kLocalFollowPack = 0x000802;
constexpr UInt32 kLocalMeetSeatedPack = 0x000804;
constexpr UInt32 kLocalHoldPack = 0x000805;   // OAIHold: Wander near current location, radius 0   // OAIMeetSeated: follow a seated scene anchor at 120 units
constexpr UInt32 kLocalNoteBook = 0x000803;
constexpr UInt32 kLocalInfoBase = 0x000820;
constexpr double kRadToDeg = 57.29577951308232;

const char kPluginName[] = "OblivionAIChat";
const char kLogName[] = "OblivionAIChat.log";
const char kEspName[] = "OblivionAIChat.esp";

struct CosavePayload {
    char world_id[40];
    char checkpoint_id[40];
};

struct SayLine {
    int line_id = 0;
    int scene = 0;
    int gen = 0;
    UInt32 speaker_ref = 0;
    std::string speaker_name;
    std::string listener;
    std::string text;
    std::string voice_profile;
};

struct PreparedVoice {
    SayLine line;
    UInt32 epoch = 0;
    UInt32 slot = 0;
    float seconds = 0.0f;
    bool audio_ok = false;
    std::string out_base;
};

struct PendingAction {
    UInt32 speaker_ref = 0;
    std::string action_type;
    std::string form_id;
    std::string spell;
    std::string faction;
    std::string mode;
    std::string title;
    std::string text;
    std::string actor_value;
    std::string amount;
    int delta = 0;
    int count = 1;
    bool enabled = false;
};

PluginHandle g_pluginHandle = kPluginHandle_Invalid;
OBSEConsoleInterface* g_consoleInterface = nullptr;
OBSECommandTableInterface* g_commandTable = nullptr;
OBSETasks2Interface* g_tasksInterface = nullptr;
OBSESerializationInterface* g_serialization = nullptr;
OBSEMessagingInterface* g_messaging = nullptr;

std::atomic<bool> g_running{true};
std::atomic<bool> g_tasksRegistered{false};
std::atomic<bool> g_voiceChat{false};
std::atomic<bool> g_actionsArmed{false};
std::atomic<bool> g_menuOpen{false};
std::atomic<UInt32> g_slotCursor{0};

HANDLE g_jobObject = nullptr;
HANDLE g_ttsIn = nullptr;
HANDLE g_ttsOut = nullptr;
HANDLE g_ttsProcess = nullptr;
std::mutex g_ttsMutex;

std::string g_bridgeHost = "127.0.0.1";
UInt16 g_bridgePort = 17813;
bool g_autoStartBridge = true;
bool g_showBridgeConsole = true;
std::string g_bridgePython = "python.exe";
bool g_enableVoice = true;
bool g_micDefaultOn = true;
char g_hotkeyTalk = 'K';
char g_hotkeyMic = 'V';
char g_hotkeyListen = 'L';
char g_hotkeyDescribe = 'O';
char g_hotkeyAccept = 'Y';
char g_hotkeyDecline = 'N';
std::string g_ttsExecutable;
std::string g_voiceServiceScript;
std::string g_gameRoot;

std::mutex g_sockMutex;
SOCKET g_bridgeSocket = INVALID_SOCKET;
std::atomic<bool> g_bridgeConnected{false};
std::atomic<bool> g_helloSent{false};
std::string g_snapshotDiagState;
ULONGLONG g_snapshotDiagAt = 0;

std::mutex g_sayMutex;
std::condition_variable g_sayCv;
std::deque<SayLine> g_sayQueue;
// Leave slots for the playing line and the next synthesis. Never overwrite queued audio.
constexpr size_t kVoiceLookahead = 3;
static_assert(kVoiceLookahead + 2 <= kSlotCount);
std::deque<PreparedVoice> g_readyVoice;
std::atomic<UInt32> g_voiceEpoch{0};

std::mutex g_mainTaskMutex;
std::deque<std::function<void()>> g_mainTasks;
bool g_snapshotPending = false;  // guarded by g_mainTaskMutex

std::mutex g_stateMutex;
std::mutex g_displayNameMutex;
std::unordered_map<UInt32, std::string> g_refDisplayNames;
std::string g_worldId;
std::string g_nativeSessionId;  // rotates only when native save/new-game changes lineage
std::string g_loadedCheckpointId;
std::string g_lastVanillaDialog;
std::string g_lastOutdoorWorldspace;
std::string g_lastOutdoorWorldspaceName;
float g_lastOutdoorX = 0.0f;
float g_lastOutdoorY = 0.0f;
bool g_hasLastOutdoor = false;
bool g_chatterSaved = false;

std::string make_hex_id(size_t bytes = 8) {
    static std::mt19937_64 rng(static_cast<UInt64>(GetTickCount64()) ^ (static_cast<UInt64>(GetCurrentProcessId()) << 32));
    std::ostringstream oss;
    oss << std::hex << std::setfill('0');
    for (size_t i = 0; i < bytes; ++i) {
        oss << std::setw(2) << (rng() & 0xFF);
    }
    return oss.str();
}

std::string hex_form_id(UInt32 id) {
    char buf[16] = {};
    sprintf_s(buf, sizeof(buf), "%08X", id);
    return buf;
}

UInt32 parse_hex_id(const std::string& raw) {
    if (raw.empty()) return 0;
    return static_cast<UInt32>(strtoul(raw.c_str(), nullptr, 16));
}

std::mutex g_logMutex;

std::string game_dir() {
    char path[MAX_PATH] = {};
    DWORD n = GetModuleFileNameA(nullptr, path, sizeof(path));
    if (!n || n >= sizeof(path)) return "";
    while (n && path[n - 1] != '\\') --n;
    path[n] = 0;
    return path;
}

void append_log(const char* file_name, const std::string& text) {
    const std::string dir = game_dir();
    if (dir.empty()) return;
    SYSTEMTIME now{};
    GetLocalTime(&now);
    char stamp[16] = {};
    sprintf_s(stamp, "%02u:%02u:%02u.%03u ", now.wHour, now.wMinute, now.wSecond, now.wMilliseconds);
    std::lock_guard<std::mutex> lk(g_logMutex);
    std::ofstream log(dir + "Data\\OBSE\\Plugins\\" + file_name, std::ios::app);
    if (log) log << (text.rfind("===", 0) == 0 ? "" : stamp) << text << "\n";
}

void log_line(const std::string& text) {
    append_log(kLogName, text);
}

void snapshot_diag(const std::string& state) {
    const ULONGLONG now = GetTickCount64();
    if (state != g_snapshotDiagState || now - g_snapshotDiagAt >= 5000) {
        g_snapshotDiagState = state;
        g_snapshotDiagAt = now;
        log_line("snapshot: " + state);
    }
}

// --- Engine warnings -----------------------------------------------------------
// Oblivion 1.2.0416 formats ~850 kinds of warning through 0x004A7A60 -> 0x004941A0. 0x4941A0+0x29 is
// "cmp [0x00B34D90], esi / je drop" and that MessageHandler slot is 0 in the shipped .data, so retail drops every
// warning, including the voice path's own errors in 0x006A9E00 ("MP3 file '%s' not found", "... is not compatible
// with current decoder.", "CreateSoundBuffer failed while playing voice %s"). The game's own MessageHandler
// (vtable 0xA3DA08) cannot stand in: its level-0 method is ExitProcess and its warning method returns 0. So the
// 21-byte 0x4A7A60 stub (bytes checked below) jumps here instead and the text goes to engine-warnings.log.
constexpr UInt32 kEngineWarningStub = 0x004A7A60;
const UInt8 kEngineWarningStubBytes[] = {0x8B, 0x4C, 0x24, 0x04, 0x8D, 0x44, 0x24, 0x08, 0x50, 0x51, 0x6A,
                                         0x01, 0xE8, 0x2F, 0xC7, 0xFE, 0xFF, 0x83, 0xC4, 0x0C, 0xC3};
const char kEngineLogName[] = "OblivionAIChat\\engine-warnings.log";
std::mutex g_engineMutex;
std::unordered_map<std::string, int> g_engineSeen;
size_t g_engineLogged = 0;

void __cdecl EngineWarning_Hook(const char* fmt, ...) {
    if (!fmt) return;
    char buf[1024] = {};
    va_list ap;
    va_start(ap, fmt);
    _vsnprintf_s(buf, sizeof(buf), _TRUNCATE, fmt, ap);
    va_end(ap);
    std::string msg(buf);
    while (!msg.empty() && (msg.back() == '\n' || msg.back() == '\r')) msg.pop_back();
    if (msg.empty()) return;
    {
        std::lock_guard<std::mutex> lk(g_engineMutex);
        if (g_engineSeen.size() > 20000) g_engineSeen.clear();
        const int seen = ++g_engineSeen[msg];
        if (seen > 3 || g_engineLogged > 40000) return;  // keep repeats and runaway spam out of the file
        ++g_engineLogged;
        if (seen == 3) msg += "   [repeats; further copies not logged]";
    }
    append_log(kEngineLogName, msg);
    std::string low = msg;
    for (auto& c : low) c = static_cast<char>(tolower(static_cast<unsigned char>(c)));
    if (low.find("mp3") != std::string::npos || low.find("voice") != std::string::npos || low.find("lip") != std::string::npos) {
        log_line("engine: " + msg);
    }
}

void install_engine_warning_hook() {
    if (memcmp(reinterpret_cast<const void*>(kEngineWarningStub), kEngineWarningStubBytes, sizeof(kEngineWarningStubBytes)) == 0) {
        WriteRelJump(kEngineWarningStub, reinterpret_cast<UInt32>(&EngineWarning_Hook));
        log_line("debug: engine warnings now logged to Data\\OBSE\\Plugins\\" + std::string(kEngineLogName));
    } else {
        log_line("debug: engine warning hook skipped (unexpected bytes at 0x004A7A60)");
    }
}

// Same checks Oblivion's own MP3 reader applies (0x006B4500 counts FF FB frames; 0x006B3790 accepts MPEG-1
// Layer 3, 32-64 kbps, 44.1/48/32 kHz, mono). Reads the file through MO2's VFS exactly as the game will.
std::string voice_file_check(const std::string& mp3_path) {
    HANDLE f = CreateFileA(mp3_path.c_str(), GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                           nullptr, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (f == INVALID_HANDLE_VALUE) return "file NOT FOUND by the game (err " + std::to_string(GetLastError()) + ")";
    UInt8 head[4096] = {};
    DWORD got = 0;
    ReadFile(f, head, sizeof(head), &got, nullptr);
    const DWORD size = GetFileSize(f, nullptr);
    CloseHandle(f);
    DWORD pos = 0;
    if (got >= 10 && head[0] == 'I' && head[1] == 'D' && head[2] == '3') {
        pos = 10 + ((head[6] & 0x7F) << 21 | (head[7] & 0x7F) << 14 | (head[8] & 0x7F) << 7 | (head[9] & 0x7F));
    }
    while (pos + 4 <= got && !(head[pos] == 0xFF && head[pos + 1] == 0xFB)) ++pos;
    if (pos + 4 > got) return "file NOT DECODABLE: no MPEG-1 Layer 3 frame (FF FB) in the first 4 KB";
    const int brIdx = head[pos + 2] >> 4, srIdx = (head[pos + 2] >> 2) & 3, mode = head[pos + 3] >> 6;
    static const int kRates[] = {44100, 48000, 32000, 0};
    if (brIdx < 1 || brIdx > 5) return "file NOT DECODABLE: bitrate above 64 kbps";
    if (srIdx > 2) return "file NOT DECODABLE: bad sample rate";
    if (mode != 3) return "file NOT DECODABLE: not mono";
    return "file ok (" + std::to_string(size) + " bytes, " + std::to_string(kRates[srIdx]) + " Hz, " +
           std::to_string(brIdx * 8 + 24) + " kbps mono" + (pos ? ", first frame at " + std::to_string(pos) : "") + ")";
}

std::string ini_value(const char* section, const char* key, const char* fallback) {
    char ini[MAX_PATH] = {};
    DWORD n = GetModuleFileNameA(nullptr, ini, sizeof(ini));
    if (!n || n >= sizeof(ini)) return fallback;
    while (n && ini[n - 1] != '\\') --n;
    strcpy_s(ini + n, sizeof(ini) - n, "Data\\OBSE\\Plugins\\OblivionAIChat.ini");
    char value[512] = {};
    GetPrivateProfileStringA(section, key, fallback, value, sizeof(value), ini);
    return value;
}

char read_hotkey(const char* section, const char* key, char fallback) {
    std::string raw = ini_value(section, key, "");
    if (!raw.empty()) {
        return static_cast<char>(std::toupper(static_cast<unsigned char>(raw[0])));
    }
    return fallback;
}

void load_config() {
    g_bridgeHost = ini_value("Bridge", "Host", "127.0.0.1");
    g_bridgePort = static_cast<UInt16>(atoi(ini_value("Bridge", "Port", "17813").c_str()));
    g_autoStartBridge = ini_value("Bridge", "AutoStart", "1") != "0";
    g_showBridgeConsole = ini_value("Bridge", "ShowConsole", "1") != "0";
    g_bridgePython = ini_value("Bridge", "PythonExecutable", "python.exe");
    if (g_bridgePython.empty()) g_bridgePython = "python.exe";
    g_enableVoice = ini_value("Voice", "Enabled", "1") != "0";
    g_micDefaultOn = ini_value("Voice", "MicAutoStart", "0") == "1";
    g_hotkeyTalk = read_hotkey("Hotkeys", "Talk", 'K');
    g_hotkeyMic = read_hotkey("Voice", "Hotkey", 'V');
    g_hotkeyListen = read_hotkey("Hotkeys", "Listen", 'L');
    g_hotkeyDescribe = read_hotkey("Hotkeys", "Describe", 'O');
    g_hotkeyAccept = read_hotkey("Hotkeys", "Accept", 'Y');
    g_hotkeyDecline = read_hotkey("Hotkeys", "Decline", 'N');
    g_ttsExecutable = ini_value("Voice", "TTSExecutable", "");
    g_voiceServiceScript = ini_value("Voice", "VoiceServiceScript", "tools\\oblivion_voice_service.py");
    g_actionsArmed = ini_value("Actions", "Enabled", "0") == "1";

    char exePath[MAX_PATH] = {};
    DWORD n = GetModuleFileNameA(nullptr, exePath, sizeof(exePath));
    if (n && n < sizeof(exePath)) {
        while (n && exePath[n - 1] != '\\') --n;
        exePath[n] = 0;
        g_gameRoot = exePath;
    } else {
        char cwd[MAX_PATH] = {};
        GetCurrentDirectoryA(sizeof(cwd), cwd);
        g_gameRoot = cwd;
    }
    {
        std::lock_guard<std::mutex> lk(g_stateMutex);
        if (g_worldId.empty()) g_worldId = "cyrodiil_" + make_hex_id(4);
        if (g_nativeSessionId.empty()) g_nativeSessionId = "session_" + make_hex_id(12);
    }
    SYSTEMTIME st{};
    GetLocalTime(&st);
    char ts[48] = {};
    sprintf_s(ts, sizeof(ts), "%04u-%02u-%02u %02u:%02u:%02u", st.wYear, st.wMonth, st.wDay, st.wHour, st.wMinute, st.wSecond);
    log_line(std::string("=== session ") + ts + " ===");
    log_line("config: v2 host=" + g_bridgeHost + " port=" + std::to_string(g_bridgePort) +
             " console=" + (g_showBridgeConsole ? "on" : "off") +
             " hotkeys=" + std::string(1, g_hotkeyTalk) + "/" + std::string(1, g_hotkeyMic) + "/" +
             std::string(1, g_hotkeyListen) + "/" + std::string(1, g_hotkeyDescribe) + "/" +
             std::string(1, g_hotkeyAccept) + "/" + std::string(1, g_hotkeyDecline) +
             " actions=" + (g_actionsArmed ? "on" : "off"));
}

std::string json_escape(const std::string& raw) {
    std::string out;
    out.reserve(raw.size() + 16);
    for (unsigned char ch : raw) {
        if (ch == '\\') out += "\\\\";
        else if (ch == '"') out += "\\\"";
        else if (ch == '\r' || ch == '\n' || ch == '\t') out += ' ';
        else if (ch >= 32 && ch < 127) out += static_cast<char>(ch);
    }
    return out;
}

std::string json_string(const std::string& json, const std::string& key) {
    const std::string needle = "\"" + key + "\"";
    const size_t key_start = json.find(needle);
    if (key_start == std::string::npos) return {};
    size_t start = json.find(':', key_start + needle.size());
    if (start == std::string::npos) return {};
    ++start;
    while (start < json.size() && (json[start] == ' ' || json[start] == '\t')) ++start;
    if (start >= json.size() || json[start] != '"') return {};
    ++start;
    std::string out;
    for (size_t i = start; i < json.size(); ++i) {
        if (json[i] == '"') break;
        if (json[i] == '\\' && i + 1 < json.size()) {
            ++i;
            out += (json[i] == 'n' || json[i] == 'r') ? ' ' : json[i];
        } else {
            out += json[i];
        }
    }
    return out;
}

std::string json_token(const std::string& json, const std::string& key) {
    const std::string needle = "\"" + key + "\"";
    const size_t key_start = json.find(needle);
    if (key_start == std::string::npos) return {};
    size_t pos = json.find(':', key_start + needle.size());
    if (pos == std::string::npos) return {};
    ++pos;
    while (pos < json.size() && (json[pos] == ' ' || json[pos] == '\t')) ++pos;
    if (pos < json.size() && json[pos] == '"') return json_string(json, key);
    const size_t end = json.find_first_of(",}]", pos);
    return json.substr(pos, end == std::string::npos ? std::string::npos : end - pos);
}

bool safe_token(const std::string& token, size_t max_len = 48) {
    if (token.empty() || token.size() > max_len) return false;
    for (unsigned char ch : token) {
        if (!(std::isalnum(ch) || ch == '_' || ch == '-' || ch == '+' || ch == '.')) return false;
    }
    return true;
}

double safe_num(double v, double fallback = 0.0) {
    return std::isfinite(v) ? v : fallback;
}

std::string display_name_for_ref(UInt32 ref, const std::string& fallback) {
    if (!ref) return fallback;
    std::lock_guard<std::mutex> lk(g_displayNameMutex);
    auto it = g_refDisplayNames.find(ref);
    if (it != g_refDisplayNames.end() && !it->second.empty()) return it->second;
    return fallback;
}

void clear_display_names() {
    std::lock_guard<std::mutex> lk(g_displayNameMutex);
    g_refDisplayNames.clear();
}

void apply_crosshair_name_main() {
    try {
        InterfaceManager* ui = InterfaceManager::GetSingleton();
        if (!ui || !ui->IsGameMode()) return;
        if (!g_thePlayer || !*g_thePlayer || !(*g_thePlayer)->parentCell) return;
        if (!g_HUDInfoMenu || !*g_HUDInfoMenu) return;
        HUDInfoMenu* hud = *g_HUDInfoMenu;
        if (!hud->crosshairRef || !hud->crosshairRef->baseForm || !hud->name) return;
        const std::string desired = display_name_for_ref(hud->crosshairRef->refID, "");
        if (desired.empty()) return;
        const char* cur = nullptr;
        hud->name->GetStringValue(kTileValue_string, &cur);
        if (!cur || desired != cur) {
            hud->name->UpdateString(kTileValue_string, desired.c_str());
        }
    } catch (...) {}
}

constexpr UInt32 kHUDInfoMenu_GetFullNameCall = 0x005A49D3;
constexpr UInt32 kHUDInfoMenu_GetFullNameOrig = 0x004DA2A0;

const char* __fastcall HUDInfoMenu_GetFullName_Hook(TESObjectREFR* ref, void*) {
    if (ref && ref->refID) {
        static thread_local std::string tlsName;
        tlsName = display_name_for_ref(ref->refID, "");
        if (!tlsName.empty()) {
            return tlsName.c_str();
        }
    }
    return reinterpret_cast<const char*>(ThisStdCall(kHUDInfoMenu_GetFullNameOrig, ref));
}

void install_crosshair_name_hook() {
    const auto* site = reinterpret_cast<const UInt8*>(kHUDInfoMenu_GetFullNameCall);
    if (site[0] == 0xE8 && site[1] == 0xC8 && site[2] == 0x58 && site[3] == 0xF3 && site[4] == 0xFF) {
        WriteRelCall(kHUDInfoMenu_GetFullNameCall, reinterpret_cast<UInt32>(&HUDInfoMenu_GetFullName_Hook));
        log_line("hud: installed flicker-free HUDInfoMenu crosshair name hook");
    } else {
        log_line("hud: skipped crosshair name hook (unexpected bytes at 0x005A49D3)");
    }
}

void tick_voice_main();

void drain_main_tasks() {
    static ULONGLONG previousEnd = 0;
    const ULONGLONG entered = GetTickCount64();
    if (previousEnd && entered - previousEnd >= 1000 && g_bridgeConnected) {
        DWORD owner = 0;
        GetWindowThreadProcessId(GetForegroundWindow(), &owner);
        log_line("frame: gap outside main tasks " + std::to_string(entered - previousEnd) +
                 " ms; foreground at resume=" + (owner == GetCurrentProcessId() ? "yes" : "no"));
    }
    std::deque<std::function<void()>> batch;
    {
        std::lock_guard<std::mutex> lk(g_mainTaskMutex);
        batch.swap(g_mainTasks);
    }
    const ULONGLONG start = GetTickCount64();
    for (auto& fn : batch) {
        const ULONGLONG t0 = GetTickCount64();
        try {
            fn();
        } catch (...) {
            log_line("main_task: caught exception");
        }
        const ULONGLONG took = GetTickCount64() - t0;
        if (took >= 100) {
            log_line("main_task: one task held the game's main thread " + std::to_string(took) + " ms");
        }
    }
    const ULONGLONG t1 = GetTickCount64();
    tick_voice_main();
    const ULONGLONG voiceTook = GetTickCount64() - t1;
    if (voiceTook >= 100) {
        log_line("main_task: voice tick held the game's main thread " + std::to_string(voiceTook) + " ms");
    }
    previousEnd = GetTickCount64();
    if (previousEnd - start >= 100)
        log_line("frame: plugin tasks " + std::to_string(batch.size()) + " took " +
                 std::to_string(previousEnd - start) + " ms");
}

void enqueue_main(std::function<void()> fn) {
    if (!g_tasksRegistered.load()) return;
    std::lock_guard<std::mutex> lk(g_mainTaskMutex);
    if (g_mainTasks.size() < 256) {
        g_mainTasks.push_back(std::move(fn));
    }
}

void enqueue_main_critical(std::function<void()> fn) {
    if (!g_tasksRegistered.load()) return;
    std::lock_guard<std::mutex> lk(g_mainTaskMutex);
    // Cleanup must not be dropped when the bounded queue is full. This adds at
    // most one recovery task per disconnect and still runs only on the drainer.
    g_mainTasks.push_back(std::move(fn));
}

// Game freezes, 2026-12-15: the main thread (snapshots, menu state, voice pipe) wrote to the bridge socket with a
// blocking send(). The bridge reads on the same thread that runs its scene logic, so whenever it was busy (scene
// start, AI DM, world engine) the socket buffer filled and Oblivion's main thread sat in send() for seconds; queued
// stage commands then ran 4 s late (15:28:02 -> 15:28:06). Now the main thread only queues; this writer thread does
// the blocking I/O. A newer world snapshot replaces an unsent one, so a slow bridge never builds a backlog.
bool send_bridge_line_blocking(const std::string& json_line);
void send_voice_command_blocking(const std::string& cmd);
struct OutLine { bool voice; std::string text; };
std::mutex g_outMutex;
std::condition_variable g_outCv;
std::deque<OutLine> g_outQueue;

bool send_bridge_line(const std::string& json_line) {
    if (!g_bridgeConnected) return false;
    {
        std::lock_guard<std::mutex> lk(g_outMutex);
        static const char kWorld[] = "{\"type\":\"world\"";
        if (json_line.compare(0, sizeof(kWorld) - 1, kWorld) == 0) {
            // Never overwrite a pre-load world ahead of a queued checkpoint/reset/hello.
            // Coalesce only a trailing world packet, preserving identity and save event ordering.
            if (!g_outQueue.empty()) {
                auto& q = g_outQueue.back();
                if (!q.voice && q.text.compare(0, sizeof(kWorld) - 1, kWorld) == 0) {
                    q.text = json_line;
                    return true;
                }
            }
        }
        g_outQueue.push_back({false, json_line});
    }
    g_outCv.notify_one();
    return true;
}

void send_voice_command(const std::string& cmd) {
    {
        std::lock_guard<std::mutex> lk(g_outMutex);
        g_outQueue.push_back({true, cmd});
    }
    g_outCv.notify_one();
}

void outbound_writer_worker() {
    while (g_running) {
        OutLine item;
        {
            std::unique_lock<std::mutex> lk(g_outMutex);
            g_outCv.wait_for(lk, std::chrono::milliseconds(500), [] { return !g_outQueue.empty(); });
            if (g_outQueue.empty()) continue;
            item = std::move(g_outQueue.front());
            g_outQueue.pop_front();
        }
        const ULONGLONG t0 = GetTickCount64();
        if (item.voice) send_voice_command_blocking(item.text);
        else send_bridge_line_blocking(item.text);
        const ULONGLONG took = GetTickCount64() - t0;
        if (took >= 250) {
            log_line(std::string(item.voice ? "voice pipe" : "bridge") + ": write waited " + std::to_string(took) +
                     " ms (the reader was busy; the game kept running)");
        }
    }
}

bool send_bridge_line_blocking(const std::string& json_line) {
    std::lock_guard<std::mutex> lk(g_sockMutex);
    if (g_bridgeSocket == INVALID_SOCKET) return false;
    std::string wire = json_line + "\n";
    size_t total = 0;
    while (total < wire.size()) {
        const int sent = send(g_bridgeSocket, wire.data() + total, static_cast<int>(wire.size() - total), 0);
        if (sent <= 0) {
            log_line("bridge: send failed wsa=" + std::to_string(WSAGetLastError()) + " bytes=" + std::to_string(wire.size()));
            closesocket(g_bridgeSocket);
            g_bridgeSocket = INVALID_SOCKET;
            g_bridgeConnected = false;
            g_helloSent = false;
            return false;
        }
        total += static_cast<size_t>(sent);
    }
    return true;
}

void send_voice_command_blocking(const std::string& cmd) {
    std::lock_guard<std::mutex> lk(g_ttsMutex);
    if (!g_ttsIn) return;
    std::string line = cmd + "\n";
    DWORD written = 0;
    WriteFile(g_ttsIn, line.data(), static_cast<DWORD>(line.size()), &written, nullptr);
}

void show_notice_main(const std::string& text, float duration = 4.5f) {
    std::string bounded = text.substr(0, 500);
    // Corner notification, like OBSE's MessageEx. QueueUIMessage (0x0057ACC0) passes (unk2 != 0) + 1 as the
    // message kind: unk2 = 0 put notices in the NPC subtitle text, where the subtitle guard wiped them a frame later.
    QueueUIMessage(bounded.c_str(), 0, 1, duration);
}

std::string g_lastAiSubtitle;   // main thread only
std::string g_lastVanillaLogged;

void clear_subtitle_main();

void show_subtitle_main(const std::string& speaker_name, const std::string& text, float duration) {
    std::string display = speaker_name.empty() ? text : (speaker_name + ": " + text);
    if (display.size() > 360) display.resize(360);
    g_lastAiSubtitle = display;
    // Exact tile path verified from vanilla Oblivion - Misc.bsa -> menus/main/hud_subtitle_menu.xml
    Menu* subMenu = GetMenuByType(kMenuType_HUDSubtitle);
    if (subMenu && subMenu->tile) {
        Tile* textTile = subMenu->GetComponentByName("hudsubtitle_text_layout/hudsubtitle_text");
        if (!textTile) textTile = subMenu->GetComponentByName("hudsubtitle_text");
        if (textTile) {
            textTile->UpdateString(kTileValue_string, display.c_str());
            textTile->UpdateFloat(kTileValue_visible, 2.0f);
            subMenu->tile->UpdateFloat(kTileValue_visible, 2.0f);
            return;
        }
    }
    QueueUIMessage(display.c_str(), 0, 0, duration);
}

// While AI dialogue is running (ambient chatter silenced), log any subtitle that is not ours: that is a vanilla line
// talking over the AI conversation, and the log names it so the next fix is aimed, not guessed.
void log_vanilla_subtitle_main() {
    if (!g_chatterSaved) return;
    Menu* subMenu = GetMenuByType(kMenuType_HUDSubtitle);
    if (!subMenu || !subMenu->tile) return;
    Tile* textTile = subMenu->GetComponentByName("hudsubtitle_text_layout/hudsubtitle_text");
    if (!textTile) textTile = subMenu->GetComponentByName("hudsubtitle_text");
    if (!textTile) return;
    float menuVis = 2.0f, tileVis = 2.0f;
    subMenu->tile->GetFloatValue(kTileValue_visible, &menuVis);
    textTile->GetFloatValue(kTileValue_visible, &tileVis);
    if (menuVis < 1.5f || tileVis < 1.5f) return;
    const char* shown = nullptr;
    if (!textTile->GetStringValue(kTileValue_string, &shown) || !shown || !*shown) return;
    const std::string text(shown);
    if (text.find_first_not_of(" \t\r\n") == std::string::npos) {
        if (g_lastAiSubtitle.empty()) {
            clear_subtitle_main();
        } else {
            textTile->UpdateString(kTileValue_string, g_lastAiSubtitle.c_str());
            textTile->UpdateFloat(kTileValue_visible, 2.0f);
        }
        return;
    }
    if (text == g_lastAiSubtitle || text.find("(OblivionAIChat slot") != std::string::npos) return;
    const bool first_seen = text != g_lastVanillaLogged;
    if (first_seen) g_lastVanillaLogged = text;
    // The GMST gate stops new ambient chatter, but a line already queued by the engine can still reach the HUD.
    if (g_lastAiSubtitle.empty()) {
        clear_subtitle_main();
    } else {
        textTile->UpdateString(kTileValue_string, g_lastAiSubtitle.c_str());
        textTile->UpdateFloat(kTileValue_visible, 2.0f);
    }
    if (first_seen) log_line("vanilla: line shown during AI dialogue: \"" + text.substr(0, 200) + "\"");
}

void clear_subtitle_main() {
    g_lastAiSubtitle.clear();
    Menu* subMenu = GetMenuByType(kMenuType_HUDSubtitle);
    if (subMenu && subMenu->tile) {
        Tile* textTile = subMenu->GetComponentByName("hudsubtitle_text_layout/hudsubtitle_text");
        if (!textTile) textTile = subMenu->GetComponentByName("hudsubtitle_text");
        if (textTile) {
            textTile->UpdateString(kTileValue_string, "");
            textTile->UpdateFloat(kTileValue_visible, 1.0f);
        }
    }
}

// --- Safe Main-Thread Game State Helpers ------------------------------------

std::string form_full_name(TESForm* form, const char* fallback = "") {
    if (!form) return fallback;
    try {
        TESFullName* full = form->GetFullName();
        if (full && full->name.m_data && full->name.m_data[0]) return full->name.m_data;
    } catch (...) {}
    return fallback;
}

struct InventoryInfo {
    const char* group = nullptr;
    const char* icon = nullptr;
    UInt32 value = 0;
};
InventoryInfo inventory_info(TESForm* f, bool female);

// Everything this NPC owns in the interior they are standing in, including chests, barrels, and crates
// and whatever is inside them. Faction property counts when their rank meets the rank on the object.
// A later snapshot that lacks a line the last one had is how the bridge learns something is gone.
std::string house_goods_json(Actor* act) {
    if (!act || !act->baseForm || !act->parentCell) return "";
    if ((act->parentCell->flags0 & TESObjectCELL::kFlags0_Interior) == 0) return "";
    TESNPC* npc = (act->baseForm->typeID == kFormType_NPC) ? static_cast<TESNPC*>(act->baseForm) : nullptr;
    auto theirs = [&](ExtraDataList* list) -> bool {
        if (!list) return false;
        auto* own = static_cast<ExtraOwnership*>(list->GetByType(kExtraData_Ownership));
        if (!own || !own->owner) return false;
        TESForm* owner = own->owner;
        if (owner == act->baseForm || owner->refID == act->baseForm->refID || owner->refID == act->refID) return true;
        if (owner->typeID != kFormType_Faction || !npc) return false;
        SInt8 req = 0;
        if (auto* xr = static_cast<ExtraRank*>(list->GetByType(kExtraData_Rank))) req = static_cast<SInt8>(xr->rank);
        const SInt8 have = npc->actorBaseData.GetFactionRank(static_cast<TESFaction*>(owner));
        return have >= 0 && have >= req;
    };
    auto item_name = [&](TESForm* form, SInt32 n) -> std::string {
        if (!form || n <= 0 || form->refID == 0x0000000F) return "";
        if (!inventory_info(form, false).group) return "";
        std::string nm = form_full_name(form, "");
        if (nm.empty()) return "";
        if (n > 1) nm += " x" + std::to_string(n);
        return nm;
    };
    std::vector<std::string> lines;
    auto push = [&](const std::string& line) {
        if (line.empty()) return;
        for (const auto& have : lines) if (have == line) return;
        lines.push_back(line);
    };
    try {
        const bool cellTheirs = theirs(&act->parentCell->extraData);
        std::unordered_map<std::string, int> sameName;
        std::unordered_map<TESObjectCELL::ObjectListEntry*, int> seen;
        for (TESObjectCELL::ObjectListEntry* e = &act->parentCell->objectList; e; e = e->next) {
            if (!seen.emplace(e, 1).second) break;
            TESObjectREFR* ref = e->refr;
            if (!ref || !ref->baseForm || ref->IsActor()) continue;
            if (ref->flags & (TESObjectREFR::kFlags_Deleted | TESObjectREFR::kFlags_Disabled)) continue;
            const bool hasOwner = ref->baseExtraList.GetByType(kExtraData_Ownership) != nullptr;
            if (!(hasOwner ? theirs(&ref->baseExtraList) : cellTheirs)) continue;
            if (ref->baseForm->typeID == kFormType_Container) {
                std::string box = form_full_name(ref->baseForm, "");
                if (box.empty()) box = "Container";
                const int n = ++sameName[box];
                if (n > 1) box += " " + std::to_string(n);
                std::unordered_map<TESForm*, SInt32> counts;
                TESContainer& cont = static_cast<TESObjectCONT*>(ref->baseForm)->container;
                for (TESContainer::Entry* ce = &cont.list; ce; ce = ce->next) {
                    if (ce->data && ce->data->type) counts[ce->data->type] += ce->data->count;
                }
                if (ExtraContainerChanges* xc = ExtraContainerChanges::GetForRef(ref)) {
                    if (xc->data && xc->data->objList) {
                        for (auto* node = xc->data->objList->Head(); node; node = node->Next()) {
                            ExtraContainerChanges::EntryData* entry = node->Item();
                            if (entry && entry->type) counts[entry->type] += entry->countDelta;
                        }
                    }
                }
                std::string inside;
                for (const auto& [form, count] : counts) {
                    const std::string nm = item_name(form, count);
                    if (nm.empty()) continue;
                    if (!inside.empty()) inside += ", ";
                    inside += nm;
                }
                push(box + ": " + (inside.empty() ? "empty" : inside));
            } else {
                push(item_name(ref->baseForm, 1));
            }
        }
    } catch (...) {}
    std::ostringstream out;
    out << "[";
    for (size_t i = 0; i < lines.size(); ++i) {
        if (i) out << ",";
        out << "\"" << json_escape(lines[i]) << "\"";
    }
    out << "]";
    return out.str();
}

double current_game_days() {
    try {
        return static_cast<double>(TimeGlobals::GameDaysPassed()) + static_cast<double>(TimeGlobals::GameHour()) / 24.0;
    } catch (...) {
        return 0.0;
    }
}

float current_game_hour() {
    try {
        return TimeGlobals::GameHour();
    } catch (...) {
        return 12.0f;
    }
}

std::string current_weather_name() {
    try {
        Sky* sky = Sky::GetSingleton();
        if (sky && sky->firstWeather) {
            const char* edid = sky->firstWeather->GetEditorID();
            if (edid && edid[0]) return edid;
            std::string full = form_full_name(sky->firstWeather, "");
            if (!full.empty()) return full;
        }
    } catch (...) {}
    return "";
}

UInt32 current_game_day() {
    try { return TimeGlobals::GameDay(); } catch (...) { return 0; }
}

UInt32 current_game_month() {
    try { return TimeGlobals::GameMonth(); } catch (...) { return 0; }
}

UInt32 current_game_year() {
    try { return TimeGlobals::GameYear(); } catch (...) { return 433; }
}

std::optional<int> player_armor_rating(PlayerCharacter* player) {
    // Oblivion 1.2.0416 InventoryMenu reads the player's armor rating via vtable slot 210.
    // Check that the slot still points to Character::vfD2 with the verified prologue.
    constexpr size_t kArmorRatingSlot = 210;
    constexpr std::uintptr_t kArmorRatingRva = 0x0020E580;
    constexpr UInt8 kArmorRatingPrologue[] = {
        0x83, 0xEC, 0x50, 0xD9, 0xEE, 0x53, 0x55, 0x8B, 0xE9, 0xD8, 0x95, 0x08, 0x01, 0x00, 0x00,
    };
    static const auto moduleBase = reinterpret_cast<std::uintptr_t>(GetModuleHandleW(nullptr));
    const auto* vtable = *reinterpret_cast<const std::uintptr_t* const*>(player);
    const auto entry = vtable[kArmorRatingSlot];
    if (!moduleBase || entry != moduleBase + kArmorRatingRva ||
        std::memcmp(reinterpret_cast<const void*>(entry), kArmorRatingPrologue, sizeof(kArmorRatingPrologue)) != 0) {
        static const bool reported = [] {
            log_line("snapshot: armor rating unavailable (unexpected Oblivion engine function)");
            return true;
        }();
        (void)reported;
        return std::nullopt;
    }

    using GetArmorRating = float (__thiscall*)(PlayerCharacter*);
    const double rating = reinterpret_cast<GetArmorRating>(entry)(player);
    if (!std::isfinite(rating) || rating < INT_MIN || rating > INT_MAX) return std::nullopt;
    // The vanilla inventory converts the result to an integer by truncating toward zero.
    return static_cast<int>(rating);
}

std::string classify_equipped_item(TESForm* item, bool& outIsWeapon) {
    outIsWeapon = false;
    if (!item) return "item";
    if (item->typeID == kFormType_Weapon) {
        outIsWeapon = true;
        if (TESObjectWEAP* weap = OBLIVION_CAST(item, TESForm, TESObjectWEAP)) {
            switch (weap->type) {
                case TESObjectWEAP::kType_BladeOneHand: return "one-handed blade";
                case TESObjectWEAP::kType_BladeTwoHand: return "two-handed blade";
                case TESObjectWEAP::kType_BluntOneHand: return "one-handed blunt weapon";
                case TESObjectWEAP::kType_BluntTwoHand: return "two-handed blunt weapon";
                case TESObjectWEAP::kType_Staff: return "staff";
                case TESObjectWEAP::kType_Bow: return "bow";
                default: return "weapon";
            }
        }
        return "weapon";
    }
    if (item->typeID == kFormType_Armor) {
        if (TESObjectARMO* armo = OBLIVION_CAST(item, TESForm, TESObjectARMO)) {
            if ((armo->bipedModel.partMask & (1 << TESBipedModelForm::kPart_Shield)) != 0) return "shield";
            return armo->IsHeavyArmor() ? "heavy armor" : "light armor";
        }
        return "armor";
    }
    if (item->typeID == kFormType_Clothing) return "clothing";
    if (item->typeID == kFormType_Ammo) return "arrows";
    if (item->typeID == kFormType_Light) return "torch";
    return "item";
}

struct EquippedSummary {
    std::string flat_json = "[]";
    std::string detailed_json = "[]";
    std::string equipped_weapon;
    bool has_weapon = false;
    bool weapon_out = false;
    bool fists_out = false;
    int clothing_value = 0;
};

EquippedSummary inspect_equipped(Actor* actor, size_t limit = 10) {
    EquippedSummary out;
    if (!actor) return out;
    std::ostringstream flat, det;
    flat << "[";
    det << "[";
    bool first = true;
    size_t count = 0;
    try {
        EquippedItemsList equipped = actor->GetEquippedItems();
        for (TESForm* item : equipped) {
            if (!item) continue;
            std::string nm = form_full_name(item, "");
            if (nm.empty()) continue;
            bool isWeap = false;
            std::string kind = classify_equipped_item(item, isWeap);
            if (isWeap) {
                out.has_weapon = true;
                if (out.equipped_weapon.empty()) out.equipped_weapon = nm;
            }
            if (item->typeID == kFormType_Clothing) {
                if (TESObjectCLOT* clot = OBLIVION_CAST(item, TESForm, TESObjectCLOT)) {
                    out.clothing_value += static_cast<int>(clot->value.value);
                }
            }
            if (count < limit) {
                if (!first) {
                    flat << ",";
                    det << ",";
                }
                first = false;
                flat << "\"" << json_escape(nm) << "\"";
                det << "{\"name\":\"" << json_escape(nm) << "\",\"kind\":\"" << json_escape(kind) << "\"}";
                ++count;
            }
        }
    } catch (...) {}
    flat << "]";
    det << "]";
    out.flat_json = flat.str();
    out.detailed_json = det.str();

    // Use BaseProcess::GetWeaponOut() instead of IsAlerted() (which checks AI alert flag, not weapon state),
    // and only report weapon_out when an actual weapon is equipped (otherwise bare fists are raised).
    const bool rawOut = (actor->process && actor->process->GetWeaponOut() != 0);
    out.weapon_out = rawOut && out.has_weapon;
    out.fists_out = rawOut && !out.has_weapon;
    return out;
}

// Inventory page support: everything the player carries, not just what is worn.
// Count = base-container count + container-change delta (the engine stores only the delta).
// Gold is left out (reported as "gold"). The icon path is the item's own inventory icon
// (relative to textures\menus\icons), so the web panel can show the real item art.
InventoryInfo inventory_info(TESForm* f, bool female) {
    InventoryInfo info;
    auto icon_of = [](const TESTexture& t) -> const char* { return (t.ddsPath.m_data && t.ddsPath.m_data[0]) ? t.ddsPath.m_data : nullptr; };
    auto biped_icon = [&](TESBipedModelForm& b) -> const char* {
        const char* p = icon_of(b.icon[female ? 1 : 0]);
        return p ? p : icon_of(b.icon[female ? 0 : 1]);
    };
    switch (f->typeID) {
        case kFormType_Weapon: { auto* x = static_cast<TESObjectWEAP*>(f); info.group = "weapon"; info.icon = icon_of(x->icon); info.value = x->value.value; break; }
        case kFormType_Armor: { auto* x = static_cast<TESObjectARMO*>(f); info.group = "armor"; info.icon = biped_icon(x->bipedModel); info.value = x->value.value; break; }
        case kFormType_Clothing: {
            auto* x = static_cast<TESObjectCLOT*>(f);
            const UInt16 jewelry = (1 << TESBipedModelForm::kPart_RightRing) | (1 << TESBipedModelForm::kPart_LeftRing) | (1 << TESBipedModelForm::kPart_Amulet);
            info.group = (x->bipedModel.partMask & jewelry) ? "jewelry" : "clothing";
            info.icon = biped_icon(x->bipedModel);
            info.value = x->value.value;
            break;
        }
        case kFormType_Ammo: { auto* x = static_cast<TESAmmo*>(f); info.group = "arrows"; info.icon = icon_of(x->icon); info.value = x->value.value; break; }
        case kFormType_Book: { auto* x = static_cast<TESObjectBOOK*>(f); info.group = "book"; info.icon = icon_of(x->icon); info.value = x->value.value; break; }
        case kFormType_Ingredient: { auto* x = static_cast<IngredientItem*>(f); info.group = "ingredient"; info.icon = icon_of(x->icon); break; }
        case kFormType_AlchemyItem: { auto* x = static_cast<AlchemyItem*>(f); info.group = "potion"; info.icon = icon_of(x->icon); break; }
        case kFormType_SoulGem: { auto* x = static_cast<TESSoulGem*>(f); info.group = "soul gem"; info.icon = icon_of(x->icon); info.value = x->value.value; break; }
        case kFormType_Key: { auto* x = static_cast<TESKey*>(f); info.group = "key"; info.icon = icon_of(x->texture); info.value = x->value.value; break; }
        case kFormType_Misc: { auto* x = static_cast<TESObjectMISC*>(f); info.group = "misc"; info.icon = icon_of(x->texture); info.value = x->value.value; break; }
        case kFormType_Apparatus: { auto* x = static_cast<TESObjectAPPA*>(f); info.group = "apparatus"; info.icon = icon_of(x->icon); info.value = x->value.value; break; }
        case kFormType_SigilStone: { auto* x = static_cast<TESSigilStone*>(f); info.group = "sigil stone"; info.icon = icon_of(x->icon); info.value = x->value.value; break; }
        case kFormType_Light: { auto* x = static_cast<TESObjectLIGH*>(f); info.group = "torch"; info.icon = icon_of(x->icon); info.value = x->value.value; break; }
        default: break;  // leveled lists and anything that is not an inventory item
    }
    return info;
}

std::string player_inventory_json(PlayerCharacter* player, size_t limit = 250) {
    if (!player) return "[]";
    std::vector<std::pair<TESForm*, SInt32>> items;
    std::unordered_map<TESForm*, size_t> index;
    auto add = [&](TESForm* form, SInt32 n) {
        if (!form || n == 0) return;
        auto it = index.find(form);
        if (it != index.end()) { items[it->second].second += n; return; }
        index.emplace(form, items.size());
        items.emplace_back(form, n);
    };
    bool female = false;
    try {
        if (TESNPC* npc = OBLIVION_CAST(player->baseForm, TESForm, TESNPC)) {
            female = npc->actorBaseData.IsFemale();
            for (TESContainer::Entry* e = &npc->container.list; e; e = e->next) {
                if (e->data && e->data->type) add(e->data->type, e->data->count);
            }
        }
        if (ExtraContainerChanges* xc = ExtraContainerChanges::GetForRef(player)) {
            if (xc->data && xc->data->objList) {
                for (auto* node = xc->data->objList->Head(); node; node = node->Next()) {
                    ExtraContainerChanges::EntryData* entry = node->Item();
                    if (entry && entry->type) add(entry->type, entry->countDelta);
                }
            }
        }
    } catch (...) {}

    std::vector<TESForm*> worn;
    try {
        EquippedItemsList equipped = player->GetEquippedItems();
        for (TESForm* f : equipped) if (f) worn.push_back(f);
    } catch (...) {}

    std::ostringstream out;
    out << "[";
    size_t count = 0;
    try {
        for (const auto& [form, n] : items) {
            if (count >= limit) break;
            if (n <= 0 || form->refID == 0x0000000F) continue;
            const InventoryInfo info = inventory_info(form, female);
            if (!info.group) continue;
            const std::string nm = form_full_name(form, "");
            if (nm.empty()) continue;
            bool isWeap = false;
            const std::string kind = (form->typeID == kFormType_Weapon || form->typeID == kFormType_Armor) ? classify_equipped_item(form, isWeap) : std::string(info.group);
            const bool equipped = std::find(worn.begin(), worn.end(), form) != worn.end();
            if (count) out << ",";
            out << "{\"name\":\"" << json_escape(nm) << "\",\"count\":" << n
                << ",\"group\":\"" << info.group << "\",\"kind\":\"" << json_escape(kind) << "\""
                << ",\"value\":" << info.value
                << ",\"icon\":\"" << json_escape(info.icon ? info.icon : "") << "\""
                << ",\"equipped\":" << (equipped ? "true" : "false") << "}";
            ++count;
        }
    } catch (...) {}
    out << "]";
    return out.str();
}

void build_actor_factions_json(TESForm* baseForm, size_t limit, std::string& outFlat, std::string& outDetailed) {
    outFlat = "[]";
    outDetailed = "[]";
    if (!baseForm || baseForm->typeID != kFormType_NPC) return;
    TESNPC* npc = static_cast<TESNPC*>(baseForm);
    const bool isFem = npc->actorBaseData.IsFemale();
    std::ostringstream flat, det;
    flat << "[";
    det << "[";
    bool first = true;
    size_t count = 0;
    try {
        for (TESActorBaseData::FactionListEntry* node = &npc->actorBaseData.factionList; node && (limit == 0 || count < limit); node = node->next) {
            TESActorBaseData::FactionListData* d = node->data;
            if (!d || !d->faction) continue;
            std::string nm = form_full_name(d->faction, "");
            if (nm.empty()) continue;
            std::string rankTitle;
            const char* rptr = d->faction->GetNthRankName(d->rank, isFem);
            if (rptr && rptr[0]) rankTitle = rptr;
            if (!first) {
                flat << ",";
                det << ",";
            }
            first = false;
            flat << "\"" << json_escape(nm) << "\"";
            det << "{\"id\":\"" << hex_form_id(d->faction->refID)
                << "\",\"name\":\"" << json_escape(nm)
                << "\",\"rank\":" << static_cast<int>(d->rank)
                << ",\"rank_title\":\"" << json_escape(rankTitle) << "\"}";
            ++count;
        }
    } catch (...) {}
    flat << "]";
    det << "]";
    outFlat = flat.str();
    outDetailed = det.str();
}

std::string active_quests_json(PlayerCharacter* player, size_t limit = 8) {
    if (!player) return "[]";
    std::ostringstream oss;
    oss << "[";
    bool first = true;
    size_t count = 0;
    try {
        if (player->activeQuest) {
            std::string qn = form_full_name(player->activeQuest, "");
            if (!qn.empty()) {
                oss << "\"" << json_escape(qn) << "\"";
                first = false;
                ++count;
            }
        }
        if (g_dataHandler && *g_dataHandler) {
            for (tList<TESQuest>::Iterator it = (*g_dataHandler)->quests.Begin(); !it.End() && count < limit; ++it) {
                TESQuest* q = it.Get();
                if (!q || q == player->activeQuest) continue;
                if ((q->questFlags & TESQuest::kQuestFlag_Active) == 0 || q->IsCompleted()) continue;
                std::string qn = form_full_name(q, "");
                if (qn.empty()) continue;
                if (!first) oss << ",";
                first = false;
                oss << "\"" << json_escape(qn) << "\"";
                ++count;
            }
        }
    } catch (...) {}
    oss << "]";
    return oss.str();
}

std::string world_state_json() {
    if (!g_dataHandler || !*g_dataHandler) return "{}";
    std::ostringstream oss;
    oss << "{\"quests\":{";
    bool firstQ = true;
    try {
        for (tList<TESQuest>::Iterator it = (*g_dataHandler)->quests.Begin(); !it.End(); ++it) {
            TESQuest* q = it.Get();
            if (!q) continue;
            const bool active = (q->questFlags & TESQuest::kQuestFlag_Active) != 0;
            const bool done = q->IsCompleted();
            if (!active && !done && q->stageIndex == 0) continue;
            const char* edid = q->editorName.m_data;
            if (!edid || !edid[0]) continue;
            std::ostringstream doneJson;
            doneJson << "[";
            bool firstDone = true;
            for (TESQuest::StageEntryList::Iterator sit = q->stageList.Begin(); !sit.End(); ++sit) {
                TESQuest::StageEntry* se = sit.Get();
                if (!se) continue;
                bool stageDone = false;
                for (TESQuest::StageItemList::Iterator iit = se->itemList.Begin(); !iit.End(); ++iit) {
                    QuestStageItem* qsi = iit.Get();
                    if (qsi && qsi->logDate != nullptr) {
                        stageDone = true;
                        break;
                    }
                }
                if (stageDone) {
                    if (!firstDone) doneJson << ",";
                    firstDone = false;
                    doneJson << static_cast<int>(se->index);
                }
            }
            doneJson << "]";
            if (!firstQ) oss << ",";
            firstQ = false;
            oss << "\"" << json_escape(edid) << "\":{"
                << "\"stage\":" << static_cast<int>(q->stageIndex)
                << ",\"completed\":" << (done ? "true" : "false")
                << ",\"done\":" << doneJson.str()
                << ",\"name\":\"" << json_escape(form_full_name(q, edid)) << "\"}";
        }
    } catch (...) {}
    oss << "},\"globals\":{";
    bool firstG = true;
    size_t gCount = 0;
    try {
        for (tList<TESGlobal>::Iterator it = (*g_dataHandler)->globals.Begin(); !it.End() && gCount < 120; ++it) {
            TESGlobal* g = it.Get();
            if (!g || !g->name.m_data || !g->name.m_data[0]) continue;
            std::string nm = g->name.m_data;
            if (g->data == 0.0f && nm.find("Kvatch") == std::string::npos) continue;
            if (nm == "GameHour" || nm == "GameDay" || nm == "GameMonth" || nm == "GameYear" ||
                nm == "GameDaysPassed" || nm == "TimeScale") {
                continue;
            }
            if (!firstG) oss << ",";
            firstG = false;
            oss << "\"" << json_escape(nm) << "\":" << safe_num(g->data, 0.0);
            ++gCount;
        }
    } catch (...) {}
    oss << "}}";
    return oss.str();
}

int actor_effective_level(Actor* act, int playerLevel) {
    if (!act || !act->baseForm || act->baseForm->typeID != kFormType_NPC) return 1;
    TESNPC* npc = static_cast<TESNPC*>(act->baseForm);
    if (!npc->actorBaseData.IsPCLevelOffset()) {
        return npc->actorBaseData.level > 0 ? static_cast<int>(npc->actorBaseData.level) : 1;
    }
    int lvl = playerLevel + static_cast<int>(npc->actorBaseData.level);
    int minLvl = static_cast<int>(npc->actorBaseData.minLevel);
    int maxLvl = static_cast<int>(npc->actorBaseData.maxLevel);
    if (minLvl > 0 && lvl < minLvl) lvl = minLvl;
    if (maxLvl > 0 && lvl > maxLvl) lvl = maxLvl;
    return lvl > 0 ? lvl : 1;
}

bool is_walled_city_worldspace(TESWorldSpace* ws) {
    if (!ws || !ws->parentWorldspace) return false;
    std::string ed = ws->editorID.m_data ? ws->editorID.m_data : "";
    for (char& ch : ed) ch = static_cast<char>(std::tolower(static_cast<unsigned char>(ch)));
    if (ed.find("world") == std::string::npos && ed.find("imperial") == std::string::npos &&
        ed.find("ic") != 0) {
        std::string nm = form_full_name(ws, "");
        for (char& ch : nm) ch = static_cast<char>(std::tolower(static_cast<unsigned char>(ch)));
        return nm.find("imperial city") != std::string::npos || nm.find("anvil") != std::string::npos ||
               nm.find("bravil") != std::string::npos || nm.find("bruma") != std::string::npos ||
               nm.find("cheydinhal") != std::string::npos || nm.find("chorrol") != std::string::npos ||
               nm.find("leyawiin") != std::string::npos || nm.find("skingrad") != std::string::npos;
    }
    return true;
}

// The player's spellbook: spells, powers, lesser powers, abilities and diseases on the player's base form
// (TESSpellList, the list xOBSE's GetSpellCount/GetNthSpell read). Panel Magic page + AI context.
std::string player_spells_json(PlayerCharacter* player) {
    TESSpellList* list = (player && player->baseForm) ? OBLIVION_CAST(player->baseForm, TESForm, TESSpellList) : nullptr;
    if (!list) return "[]";
    static const char* kSchools[] = {"Alteration", "Conjuration", "Destruction", "Illusion", "Mysticism", "Restoration"};
    static const char* kTypes[] = {"Spell", "Disease", "Power", "Lesser Power", "Ability"};
    std::ostringstream out;
    out << "[";
    int count = 0;
    for (TESSpellList::Entry* e = &list->spellList; e && e->type && count < 120; e = e->next) {
        SpellItem* spell = OBLIVION_CAST(e->type, TESForm, SpellItem);
        if (!spell) continue;
        const std::string name = form_full_name(spell, "");
        if (name.empty()) continue;
        const UInt32 type = spell->spellType;
        out << (count ? "," : "") << "{\"name\":\"" << json_escape(name) << "\",\"type\":\""
            << (type <= SpellItem::kType_Ability ? kTypes[type] : "Spell") << "\"";
        if (type == SpellItem::kType_Spell || type == SpellItem::kType_Power || type == SpellItem::kType_LesserPower) {
            const UInt32 school = spell->GetSchool();
            out << ",\"school\":\"" << (school < 6 ? kSchools[school] : "") << "\",\"cost\":" << spell->GetMagickaCost();
        }
        out << "}";
        ++count;
    }
    out << "]";
    return out.str();
}

std::string actor_skills_json(Actor* act) {
    if (!act) return "{}";
    static const std::pair<UInt32, const char*> kTrackedSkills[] = {
        {kActorVal_Blade, "Blade"},
        {kActorVal_Blunt, "Blunt"},
        {kActorVal_HandToHand, "Hand to Hand"},
        {kActorVal_Marksman, "Marksman"},
        {kActorVal_Block, "Block"},
        {kActorVal_HeavyArmor, "Heavy Armor"},
        {kActorVal_LightArmor, "Light Armor"},
        {kActorVal_Armorer, "Armorer"},
        {kActorVal_Alchemy, "Alchemy"},
        {kActorVal_Alteration, "Alteration"},
        {kActorVal_Conjuration, "Conjuration"},
        {kActorVal_Destruction, "Destruction"},
        {kActorVal_Illusion, "Illusion"},
        {kActorVal_Mysticism, "Mysticism"},
        {kActorVal_Restoration, "Restoration"},
        {kActorVal_Security, "Security"},
        {kActorVal_Sneak, "Sneak"},
        {kActorVal_Acrobatics, "Acrobatics"},
        {kActorVal_Athletics, "Athletics"},
        {kActorVal_Mercantile, "Mercantile"},
        {kActorVal_Speechcraft, "Speechcraft"},
    };
    std::ostringstream oss;
    oss << "{";
    bool first = true;
    for (const auto& entry : kTrackedSkills) {
        if (!first) oss << ",";
        first = false;
        oss << "\"" << entry.second << "\":" << act->GetActorValue(entry.first);
    }
    oss << "}";
    return oss.str();
}

std::string actor_attributes_json(Actor* act) {
    if (!act) return "{}";
    static const std::pair<UInt32, const char*> kTrackedAttributes[] = {
        {kActorVal_Strength, "Strength"},
        {kActorVal_Intelligence, "Intelligence"},
        {kActorVal_Willpower, "Willpower"},
        {kActorVal_Agility, "Agility"},
        {kActorVal_Speed, "Speed"},
        {kActorVal_Endurance, "Endurance"},
        {kActorVal_Personality, "Personality"},
        {kActorVal_Luck, "Luck"},
    };
    std::ostringstream oss;
    oss << "{";
    bool first = true;
    for (const auto& entry : kTrackedAttributes) {
        if (!first) oss << ",";
        first = false;
        oss << "\"" << entry.second << "\":" << act->GetActorValue(entry.first);
    }
    oss << "}";
    return oss.str();
}

std::string player_stats_json(Actor* act) {
    if (!act) return "{}";
    std::ostringstream oss;
    oss << "{"
        << "\"encumbrance\":" << safe_num(act->GetAV_F(kActorVal_Encumbrance), 0.0)
        << ",\"chameleon\":" << safe_num(act->GetAV_F(kActorVal_Chameleon), 0.0)
        << ",\"invisibility\":" << safe_num(act->GetAV_F(kActorVal_Invisibility), 0.0)
        << ",\"spell_absorb_chance\":" << safe_num(act->GetAV_F(kActorVal_SpellAbsorbChance), 0.0)
        << ",\"spell_reflect_chance\":" << safe_num(act->GetAV_F(kActorVal_SpellReflectChance), 0.0)
        << ",\"swim_speed_multiplier\":" << safe_num(act->GetAV_F(kActorVal_SwimSpeedMultiplier), 0.0)
        << ",\"detect_life_range\":" << safe_num(act->GetAV_F(kActorVal_DetectLifeRange), 0.0)
        << ",\"resist_fire\":" << safe_num(act->GetAV_F(kActorVal_ResistFire), 0.0)
        << ",\"resist_frost\":" << safe_num(act->GetAV_F(kActorVal_ResistFrost), 0.0)
        << ",\"resist_disease\":" << safe_num(act->GetAV_F(kActorVal_ResistDisease), 0.0)
        << ",\"resist_magic\":" << safe_num(act->GetAV_F(kActorVal_ResistMagic), 0.0)
        << ",\"resist_normal_weapons\":" << safe_num(act->GetAV_F(kActorVal_ResistNormalWeapons), 0.0)
        << ",\"resist_paralysis\":" << safe_num(act->GetAV_F(kActorVal_ResistParalysis), 0.0)
        << ",\"resist_poison\":" << safe_num(act->GetAV_F(kActorVal_ResistPoison), 0.0)
        << ",\"resist_shock\":" << safe_num(act->GetAV_F(kActorVal_ResistShock), 0.0)
        << "}";
    return oss.str();
}

std::mutex g_voiceFolderMutex;
std::unordered_map<UInt32, std::pair<std::string, std::string>> g_actorVoiceFolders;

std::string voice_folder_for_profile(const std::string& profile, std::string& out_sex) {
    out_sex = (profile.size() >= 2 && profile.substr(profile.size() - 2) == "_f") ? "F" : "M";
    if (profile.find("argonian") != std::string::npos) return "Argonian";
    if (profile.find("breton") != std::string::npos) return out_sex == "F" ? "Imperial" : "Breton";
    if (profile.find("darkseducer") != std::string::npos) return "Dark Seducer";
    if (profile.find("dremora") != std::string::npos) { out_sex = "M"; return "Dremora"; }
    if (profile.find("goldensaint") != std::string::npos) return "Golden Saint";
    if (profile.find("highelf") != std::string::npos) return "High Elf";
    if (profile.find("nord") != std::string::npos) return "Nord";
    if (profile.find("redguard") != std::string::npos) return "Redguard";
    if (profile.find("sheogorath") != std::string::npos) { out_sex = "M"; return "Sheogorath"; }
    return "Imperial";
}

// Ambient vanilla speech that would talk over AI dialogue. All are GMSTs in Oblivion.esm that only time or gate
// *random* lines; quest dialogue (dialogue menu, scripted Say/SayTo/StartConversation/ForceGreet) does not use them.
struct ChatterSetting {
    const char* name;
    float quiet;
    float saved;
};
ChatterSetting g_chatterSettings[] = {
    {"fAISocialchanceForConversation", 0.0f, 0.0f},          // NPC-to-NPC random conversations (exterior)
    {"fAISocialchanceForConversationInterior", 0.0f, 0.0f},  // ... (interior)
    {"fAISocialRadiusToTriggerConversation", 0.0f, 0.0f},
    {"fAISocialRadiusToTriggerConversationInterior", 0.0f, 0.0f},
    {"fAIMinGreetingDistance", 0.0f, 0.0f},                  // vanilla "Hello!" / "How goes it?" greetings
    {"fAIGreetingTimer", 100000.0f, 0.0f},
    {"fAISpectatorCommentTimer", 100000.0f, 0.0f},
    {"fIdleChatterCommentTimer", 100000.0f, 0.0f},          // idle comments
    {"fDetectionCommentTimer", 100000.0f, 0.0f},            // "What was that?" / "I'm watching you" remarks
};

void set_chatter_suppressed_main(bool suppress) {
    if (suppress == g_chatterSaved) return;
    std::string changed;
    for (auto& s : g_chatterSettings) {
        SettingInfo* info = nullptr;
        if (!GetGameSetting(s.name, &info) || !info) continue;
        if (suppress) {
            s.saved = info->f;
            info->f = s.quiet;
        } else {
            info->f = s.saved;
        }
        changed += std::string(changed.empty() ? "" : ", ") + s.name;
    }
    g_chatterSaved = suppress;
    log_line(std::string("scene: vanilla ambient chatter ") + (suppress ? "silenced" : "restored") + " (" + changed + ")");
}

std::unordered_map<UInt32, std::string> g_heldRefs;  // main thread only: who is held, facing whom
std::unordered_map<UInt32, std::string> g_unrestrainedSkipLogged;  // avoid repeating 2 s hold-skip logs
std::unordered_map<UInt32, ULONGLONG> g_recentSitSleepUntil;     // 4 s grace after exiting furniture
std::unordered_map<UInt32, bool> g_cachedRoomLos;                // cached player-to-actor Havok GetLineOfSight

bool same_playable_space_main(TESObjectREFR* a, TESObjectREFR* b) {
    if (!a || !b || !a->parentCell || !b->parentCell) return false;
    if (a->parentCell == b->parentCell) return true;
    return !a->parentCell->IsInterior() && !b->parentCell->IsInterior() &&
           a->parentCell->worldSpace == b->parentCell->worldSpace;
}

const char* restrain_skip_reason_main(Actor* actor, TESObjectREFR* listener) {
    if (!actor) return "not-actor";
    if (actor->IsInCombat(false)) return "combat";
    if (actor->horseOrRider != nullptr) return "mounted";
    const UInt8 sitSleep = actor->GetSitSleepState();
    const ULONGLONG nowTick = GetTickCount64();
    if (sitSleep != 0) {
        g_recentSitSleepUntil[actor->refID] = nowTick + 4000ULL;
        return (sitSleep >= 3 && sitSleep <= 5) ? "seated" : "sleeping-or-transition";
    }
    auto sitIt = g_recentSitSleepUntil.find(actor->refID);
    if (sitIt != g_recentSitSleepUntil.end()) {
        if (nowTick < sitIt->second) return "furniture-exit";
        g_recentSitSleepUntil.erase(sitIt);
    }
    if (listener && same_playable_space_main(actor, listener)) {
        const float dz = std::fabs(actor->posZ - listener->posZ);
        if (dz > 180.0f) return "vertical-gap";
        const float dx = actor->posX - listener->posX;
        const float dy = actor->posY - listener->posY;
        if (dx * dx + dy * dy + dz * dz > 900.0f * 900.0f) return "too-far";
    }
    return nullptr;
}

bool player_has_room_los_main(PlayerCharacter* player, Actor* act, bool allowEval, bool fallbackLos) {
    if (!player || !player->parentCell || !act || act->IsDisabled() ||
        static_cast<TESObjectREFR*>(act)->IsDead(false) || !act->parentCell ||
        !same_playable_space_main(player, act)) {
        return false;
    }
    const float dx = act->posX - player->posX;
    const float dy = act->posY - player->posY;
    const float dz = act->posZ - player->posZ;
    if (dx * dx + dy * dy + dz * dz > 2200.0f * 2200.0f) return fallbackLos;
    if (!allowEval || !static_cast<TESObjectREFR*>(player)->GetNiNode() ||
        !static_cast<TESObjectREFR*>(act)->GetNiNode() || !g_commandTable) {
        auto it = g_cachedRoomLos.find(act->refID);
        return it != g_cachedRoomLos.end() ? it->second : fallbackLos;
    }
    const CommandInfo* losCmd = g_commandTable->GetByName("GetLineOfSight");
    if (!losCmd || !losCmd->eval) return fallbackLos;
    double res = 0.0;
    if (!losCmd->eval(player, act, nullptr, &res) || !std::isfinite(res)) return fallbackLos;
    const bool clear = (res >= 0.5);
    g_cachedRoomLos[act->refID] = clear;
    return clear;
}

TESObjectREFR* stage_target_main(const std::string& target) {
    if (target.empty() || target == "player") return g_thePlayer ? *g_thePlayer : nullptr;
    if (!safe_token(target, 12)) return nullptr;
    TESForm* form = LookupFormByID(parse_hex_id(target));
    return form ? OBLIVION_CAST(form, TESForm, TESObjectREFR) : nullptr;
}

bool face_actor_toward_main(TESObjectREFR* speaker, const std::string& target, double minTurnDegrees = 25.0) {
    if (!g_consoleInterface || !speaker || speaker->IsDisabled() || speaker->IsDead(false)) return false;
    Actor* actor = OBLIVION_CAST(speaker, TESObjectREFR, Actor);
    TESObjectREFR* listener = stage_target_main(target);
    if (!actor || restrain_skip_reason_main(actor, listener) != nullptr) return false;
    if (!listener || listener == speaker || listener->IsDisabled() || listener->IsDead(false) ||
        !same_playable_space_main(speaker, listener) || !g_commandTable) return false;

    // Use the game's own relative-heading evaluator so the coordinate and yaw
    // conventions exactly match SetAngle. GetHeadingAngle returns degrees;
    // rotZ is radians; SetAngle Z accepts degrees and converts back to radians.
    const CommandInfo* headingCommand = g_commandTable->GetByName("GetHeadingAngle");
    if (!headingCommand || !headingCommand->eval) return false;
    double relativeHeading = 0.0;
    if (!headingCommand->eval(speaker, listener, nullptr, &relativeHeading) || !std::isfinite(relativeHeading)) return false;
    // Within +-25 deg, Look alone handles natural head/upper-body turning without
    // resetting the actor's NiNode/Havok proxy via SetAngle Z.
    if (std::fabs(relativeHeading) <= minTurnDegrees) return true;
    double absoluteHeading = speaker->rotZ * kRadToDeg + relativeHeading;
    if (!std::isfinite(absoluteHeading)) return false;
    absoluteHeading = std::fmod(absoluteHeading, 360.0);
    if (absoluteHeading < 0.0) absoluteHeading += 360.0;

    std::ostringstream command;
    command << "SetAngle Z " << std::fixed << std::setprecision(3) << absoluteHeading;
    const std::string line = command.str();
    g_consoleInterface->RunScriptLine2(line.c_str(), speaker, true);
    return true;
}

std::set<UInt32> g_meetSeatedRefs;   // walkers given a walk package; it comes off when they are released
std::map<UInt32, UInt32> g_walkPackId;  // walker -> full package form id (one form cannot be shared)
UInt32 g_followPackPool[4] = {};        // standing anchor: OAIFollow and clones
UInt32 g_meetPackPool[4] = {};          // seated anchor: OAIMeetSeated and clones
int g_followPackPoolCount = 0;
int g_meetPackPoolCount = 0;
std::set<UInt32> g_holdPackRefs;     // held actors running OAIHold; it comes off when they are released
// Self-check: where each held actor was put, and the last rule break logged for them (one line per new break).
std::map<UInt32, std::pair<float, float>> g_holdPos;
std::map<UInt32, std::string> g_selfCheckLast;
struct WalkStart { float x, y; ULONGLONG ms; UInt32 target; std::string lastState{}; };

// A Follow package can be active while its movement procedure is not.
// Read the same procedure as xOBSE GetCurrentPackageProcedure.
std::string walk_state_main(Actor* actor, TESPackage* pkg) {
    if (!actor || !actor->process || !pkg) return "no process/package";
    BaseProcess* process = actor->process;
    const auto step = process->GetCurrentPackProcedure();
    const char* name = static_cast<UInt32>(step) < TESPackage::kProcedure_MAX
        ? TESPackage::StringForProcedureCode(step) : nullptr;
    std::string state = "step=" + std::string(name ? name : "unknown") +
        "(" + std::to_string(static_cast<UInt32>(step)) + ") sequence=" + std::to_string(pkg->procedureArrayIndex);
    TESObjectREFR* target = pkg->target && pkg->target->targetType == TESPackage::kTargetType_Refr
        ? pkg->target->target.refr : nullptr;
    if (target) state += " packageTarget=" + hex_form_id(target->refID);
    if (process->GetProcessLevel() == 0) {
        auto* high = static_cast<HighProcess*>(process);
        state += std::string(" follow=") + (!high->follow ? "none" : high->follow == target ? "match" : "other") +
            " action=" + std::to_string(high->currentAction) + " movement=" + hex_form_id(high->movementFlags);
        auto* basePath = high->pathing;
        if (!basePath) state += " path=none";
        else if (basePath->GetType() == PathLow::kPathType_High) {
            auto* path = static_cast<PathHigh*>(basePath);
            state += path->GetPathingFailed() ? " path=failed" : " path=present";
            state += " reach=" + std::to_string(path->pathPointReachDistance);
            if (path->avoidanceInfo) state += " avoidance=" + std::to_string(path->avoidanceInfo->status);
        } else state += " pathType=" + std::to_string(basePath->GetType());
    }
    return state;
}
std::map<UInt32, WalkStart> g_walkStart;   // self-check: where and when each walker was sent

// SetRestrained does not stop package movement: in oblivion 1.2.0416 every lifeState==5 test (HighProcess vf12,
// MiddleHighProcess vf8A, 0x629F40, 0x660F10 ...) is dialogue, greeting or combat code, none is pathing. A held
// actor's own Wander package walked them off mid-scene (Batul 15:28:35, Boldon 15:28:54 on 2026-12-15, pkg=wander).
// OAIHold replaces whatever package they run (wander, vanilla chat) with standing where they are.
std::string script_pack_command_main(const char* verb, UInt32 localId) {
    if (!g_dataHandler || !*g_dataHandler) return std::string();
    const UInt8 modIdx = (*g_dataHandler)->GetModIndex(kEspName);
    if (modIdx == 0xFF) {
        log_line(std::string("scene: ERROR ") + kEspName + " not loaded; cannot " + verb);
        return std::string();
    }
    return std::string(verb) + " " + hex_form_id((static_cast<UInt32>(modIdx) << 24) | localId);
}

void release_staged_actor_main(UInt32 speaker_ref, TESObjectREFR* refr) {
    const bool walking = g_meetSeatedRefs.erase(speaker_ref) != 0;
    const bool holding = g_holdPackRefs.erase(speaker_ref) != 0;
    if (g_consoleInterface && refr) {
        g_consoleInterface->RunScriptLine2("StopLook", refr, true);
        g_consoleInterface->RunScriptLine2("SetRestrained 0", refr, true);
        if (walking && g_dataHandler && *g_dataHandler) {
            const UInt8 modIdx = (*g_dataHandler)->GetModIndex(kEspName);
            const auto packIt = g_walkPackId.find(speaker_ref);
            const UInt32 packId = packIt != g_walkPackId.end() ? packIt->second : 0;
            g_walkPackId.erase(speaker_ref);
            if (modIdx != 0xFF && packId) {
                const std::string cmd = "RemoveScriptPackage " + hex_form_id(packId);
                g_consoleInterface->RunScriptLine2(cmd.c_str(), refr, true);
                g_consoleInterface->RunScriptLine2("EvaluatePackage", refr, true);
            }
        }
    }
    g_holdPos.erase(speaker_ref);
    g_selfCheckLast.erase(speaker_ref);
    g_walkStart.erase(speaker_ref);
    if (g_consoleInterface && refr && holding) {
        const std::string cmd = script_pack_command_main("RemoveScriptPackage", kLocalHoldPack);
        if (!cmd.empty()) {
            g_consoleInterface->RunScriptLine2(cmd.c_str(), refr, true);
            g_consoleInterface->RunScriptLine2("EvaluatePackage", refr, true);
        }
    }
    g_unrestrainedSkipLogged.erase(speaker_ref);
    if (g_heldRefs.erase(speaker_ref) || walking || holding) {
        log_line("scene: released " + hex_form_id(speaker_ref));
    }
}

void release_all_staged_main(const char* reason) {
    g_unrestrainedSkipLogged.clear();
    g_recentSitSleepUntil.clear();
    g_cachedRoomLos.clear();
    std::set<UInt32> refs = g_meetSeatedRefs;
    refs.insert(g_holdPackRefs.begin(), g_holdPackRefs.end());
    for (const auto& held : g_heldRefs) refs.insert(held.first);
    if (refs.empty()) return;
    for (UInt32 ref : refs) {
        TESForm* form = LookupFormByID(ref);
        TESObjectREFR* refr = form ? OBLIVION_CAST(form, TESForm, TESObjectREFR) : nullptr;
        release_staged_actor_main(ref, refr);
    }
    log_line(std::string("scene: released all staged actors after ") + (reason ? reason : "cleanup"));
}


// End a running vanilla NPC chat the way the engine does. A chat is a DialoguePackage (type 0x12 at +0x20) with the
// speaker at +0x5C and partner at +0x60 (DialoguePackage::vf3A 0x626600, ctor 0x625D80). Actor vf5F only sets flags
// (17:52:45 test: Boldon kept the chat package); a script package added while it runs loses to it
// (2026-12-15 17:49:45 Boldon held, still walked 123/s to Batul).
void end_vanilla_chat_main(TESObjectREFR* refr, UInt32 speaker_ref) {
    Actor* actor = refr ? OBLIVION_CAST(refr, TESObjectREFR, Actor) : nullptr;
    if (!actor || !actor->process) return;
    void* proc = actor->process;
    auto getPkg = reinterpret_cast<void* (__thiscall*)(void*)>((*reinterpret_cast<void***>(proc))[0x184 / 4]);
    UInt8* pkg = static_cast<UInt8*>(getPkg(proc));
    if (!pkg || pkg[0x20] != 0x12) return;
    Actor* a = *reinterpret_cast<Actor**>(pkg + 0x5C);
    Actor* b = *reinterpret_cast<Actor**>(pkg + 0x60);
    // Character::vfC3 (slot 0x30C, 0x6116D0) is the engine's own chat teardown, called by HighProcess::vf161
    // (0x62F4E0) when a chat finishes and by 0x5EAE70 on interrupt: it releases both talkers, restores the package
    // each had before the chat, and lets EvaluatePackage run again (0x601B80 returns early while type 0x12 is current).
    UInt8* slot8 = *reinterpret_cast<UInt8**>(static_cast<UInt8*>(proc) + 8);
    if (slot8 != pkg) {
        log_line("scene: ERROR " + hex_form_id(speaker_ref) + " chat package is not in process+8; vfC3 would take its other branch, chat not ended");
        return;
    }
    auto endChat = reinterpret_cast<void (__thiscall*)(void*)>((*reinterpret_cast<void***>(actor))[0x30C / 4]);
    endChat(actor);
    log_line("scene: ended vanilla chat of " + hex_form_id(speaker_ref) + " (" + (a ? hex_form_id(a->refID) : std::string("none")) +
             " + " + (b ? hex_form_id(b->refID) : std::string("none")) + ")");
}


// Trace: both package slots and the script-package flag (0x4000 at +0x1C, set by AddScriptPackage 0x5660C0).
std::string package_slots_main(TESObjectREFR* refr) {
    Actor* actor = refr ? OBLIVION_CAST(refr, TESObjectREFR, Actor) : nullptr;
    if (!actor || !actor->process) return "no process";
    UInt8* proc = reinterpret_cast<UInt8*>(actor->process);
    const UInt32 level = actor->process->GetProcessLevel();
    TESPackage* ed = *reinterpret_cast<TESPackage**>(proc + 0x08);
    std::string out = "sitSleep=" + std::to_string(static_cast<int>(actor->GetSitSleepState())) + " level=" + std::to_string(level) +
                      " editor=" + (ed ? hex_form_id(ed->refID) : std::string("none"));
    if (ed) out += " flags=" + hex_form_id(*reinterpret_cast<UInt32*>(reinterpret_cast<UInt8*>(ed) + 0x1C));
    if (level <= 1) {
        TESPackage* run = *reinterpret_cast<TESPackage**>(proc + 0xC0);
        out += " running=" + (run ? hex_form_id(run->refID) : std::string("none"));
    }
    return out;
}

// After AddScriptPackage: verify the package landed in BaseProcess::editorPackage (+0x08). The setter it calls
// (0x5F1590) already clears MiddleHighProcess::currentPackage (+0xC0) except for types 0x15-0x17, which the engine
// keeps on purpose; if one of those is running, it wins in GetCurrentPackage (0x64B040), so it is logged, not fought.
void make_script_package_current_main(TESObjectREFR* refr, UInt32 speaker_ref, UInt32 id, const char* name, bool fullId = false) {
    Actor* actor = refr ? OBLIVION_CAST(refr, TESObjectREFR, Actor) : nullptr;
    if (!actor || !actor->process) return;
    UInt8* proc = reinterpret_cast<UInt8*>(actor->process);
    const UInt8 modIdx = (g_dataHandler && *g_dataHandler) ? (*g_dataHandler)->GetModIndex(kEspName) : 0xFF;
    const UInt32 want = fullId ? id : (modIdx != 0xFF ? ((static_cast<UInt32>(modIdx) << 24) | id) : 0);
    TESPackage* editorPkg = *reinterpret_cast<TESPackage**>(proc + 0x08);
    if (!editorPkg || editorPkg->refID != want) {
        log_line("scene: ERROR " + hex_form_id(speaker_ref) + " AddScriptPackage " + name + " did not land: " + package_slots_main(refr));
        return;
    }
    if (actor->process->GetProcessLevel() <= 1) {
        TESPackage* runPkg = *reinterpret_cast<TESPackage**>(proc + 0xC0);
        if (runPkg && runPkg != editorPkg) {
            log_line("scene: ERROR " + hex_form_id(speaker_ref) + " " + name + " landed but engine package " +
                     hex_form_id(runPkg->refID) + " type " + std::to_string(static_cast<int>(runPkg->type)) + " runs over it");
        }
    }
}

void apply_stage_main(UInt32 speaker_ref, const std::string& action, const std::string& target) {
    if (!speaker_ref) return;
    TESForm* form = LookupFormByID(speaker_ref);
    TESObjectREFR* refr = form ? OBLIVION_CAST(form, TESForm, TESObjectREFR) : nullptr;
    if (action == "release") {
        release_staged_actor_main(speaker_ref, refr);
        return;
    }
    if (!g_consoleInterface) return;
    if (!refr || refr->IsDisabled() || refr->IsDead(false)) {
        log_line("scene: " + action + " " + hex_form_id(speaker_ref) + " skipped (" + (refr ? "disabled or dead" : "not loaded") + ")");
        return;
    }
    if (action == "engage") {
        Actor* actor = OBLIVION_CAST(refr, TESObjectREFR, Actor);
        if (!actor) return;
        std::string lookTarget = (target == "player" || target.empty()) ? "player" : target;
        if (lookTarget != "player" && !safe_token(lookTarget, 12)) lookTarget = "player";
        TESObjectREFR* listener = stage_target_main(lookTarget);
        const char* skipReason = restrain_skip_reason_main(actor, listener);
        if (skipReason != nullptr) {
            if (std::strcmp(skipReason, "combat") == 0) {
                release_staged_actor_main(speaker_ref, refr);
                log_line("scene: left combatant " + hex_form_id(speaker_ref) + " unstaged");
                return;
            }
            if (g_heldRefs.find(speaker_ref) != g_heldRefs.end()) {
                release_staged_actor_main(speaker_ref, refr);
            }
            // A seated NPC stays as they sit: no turning or head-tracking; only standing NPCs face the speaker.
            if (g_unrestrainedSkipLogged[speaker_ref] != skipReason) {
                g_unrestrainedSkipLogged[speaker_ref] = skipReason;
                log_line("scene: left " + hex_form_id(speaker_ref) + " unrestrained (" + skipReason + ")");
            }
            return;
        }
        g_unrestrainedSkipLogged.erase(speaker_ref);
        auto it = g_heldRefs.find(speaker_ref);
        const bool sameTarget = (it != g_heldRefs.end() && it->second == lookTarget);
        if (!sameTarget) {
            face_actor_toward_main(refr, lookTarget, 25.0);
            std::string cmdLook = "Look " + lookTarget;
            g_consoleInterface->RunScriptLine2(cmdLook.c_str(), refr, true);
            g_heldRefs[speaker_ref] = lookTarget;
            log_line("scene: holding " + hex_form_id(speaker_ref) + " in place, facing " + lookTarget);
        }
        g_consoleInterface->RunScriptLine2("SetRestrained 1", refr, true);
        if (g_holdPackRefs.find(speaker_ref) == g_holdPackRefs.end()) {
            if (g_meetSeatedRefs.erase(speaker_ref)) {
                g_walkStart.erase(speaker_ref);
                const auto packIt = g_walkPackId.find(speaker_ref);
                const UInt32 packId = packIt != g_walkPackId.end() ? packIt->second : 0;
                g_walkPackId.erase(speaker_ref);
                const std::string off = packId ? std::string("RemoveScriptPackage ") + hex_form_id(packId) : std::string();
                if (!off.empty()) g_consoleInterface->RunScriptLine2(off.c_str(), refr, true);
            }
            end_vanilla_chat_main(refr, speaker_ref);
            const std::string cmd = script_pack_command_main("AddScriptPackage", kLocalHoldPack);
            if (!cmd.empty()) {
                const std::string before = package_slots_main(refr);
                const bool okAdd = g_consoleInterface->RunScriptLine2(cmd.c_str(), refr, true);
                const std::string afterAdd = package_slots_main(refr);
                // No EvaluatePackage here: trace 18:05:51 showed AddScriptPackage set OAIHold (editor=0C000805, flag
                // 0x4000) and the EvaluatePackage after it swapped Boldon back to his wander 0001DC54 (LowProcess::vf06
                // 0x649340 treats a package without must-complete as done and re-picks from the AI list).
                (void)okAdd;
                log_line("scene: TRACE " + hex_form_id(speaker_ref) + " '" + cmd + "' | before: " + before + " | after add: " + afterAdd);
                make_script_package_current_main(refr, speaker_ref, kLocalHoldPack, "OAIHold");
                g_holdPackRefs.insert(speaker_ref);
                g_holdPos[speaker_ref] = {refr->posX, refr->posY};
                log_line("scene: " + hex_form_id(speaker_ref) + " standing still (OAIHold replaces their package)");
            }
        }
    } else if (action == "gather") {
        // Walk over to the scene's anchor before the AI talk starts. Native StartConversation (0x0050AE10,
        // oblivion-1.2.0416) paths the caller to any loaded actor (no persistence requirement, unlike a package
        // target); the silent OAIMeet topic keeps vanilla chatter out of it.
        if (!safe_token(target, 12)) return;
        Actor* walker = OBLIVION_CAST(refr, TESObjectREFR, Actor);
        TESObjectREFR* targetRef = stage_target_main(target);
        Actor* targetActor = targetRef ? OBLIVION_CAST(targetRef, TESObjectREFR, Actor) : nullptr;
        if (!walker || walker->IsInCombat(false) || walker->horseOrRider != nullptr ||
            (walker->GetSitSleepState() >= 8 && walker->GetSitSleepState() <= 10) ||   // asleep; a seated walker stands up and comes
           
            !targetActor || targetActor->IsDisabled() || targetRef->IsDead(false) ||
            targetActor->IsInCombat(false) || targetActor->horseOrRider != nullptr ||
            (targetActor->GetSitSleepState() >= 8 && targetActor->GetSitSleepState() <= 10) ||
            !same_playable_space_main(refr, targetRef) || std::fabs(refr->posZ - targetRef->posZ) > 180.0f) {
            if (g_unrestrainedSkipLogged[speaker_ref] != "gather-skip") {
                g_unrestrainedSkipLogged[speaker_ref] = "gather-skip";
                log_line("scene: skipped gather for " + hex_form_id(speaker_ref) + " -> " + target + " (seated/combat/mounted/vertical)");
            }
            return;
        }
        PlayerCharacter* player = g_thePlayer ? *g_thePlayer : nullptr;
        const bool allowLos = !g_menuOpen.load() && !IsConsoleOpen();
        const bool interiorBlocked = player && player->parentCell && player->parentCell->IsInterior() &&
            (!player_has_room_los_main(player, walker, allowLos, true) ||
             !player_has_room_los_main(player, targetActor, allowLos, true));
        if (interiorBlocked) {
            if (g_unrestrainedSkipLogged[speaker_ref] != "gather-los-skip") {
                g_unrestrainedSkipLogged[speaker_ref] = "gather-los-skip";
                log_line("scene: skipped gather for " + hex_form_id(speaker_ref) + " -> " + target + " (separate room / blocked LOS)");
            }
            return;
        }
        end_vanilla_chat_main(refr, speaker_ref);
        // Every walker uses the OAIMeetSeated follow package. StartConversation went through the engine's chat
        // logic and a walker could head the wrong way (Tavia, 2026-12-15 17:41:21, 18 s west away from Boldon).
        {
            // Seated anchor: StartConversation would pull them off the seat, so the walker follows them at 120 units
            // with OAIMeetSeated (its target pointed at the anchor here) and the anchor stays seated.
            const UInt8 modIdx = (g_dataHandler && *g_dataHandler) ? (*g_dataHandler)->GetModIndex(kEspName) : 0xFF;
            // The procedure index lives on the TESPackage form. Two walkers on one form share it, and the
            // second never gets movement flags (21:57:37 Tavia sequence=7 moved 0 while Batul walked).
            // A scene is one anchor plus up to four walkers, so the pool is four distinct forms.
            auto fill_pool = [&](TESForm* src, UInt32* pool, int& count) {
                if (!src || count > 0) return;
                pool[count++] = src->refID;
                while (count < 4) {
                    TESForm* cloned = src->Clone(true, nullptr);
                    if (!cloned) break;
                    AddFormToDataHandler(*g_dataHandler, cloned);
                    TESPackage* clonedPack = OBLIVION_CAST(cloned, TESForm, TESPackage);
                    if (!clonedPack || !clonedPack->target) break;
                    pool[count++] = cloned->refID;
                }
            };
            if (modIdx != 0xFF && g_dataHandler && *g_dataHandler) {
                TESForm* meet = LookupFormByID((static_cast<UInt32>(modIdx) << 24) | kLocalMeetSeatedPack);
                TESForm* follow = LookupFormByID((static_cast<UInt32>(modIdx) << 24) | kLocalFollowPack);
                fill_pool(follow, g_followPackPool, g_followPackPoolCount);
                fill_pool(meet, g_meetPackPool, g_meetPackPoolCount);
            }
            // 22:24:34 Boldon was standing. Tavia got OAIMeetSeated (reach 120, movement 0, 532 units away).
            // Batul got OAIFollow (reach 180) and walked. MeetSeated is only for a seated anchor.
            const UInt8 anchorSit = targetActor->GetSitSleepState();
            const bool anchorSeated = anchorSit >= 3 && anchorSit <= 5;
            UInt32* pools[2] = { anchorSeated ? g_meetPackPool : g_followPackPool,
                                 anchorSeated ? g_followPackPool : g_meetPackPool };
            int counts[2] = { anchorSeated ? g_meetPackPoolCount : g_followPackPoolCount,
                              anchorSeated ? g_followPackPoolCount : g_meetPackPoolCount };
            TESPackage* pack = nullptr;
            for (int p = 0; p < 2 && !pack; ++p) {
                for (int i = 0; i < counts[p]; ++i) {
                    bool taken = false;
                    for (const auto& kv : g_walkPackId) if (kv.second == pools[p][i]) taken = true;
                    if (taken) continue;
                    TESForm* form = LookupFormByID(pools[p][i]);
                    pack = form ? OBLIVION_CAST(form, TESForm, TESPackage) : nullptr;
                    if (pack && pack->target) break;
                    pack = nullptr;
                }
            }
            if (!pack) {
                log_line("scene: no free walk package for " + hex_form_id(speaker_ref) + " -> " + target +
                         " (4 walkers already out)");
                return;
            }
            // Leave procedureArrayIndex as the package was saved. Forcing 0 drops the package: at 22:14:20
            // Batul's editor slot took 0C000804 and 78 ms later GetCurrentPackage was her wander 000025EF again.
            // The saved index (7, TRAVEL) is the state that actually walked at 21:57:37.
            pack->target->targetType = TESPackage::kTargetType_Refr;
            pack->target->target.refr = targetRef;
            const std::string add = "AddScriptPackage " + hex_form_id(pack->refID);
            const std::string before = package_slots_main(refr) + " " +
                walk_state_main(walker, walker->GetCurrentPackage());
            g_consoleInterface->RunScriptLine2(add.c_str(), refr, true);   // no EvaluatePackage: it drops the script package (see hold)
            log_line("scene: TRACE walker " + hex_form_id(speaker_ref) + " '" + add + "' | before: " + before +
                     " | after add: " + package_slots_main(refr));
            make_script_package_current_main(refr, speaker_ref, pack->refID, "walk", true);
            g_meetSeatedRefs.insert(speaker_ref);
            g_walkPackId[speaker_ref] = pack->refID;
            g_walkStart[speaker_ref] = {refr->posX, refr->posY, GetTickCount64(), targetRef->refID};
            log_line("scene: " + hex_form_id(speaker_ref) + " walking over to " + target + " (" + hex_form_id(pack->refID) + ")");
            return;
        }
    }
}

int player_gold(PlayerCharacter* player) {
    auto* changes = ExtraContainerChanges::GetForRef(player);
    auto* gold = LookupFormByID(0x0000000F);
    const auto* entry = changes && gold ? changes->GetByType(gold) : nullptr;
    return entry && entry->countDelta > 0 ? entry->countDelta : 0;
}

void apply_action_main(const PendingAction& act) {
    if (!g_actionsArmed || !g_consoleInterface) return;
    PlayerCharacter* player = g_thePlayer ? *g_thePlayer : nullptr;
    TESForm* spkForm = act.speaker_ref ? LookupFormByID(act.speaker_ref) : nullptr;
    TESObjectREFR* speaker = spkForm ? OBLIVION_CAST(spkForm, TESForm, TESObjectREFR) : nullptr;
    if (!player || !speaker) return;

    // RunScriptLine2's bool is leftover AL: Script::CompileAndRun (0x004FBF00, oblivion-1.2.0416,
    // decompiled/native-named/functions/004fbf00_Script_CompileAndRun.c) returns void. Logging it as
    // applied/rejected reported "rejected ModDisposition player 5" for lines that ran.
    auto exec_on = [](TESObjectREFR* target, const std::string& line) {
        g_consoleInterface->RunScriptLine2(line.c_str(), target, true);
        log_line("action: ran " + line);
    };

    if (act.action_type == "Parley") {
        Actor* actor = OBLIVION_CAST(speaker, TESObjectREFR, Actor);
        if (!actor || actor->IsDead() || !actor->IsInCombat(false) ||
            actor->GetCombatTarget() != static_cast<TESForm*>(player) ||
            actor->parentCell != player->parentCell || inspect_equipped(player, 1).weapon_out) return;
        const int amount = act.count;
        if (amount < 0 || amount > 999 || player_gold(player) < amount) {
            show_notice_main("Sentient: You do not have the offered gold.");
            return;
        }
        exec_on(speaker, "StopCombat");
        if (actor->IsInCombat(false)) return;
        if (amount > 0) {
            const int previous = player_gold(player);
            exec_on(player, "RemoveItem 0000000F " + std::to_string(amount));
            if (previous - player_gold(player) == amount)
                exec_on(speaker, "AddItem 0000000F " + std::to_string(amount));
        }
        show_notice_main("Sentient: Your opponent stopped fighting.");
    } else if (act.action_type == "StartCombat") {
        exec_on(speaker, "StartCombat player");
    } else if (act.action_type == "StopCombat") {
        exec_on(speaker, "StopCombat");
    } else if (act.action_type == "Enable") {
        exec_on(speaker, "Enable");
    } else if (act.action_type == "Disable") {
        exec_on(speaker, "Disable");
    } else if (act.action_type == "ForceFlee") {
        exec_on(speaker, "ForceFlee");
    } else if (act.action_type == "SetEssential") {
        exec_on(speaker, act.enabled ? "SetEssential 1" : "SetEssential 0");
    } else if (act.action_type == "ModDisposition" && act.delta != 0) {
        int clamped = act.delta < -50 ? -50 : (act.delta > 50 ? 50 : act.delta);
        exec_on(speaker, "ModDisposition player " + std::to_string(clamped));
    } else if (act.action_type == "ModCrimeGold" && act.count > 0) {
        int amt = act.count > 5000 ? 5000 : act.count;
        exec_on(player, "ModCrimeGold " + std::to_string(amt));
    } else if (act.action_type == "ModActorValue" && safe_token(act.actor_value, 16) && safe_token(act.amount, 16)) {
        exec_on(speaker, "ModActorValue " + act.actor_value + " " + act.amount);
    } else if ((act.action_type == "AddItem" || act.action_type == "RemoveItem") && safe_token(act.form_id, 12) && act.count > 0) {
        UInt32 itemId = parse_hex_id(act.form_id);
        TESForm* itemForm = itemId ? LookupFormByID(itemId) : nullptr;
        if (!itemForm) {
            log_line("action: rejected unknown item " + act.form_id);
            return;
        }
        // Native universal quest-item protection before removing anything from the player.
        if (act.action_type == "RemoveItem" && itemForm->IsQuestItem()) {
            log_line("action: blocked RemoveItem on quest item " + act.form_id);
            show_notice_main("Sentient Cyrodiil: quest item protected from transfer.");
            return;
        }
        std::string cmd = act.action_type + " " + hex_form_id(itemId) + " " + std::to_string(act.count);
        exec_on(player, cmd);
    } else if (act.action_type == "AddSpell" && safe_token(act.spell, 48)) {
        exec_on(player, "AddSpell " + act.spell);
    } else if (act.action_type == "SetFactionRank" && safe_token(act.faction, 48)) {
        if (act.mode == "promote") {
            exec_on(player, "ModFactionRank " + act.faction + " 1");
        } else {
            exec_on(player, "SetFactionRank " + act.faction + " 0");
        }
    } else if ((act.action_type == "AIFollow" || act.action_type == "AIStopFollow") && g_dataHandler && *g_dataHandler) {
        UInt8 modIdx = (*g_dataHandler)->GetModIndex(kEspName);
        if (modIdx != 0xFF) {
            UInt32 packId = (static_cast<UInt32>(modIdx) << 24) | kLocalFollowPack;
            std::string verb = (act.action_type == "AIFollow") ? "AddScriptPackage " : "RemoveScriptPackage ";
            exec_on(speaker, verb + hex_form_id(packId));
            // EvaluatePackage only after a remove: after an add it re-picks the NPC's own schedule and throws the
            // script package away (LowProcess::vf06 0x649340; trace 2026-12-15 18:05:51). RemoveScriptPackage
            // (0x50B6A0) re-picks by itself; the extra call is kept for the stop case only.
            if (act.action_type == "AIStopFollow") exec_on(speaker, "EvaluatePackage");
        }
    } else if (act.action_type == "CreateNote" && g_dataHandler && *g_dataHandler && !act.title.empty() && !act.text.empty()) {
        UInt8 modIdx = (*g_dataHandler)->GetModIndex(kEspName);
        if (modIdx != 0xFF) {
            TESForm* tmpl = LookupFormByID((static_cast<UInt32>(modIdx) << 24) | kLocalNoteBook);
            if (tmpl) {
                if (TESForm* cloned = tmpl->Clone(true, nullptr)) {
                    cloned->SetName(act.title.c_str());
                    AddFormToDataHandler(*g_dataHandler, cloned);
                    std::string safeBody = json_escape(act.text);
                    exec_on(player, "SetDescription \"" + safeBody + "\" " + hex_form_id(cloned->refID));
                    exec_on(player, "AddItem " + hex_form_id(cloned->refID) + " 1");
                    show_notice_main("Received note: " + act.title);
                }
            }
        }
    }
}

bool actor_is_talking_main(UInt32 actor_ref) {
    TESForm* f = actor_ref ? LookupFormByID(actor_ref) : nullptr;
    Actor* a = f ? OBLIVION_CAST(f, TESForm, Actor) : nullptr;
    if (!a || !a->process || a->process->GetProcessLevel() != 0) return false;
    HighProcess* hp = static_cast<HighProcess*>(a->process);
    return hp->unk220[0] != 0;
}

bool trigger_say_to_main(UInt32 speaker_ref, const std::string& listener, UInt32 slot, const std::string& speaker_name, const std::string& text, float duration, bool audio_ok, const std::string& out_base) {
    if (!g_consoleInterface || !g_dataHandler || !*g_dataHandler || !speaker_ref) {
        log_line("voice: SayTo skipped - console/data handler/speaker unavailable");
        return false;
    }

    TESForm* spkForm = LookupFormByID(speaker_ref);
    TESObjectREFR* speaker = spkForm ? OBLIVION_CAST(spkForm, TESForm, TESObjectREFR) : nullptr;
    if (!speaker || speaker->IsDisabled() || speaker->IsDead(false)) {
        log_line("voice: SayTo skipped - speaker " + hex_form_id(speaker_ref) + (speaker ? " is disabled or dead" : " not found"));
        return false;
    }

    PlayerCharacter* player = g_thePlayer ? *g_thePlayer : nullptr;
    const auto* playerCell = player ? player->parentCell : nullptr;
    const auto* speakerCell = speaker->parentCell;
    if (!playerCell || !speakerCell ||
        (speakerCell != playerCell && (playerCell->IsInterior() || speakerCell->IsInterior() ||
                                       speakerCell->worldSpace != playerCell->worldSpace))) {
        log_line("voice: SayTo skipped - speaker " + hex_form_id(speaker_ref) + " is outside the player's area");
        return false;
    }
    const float dx = speaker->posX - player->posX;
    const float dy = speaker->posY - player->posY;
    const float dz = speaker->posZ - player->posZ;
    if (dx * dx + dy * dy + dz * dz > 2400.0f * 2400.0f) {
        log_line("voice: SayTo skipped - speaker " + hex_form_id(speaker_ref) + " is out of earshot");
        return false;
    }

    if (!audio_ok) {
        // Oblivion only shows its subtitle box while the game itself speaks a line, so a text-only line still needs
        // SayTo. Remove this slot's old voice first: with no file the game shows the subtitle silently, as vanilla
        // does for unvoiced lines, instead of replaying an earlier line's audio (2026-11-30: text-only lines were
        // invisible once voices-still-loading skipped SayTo).
        // A clean silent installation may have no generated voice-slot directory at all.
        // Only successful deletion or a genuinely absent file/path is safe; permission and sharing failures stay closed.
        constexpr auto absentSlot = [](DWORD error) { return error == ERROR_FILE_NOT_FOUND || error == ERROR_PATH_NOT_FOUND; };
        static_assert(absentSlot(ERROR_FILE_NOT_FOUND) && absentSlot(ERROR_PATH_NOT_FOUND), "fresh silent slot must be accepted");
        static_assert(!absentSlot(ERROR_ACCESS_DENIED) && !absentSlot(ERROR_SHARING_VIOLATION) && !absentSlot(ERROR_INVALID_NAME) && !absentSlot(ERROR_SUCCESS), "unsafe deletion failures must remain blocked");
        const bool mp3Deleted = DeleteFileA((out_base + ".mp3").c_str()) != FALSE;
        const DWORD mp3Error = mp3Deleted ? ERROR_SUCCESS : GetLastError();
        const bool mp3Gone = mp3Deleted || absentSlot(mp3Error);
        DeleteFileA((out_base + ".lip").c_str());
        if (!mp3Gone) {
            log_line("voice: text-only line not spoken - could not clear the slot's old audio (err " + std::to_string(mp3Error) + ")");
            return false;
        }
    }

    UInt8 modIdx = (*g_dataHandler)->GetModIndex(kEspName);
    if (modIdx == 0xFF) {
        log_line("voice: SayTo skipped - OblivionAIChat.esp is not in the load order, so there is no OAIReply topic");
        return false;
    }

    // A quest's topics can only be spoken while the quest runs. OAIQuest is Start Game Enabled, but a save made
    // before the ESP was added may never have started it; then SayTo plays nothing and only our subtitle shows.
    if (TESForm* questForm = LookupFormByID((static_cast<UInt32>(modIdx) << 24) | kLocalQuest)) {
        TESQuest* quest = OBLIVION_CAST(questForm, TESForm, TESQuest);
        if (quest && (quest->questFlags & TESQuest::kQuestFlag_Active) == 0) {
            g_consoleInterface->RunScriptLine2("StartQuest OAIQuest", nullptr, true);
            log_line(std::string("voice: OAIQuest was not running; started it -> ") +
                     ((quest->questFlags & TESQuest::kQuestFlag_Active) ? "running now" : "STILL NOT RUNNING"));
        }
    } else {
        log_line("voice: OAIQuest form not found in OblivionAIChat.esp");
    }

    bool slotSet = false;
    if (TESForm* globForm = LookupFormByID((static_cast<UInt32>(modIdx) << 24) | kLocalSlotGlobal)) {
        if (TESGlobal* glob = OBLIVION_CAST(globForm, TESForm, TESGlobal)) {
            glob->data = static_cast<float>(slot % kSlotCount);
            slotSet = true;
        }
    }

    std::string target = (listener.empty() || listener == "player" || listener == "null") ? "player" : listener;
    if (target != "player" && !safe_token(target, 12)) target = "player";
    const bool isPlayerSpeaker = (player && speaker == static_cast<TESObjectREFR*>(player));
    // Scene participants stay staged between turns. Refresh body yaw toward
    // this exact line's listener; ambient barks are not staged and keep their
    // current vanilla behavior. Combat is checked inside the helper. Never rotate
    // or force Look on the player camera/character.
    if (!isPlayerSpeaker && g_heldRefs.find(speaker_ref) != g_heldRefs.end()) {
        if (face_actor_toward_main(speaker, target)) {
            const std::string lookCommand = "Look " + target;
            g_consoleInterface->RunScriptLine2(lookCommand.c_str(), speaker, true);
        }
    }
    std::string cmd = isPlayerSpeaker ? "Say OAIReply 1" : ("SayTo " + target + " OAIReply 1");
    g_consoleInterface->RunScriptLine2(cmd.c_str(), speaker, true);
    const bool voiceActive = audio_ok ? actor_is_talking_main(speaker_ref) : false;
    // SayTo creates HUDSubtitleMenu lazily, so write the text after the command.
    show_subtitle_main(speaker_name, text, duration);
    log_line("voice: " + hex_form_id(speaker_ref) + " ran \"" + cmd + "\" for slot " + std::to_string(slot % kSlotCount + 1) +
             (audio_ok ? (voiceActive ? " (voice active)" : " (WARNING: voice handle inactive)") : " (text only, no audio)") +
             (slotSet ? "" : " (WARNING: OAISlot global not found, the wrong INFO may play)"));
    return true;
}

// --- 500 ms Main-Thread World Snapshot + Vanilla Dialog Bridge --------------

void capture_and_send_snapshot_main() {
    if (!g_bridgeConnected) return;
    PlayerCharacter* player = g_thePlayer ? *g_thePlayer : nullptr;
    if (!player) {
        snapshot_diag("waiting_for_player");
        return;
    }
    if (!player->parentCell) {
        snapshot_diag("waiting_for_cell");
        return;
    }
    log_vanilla_subtitle_main();

    InterfaceManager* ui = InterfaceManager::GetSingleton();
    const bool menu_open = !ui || !ui->IsGameMode() || IsConsoleOpen();
    if (menu_open != g_menuOpen.exchange(menu_open)) {
        send_voice_command(menu_open ? "mic-pause" : "mic-resume");
        send_bridge_line(std::string("{\"type\":\"menu\",\"open\":") + (menu_open ? "true}" : "false}"));
    }

    // Send hello once player identity is loaded.
    if (!g_helloSent.exchange(true)) {
        std::string pRace, pVoiceRace, pSex = "male";
        if (TESNPC* pNpc = OBLIVION_CAST(player->baseForm, TESForm, TESNPC)) {
            const bool pIsFem = pNpc->actorBaseData.IsFemale();
            if (pIsFem) pSex = "female";
            if (pNpc->race.race) {
                pRace = form_full_name(pNpc->race.race, "");
                TESRace* vr = pNpc->race.race->voiceRaces[pIsFem ? 1 : 0];
                pVoiceRace = form_full_name(vr ? vr : pNpc->race.race, pRace.c_str());
                std::lock_guard<std::mutex> vlk(g_voiceFolderMutex);
                g_actorVoiceFolders[player->refID] = {pVoiceRace, pIsFem ? "F" : "M"};
            }
        }
        std::string wid, sid, cp;
        {
            std::lock_guard<std::mutex> lk(g_stateMutex);
            wid = g_worldId; sid = g_nativeSessionId; cp = g_loadedCheckpointId;
        }
        std::ostringstream hello;
        hello << "{\"type\":\"hello\",\"plugin_version\":2,\"auto_talk_turns\":6,\"mic_enabled\":" << (g_voiceChat ? "true" : "false")
              << ",\"world_id\":\"" << json_escape(wid) << "\",\"session_id\":\"" << json_escape(sid)
              << "\",\"loaded_checkpoint_id\":\"" << json_escape(cp) << "\",\"game_days\":" << std::fixed << std::setprecision(4) << safe_num(current_game_days(), 0.0) << ",\"player\":{"
              << "\"ref\":\"" << hex_form_id(player->refID) << "\","
              << "\"name\":\"" << json_escape(form_full_name(player->baseForm, "Traveler")) << "\","
              << "\"race\":\"" << json_escape(pRace) << "\","
              << "\"voice_race\":\"" << json_escape(pVoiceRace) << "\","
              << "\"sex\":\"" << pSex << "\"}}";
        send_bridge_line(hello.str());
    }

    // Bridge vanilla DialogMenu lines into memory whenever a vanilla dialogue line changes.
    if (Menu* rawDlg = GetMenuByType(kMenuType_Dialog)) {
        DialogMenu* dlg = static_cast<DialogMenu*>(rawDlg);
        if (dlg->speaker && dlg->dialogText) {
            const char* rawText = nullptr;
            if (dlg->dialogText->GetStringValue(kTileValue_string, &rawText) && rawText && rawText[0]) {
                std::string line = rawText;
                bool is_new = false;
                {
                    std::lock_guard<std::mutex> lk(g_stateMutex);
                    if (line != g_lastVanillaDialog) {
                        g_lastVanillaDialog = line;
                        is_new = true;
                    }
                }
                if (is_new) {
                    std::ostringstream vd;
                    vd << "{\"type\":\"vanilla_dialog\",\"speaker\":\"" << hex_form_id(dlg->speaker->refID)
                       << "\",\"speaker_name\":\"" << json_escape(form_full_name(dlg->speaker->baseForm, "NPC"))
                       << "\",\"text\":\"" << json_escape(line)
                       << "\",\"game_days\":" << std::fixed << std::setprecision(4) << current_game_days() << "}";
                    send_bridge_line(vd.str());
                }
            }
        }
    }

    TESObjectCELL* cell = player->parentCell;
    const bool interior = cell->IsInterior();
    std::string worldspace = (!interior && cell->worldSpace) ? hex_form_id(cell->worldSpace->refID) : "";
    std::string worldspaceName = (!interior && cell->worldSpace) ? form_full_name(cell->worldSpace, "") : "";
    const bool inTown = (!interior && cell->worldSpace) ? is_walled_city_worldspace(cell->worldSpace) : false;

    std::string lastOutWs, lastOutWsName;
    float lastOutX = 0.0f, lastOutY = 0.0f;
    bool hasLastOut = false;
    {
        std::lock_guard<std::mutex> lk(g_stateMutex);
        if (!interior && !worldspace.empty()) {
            g_lastOutdoorWorldspace = worldspace;
            g_lastOutdoorWorldspaceName = worldspaceName;
            g_lastOutdoorX = player->posX;
            g_lastOutdoorY = player->posY;
            g_hasLastOutdoor = true;
        } else if (interior && g_hasLastOutdoor) {
            lastOutWs = g_lastOutdoorWorldspace;
            lastOutWsName = g_lastOutdoorWorldspaceName;
            lastOutX = g_lastOutdoorX;
            lastOutY = g_lastOutdoorY;
            hasLastOut = true;
        }
    }

    bool pSneaking = false;
    if (player->process && player->process->GetProcessLevel() == 0) {
        HighProcess* php = static_cast<HighProcess*>(player->process);
        pSneaking = php->IsMovementFlagSet(HighProcess::kMovement_Sneak);
    }
    const float pInvis = player->GetAV_F(kActorVal_Invisibility);
    const float pCham = player->GetAV_F(kActorVal_Chameleon);
    const int pBounty = player->GetActorValue(kActorVal_Bounty);
    const int pFame = player->GetActorValue(kActorVal_Fame);
    const int pInfamy = player->GetActorValue(kActorVal_Infamy);
    const float pCurHp = player->GetAV_F(kActorVal_Health);
    const float pBaseHp = player->GetCalculatedBaseAV(kActorVal_Health);
    const float pHpPct = (pBaseHp > 0.0f) ? (100.0f * pCurHp / pBaseHp) : 100.0f;
    const float pCurMp = player->GetAV_F(kActorVal_Magicka);
    const float pBaseMp = player->GetCalculatedBaseAV(kActorVal_Magicka);
    const float pCurFp = player->GetAV_F(kActorVal_Fatigue);
    const float pBaseFp = player->GetCalculatedBaseAV(kActorVal_Fatigue);
    int pLevel = 1;
    std::string pClass = "Adventurer";
    std::string pName = form_full_name(player->baseForm, "Traveler");
    std::string pRace, pVoiceRace;
    std::string pSex = "male";
    if (TESNPC* pNpc = OBLIVION_CAST(player->baseForm, TESForm, TESNPC)) {
        if (pNpc->actorBaseData.level > 0) pLevel = static_cast<int>(pNpc->actorBaseData.level);
        const bool pIsFem = pNpc->actorBaseData.IsFemale();
        pSex = pIsFem ? "female" : "male";
        if (pNpc->race.race) {
            pRace = form_full_name(pNpc->race.race, "");
            TESRace* vr = pNpc->race.race->voiceRaces[pIsFem ? 1 : 0];
            pVoiceRace = form_full_name(vr ? vr : pNpc->race.race, pRace.c_str());
            std::lock_guard<std::mutex> vlk(g_voiceFolderMutex);
            g_actorVoiceFolders[player->refID] = {pVoiceRace, pIsFem ? "F" : "M"};
        }
    }
    if (TESClass* pCls = player->GetPlayerClass()) {
        pClass = form_full_name(pCls, "Adventurer");
    }
    int pGold = 0;
    try {
        pGold = player_gold(player);
    } catch (...) {}

    const EquippedSummary pEquip = inspect_equipped(player, 12);
    const auto pArmorRating = player_armor_rating(player);
    std::string pFacFlat, pFacDetailed;
    build_actor_factions_json(player->baseForm, 10, pFacFlat, pFacDetailed);

    UInt32 crosshairRef = 0;
    if (g_HUDInfoMenu && *g_HUDInfoMenu && (*g_HUDInfoMenu)->crosshairRef) {
        crosshairRef = (*g_HUDInfoMenu)->crosshairRef->refID;
    }

    std::string wid, sid, cp;
    {
        std::lock_guard<std::mutex> lk(g_stateMutex);
        wid = g_worldId; sid = g_nativeSessionId; cp = g_loadedCheckpointId;
    }

    std::ostringstream snap;
    snap << std::fixed << std::setprecision(2);
    snap << "{\"type\":\"world\",\"world_id\":\"" << json_escape(wid)
         << "\",\"session_id\":\"" << json_escape(sid) << "\",\"loaded_checkpoint_id\":\"" << json_escape(cp)
         << "\",\"game_days\":" << std::setprecision(4) << safe_num(current_game_days(), 0.0)
         << ",\"game_hour\":" << std::setprecision(2) << safe_num(current_game_hour(), 12.0)
         << ",\"game_day\":" << current_game_day()
         << ",\"game_month\":" << current_game_month()
         << ",\"game_year\":" << current_game_year()
         << ",\"weather\":\"" << json_escape(current_weather_name()) << "\""
         << ",\"cell\":{\"id\":\"" << hex_form_id(cell->refID)
         << "\",\"name\":\"" << json_escape(form_full_name(cell, interior ? "Interior" : "Cyrodiil"))
         << "\",\"interior\":" << (interior ? "true" : "false")
         << ",\"in_town\":" << (inTown ? "true" : "false")
         << ",\"worldspace\":\"" << json_escape(worldspace)
         << "\",\"worldspace_name\":\"" << json_escape(worldspaceName) << "\""
         << ",\"last_outdoor_worldspace\":\"" << json_escape(lastOutWs)
         << "\",\"last_outdoor_worldspace_name\":\"" << json_escape(lastOutWsName)
         << "\",\"last_outdoor_pos\":[" << safe_num(lastOutX) << "," << safe_num(lastOutY) << "]}"
         << ",\"world_state\":" << world_state_json()
         << ",\"player\":{\"ref\":\"" << hex_form_id(player->refID)
         << "\",\"name\":\"" << json_escape(pName)
         << "\",\"race\":\"" << json_escape(pRace)
         << "\",\"voice_race\":\"" << json_escape(pVoiceRace)
         << "\",\"sex\":\"" << json_escape(pSex)
         << "\",\"level\":" << pLevel
         << ",\"class\":\"" << json_escape(pClass) << "\""
         << ",\"pos\":[" << safe_num(player->posX) << "," << safe_num(player->posY) << "," << safe_num(player->posZ) << "]"
         << ",\"heading\":" << safe_num(player->rotZ * kRadToDeg)
         << ",\"sneaking\":" << (pSneaking ? "true" : "false")
         << ",\"invisibility\":" << safe_num(pInvis)
         << ",\"chameleon\":" << safe_num(pCham)
         << ",\"bounty\":" << pBounty
         << ",\"fame\":" << pFame
         << ",\"infamy\":" << pInfamy
         << ",\"gold\":" << pGold
         << ",\"crosshair\":\"" << (crosshairRef ? hex_form_id(crosshairRef) : "") << "\""
         << ",\"menu_open\":" << (menu_open ? "true" : "false")
         << ",\"in_combat\":" << (player->IsInCombat(false) ? "true" : "false")
         << ",\"weapon_out\":" << (pEquip.weapon_out ? "true" : "false")
         << ",\"fists_out\":" << (pEquip.fists_out ? "true" : "false")
         << ",\"equipped_weapon\":\"" << json_escape(pEquip.equipped_weapon) << "\""
         << ",\"armor_rating\":" << (pArmorRating ? std::to_string(*pArmorRating) : "null")
         << ",\"armor_rating_source\":\"engine\""
         << ",\"clothing_value\":" << pEquip.clothing_value
         << ",\"health\":" << safe_num(pCurHp, 100.0)
         << ",\"base_health\":" << safe_num(pBaseHp, 100.0)
         << ",\"health_pct\":" << safe_num(pHpPct, 100.0)
         << ",\"magicka\":" << safe_num(pCurMp, 100.0)
         << ",\"base_magicka\":" << safe_num(pBaseMp, 100.0)
         << ",\"fatigue\":" << safe_num(pCurFp, 100.0)
         << ",\"base_fatigue\":" << safe_num(pBaseFp, 100.0)
         << ",\"equipment\":" << pEquip.flat_json
         << ",\"equipment_detailed\":" << pEquip.detailed_json
         << ",\"inventory\":" << player_inventory_json(player, 250)
         << ",\"factions\":" << pFacFlat
         << ",\"factions_detailed\":" << pFacDetailed
         << ",\"attributes\":" << actor_attributes_json(player)
         << ",\"skills\":" << actor_skills_json(player)
         << ",\"spells\":" << player_spells_json(player)
         << ",\"stats\":" << player_stats_json(player)
         << ",\"active_quests\":" << active_quests_json(player, 8) << "}"
         << ",\"actors\":[";

    auto* pm = reinterpret_cast<ActorProcessManager*>(0x00B3BD00);
    bool firstActor = true;
    int actorCount = 0;
    if (pm) {
        for (tList<Actor>::Iterator it = pm->highActors.Begin(); !it.End() && actorCount < 40; ++it) {
            Actor* act = it.Get();
            if (!act || act == player || !act->baseForm || act->IsDisabled()) continue;

            const bool isCreature = (act->baseForm->typeID == kFormType_Creature);
            std::string raceName, voiceRace, className, specializationName, pluginName, sex = "male";
            bool isGuard = false;
            bool isEssential = false;
            int disp = 50;
            int aLevel = 1;
            std::ostringstream majorSkillsJson;
            majorSkillsJson << "[";
            if (g_dataHandler && *g_dataHandler) {
                const char* modNm = (*g_dataHandler)->GetNthModName(act->baseForm->refID >> 24);
                if (modNm && modNm[0]) pluginName = modNm;
            }

            if (!isCreature && act->baseForm->typeID == kFormType_NPC) {
                TESNPC* npc = static_cast<TESNPC*>(act->baseForm);
                isEssential = npc->actorBaseData.IsEssential();
                aLevel = actor_effective_level(act, pLevel);
                const bool isFem = npc->actorBaseData.IsFemale();
                sex = isFem ? "female" : "male";
                if (npc->race.race) {
                    raceName = form_full_name(npc->race.race, "Imperial");
                    TESRace* vr = npc->race.race->voiceRaces[isFem ? 1 : 0];
                    voiceRace = form_full_name(vr ? vr : npc->race.race, raceName.c_str());
                    std::lock_guard<std::mutex> vlk(g_voiceFolderMutex);
                    g_actorVoiceFolders[act->refID] = {voiceRace, isFem ? "F" : "M"};
                }
                if (npc->npcClass) {
                    className = form_full_name(npc->npcClass, "");
                    isGuard = (npc->npcClass->classFlags & TESClass::kFlag_Guard) != 0;
                    if (npc->npcClass->specialization == TESClass::eSpec_Combat) specializationName = "combat";
                    else if (npc->npcClass->specialization == TESClass::eSpec_Magic) specializationName = "magic";
                    else if (npc->npcClass->specialization == TESClass::eSpec_Stealth) specializationName = "stealth";
                    bool firstMajor = true;
                    for (size_t mi = 0; mi < 7; ++mi) {
                        const char* sName = GetActorValueString(npc->npcClass->majorSkills[mi]);
                        if (sName && sName[0]) {
                            if (!firstMajor) majorSkillsJson << ",";
                            firstMajor = false;
                            majorSkillsJson << "\"" << json_escape(sName) << "\"";
                        }
                    }
                }
                disp = 50 + (act->dispositionModifier ? act->dispositionModifier->modifier : 0);
                if (disp < 0) disp = 0;
                if (disp > 100) disp = 100;
            }
            majorSkillsJson << "]";

            const UInt8 sitSleep = act->GetSitSleepState();
            const bool sitting = (sitSleep >= 3 && sitSleep <= 5);
            const bool sleeping = (sitSleep >= 8 && sitSleep <= 10);
            const bool inCombat = act->IsInCombat(false);
            if (inCombat && (g_heldRefs.count(act->refID) || g_meetSeatedRefs.count(act->refID))) {
                // Combat may begin after staging. Free the actor on this main-thread
                // snapshot before the scene's next line can keep it restrained.
                apply_stage_main(act->refID, "release", "");
            }
            const bool targetIsPlayer = inCombat && (act->GetCombatTarget() == static_cast<TESForm*>(player));
            TESPackage* pkg = act->GetCurrentPackage();
            const int pkgType = pkg ? static_cast<int>(pkg->type) : -1;
            if (g_holdPackRefs.count(act->refID)) {
                // SELF-CHECK: a held actor must run OAIHold and stay where it was put. Any break is logged with the
                // package that took over, so the cause is in the log before the player notices.
                const UInt8 modIdx = (g_dataHandler && *g_dataHandler) ? (*g_dataHandler)->GetModIndex(kEspName) : 0xFF;
                const UInt32 holdId = modIdx != 0xFF ? ((static_cast<UInt32>(modIdx) << 24) | kLocalHoldPack) : 0;
                std::string problem;
                if (!pkg || pkg->refID != holdId) {
                    problem = "running package " + (pkg ? hex_form_id(pkg->refID) : std::string("none")) +
                              " type " + std::to_string(pkgType) + " instead of OAIHold";
                }
                auto hp = g_holdPos.find(act->refID);
                if (hp != g_holdPos.end()) {
                    const float dx = act->posX - hp->second.first, dy = act->posY - hp->second.second;
                    const float moved = std::sqrt(dx * dx + dy * dy);
                    if (moved > 120.0f) {
                        problem += (problem.empty() ? "" : "; ") + std::string("moved ") + std::to_string(static_cast<int>(moved)) +
                                   " units while held (package type " + std::to_string(pkgType) + ")";
                    }
                }
                std::string& last = g_selfCheckLast[act->refID];
                const std::string key = problem.empty() ? "" : problem.substr(0, problem.find(" units") == std::string::npos ? problem.size() : 12);
                if (!problem.empty() && last != key) {
                    log_line("SELF-CHECK FAILED: " + hex_form_id(act->refID) + " " + problem);
                }
                last = key;
            } else if (g_meetSeatedRefs.count(act->refID)) {
                const auto packIt = g_walkPackId.find(act->refID);
                const UInt32 meetId = packIt != g_walkPackId.end() ? packIt->second : 0;
                std::string& last = g_selfCheckLast[act->refID];
                std::string key = (!pkg || pkg->refID != meetId) ? ("walk:" + std::to_string(pkgType)) : "";
                auto ws = g_walkStart.find(act->refID);
                if (key.empty() && ws != g_walkStart.end()) {
                    // SELF-CHECK: a walker running OAIMeetSeated must be moving. 2026-12-15 18:12:40 Tavia had the
                    // package and stood still 16 s while Batul, sent at the same moment, walked over.
                    const ULONGLONG ageMs = GetTickCount64() - ws->second.ms;
                    const float dx = act->posX - ws->second.x, dy = act->posY - ws->second.y;
                    const float moved = std::sqrt(dx * dx + dy * dy);
                    const std::string state = walk_state_main(act, pkg);
                    if (state != ws->second.lastState) {
                        ws->second.lastState = state;
                        log_line("scene: walker " + hex_form_id(act->refID) + " expected=" +
                                 hex_form_id(ws->second.target) + " moved=" + std::to_string(static_cast<int>(moved)) +
                                 " " + state);
                    }
                    if (ageMs >= 4000 && moved < 50.0f) {
                        TESForm* tf = LookupFormByID(ws->second.target);
                        TESObjectREFR* tr = tf ? OBLIVION_CAST(tf, TESForm, TESObjectREFR) : nullptr;
                        const float tdx = tr ? act->posX - tr->posX : 0.0f, tdy = tr ? act->posY - tr->posY : 0.0f;
                        key = "still";
                        if (g_selfCheckLast[act->refID] != key) {
                            log_line("SELF-CHECK FAILED: walker " + hex_form_id(act->refID) + " has OAIMeetSeated but moved " +
                                     std::to_string(static_cast<int>(moved)) + " units in " + std::to_string(ageMs / 1000) +
                                     " s; " + std::to_string(static_cast<int>(std::sqrt(tdx * tdx + tdy * tdy))) +
                                     " units from target | " + package_slots_main(act));
                        }
                    }
                }
                if (key.rfind("walk:", 0) == 0 && last != key) {
                    log_line("SELF-CHECK FAILED: walker " + hex_form_id(act->refID) + " running package " +
                             (pkg ? hex_form_id(pkg->refID) : std::string("none")) + " type " + std::to_string(pkgType) +
                             " instead of OAIMeetSeated");
                }
                last = key;
            }
            const bool follower = (pkgType == TESPackage::kPackageType_Follow || pkgType == TESPackage::kPackageType_Escort);

            int pDetState = 0;
            bool pDetLos = false;
            bool talking = false;
            bool reading = false;
            std::string usedItemName;
            std::ostringstream seesJson;
            bool firstSee = true;

            // Read ONLY cached HighProcess::DetectionList and LowProcess::usedItem (never calls GetDetected).
            if (act->process && act->process->GetProcessLevel() <= 3) {
                LowProcess* lp = static_cast<LowProcess*>(act->process);
                if (lp->usedItem) {
                    usedItemName = form_full_name(lp->usedItem, "");
                    reading = (lp->usedItem->typeID == kFormType_Book);
                }
                if (act->process->GetProcessLevel() == 0) {
                    HighProcess* hp = static_cast<HighProcess*>(act->process);
                    talking = (hp->actionActive[HighProcess::kActionType_Dialog] != 0);
                    for (HighProcess::DetectionList* node = hp->detectionList; node; node = node->next) {
                        HighProcess::DetectionList::Data* d = node->data;
                        if (!d || !d->actor) continue;
                        if (d->actor == player) {
                            pDetState = d->detectionState;
                            pDetLos = (d->hasLOS != 0);
                        } else if (d->detectionState >= 2) {
                            if (!firstSee) seesJson << ",";
                            firstSee = false;
                            seesJson << "{\"ref\":\"" << hex_form_id(d->actor->refID)
                                     << "\",\"state\":" << static_cast<int>(d->detectionState)
                                     << ",\"los\":" << (d->hasLOS ? "true" : "false") << "}";
                        }
                    }
                }
            }

            const float baseHp = act->GetCalculatedBaseAV(kActorVal_Health);
            const float hpPct = (baseHp > 0.0f) ? (100.0f * act->GetAV_F(kActorVal_Health) / baseHp) : 100.0f;
            const bool allowLosEval = !menu_open && !IsConsoleOpen();
            const bool roomLos = player_has_room_los_main(player, act, allowLosEval, pDetLos);
            const EquippedSummary aEquip = inspect_equipped(act, 8);
            std::string aFacFlat, aFacDetailed;
            build_actor_factions_json(act->baseForm, 0, aFacFlat, aFacDetailed);

            if (!firstActor) snap << ",";
            firstActor = false;
            ++actorCount;

            snap << "{\"ref\":\"" << hex_form_id(act->refID)
                 << "\",\"base\":\"" << hex_form_id(act->baseForm->refID)
                 << "\",\"plugin\":\"" << json_escape(pluginName)
                 << "\",\"name\":\"" << json_escape(form_full_name(act->baseForm, "Local"))
                 << "\",\"race\":\"" << json_escape(raceName)
                 << "\",\"voice_race\":\"" << json_escape(voiceRace)
                 << "\",\"sex\":\"" << sex
                 << "\",\"class\":\"" << json_escape(className)
                 << "\",\"specialization\":\"" << json_escape(specializationName)
                 << "\",\"level\":" << aLevel
                 << ",\"pos\":[" << safe_num(act->posX) << "," << safe_num(act->posY) << "," << safe_num(act->posZ) << "]"
                 << ",\"heading\":" << safe_num(act->rotZ * kRadToDeg)
                 << ",\"cell\":\"" << (act->parentCell ? hex_form_id(act->parentCell->refID) : "") << "\""
                 // IsDead(void) is only "DeadState == 1" (xOBSE GameObjects.h:677), so corpses loaded from a save read as
                 // alive and could still be picked to talk. Use the general check (as lines 848/956 do) plus health <= 0.
                 << ",\"dead\":" << ((static_cast<TESObjectREFR*>(act)->IsDead(false) || act->GetAV_F(kActorVal_Health) <= 0.0f) ? "true" : "false")
                 << ",\"in_combat\":" << (inCombat ? "true" : "false")
                 << ",\"combat_target_is_player\":" << (targetIsPlayer ? "true" : "false")
                 << ",\"sleeping\":" << (sleeping ? "true" : "false")
                 << ",\"sitting\":" << (sitting ? "true" : "false")
                 << ",\"talking\":" << (talking ? "true" : "false")
                 << ",\"reading\":" << (reading ? "true" : "false")
                 << ",\"used_item\":\"" << json_escape(usedItemName) << "\""
                 << ",\"package\":" << pkgType
                 << ",\"disposition\":" << disp
                 << ",\"guard\":" << (isGuard ? "true" : "false")
                 << ",\"essential\":" << (isEssential ? "true" : "false")
                 << ",\"follower\":" << (follower ? "true" : "false")
                 << ",\"creature\":" << (isCreature ? "true" : "false")
                 << ",\"weapon_out\":" << (aEquip.weapon_out ? "true" : "false")
                 << ",\"fists_out\":" << (aEquip.fists_out ? "true" : "false")
                 << ",\"equipped_weapon\":\"" << json_escape(aEquip.equipped_weapon) << "\""
                 << ",\"health_pct\":" << safe_num(hpPct, 100.0)
                 << ",\"equipment\":" << aEquip.flat_json
                 << ",\"equipment_detailed\":" << aEquip.detailed_json
                 << ",\"house_goods\":" << [&]() { std::string g = house_goods_json(act); return g.empty() ? std::string("null") : g; }()
                 << ",\"factions\":" << aFacFlat
                 << ",\"factions_detailed\":" << aFacDetailed
                 << ",\"major_skills\":" << majorSkillsJson.str()
                 << ",\"skills\":" << actor_skills_json(act)
                 << ",\"room_los\":" << (roomLos ? "true" : "false")
                 << ",\"player_detection\":{\"state\":" << pDetState << ",\"los\":" << (pDetLos ? "true" : "false") << "}"
                 << ",\"sees\":[" << seesJson.str() << "]}";
        }
    }
    snap << "]}";
    if (send_bridge_line(snap.str())) {
        snapshot_diag("world_sent cell=" + hex_form_id(cell->refID) + " actors=" + std::to_string(actorCount) +
                      " menu=" + (menu_open ? "open" : "closed"));
    } else {
        snapshot_diag("send_failed");
    }
}

void send_talk_hotkey_main() {
    capture_and_send_snapshot_main();
    UInt32 crosshairRef = 0;
    if (g_HUDInfoMenu && *g_HUDInfoMenu && (*g_HUDInfoMenu)->crosshairRef) {
        crosshairRef = (*g_HUDInfoMenu)->crosshairRef->refID;
    }
    std::ostringstream out;
    out << "{\"type\":\"hotkey\",\"key\":\"talk\",\"target\":\"" << (crosshairRef ? hex_form_id(crosshairRef) : "") << "\"}";
    send_bridge_line(out.str());
}

// --- Playback Worker (Voice Service JSON -> OblivionAIChat.esp SayTo) -------

void reset_voice_queue() {
    {
        std::lock_guard<std::mutex> lock(g_sayMutex);
        ++g_voiceEpoch;
        g_sayQueue.clear();
        g_readyVoice.clear();
    }
    g_sayCv.notify_all();
}

void tick_voice_main() {
    static std::optional<PreparedVoice> playing;
    static ULONGLONG previousTick = 0;
    static ULONGLONG elapsed = 0;
    static bool refreshSubtitle = false;

    InterfaceManager* ui = InterfaceManager::GetSingleton();
    const bool gameMode = ui && ui->IsGameMode() && !IsConsoleOpen();
    const ULONGLONG now = GetTickCount64();
    const ULONGLONG frameTime = now - previousTick;
    previousTick = now;
    if (playing && playing->epoch != g_voiceEpoch.load()) {
        playing.reset();
        clear_subtitle_main();
    }
    if (!gameMode || !g_running) return;

    if (playing) {
        // A stalled game loop can also pause native speech without reporting a menu.
        elapsed += std::min<ULONGLONG>(frameTime, 250);
        const auto duration = static_cast<ULONGLONG>(playing->seconds * 1000.0f);
        // The native subtitle can arrive a frame or two after SayTo.
        if (refreshSubtitle && elapsed >= 120 && elapsed < duration) {
            show_subtitle_main(playing->line.speaker_name, playing->line.text, playing->seconds);
            refreshSubtitle = false;
        }
        const bool stillTalking = playing->audio_ok && elapsed < duration + 2000 &&
                                  actor_is_talking_main(playing->line.speaker_ref);
        if (elapsed < duration + 450 || stillTalking) {
            return;
        }
        const auto& finished = playing->line;
        std::ostringstream done;
        done << "{\"type\":\"playback_finished\",\"line_id\":" << finished.line_id
             << ",\"scene\":" << finished.scene << ",\"gen\":" << finished.gen << "}";
        send_bridge_line(done.str());
        playing.reset();
        clear_subtitle_main();
    }

    std::optional<PreparedVoice> next;
    {
        std::lock_guard<std::mutex> lock(g_sayMutex);
        if (g_readyVoice.empty()) return;
        next = std::move(g_readyVoice.front());
        g_readyVoice.pop_front();
    }
    // Free one buffer slot as soon as playback takes ownership.
    g_sayCv.notify_one();
    if (next->epoch != g_voiceEpoch.load()) return;
    SayLine& line = next->line;
    line.speaker_name = display_name_for_ref(line.speaker_ref, line.speaker_name);
    const bool started = trigger_say_to_main(line.speaker_ref, line.listener, next->slot,
                                             line.speaker_name, line.text, next->seconds,
                                             next->audio_ok, next->out_base);
    std::ostringstream ack;
    ack << "{\"type\":\"said\",\"line_id\":" << line.line_id << ",\"scene\":" << line.scene
        << ",\"gen\":" << line.gen << ",\"started\":" << (started ? "true" : "false")
        << ",\"reports_finish\":true,\"seconds\":" << next->seconds << "}";
    send_bridge_line(ack.str());
    if (started) {
        playing = std::move(next);
        previousTick = GetTickCount64();
        elapsed = 0;
        refreshSubtitle = true;
    }
}

void playback_worker() {
    while (g_running) {
        SayLine line;
        UInt32 epoch;
        {
            std::unique_lock<std::mutex> lock(g_sayMutex);
            g_sayCv.wait(lock, [] { return !g_running || (g_readyVoice.size() < kVoiceLookahead && !g_sayQueue.empty()); });
            if (!g_running) break;
            line = std::move(g_sayQueue.front());
            g_sayQueue.pop_front();
            epoch = g_voiceEpoch.load();
        }

        const UInt32 slot = g_slotCursor.fetch_add(1) % kSlotCount;
        std::string sexFolder;
        std::string raceFolder = voice_folder_for_profile(line.voice_profile, sexFolder);
        {
            std::lock_guard<std::mutex> vlk(g_voiceFolderMutex);
            auto it = g_actorVoiceFolders.find(line.speaker_ref);
            if (it != g_actorVoiceFolders.end() && !it->second.first.empty()) {
                raceFolder = it->second.first;
                sexFolder = it->second.second;
            }
        }

        // Proven from decompiled Oblivion.exe FUN_0052e320: voice filenames mask INFO FormID with & 0x00FFFFFF (no mod index byte).
        const UInt32 localInfoFid = (kLocalInfoBase + slot) & 0x00FFFFFF;
        std::string outBase = g_gameRoot + "Data\\Sound\\Voice\\" + kEspName + "\\" + raceFolder + "\\" + sexFolder +
                              "\\OAIQuest_OAIReply_" + hex_form_id(localInfoFid) + "_1";

        bool audioOk = false;
        float seconds = std::max(1.8f, std::min(12.0f, static_cast<float>(line.text.size()) * 0.065f));

        std::string voiceNote = "voice off";
        if (!g_enableVoice || !g_ttsIn || !g_ttsOut) {
            voiceNote = "NO VOICE: voice service not running";
        } else if (line.voice_profile.empty()) {
            voiceNote = "NO VOICE: bridge sent no voice profile";
        } else {
            const ULONGLONG ttsStart = GetTickCount64();
            std::lock_guard<std::mutex> lk(g_ttsMutex);
            std::string cmd = "say\t" + line.voice_profile + "\t" + outBase + "\t" + line.text + "\n";
            DWORD written = 0;
            if (WriteFile(g_ttsIn, cmd.data(), static_cast<DWORD>(cmd.size()), &written, nullptr)) {
                std::string reply;
                char ch = 0;
                DWORD rd = 0;
                while (ReadFile(g_ttsOut, &ch, 1, &rd, nullptr) && rd == 1) {
                    if (ch == '\n') break;
                    reply.push_back(ch);
                    if (reply.size() > 8192) break;
                }
                const std::string took = std::to_string((GetTickCount64() - ttsStart) / 100 / 10.0).substr(0, 4) + "s";
                if (json_token(reply, "ok") == "true") {
                    audioOk = true;
                    float parsedSec = static_cast<float>(atof(json_token(reply, "seconds").c_str()));
                    if (parsedSec > 0.2f) seconds = parsedSec;
                    voiceNote = "made in " + took + "; " + voice_file_check(outBase + ".mp3");
                } else {
                    voiceNote = "NO VOICE after " + took + ": " + (reply.empty() ? std::string("voice service gave no reply") : reply.substr(0, 200));
                }
            } else {
                voiceNote = "NO VOICE: could not write to the voice service (err " + std::to_string(GetLastError()) + ")";
            }
        }
        log_line("voice: line " + std::to_string(line.line_id) + " slot " + std::to_string(slot + 1) + " " +
                 line.voice_profile + " " + raceFolder + "\\" + sexFolder + " | " + voiceNote);

        std::lock_guard<std::mutex> lock(g_sayMutex);
        if (g_running && epoch == g_voiceEpoch.load()) {
            g_readyVoice.push_back(PreparedVoice{std::move(line), epoch, slot, seconds, audioOk, std::move(outBase)});
        }
    }
}

// --- Persistent NDJSON Bridge Link ------------------------------------------

void handle_bridge_message(const std::string& line) {
    const std::string type = json_string(line, "type");
    if (type == "say") {
        SayLine item;
        item.line_id = atoi(json_token(line, "line_id").c_str());
        item.scene = atoi(json_token(line, "scene").c_str());
        item.gen = atoi(json_token(line, "gen").c_str());
        item.speaker_ref = parse_hex_id(json_string(line, "speaker"));
        item.speaker_name = json_string(line, "speaker_name");
        item.listener = json_token(line, "listener");
        item.text = json_string(line, "text");
        item.voice_profile = json_string(line, "voice_profile");
        if (!item.text.empty()) {
            {
                std::lock_guard<std::mutex> lk(g_sayMutex);
                g_sayQueue.push_back(std::move(item));
            }
            g_sayCv.notify_one();
        }
    } else if (type == "cancel") {
        const int sc = atoi(json_token(line, "scene").c_str());
        const int gn = atoi(json_token(line, "gen").c_str());
        const std::string why = json_string(line, "reason");
        log_line("voice: bridge cancelled scene " + std::to_string(sc) + " gen " + std::to_string(gn) +
                 (why.empty() ? std::string(" (new player turn)") : " (" + why + ")"));
        reset_voice_queue();
    } else if (type == "notice") {
        const std::string msg = json_string(line, "text");
        if (!msg.empty()) {
            enqueue_main([msg]() { show_notice_main("Sentient Cyrodiil: " + msg); });
        }
    } else if (type == "hud") {
        // O (Speak to NPCs): "<player> is thinking..." and then the player's own line, shown as said in game.
        const std::string msg = json_string(line, "text");
        if (!msg.empty()) {
            enqueue_main([msg]() { show_notice_main(msg, 6.0f); });
        }
    } else if (type == "stage") {
        const UInt32 spk = parse_hex_id(json_string(line, "speaker"));
        const std::string act = json_string(line, "action");
        const std::string tgt = json_string(line, "target");
        if (act == "release") enqueue_main_critical([spk, act, tgt]() { apply_stage_main(spk, act, tgt); });
        else enqueue_main([spk, act, tgt]() { apply_stage_main(spk, act, tgt); });
    } else if (type == "chatter_suppress") {
        const bool sup = (json_token(line, "suppressed") == "true");
        if (!sup) enqueue_main_critical([sup]() { set_chatter_suppressed_main(sup); });
        else enqueue_main([sup]() { set_chatter_suppressed_main(sup); });
    } else if (type == "mic_set") {
        const bool on = (json_token(line, "enabled") == "true" || json_token(line, "enabled") == "1");
        if (on != g_voiceChat.exchange(on)) {
            send_voice_command(on ? "listen-on" : "listen-off");
            send_bridge_line(std::string("{\"type\":\"mic_state\",\"enabled\":") + (on ? "true}" : "false}"));
        }
    } else if (type == "action") {
        PendingAction act;
        act.speaker_ref = parse_hex_id(json_string(line, "speaker"));
        act.action_type = json_string(line, "action_type");
        act.form_id = json_string(line, "form_id");
        act.spell = json_string(line, "spell");
        act.faction = json_string(line, "faction");
        act.mode = json_string(line, "mode");
        act.title = json_string(line, "title");
        act.text = json_string(line, "text");
        act.actor_value = json_token(line, "actor_value");
        act.amount = json_token(line, "amount");
        act.delta = atoi(json_token(line, "delta").c_str());
        act.count = atoi(json_token(line, "count").c_str());
        if (act.count <= 0) act.count = atoi(json_token(line, "amount").c_str());
        act.enabled = (json_token(line, "enabled") == "true" || json_token(line, "enabled") == "1");
        enqueue_main([act]() { apply_action_main(act); });
    } else if (type == "display_name") {
        const UInt32 ref = parse_hex_id(json_string(line, "ref"));
        const std::string name = json_string(line, "name");
        if (ref) {
            bool changed = false;
            {
                std::lock_guard<std::mutex> lk(g_displayNameMutex);
                if (name.empty()) {
                    changed = (g_refDisplayNames.erase(ref) > 0);
                } else {
                    auto it = g_refDisplayNames.find(ref);
                    if (it == g_refDisplayNames.end() || it->second != name) {
                        g_refDisplayNames[ref] = name;
                        changed = true;
                    }
                }
            }
            if (changed) {
                enqueue_main([]() { apply_crosshair_name_main(); });
            }
        }
    }
}

void start_bridge();

void bridge_client_worker() {
    int reconnect_failures = 0;
    while (g_running) {
        SOCKET sock = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
        if (sock == INVALID_SOCKET) {
            if (++reconnect_failures >= 10 && g_autoStartBridge) {
                log_line("bridge: reconnect socket creation failed repeatedly; restarting bridge process");
                start_bridge();
                reconnect_failures = 0;
            }
            Sleep(1000);
            continue;
        }
        sockaddr_in addr{};
        addr.sin_family = AF_INET;
        addr.sin_port = htons(g_bridgePort);
        inet_pton(AF_INET, g_bridgeHost.c_str(), &addr.sin_addr);
        if (connect(sock, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) != 0) {
            closesocket(sock);
            if (++reconnect_failures >= 10 && g_autoStartBridge) {
                log_line("bridge: reconnect failed 10 times; restarting bridge process");
                start_bridge();
                reconnect_failures = 0;
            }
            Sleep(1000);
            continue;
        }
        reconnect_failures = 0;
        {
            std::lock_guard<std::mutex> lk(g_sockMutex);
            g_bridgeSocket = sock;
        }
        g_bridgeConnected = true;
        g_helloSent = false;
        log_line("bridge: connected persistent NDJSON link");
        // A reconnect starts a fresh bridge scene state. Release any stale
        // native staging before accepting its first new scene command.
        enqueue_main_critical([]() {
            release_all_staged_main("bridge reconnect");
            set_chatter_suppressed_main(false);
        });

        std::string pending;
        char buf[8192] = {};
        while (g_running) {
            int n = recv(sock, buf, sizeof(buf), 0);
            if (n <= 0) {
                log_line("bridge: recv ended n=" + std::to_string(n) + " wsa=" + std::to_string(WSAGetLastError()));
                // Never leave vanilla chatter silenced when the bridge that asked for it is gone.
                enqueue_main_critical([]() {
                    release_all_staged_main("bridge disconnect");
                    set_chatter_suppressed_main(false);
                });
                break;
            }
            pending.append(buf, n);
            size_t nl = 0;
            while ((nl = pending.find('\n')) != std::string::npos) {
                std::string msg = pending.substr(0, nl);
                pending.erase(0, nl + 1);
                if (!msg.empty()) handle_bridge_message(msg);
            }
        }
        {
            std::lock_guard<std::mutex> lk(g_sockMutex);
            if (g_bridgeSocket == sock) g_bridgeSocket = INVALID_SOCKET;
        }
        closesocket(sock);
        g_bridgeConnected = false;
        reset_voice_queue();
        g_helloSent = false;
        clear_display_names();
        Sleep(1000);
    }
}

void snapshot_timer_worker() {
    while (g_running) {
        if (g_bridgeConnected && g_tasksRegistered.load()) {
            // Captures read live state at execution time. Queuing every missed capture
            // during a pause used to rescan the same world dozens of times in one frame.
            std::lock_guard<std::mutex> lk(g_mainTaskMutex);
            if (!g_snapshotPending && g_mainTasks.size() < 256) {
                g_mainTasks.emplace_back([] {
                    {
                        std::lock_guard<std::mutex> guard(g_mainTaskMutex);
                        g_snapshotPending = false;
                    }
                    if (g_bridgeConnected) capture_and_send_snapshot_main();
                });
                g_snapshotPending = true;
            }
        }
        Sleep(500);
    }
}

// --- Voice Service Pipe Events & Process Supervision (Win32 Job Object) -----

void speech_pipe_worker(HANDLE pipe) {
    if (!ConnectNamedPipe(pipe, nullptr) && GetLastError() != ERROR_PIPE_CONNECTED) {
        CloseHandle(pipe);
        return;
    }
    char buffer[4096] = {};
    std::string pending;
    while (g_running) {
        DWORD read = 0;
        if (!ReadFile(pipe, buffer, sizeof(buffer), &read, nullptr) || !read) break;
        pending.append(buffer, read);
        size_t nl = 0;
        while ((nl = pending.find('\n')) != std::string::npos) {
            std::string line = pending.substr(0, nl);
            pending.erase(0, nl + 1);
            if (line == "speech-start") {
                send_bridge_line("{\"type\":\"speech_start\"}");
            } else if (line == "speech-end") {
                send_bridge_line("{\"type\":\"speech_end\"}");
            } else if (line.rfind("heard\t", 0) == 0) {
                size_t p1 = line.find('\t', 6);
                size_t p2 = (p1 != std::string::npos) ? line.find('\t', p1 + 1) : std::string::npos;
                if (p1 != std::string::npos && p2 != std::string::npos) {
                    std::string loudness = line.substr(6, p1 - 6);
                    std::string db = line.substr(p1 + 1, p2 - p1 - 1);
                    std::string text = line.substr(p2 + 1);
                    std::ostringstream out;
                    out << "{\"type\":\"heard\",\"loudness\":\"" << json_escape(loudness)
                        << "\",\"db\":" << (safe_token(db, 12) ? db : "0.0")
                        << ",\"text\":\"" << json_escape(text) << "\"}";
                    send_bridge_line(out.str());
                }
            } else if (line.rfind("notice\t", 0) == 0) {
                std::string msg = line.substr(7);
                enqueue_main([msg]() { show_notice_main("Sentient Cyrodiil: " + msg); });
            }
        }
    }
    DisconnectNamedPipe(pipe);
    CloseHandle(pipe);
}

void init_job_object() {
    g_jobObject = CreateJobObjectA(nullptr, nullptr);
    if (!g_jobObject) return;
    JOBOBJECT_EXTENDED_LIMIT_INFORMATION info{};
    info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
    SetInformationJobObject(g_jobObject, JobObjectExtendedLimitInformation, &info, sizeof(info));
}

void assign_to_job(HANDLE proc) {
    if (g_jobObject && proc) AssignProcessToJobObject(g_jobObject, proc);
}

void start_bridge() {
    if (!g_autoStartBridge) return;
    STARTUPINFOA si{};
    PROCESS_INFORMATION pi{};
    si.cb = sizeof(si);
    si.dwFlags = STARTF_USESHOWWINDOW;
    si.wShowWindow = g_showBridgeConsole ? SW_SHOWNOACTIVATE : SW_HIDE;
    const DWORD flags = g_showBridgeConsole ? CREATE_NEW_CONSOLE : CREATE_NO_WINDOW;
    std::string gameRoot = g_gameRoot;
    if (!gameRoot.empty() && gameRoot.back() != '\\' && gameRoot.back() != '/') gameRoot.push_back('\\');
    const std::string packagedScript = gameRoot + "Data\\oblivion_bridge_server.py";
    const bool usePackagedLayout = GetFileAttributesA(packagedScript.c_str()) != INVALID_FILE_ATTRIBUTES;
    const std::string scriptArg = usePackagedLayout ? "Data\\oblivion_bridge_server.py" : "oblivion_bridge_server.py";
    std::string gameRootArg = gameRoot;
    while (!gameRootArg.empty() && (gameRootArg.back() == '\\' || gameRootArg.back() == '/')) gameRootArg.pop_back();
    if (!usePackagedLayout && GetFileAttributesA((gameRoot + scriptArg).c_str()) == INVALID_FILE_ATTRIBUTES) {
        log_line("bridge: script missing in Data and game root");
        return;
    }
    std::string command = "\"" + g_bridgePython + "\" -u \"" + scriptArg + "\" --game-root \"" + gameRootArg + "\"";
    if (CreateProcessA(nullptr, command.data(), nullptr, nullptr, FALSE, flags, nullptr, g_gameRoot.c_str(), &si, &pi)) {
        assign_to_job(pi.hProcess);
        CloseHandle(pi.hThread);
        CloseHandle(pi.hProcess);
        log_line("bridge: auto-started pid=" + std::to_string(pi.dwProcessId) + " console=" + (g_showBridgeConsole ? "on" : "off"));
    } else {
        log_line("bridge: auto-start failed err=" + std::to_string(GetLastError()));
    }
}

void start_voice_service() {
    if (!g_enableVoice || g_voiceServiceScript.empty()) return;
    // TTSExecutable is an optional override for installations that use a
    // dedicated Python environment. The bridge Python is the default so the
    // shipped open-mic-on setting actually starts its capture/STT adapter.
    const std::string voicePython = g_ttsExecutable.empty() ? g_bridgePython : g_ttsExecutable;
    char resolvedPython[MAX_PATH] = {};
    if (voicePython.empty() || !SearchPathA(nullptr, voicePython.c_str(), ".exe",
            static_cast<DWORD>(sizeof(resolvedPython)), resolvedPython, nullptr)) {
        log_line("voice: Python executable not found for open-mic service: " + voicePython);
        return;
    }
    std::string scriptFull = g_voiceServiceScript;
    if (scriptFull.find(':') == std::string::npos) scriptFull = g_gameRoot + scriptFull;
    if (GetFileAttributesA(scriptFull.c_str()) == INVALID_FILE_ATTRIBUTES) {
        log_line("voice: VoiceServiceScript missing: " + scriptFull);
        return;
    }
    std::string pipe_name = "\\\\.\\pipe\\oblivion-ai-stt-" + std::to_string(GetCurrentProcessId());
    HANDLE pipe = CreateNamedPipeA(pipe_name.c_str(), PIPE_ACCESS_DUPLEX, PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT, 1, 65536, 65536, 0, nullptr);
    if (pipe == INVALID_HANDLE_VALUE) {
        log_line("voice: CreateNamedPipe failed err=" + std::to_string(GetLastError()));
        return;
    }

    SECURITY_ATTRIBUTES sa{sizeof(sa), nullptr, TRUE};
    HANDLE child_in_read = nullptr, child_in_write = nullptr, child_out_read = nullptr, child_out_write = nullptr;
    if (!CreatePipe(&child_in_read, &child_in_write, &sa, 0) || !CreatePipe(&child_out_read, &child_out_write, &sa, 0)) {
        CloseHandle(pipe);
        return;
    }
    SetHandleInformation(child_in_write, HANDLE_FLAG_INHERIT, 0);
    SetHandleInformation(child_out_read, HANDLE_FLAG_INHERIT, 0);

    // Capture any voice service stderr errors in voice-service-stderr.log.
    std::string runtimeDir = g_gameRoot + "Data\\OBSE\\Plugins\\OblivionAIChat";
    CreateDirectoryA(runtimeDir.c_str(), nullptr);
    std::string stderrPath = runtimeDir + "\\voice-service-stderr.log";
    HANDLE stderrFile = CreateFileA(stderrPath.c_str(), GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE, &sa, CREATE_ALWAYS, FILE_ATTRIBUTE_NORMAL, nullptr);

    // Strip trailing backslash so Windows CommandLineToArgvW never treats \" as an escaped quote.
    std::string gameRootArg = g_gameRoot;
    while (!gameRootArg.empty() && (gameRootArg.back() == '\\' || gameRootArg.back() == '/')) {
        gameRootArg.pop_back();
    }

    STARTUPINFOA si{};
    PROCESS_INFORMATION pi{};
    si.cb = sizeof(si);
    si.dwFlags = STARTF_USESTDHANDLES | STARTF_USESHOWWINDOW;
    si.wShowWindow = SW_HIDE;
    si.hStdInput = child_in_read;
    si.hStdOutput = child_out_write;
    si.hStdError = (stderrFile != INVALID_HANDLE_VALUE) ? stderrFile : GetStdHandle(STD_ERROR_HANDLE);

    std::string command = "\"" + voicePython + "\" -u \"" + scriptFull + "\" --game-root \"" + gameRootArg + "\" --stt-events \"" + pipe_name + "\"";
    if (!CreateProcessA(nullptr, command.data(), nullptr, nullptr, TRUE, CREATE_NO_WINDOW, nullptr, g_gameRoot.c_str(), &si, &pi)) {
        log_line("voice: CreateProcess failed err=" + std::to_string(GetLastError()));
        if (stderrFile != INVALID_HANDLE_VALUE) CloseHandle(stderrFile);
        CloseHandle(pipe);
        return;
    }
    if (stderrFile != INVALID_HANDLE_VALUE) CloseHandle(stderrFile);
    assign_to_job(pi.hProcess);
    CloseHandle(pi.hThread);
    g_ttsProcess = pi.hProcess;
    CloseHandle(child_in_read);
    CloseHandle(child_out_write);
    g_ttsIn = child_in_write;
    g_ttsOut = child_out_read;
    std::thread(speech_pipe_worker, pipe).detach();
    log_line("voice: v2 open-mic voice service started pid=" + std::to_string(pi.dwProcessId));
    if (g_micDefaultOn) {
        g_voiceChat = true;
        send_voice_command("listen-on");
    }
}

// --- Input Worker (K, V, L, O, Y, N) ----------------------------------------

bool hotkey_allowed() {
    DWORD pid = 0;
    const HWND foreground = GetForegroundWindow();
    if (!foreground || !GetWindowThreadProcessId(foreground, &pid) || pid != GetCurrentProcessId()) return false;
    if (IsConsoleOpen()) return false;
    InterfaceManager* ui = InterfaceManager::GetSingleton();
    return ui && ui->IsGameMode();
}

void input_worker() {
    bool prevTalk = false, prevMic = false, prevListen = false, prevDesc = false, prevAccept = false, prevDecline = false;
    while (g_running) {
        const bool allowed = hotkey_allowed();
        const bool dTalk = (GetAsyncKeyState(g_hotkeyTalk) & 0x8000) != 0;
        const bool dMic = ((GetAsyncKeyState(g_hotkeyMic) | GetAsyncKeyState(VK_F7)) & 0x8000) != 0;
        const bool dListen = ((GetAsyncKeyState(g_hotkeyListen) | GetAsyncKeyState(VK_F8)) & 0x8000) != 0;
        const bool dDesc = (GetAsyncKeyState(g_hotkeyDescribe) & 0x8000) != 0;
        const bool dAccept = (GetAsyncKeyState(g_hotkeyAccept) & 0x8000) != 0;
        const bool dDecline = (GetAsyncKeyState(g_hotkeyDecline) & 0x8000) != 0;

        if (allowed) {
            if (dTalk && !prevTalk) {
                enqueue_main([]() { send_talk_hotkey_main(); });
            }
            if (dMic && !prevMic) {
                const bool on = !g_voiceChat.load();
                g_voiceChat = on;
                send_voice_command(on ? "listen-on" : "listen-off");
                send_bridge_line(std::string("{\"type\":\"mic_state\",\"enabled\":") + (on ? "true}" : "false}"));
                enqueue_main([on]() { show_notice_main(on ? "Oblivion AI Mic: ON" : "Oblivion AI Mic: OFF", 2.0f); });
            }
            if (dListen && !prevListen) {
                send_bridge_line("{\"type\":\"hotkey\",\"key\":\"listen\"}");
            }
            if (dDesc && !prevDesc) {
                send_bridge_line("{\"type\":\"hotkey\",\"key\":\"describe\"}");
            }
            if (dAccept && !prevAccept) {
                send_bridge_line("{\"type\":\"hotkey\",\"key\":\"accept\"}");
            }
            if (dDecline && !prevDecline) {
                send_bridge_line("{\"type\":\"hotkey\",\"key\":\"decline\"}");
            }
        }
        prevTalk = dTalk;
        prevMic = dMic;
        prevListen = dListen;
        prevDesc = dDesc;
        prevAccept = dAccept;
        prevDecline = dDecline;
        Sleep(30);
    }
}

// --- Co-Save Serialization & Messaging Callbacks ----------------------------

void on_cosave_save(void*) {
    if (!g_serialization) return;
    CosavePayload data{};
    std::string wid, sid, loadedCp, cpid = "cp_" + make_hex_id(6);
    {
        std::lock_guard<std::mutex> lk(g_stateMutex);
        if (g_worldId.empty()) g_worldId = "cyrodiil_" + make_hex_id(4);
        wid = g_worldId; sid = g_nativeSessionId; loadedCp = g_loadedCheckpointId;
    }
    strncpy_s(data.world_id, sizeof(data.world_id), wid.c_str(), _TRUNCATE);
    strncpy_s(data.checkpoint_id, sizeof(data.checkpoint_id), cpid.c_str(), _TRUNCATE);
    g_serialization->WriteRecord(kCosaveRecordTag, kCosaveRecordVersion, &data, sizeof(data));

    std::ostringstream msg;
    msg << "{\"type\":\"checkpoint\",\"event\":\"save\",\"world_id\":\"" << json_escape(wid)
        << "\",\"session_id\":\"" << json_escape(sid) << "\",\"loaded_checkpoint_id\":\"" << json_escape(loadedCp)
        << "\",\"checkpoint_id\":\"" << json_escape(cpid)
        << "\",\"game_days\":" << std::fixed << std::setprecision(4) << current_game_days() << "}";
    send_bridge_line(msg.str());
}

void on_cosave_load(void*) {
    if (!g_serialization) return;
    reset_voice_queue();
    release_all_staged_main("save load");
    clear_display_names();
    set_chatter_suppressed_main(false);

    UInt32 type = 0, version = 0, length = 0;
    bool found = false;
    CosavePayload data{};
    while (g_serialization->GetNextRecordInfo(&type, &version, &length)) {
        if (type == kCosaveRecordTag && version == kCosaveRecordVersion && length == sizeof(CosavePayload)) {
            if (g_serialization->ReadRecordData(&data, sizeof(data)) == sizeof(data)) {
                found = true;
                break;
            }
        }
    }
    if (found && data.checkpoint_id[0]) {
        std::string wid = data.world_id[0] ? std::string(data.world_id) : ("cyrodiil_" + make_hex_id(4));
        std::string cpid(data.checkpoint_id), sid;
        {
            std::lock_guard<std::mutex> lk(g_stateMutex);
            g_worldId = wid;
            g_nativeSessionId = "session_" + make_hex_id(12); sid = g_nativeSessionId;
            g_loadedCheckpointId = cpid;
            g_lastVanillaDialog.clear();
        }
        g_helloSent = false;
        std::ostringstream msg;
        msg << "{\"type\":\"checkpoint\",\"event\":\"load\",\"world_id\":\"" << json_escape(wid)
            << "\",\"session_id\":\"" << json_escape(sid) << "\",\"loaded_checkpoint_id\":\"" << json_escape(cpid)
            << "\",\"checkpoint_id\":\"" << json_escape(cpid)
            << "\",\"game_days\":" << std::fixed << std::setprecision(4) << current_game_days() << "}";
        send_bridge_line(msg.str());
    } else {
        // A legacy/unattested save has no proven memory lineage, even if it resembles the previous world.
        std::string wid, sid;
        {
            std::lock_guard<std::mutex> lk(g_stateMutex);
            g_worldId = "cyrodiil_" + make_hex_id(4); wid = g_worldId;
            g_nativeSessionId = "session_" + make_hex_id(12); sid = g_nativeSessionId;
            g_loadedCheckpointId.clear(); g_lastVanillaDialog.clear();
        }
        g_helloSent = false;
        std::ostringstream msg;
        msg << "{\"type\":\"reset\",\"reason\":\"load_uncheckpointed\",\"world_id\":\"" << json_escape(wid)
            << "\",\"session_id\":\"" << json_escape(sid) << "\",\"game_days\":" << std::fixed << std::setprecision(4) << current_game_days() << "}";
        send_bridge_line(msg.str());
    }
}

void on_cosave_new_game(void*) {
    reset_voice_queue();
    release_all_staged_main("new game");
    clear_display_names();
    std::string wid, sid;
    {
        std::lock_guard<std::mutex> lk(g_stateMutex);
        g_worldId = "cyrodiil_" + make_hex_id(4); wid = g_worldId;
        g_nativeSessionId = "session_" + make_hex_id(12); sid = g_nativeSessionId;
        g_loadedCheckpointId.clear(); g_lastVanillaDialog.clear();
    }
    g_helloSent = false;
    set_chatter_suppressed_main(false);
    send_bridge_line("{\"type\":\"reset\",\"reason\":\"new_game\",\"world_id\":\""+json_escape(wid)+"\",\"session_id\":\""+json_escape(sid)+"\"}");
}

void on_obse_message(OBSEMessagingInterface::Message* msg) {
    if (!msg) return;
    if (msg->type == OBSEMessagingInterface::kMessage_PostLoadGame && msg->data != nullptr) {
        g_helloSent = false;
        reset_voice_queue();
        release_all_staged_main("post-load");
        clear_display_names();
        set_chatter_suppressed_main(false);
        std::ostringstream resetMsg;
        resetMsg << "{\"type\":\"reset\",\"reason\":\"post_load\",\"game_days\":" << std::fixed << std::setprecision(4)
                 << safe_num(current_game_days(), 0.0) << "}";
        send_bridge_line(resetMsg.str());
    } else if (msg->type == OBSEMessagingInterface::kMessage_ExitGame) {
        send_bridge_line("{\"type\":\"session_end\",\"reason\":\"game_exit\"}");
        release_all_staged_main("game exit");
        g_running = false;
        reset_voice_queue();
        set_chatter_suppressed_main(false);
        if (g_jobObject) {
            CloseHandle(g_jobObject);
            g_jobObject = nullptr;
        }
    }
}

// --- Console Commands -------------------------------------------------------

bool Cmd_oaiVoiceChatEnabled_Execute(COMMAND_ARGS) {
    *result = g_voiceChat ? 1.0 : 0.0;
    return true;
}

bool Cmd_oaiActionsArmed_Execute(COMMAND_ARGS) {
    *result = g_actionsArmed ? 1.0 : 0.0;
    return true;
}

bool Cmd_oaiArmActions_Execute(COMMAND_ARGS) {
    UInt32 enabled = 0;
    *result = 0.0;
    if (ExtractArgs(PASS_EXTRACT_ARGS, &enabled)) {
        g_actionsArmed = (enabled != 0);
        *result = g_actionsArmed ? 1.0 : 0.0;
        log_line(g_actionsArmed ? "actions: armed" : "actions: disarmed");
    }
    return true;
}

bool Cmd_oaiTestConversation_Execute(COMMAND_ARGS) {
    *result = 0.0;
    std::thread([]() {
        SOCKET sock = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
        if (sock == INVALID_SOCKET) return;
        sockaddr_in addr{};
        addr.sin_family = AF_INET;
        addr.sin_port = htons(g_bridgePort);
        inet_pton(AF_INET, g_bridgeHost.c_str(), &addr.sin_addr);
        if (connect(sock, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) == 0) {
            const std::string req = "{\"npc_name\":\"Imperial Watch\",\"player_message\":\"Oblivion AI v2 smoke test.\",\"smoke_test\":true}\n";
            send(sock, req.data(), static_cast<int>(req.size()), 0);
            std::string resp;
            char buf[4096] = {};
            while (resp.find('\n') == std::string::npos) {
                int r = recv(sock, buf, sizeof(buf), 0);
                if (r <= 0) break;
                resp.append(buf, r);
                if (resp.size() > 32768) break;
            }
            std::string reply = json_string(resp, "dialogue_text");
            if (reply.empty()) reply = json_string(resp, "detail");
            if (!reply.empty()) enqueue_main([reply]() { show_notice_main("Smoke Test: " + reply, 5.0f); });
        }
        closesocket(sock);
    }).detach();
    *result = 1.0;
    return true;
}

} // namespace

extern "C" bool OBSEPlugin_Query(const OBSEInterface* obse, PluginInfo* info) {
    if (!info) return false;
    info->infoVersion = PluginInfo::kInfoVersion;
    info->name = kPluginName;
    info->version = 2;
    if (!obse || obse->isEditor) return true;
    return obse->oblivionVersion == kOblivionVersion;
}

extern "C" bool OBSEPlugin_Load(const OBSEInterface* obse) {
    if (!obse || obse->isEditor) return true;
    g_pluginHandle = obse->GetPluginHandle();
    load_config();
    install_engine_warning_hook();
    install_crosshair_name_hook();
    WSADATA data{};
    if (WSAStartup(MAKEWORD(2, 2), &data) != 0) return false;

    obse->SetOpcodeBase(kOpcodeBase);
    static CommandInfo cmd_enabled = {"oaiVoiceChatEnabled", "", 0, "reports Oblivion AI open-mic state", 0, 0, nullptr, HANDLER(Cmd_oaiVoiceChatEnabled_Execute), nullptr, nullptr, 0};
    static CommandInfo cmd_armed = {"oaiActionsArmed", "", 0, "reports whether model actions are armed", 0, 0, nullptr, HANDLER(Cmd_oaiActionsArmed_Execute), nullptr, nullptr, 0};
    static CommandInfo cmd_arm = {"oaiArmActions", "", 0, "arms or disarms the allowlisted model action dispatcher", 0, 1, kParams_OneInt, HANDLER(Cmd_oaiArmActions_Execute), nullptr, nullptr, 0};
    static CommandInfo cmd_test = {"oaiTestConversation", "", 0, "runs a read-only bridge smoke test", 0, 0, nullptr, HANDLER(Cmd_oaiTestConversation_Execute), nullptr, nullptr, 0};
    obse->RegisterCommand(&cmd_enabled);
    obse->RegisterCommand(&cmd_armed);
    obse->RegisterCommand(&cmd_arm);
    obse->RegisterCommand(&cmd_test);

    g_consoleInterface = static_cast<OBSEConsoleInterface*>(obse->QueryInterface(kInterface_Console));
    g_commandTable = static_cast<OBSECommandTableInterface*>(obse->QueryInterface(kInterface_CommandTable));
    g_tasksInterface = static_cast<OBSETasks2Interface*>(obse->QueryInterface(kInterface_Tasks2));
    g_serialization = static_cast<OBSESerializationInterface*>(obse->QueryInterface(kInterface_Serialization));
    g_messaging = static_cast<OBSEMessagingInterface*>(obse->QueryInterface(kInterface_Messaging));

    if (g_serialization && g_pluginHandle != kPluginHandle_Invalid) {
        g_serialization->SetSaveCallback(g_pluginHandle, on_cosave_save);
        g_serialization->SetLoadCallback(g_pluginHandle, on_cosave_load);
        g_serialization->SetNewGameCallback(g_pluginHandle, on_cosave_new_game);
    }
    if (g_messaging && g_pluginHandle != kPluginHandle_Invalid) {
        g_messaging->RegisterListener(g_pluginHandle, "OBSE", on_obse_message);
    }

    // Register ONE permanent main-thread frame drainer on the main thread (Tasks.cpp has no lock).
    if (g_tasksInterface && g_tasksInterface->version >= OBSETasks2Interface::kVersion) {
        g_tasksInterface->EnqueueTask(drain_main_tasks);
        g_tasksRegistered = true;
    } else {
        log_line("load: WARNING xOBSE Tasks2 interface unavailable");
    }

    init_job_object();
    start_bridge();
    start_voice_service();

    std::thread(bridge_client_worker).detach();
    std::thread(playback_worker).detach();
    std::thread(snapshot_timer_worker).detach();
    std::thread(outbound_writer_worker).detach();
    std::thread(input_worker).detach();

    log_line("load: OblivionAIChat v2 native open-mic adapter ready");
    return true;
}
