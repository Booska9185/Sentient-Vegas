"""Per-NPC conversation sessions that keep each model request an exact extension of the last.

A local llama.cpp server reuses its work only where a new prompt matches the previous one
token for token. With sliding-window models such as Gemma, that reuse needs the whole
previous request as the start of the new one. So within a conversation the system prompt
stays fixed and each turn appends to the exact messages already sent. Fresh per-turn
lookups travel in the new message instead of the system prompt.

Anything that changes what came before ends the session: a different cell, memory
compression, a line recorded from vanilla dialogue or overheard from another conversation,
or a long pause. The next turn then builds a new system prompt. Changes that don't alter
what came before (items, disposition, who is nearby) travel in the turn message instead;
see sentient_core.dialogue_context.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Hashable, List, Mapping, Optional, Sequence, Set

DEFAULT_TTL_SECONDS = 600.0


def fingerprint(value: Any) -> str:
    """Stable digest of JSON-like data (a history list, an inventory)."""
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha1(encoded.encode("utf-8")).hexdigest()


def conversation_signature(npc_id: Any, request_data: Mapping[str, Any]) -> str:
    """What must stay the same for a conversation to continue: the NPC and the cell.
    Everything else that changes during a conversation is reported in the turn message."""
    player = request_data.get("player_data") or {}
    cell = player.get("cell") or request_data.get("active_cell") or ""
    return fingerprint([str(npc_id).lower(), cell])


def compose_turn_message(text: str, knowledge_lines: Sequence[str], avoid_words: Sequence[str]) -> str:
    """The user message for a continuing turn: this turn's lookups and repetition guard,
    then the turn's own text. Returns the text unchanged when there is nothing to add."""
    parts = []
    knowledge = "\n".join(knowledge_lines).strip()
    if knowledge:
        parts.append(knowledge)
    if avoid_words:
        parts.append(
            "Do not mention these again; you have repeated them recently: " + ", ".join(avoid_words) + "."
        )
    if not parts:
        return text
    return "[Context for this turn]\n" + "\n\n".join(parts) + "\n\n" + text


@dataclass
class ConversationSession:
    system_prompt: str
    signature: str
    messages: List[Dict[str, Any]] = field(default_factory=list)
    memory_fingerprint: str = ""
    sent_knowledge: Set[str] = field(default_factory=set)
    last_used: float = 0.0
    context: Any = None  # what the conversation has been told so far (a DialogueContext)


class ConversationSessions:
    """Thread-safe store of live conversation sessions, keyed by (world, NPC)."""

    def __init__(self, ttl_seconds: float = DEFAULT_TTL_SECONDS, clock: Callable[[], float] = time.monotonic) -> None:
        self._sessions: Dict[Hashable, ConversationSession] = {}
        self._lock = threading.Lock()
        self._ttl = ttl_seconds
        self._clock = clock

    def resume(self, key: Hashable, signature: str, memory_fingerprint: str) -> Optional[ConversationSession]:
        """Return the session when this turn can extend it exactly; otherwise end it."""
        with self._lock:
            session = self._sessions.get(key)
            if session is None:
                return None
            fresh = self._clock() - session.last_used <= self._ttl
            if fresh and session.signature == signature and session.memory_fingerprint == memory_fingerprint:
                return session
            del self._sessions[key]
            return None

    def start(
        self,
        key: Hashable,
        signature: str,
        system_prompt: str,
        knowledge_lines: Sequence[str] = (),
        context: Any = None,
    ) -> ConversationSession:
        """Begin a session; these lookups count as sent in its first turn."""
        session = ConversationSession(
            system_prompt=system_prompt,
            signature=signature,
            sent_knowledge={line for line in knowledge_lines if line.startswith("- ")},
            last_used=self._clock(),
            context=context,
        )
        with self._lock:
            self._sessions[key] = session
        return session

    def take_new_knowledge(self, session: ConversationSession, knowledge_lines: Sequence[str]) -> List[str]:
        """Keep only lookup entries not already sent in this session, with their headings."""
        out: List[str] = []
        heading: Optional[str] = None
        pending: List[str] = []
        for line in list(knowledge_lines) + ["### end"]:
            if line.startswith("### "):
                if heading is not None and pending:
                    out += [heading] + pending + [""]
                heading, pending = line, []
            elif line.startswith("- ") and line not in session.sent_knowledge:
                pending.append(line)
                session.sent_knowledge.add(line)
        return out

    def finish_turn(
        self,
        key: Hashable,
        session: ConversationSession,
        sent_messages: Sequence[Mapping[str, Any]],
        reply: str,
        memory_fingerprint: str,
    ) -> None:
        """Record exactly what this turn sent plus the reply; the next turn extends it."""
        with self._lock:
            session.messages = [dict(message) for message in sent_messages] + [{"role": "model", "text": reply}]
            session.memory_fingerprint = memory_fingerprint
            session.last_used = self._clock()
            self._sessions[key] = session

    def clear(self, world_id: Optional[str] = None) -> int:
        """Invalidate cached conversation sessions (all, or for one world) on save/load."""
        with self._lock:
            if world_id is None:
                count = len(self._sessions)
                self._sessions.clear()
                return count
            keys = [k for k in self._sessions if isinstance(k, tuple) and k and k[0] == world_id]
            for k in keys:
                del self._sessions[k]
            return len(keys)


_SPEAKER_LINE_RE = re.compile(r"^\s*(?:[-*]\s*)?(?:\[([^\]]+)\]|([A-Za-z][A-Za-z0-9' _().-]{0,64}))\s*:\s*(.+)$")


def parse_multi_speaker_lines(
    reply: str,
    participants: Sequence[Mapping[str, Any]],
) -> List[Dict[str, Any]]:
    """Split an NPC-to-NPC conversation reply into named speaker lines.

    Each entry carries ``speaker`` (the NPC's real name, never ``"OVERHEARD"``)
    and ``text``, plus optional ``speaker_id``, ``race``, and ``gender`` from
    ``participants`` for 3D voice synthesis and lip-sync.
    """
    roster: List[Mapping[str, Any]] = [p for p in participants if isinstance(p, Mapping)]
    default_part = roster[0] if roster else {}
    default_name = str(default_part.get("name") or default_part.get("id") or "Resident").strip() or "Resident"

    def _base_name(label: str) -> str:
        return " ".join(re.sub(r"\s*\([^)]*\)\s*", " ", str(label or "")).strip().lower().split())

    def _match_participant(raw_label: str) -> Optional[Mapping[str, Any]]:
        clean = " ".join(str(raw_label or "").strip().lower().split())
        if not clean:
            return None
        clean_base = _base_name(clean)
        for p in roster:
            pname = " ".join(str(p.get("name") or "").strip().lower().split())
            pid = str(p.get("id") or "").strip().lower()
            if clean == pname or (pid and clean == pid):
                return p
        for p in roster:
            pname = " ".join(str(p.get("name") or "").strip().lower().split())
            pbase = _base_name(pname)
            if pname and (clean in pname or pname in clean):
                return p
            if clean_base and pbase and (clean_base == pbase or clean_base in pbase or pbase in clean_base):
                return p
        # Fuzzy match minor LLM spelling slips (e.g. "Vodius Nuccius" -> "Vodunius Nuccius")
        best_p: Optional[Mapping[str, Any]] = None
        best_ratio = 0.0
        for p in roster:
            pname = " ".join(str(p.get("name") or "").strip().lower().split())
            pbase = _base_name(pname)
            ratio = max(
                difflib.SequenceMatcher(None, clean, pname).ratio() if pname else 0.0,
                difflib.SequenceMatcher(None, clean_base, pbase).ratio() if (clean_base and pbase) else 0.0,
            )
            if ratio > best_ratio:
                best_ratio = ratio
                best_p = p
        if best_p is not None and best_ratio >= 0.72:
            return best_p
        return None

    def _strip_dup_prefix(text_val: str, speaker_label: str) -> str:
        out = str(text_val or "").strip()
        if not out:
            return ""
        for cand in (speaker_label, _base_name(speaker_label)):
            if not cand:
                continue
            esc = re.escape(cand.strip())
            out = re.sub(rf"^(?:\s*\[?{esc}\]?\s*:\s*)+", "", out, flags=re.IGNORECASE).strip()
        return out.strip('"').strip()

    parsed: List[Dict[str, Any]] = []
    last_speaker: Dict[str, Any] = {
        "speaker": default_name,
        "speaker_id": str(default_part.get("id") or ""),
        "race": str(default_part.get("race") or ""),
        "gender": str(default_part.get("gender") or ""),
    }

    for raw_line in str(reply or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _SPEAKER_LINE_RE.match(line)
        if match:
            raw_name = (match.group(1) or match.group(2) or "").strip()
            spoken = match.group(3).strip().strip('"')
            matched = _match_participant(raw_name)
            if matched is not None or match.group(1) is not None or len(raw_name.split()) <= 4:
                if matched is not None:
                    speaker_name = str(matched.get("name") or matched.get("id") or raw_name).strip()
                    speaker_id = str(matched.get("id") or "")
                    race = str(matched.get("race") or "")
                    gender = str(matched.get("gender") or "")
                else:
                    speaker_name = raw_name or default_name
                    speaker_id = ""
                    race = ""
                    gender = ""
                last_speaker = {
                    "speaker": speaker_name,
                    "speaker_id": speaker_id,
                    "race": race,
                    "gender": gender,
                }
                spoken = _strip_dup_prefix(spoken, speaker_name)
                if spoken:
                    parsed.append({**last_speaker, "text": spoken})
                continue

        cleaned_plain = _strip_dup_prefix(line.lstrip("-* ").strip().strip('"'), last_speaker["speaker"])
        if cleaned_plain:
            parsed.append({**last_speaker, "text": cleaned_plain})

    return parsed

