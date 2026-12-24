#pragma once
// HUD subtitles ("Name: text") and voice playback, sequenced one sentence at a time on the game thread.
// Voice plays from the speaking NPC (Sentient.esp + SayTo, native lip sync) when possible, else through the speakers.

#include <cstdint>
#include <string>

namespace fnvai {

void HudMessage(const std::string& text, float seconds = 4.0f);
// Icon statuses ("icon:<name>|<label>") draw in the top-right corner. Non-icon status (offers/requests)
// sits below the subtitle band at kHudStatusYOffset. While sneaking, corner labels yield to HIDDEN/DETECTED.
// Names: think, mic, listen, talk, hear, error, wait.
void SetHudStatus(const std::string& status);

// What becomes of a line of world talk: the player hears it, its NPC says it out of the player's earshot (a
// conversation goes on when the player walks away; the game's 3D sound fades it), or it is never said. A line whose
// NPC is still walking over to join the conversation waits for them.
enum class LineFate { Dropped = 0, Heard = 1, OutOfEarshot = 2, Waiting = 3 };

struct LineSpec {
    std::string speaker;           // shown before the text; empty for narration
    std::string text;
    std::string audioFile;         // relative to Data\ (what the daemon sends); empty means subtitle only
    double seconds = 0.0;
    std::uint32_t speakerRefId = 0;
    std::uint32_t voiceTypeId = 0;
    std::uint32_t sceneRequest = 0;
    std::string lineKey;           // the AI's key for a scene line; reported back when it plays or is dropped
    bool worldTalk = false;
    bool autoTalk = false;          // new full cast receipt-gated six-turn dialogue
    bool toPlayer = true;          // SayTo the player (conversation) or Say (overheard scenes)
};

void SetLineReporter(void (*report)(const std::string& lineKey, LineFate fate));
void QueueLine(const LineSpec& line);
void QueueLine(const std::string& speaker, const std::string& text, const std::string& audioFile, double seconds);
void StopAllLines(bool touchWorld = true);
void DropSceneLines(std::uint32_t sceneRequest);  // a scene ended: its waiting lines are not played
bool LinesPlaying();               // a line is showing/playing or waiting in the queue
double CurrentLineSecondsLeft();   // seconds until the current line ends (0 when idle)
std::size_t QueuedLines();         // lines waiting behind the current one
std::uint32_t LastSpeakerRefId();
bool CurrentLineSilent();          // the line now playing has no voice (subtitle only)
std::string CurrentLineSpeaker();  // who says the line now playing ("" when idle)
void PresentationTick();           // call every frame

}  // namespace fnvai
