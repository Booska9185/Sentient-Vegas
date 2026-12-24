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


_SPEAKER_LINE_RE = re.compile(r"^\s*(?:[-*]\s*)?(?:\[([^\]]+)\]|([^\W_][\w' _().#-]{0,64}))\s*:\s*(.+)$")


def roster_prompt_name(participant: Mapping[str, Any]) -> str:
    """Name shown to the scene writer; disambiguated when duplicates exist."""
    return str(
        participant.get("label") or participant.get("name") or participant.get("id") or "Resident"
    ).strip() or "Resident"


def disambiguate_participant_labels(participants: Sequence[Any]) -> List[Dict[str, Any]]:
    """Assign ``label`` (e.g. ``Kings Gang Member #2``) so multi-NPC scenes route lip-sync per speaker."""
    roster: List[Dict[str, Any]] = []
    name_totals: Dict[str, int] = {}
    for raw in participants:
        if not isinstance(raw, Mapping):
            continue
        p = dict(raw)
        key = str(p.get("name") or "").strip().casefold()
        if key:
            name_totals[key] = name_totals.get(key, 0) + 1
        roster.append(p)
    name_seen: Dict[str, int] = {}
    for p in roster:
        key = str(p.get("name") or "").strip().casefold()
        base = str(p.get("name") or p.get("id") or "Resident").strip()
        if key and name_totals.get(key, 0) > 1:
            name_seen[key] = name_seen.get(key, 0) + 1
            p["label"] = f"{base} #{name_seen[key]}"
        else:
            p["label"] = base
    return roster


def register_participant_lookup(participant_by_key: Dict[str, Any], participant: Mapping[str, Any]) -> None:
    """Index a roster entry by id, instance ref, and prompt label (never overwrite duplicate bare names)."""
    if not isinstance(participant, Mapping):
        return
    pid = str(participant.get("id") or "").strip().casefold()
    if pid:
        participant_by_key[pid] = participant
    inst = str(participant.get("instance_id") or "").strip().casefold()
    if inst:
        participant_by_key[inst] = participant
    label = str(participant.get("label") or "").strip().casefold()
    if label:
        participant_by_key[label] = participant
    name = str(participant.get("name") or "").strip().casefold()
    if name and name == label:
        participant_by_key.setdefault(name, participant)


def parse_multi_speaker_lines(
    reply: str,
    participants: Sequence[Mapping[str, Any]],
    *,
    speaker_state: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """Resolve each line to a unique cast identity before synthesis or memory.
    
    State carries only an explicitly validated speaker between streaming chunks.
    An invalid label clears it. An unlabelled first line is allowed only for a
    uniquely identified one-actor roster; never assume the first face in a group.
    """
    roster = [p for p in participants if isinstance(p, Mapping) and str(p.get("id") or "").strip()]
    def norm(v: Any) -> str:
        return " ".join(str(v or "").split()).casefold()

    def base(v: Any) -> str:
        return norm(re.sub(r"\s*\([^)]*\)\s*", " ", str(v or "")))

    def route(p: Mapping[str, Any]) -> str:
        # Resolved daemon actor ids normally contain the unique runtime reference.
        # A duplicated base id cannot safely route a clone: require its live ref.
        pid = norm(p.get("id"))
        if sum(norm(q.get("id")) == pid for q in roster) > 1:
            return str(p.get("instance_id") or "").strip()
        return str(p.get("id") or "").strip()

    def unique(candidates):
        if len(candidates) != 1:
            return None
        p = candidates[0]
        rid = norm(route(p))
        return p if rid and sum(norm(route(q)) == rid for q in roster) == 1 else None

    def match(label):
        clean = norm(label)
        if not clean:
            return None
        # Match exact IDs and labels together. Ambiguous matches are terminal,
        # not an invitation to choose the first candidate or fuzzy-match it.
        exact = [p for p in roster if clean in {
            norm(p.get("label")), norm(p.get("name")), norm(p.get("id")),
            norm(p.get("instance_id")), norm(route(p))
        }]
        if exact:
            return unique(exact)
        base_matches = [p for p in roster if clean == base(p.get("name"))]
        if base_matches:
            return unique(base_matches)
        # Preserve the existing minor model-spelling repair only for an
        # isolated high-confidence candidate; generic fragments and ties fail.
        if len(clean.split()) < 2:
            return None
        scores = []
        for p in roster:
            name = norm(p.get("name"))
            if not name or len(name.split()) != len(clean.split()):
                continue
            ratio = difflib.SequenceMatcher(None, clean, name).ratio()
            scores.append((ratio, p))
        scores.sort(key=lambda item: item[0], reverse=True)
        if scores and scores[0][0] >= 0.88 and (len(scores) == 1 or scores[0][0] - scores[1][0] >= 0.08):
            return unique([scores[0][1]])
        return None

    def strip_prefix(text_val, p):
        out = str(text_val or "").strip()
        for label in (p.get("label"), p.get("name"), base(p.get("name")), route(p)):
            if label:
                out = re.sub(rf"^(?:\s*\[?{re.escape(str(label))}\]?\s*:\s*)+", "", out, flags=re.IGNORECASE).strip()
        return out.strip('"').strip()

    last = None
    if speaker_state and speaker_state[0]:
        last = unique([p for p in roster if norm(route(p)) == norm(speaker_state[0])])
    elif speaker_state is None or not speaker_state:
        if len(roster) == 1:
            last = unique(roster)
    dialogue = str(reply or "")
    labels = {str(p.get(k) or "").strip() for p in roster for k in ("label", "name", "id", "instance_id")}
    labels.discard("")
    if len(roster) > 1 and labels:
        choices = "|".join(re.escape(n) for n in sorted(labels, key=len, reverse=True))
        # Split known inline labels, plus explicit bracketed labels, for each
        # candidate to be independently checked. No arbitrary colon splitting.
        boundary = r"""([.!?]["')\]]*)[ \t]+(?=(?:\[?""" + "(?:" + choices + r")\]?|\[[^\]\r\n]{1,64}\])[ \t]*:)"
        dialogue = re.sub(boundary, r"\1\n", dialogue, flags=re.IGNORECASE)
    parsed: List[Dict[str, Any]] = []
    for raw_line in dialogue.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        found = _SPEAKER_LINE_RE.match(line)
        if found:
            label = (found.group(1) or found.group(2) or "").strip()
            candidate = match(label)
            if candidate is None:
                last = None
                print(f"[LISTEN DROP] Unknown or ambiguous speaker label: {label!r}")
                continue
            last = candidate
            spoken = strip_prefix(found.group(3), last)
        else:
            if last is None:
                print("[LISTEN DROP] Unlabelled line has no validated speaker.")
                continue
            spoken = strip_prefix(line.lstrip("-* ").strip().strip('"'), last)
        if spoken and last is not None:
            parsed.append({
                "speaker": str(last.get("name") or last.get("label") or route(last)).strip(),
                "speaker_id": route(last),
                "race": str(last.get("race") or ""),
                "gender": str(last.get("gender") or ""),
                "text": spoken,
            })
    if speaker_state is not None:
        speaker_state[:] = [route(last) if last is not None else ""]
    return parsed
