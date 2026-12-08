"""Reading a streamed reply from an OpenAI-compatible model server (llama.cpp, LM Studio).

A streamed reply arrives as server-sent events, one small piece of text at a time. Reading
it that way lets a caller give up part-way: when it stops reading and closes the connection,
the server stops generating and is free for the next request. Background jobs use this so
the player's conversation never waits behind them; live dialogue uses it to voice and
subtitle each sentence as soon as it finishes.
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable, Iterable


class StreamStopped(Exception):
    """The caller asked to stop before the reply was complete."""


# Split only on genuine sentence-ending punctuation followed by whitespace: never inside ellipses
# ("..." or "\u2026") and never at buffer-end before the next SSE token arrives.
_SENTENCE_END = re.compile(r"(?:(?<!\.)\.(?!\.)|[!?]+)(?:[\"')\]]*)\s+")
_MIN_SENTENCE_CHARS = 22
_TAG_PATTERN = re.compile(
    r"\[\s*(?:(?:GIVE|REQUEST|OFFER|TAKE|DEMAND)(?:_ITEM)?|DISP(?:OSITION)?|AI|ACT|CRIME|BOUNTY|"
    r"(?:WRITE_)?NOTE|(?:TEACH_)?SPELL|FACTION_(?:JOIN|PROMOTE)|QUEST(?:_NOTE|_COMPLETE)?|COMPLETE_QUEST|"
    r"HEAL|CURE|PARDON|CLEAR_BOUNTY|TRAIN(?:_SKILL)?|FAME|INFAMY)\s*(?::[^\]]*)?\]",
    re.IGNORECASE,
)
_ACTION_TAG_RE = re.compile(
    r"\[\s*(DISP(?:OSITION)?|AI|ACT|CRIME|BOUNTY|(?:WRITE_)?NOTE|(?:TEACH_)?SPELL|"
    r"FACTION_(?:JOIN|PROMOTE)|QUEST(?:_NOTE|_COMPLETE)?|COMPLETE_QUEST|"
    r"HEAL|CURE|PARDON|CLEAR_BOUNTY|TRAIN(?:_SKILL)?|FAME|INFAMY)\s*(?::\s*([^\]]*?))?\s*\]",
    re.IGNORECASE,
)
# Tags that take no argument; every other tag needs one ("[NOTE]" alone does nothing).
_NO_ARG_TAGS = {"HEAL", "CURE", "PARDON", "CLEAR_BOUNTY", "FAME", "INFAMY"}
_THINK_OPEN = "<think>"
_THINK_CLOSE = "</think>"


def parse_engine_action_tags(text: str) -> tuple[str, list[dict[str, Any]]]:
    """Extract single-pass engine action and world-content micro-tags and return (cleaned_text, actions)."""
    if not text:
        return "", []
    actions: list[dict[str, Any]] = []
    seen: set[tuple[str, Any]] = set()

    for match in _ACTION_TAG_RE.finditer(text):
        kind = match.group(1).strip().upper()
        arg = (match.group(2) or "").strip()
        if not arg and kind not in _NO_ARG_TAGS:
            continue
        if kind.startswith("DISP"):
            num_m = re.search(r"([+-]?\d+)", arg)
            if num_m:
                delta = max(-50, min(50, int(num_m.group(1))))
                if delta != 0 and ("disposition", delta) not in seen:
                    seen.add(("disposition", delta))
                    actions.append({"action": "disposition", "value": delta})
        elif kind in ("CRIME", "BOUNTY"):
            num_m = re.search(r"(\d+)", arg)
            bounty = max(5, min(5000, int(num_m.group(1)))) if num_m else 25
            if ("crime", bounty) not in seen:
                seen.add(("crime", bounty))
                actions.append({"action": "crime", "value": bounty})
        elif kind in ("AI", "ACT"):
            verb = re.sub(r"[^A-Z_]", "", arg.upper())
            mapped = None
            if verb in ("FOLLOW", "JOIN", "ESCORT"):
                mapped = "ai_follow"
            elif verb in ("STOP_FOLLOW", "STOPFOLLOW", "WAIT", "STAY", "WANDER", "DISMISS"):
                mapped = "ai_stop_follow"
            elif verb in ("FLEE", "RUN", "RETREAT"):
                mapped = "ai_flee"
            elif verb in ("COMBAT", "ATTACK", "FIGHT"):
                mapped = "ai_combat"
            if mapped and (mapped, None) not in seen:
                seen.add((mapped, None))
                actions.append({"action": mapped})
        elif kind in ("NOTE", "WRITE_NOTE"):
            title, sep, body = arg.partition("|")
            title = title.strip().strip('"\'') or "Written Note"
            body = (body.strip() if sep else title).strip('"\'')
            if body and ("create_note", title.lower()) not in seen:
                seen.add(("create_note", title.lower()))
                actions.append({"action": "create_note", "title": title[:64], "text": body[:600]})
        elif kind in ("SPELL", "TEACH_SPELL"):
            spell_id = arg.strip().strip('"\'').lower()
            if spell_id and ("teach_spell", spell_id) not in seen:
                seen.add(("teach_spell", spell_id))
                actions.append({"action": "teach_spell", "spell_id": spell_id})
        elif kind == "FACTION_JOIN":
            fac_id = arg.strip().strip('"\'')
            if fac_id and ("faction_join", fac_id.lower()) not in seen:
                seen.add(("faction_join", fac_id.lower()))
                actions.append({"action": "faction_join", "faction_id": fac_id})
        elif kind == "FACTION_PROMOTE":
            fac_id = arg.strip().strip('"\'')
            if fac_id and ("faction_promote", fac_id.lower()) not in seen:
                seen.add(("faction_promote", fac_id.lower()))
                actions.append({"action": "faction_promote", "faction_id": fac_id})
        elif kind in ("QUEST", "QUEST_NOTE"):
            title, sep, obj = arg.partition("|")
            title = title.strip().strip('"\'') or "Local Task"
            obj = (obj.strip() if sep else title).strip('"\'')
            if obj and ("organic_quest", title.lower()) not in seen:
                seen.add(("organic_quest", title.lower()))
                actions.append({"action": "organic_quest", "title": title[:80], "objective": obj[:300]})
        elif kind in ("QUEST_COMPLETE", "COMPLETE_QUEST"):
            title = arg.strip().strip('"\'')
            if title and ("complete_quest", title.lower()) not in seen:
                seen.add(("complete_quest", title.lower()))
                actions.append({"action": "complete_quest", "title": title[:80]})
        elif kind in ("HEAL", "CURE"):
            if ("heal", None) not in seen:
                seen.add(("heal", None))
                actions.append({"action": "heal"})
        elif kind in ("PARDON", "CLEAR_BOUNTY"):
            if ("pardon", None) not in seen:
                seen.add(("pardon", None))
                actions.append({"action": "pardon"})
        elif kind in ("FAME", "INFAMY"):
            # New Vegas reputation: AddReputation <rep> <1 = fame, 0 = infamy> 1 (vanilla scripts use this order).
            index = 1 if kind == "FAME" else 0
            if ("reputation", None) not in seen:
                seen.add(("reputation", None))
                actions.append({"action": "reputation", "index": index, "value": 1})
        elif kind in ("TRAIN", "TRAIN_SKILL"):
            skill = arg.strip().strip('"\'')
            if skill and ("train_skill", None) not in seen:
                seen.add(("train_skill", None))
                actions.append({"action": "train_skill", "skill": skill[:40]})

    cleaned = _ACTION_TAG_RE.sub("", text)
    cleaned = " ".join(cleaned.split()) if "\n" not in cleaned else "\n".join(
        " ".join(line.split()) for line in cleaned.splitlines() if line.strip()
    )
    return cleaned.strip(), actions


def _iter_sse_deltas(lines: Iterable[bytes], should_stop: Callable[[], bool]) -> Iterable[str]:
    for raw in lines:
        if should_stop():
            raise StreamStopped()
        line = raw.decode("utf-8", "replace").strip() if isinstance(raw, bytes) else str(raw).strip()
        if not line.startswith("data:"):
            continue
        data = line[len("data:") :].strip()
        if data == "[DONE]":
            break
        try:
            chunk = json.loads(data)
        except ValueError:
            continue
        choices = chunk.get("choices") or [{}]
        piece = (choices[0].get("delta") or {}).get("content")
        if piece:
            yield piece


def stream_text(lines: Iterable[bytes], should_stop: Callable[[], bool] = lambda: False) -> str:
    """The reply text from the lines of a streamed chat completion. Raises StreamStopped as
    soon as ``should_stop()`` returns true between pieces."""
    return "".join(_iter_sse_deltas(lines, should_stop))


def _pop_sentence(buf: str, max_chars: int) -> tuple[str | None, str]:
    """Extract one ready spoken sentence from ``buf``, holding incomplete bracket tags."""
    # Strip complete inline item tags before measuring sentence length.
    cleaned = _TAG_PATTERN.sub("", buf)
    # If an unclosed '[' tag is building near the end, split only before it.
    bracket_idx = cleaned.rfind("[")
    close_idx = cleaned.rfind("]")
    if bracket_idx > close_idx and len(cleaned) - bracket_idx < 80:
        ready_region = cleaned[:bracket_idx]
        tail_hold = cleaned[bracket_idx:]
    else:
        ready_region = cleaned
        tail_hold = ""

    for match in _SENTENCE_END.finditer(ready_region):
        end = match.end()
        sentence = " ".join(ready_region[:end].split())
        if len(sentence) < _MIN_SENTENCE_CHARS and len(ready_region) < max_chars:
            continue
        rest = ready_region[end:] + tail_hold
        if sentence:
            return sentence, rest.lstrip()

    if len(ready_region) >= max_chars:
        window = ready_region[:max_chars]
        # A run-on sentence is cut at a clause (";", ",", ":"), never mid-phrase at the last space:
        # each piece is voiced as its own clip, and "...the word of" / "the Mojave" sounds broken.
        cut = max(window.rfind("; "), window.rfind(", "), window.rfind(": "))
        if cut < max_chars // 3:
            cut = window.rfind(" ")
        if cut >= max_chars // 3:
            sentence = " ".join(ready_region[: cut + 1].split())
            rest = ready_region[cut + 1 :] + tail_hold
            if sentence:
                return sentence, rest.lstrip()
    return None, cleaned


def stream_sentences(
    lines: Iterable[bytes],
    on_sentence: Callable[[str], None],
    should_stop: Callable[[], bool] = lambda: False,
    max_chars: int = 260,
) -> str:
    """Stream SSE chunks, emitting clean spoken sentences to ``on_sentence`` as they finish."""
    raw_parts: list[str] = []
    spoken_buf = ""
    in_think = False

    for piece in _iter_sse_deltas(lines, should_stop):
        raw_parts.append(piece)
        spoken_buf += piece

        # Filter <think>...</think> blocks without stalling normal dialogue.
        while True:
            if in_think:
                end_idx = spoken_buf.find(_THINK_CLOSE)
                if end_idx == -1:
                    spoken_buf = spoken_buf[-(len(_THINK_CLOSE) - 1) :] if len(spoken_buf) >= len(_THINK_CLOSE) else spoken_buf
                    break
                spoken_buf = spoken_buf[end_idx + len(_THINK_CLOSE) :]
                in_think = False
                continue
            start_idx = spoken_buf.find(_THINK_OPEN)
            if start_idx != -1:
                before = spoken_buf[:start_idx]
                after = spoken_buf[start_idx + len(_THINK_OPEN) :]
                in_think = True
                spoken_buf = after
                if before.strip():
                    for s_piece in before.splitlines():
                        cleaned = " ".join(_TAG_PATTERN.sub("", s_piece).split())
                        if cleaned:
                            on_sentence(cleaned)
                continue
            break

        if in_think:
            continue

        # Hold back only if the tail might be the start of "<think>".
        maybe_think = ""
        for k in range(min(len(_THINK_OPEN) - 1, len(spoken_buf)), 0, -1):
            if _THINK_OPEN.startswith(spoken_buf[-k:]):
                maybe_think = spoken_buf[-k:]
                spoken_buf = spoken_buf[:-k]
                break

        while True:
            sentence, remaining = _pop_sentence(spoken_buf, max_chars)
            if sentence is None:
                spoken_buf = remaining
                break
            spoken_buf = remaining
            on_sentence(sentence)

        spoken_buf = spoken_buf + maybe_think

    if not in_think and spoken_buf.strip():
        tail = " ".join(_TAG_PATTERN.sub("", spoken_buf).split())
        if tail:
            on_sentence(tail)

    return "".join(raw_parts)


def stream_lines(
    lines: Iterable[bytes],
    on_line: Callable[[str], None],
    should_stop: Callable[[], bool] = lambda: False,
) -> str:
    """Stream SSE chunks and emit each completed non-empty line to ``on_line``.

    Used for multi-speaker overheard/radiant conversations formatted as
    ``[Name]: spoken dialogue`` so the first speaker starts voicing immediately
    while later lines are still generating.
    """
    raw_parts: list[str] = []
    line_buf = ""
    in_think = False

    def _emit_clean_line(raw_text: str) -> None:
        cleaned = " ".join(_TAG_PATTERN.sub("", raw_text).split()).strip()
        if cleaned:
            on_line(cleaned)

    for piece in _iter_sse_deltas(lines, should_stop):
        raw_parts.append(piece)
        line_buf += piece

        while True:
            if in_think:
                end_idx = line_buf.find(_THINK_CLOSE)
                if end_idx == -1:
                    line_buf = line_buf[-(len(_THINK_CLOSE) - 1) :] if len(line_buf) >= len(_THINK_CLOSE) else line_buf
                    break
                line_buf = line_buf[end_idx + len(_THINK_CLOSE) :]
                in_think = False
                continue
            start_idx = line_buf.find(_THINK_OPEN)
            if start_idx != -1:
                before = line_buf[:start_idx]
                after = line_buf[start_idx + len(_THINK_OPEN) :]
                in_think = True
                line_buf = after
                for part in before.splitlines():
                    _emit_clean_line(part)
                continue
            break

        if in_think:
            continue

        maybe_think = ""
        for k in range(min(len(_THINK_OPEN) - 1, len(line_buf)), 0, -1):
            if _THINK_OPEN.startswith(line_buf[-k:]):
                maybe_think = line_buf[-k:]
                line_buf = line_buf[:-k]
                break

        while "\n" in line_buf:
            completed, line_buf = line_buf.split("\n", 1)
            _emit_clean_line(completed)

        line_buf = line_buf + maybe_think

    if not in_think and line_buf.strip():
        _emit_clean_line(line_buf)

    return "".join(raw_parts)
