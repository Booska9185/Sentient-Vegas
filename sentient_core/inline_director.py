"""One spoken turn plus private direction, shared by the SE and Fallout 4 ports."""
import json
import re
from difflib import SequenceMatcher
import threading
import time

_pending = {}
_lock = threading.Lock()
_KINDS = {"grudge", "feud", "debt", "rivalry", "romance", "courtship", "friendship", "worry"}


def key(world, cell, cast):
    return (str(world), str(cell).casefold(), tuple(sorted(
        str(a.get("instance_id") or a.get("id") or a.get("name") or "").casefold() for a in cast)))


def choose(options):
    topics = [o["topic"] for o in options if o.get("topic", {}).get("a")]
    if not topics:
        return None
    def rank(t):
        data = t.get("data") or {}
        kind = t.get("kind")
        return (0 if kind == "player_joined" or data.get("continue") else
                1 if kind == "day" and data.get("routine") else
                2 if t.get("fact") and kind in ("event", "news", "observation") else
                3 if kind in ("exchange", "weather") else 4)
    return min(topics, key=rank)


def _clean(s, cap):
    if not isinstance(s, str):
        return ""
    return " ".join(s.split())[:cap]


def copied_dialogue(line, delivered):
    """Catch a verbatim sentence wrapped in a question or acknowledgment."""
    words = re.findall(r"[\w']+", line.casefold().replace("\u2019", "'"))
    if len(words) < 5:
        return False
    for entry in delivered[-6:]:
        previous = re.findall(r"[\w']+", str(entry.get("text", "")).casefold().replace("\u2019", "'"))
        if len(previous) < 5:
            continue
        copied = SequenceMatcher(None, words, previous, autojunk=False).find_longest_match().size
        if copied >= 5 and copied >= 0.60 * len(words) and copied >= 0.72 * len(previous):
            return True
    return False


def may_close(delivered, cast, continuing=False):
    if len(delivered) < (3 if continuing else max(3, len(cast) + 1)):
        return False
    spoke = {str(row.get("speaker") or "").casefold() for row in delivered}
    return continuing or all(str(n).casefold() in spoke for n in cast if n)


def prompt(step, cue="", story_cast=(), invalid=False, copied=False, may_end=False, adaptive=False):
    extra = ("\nOutput exactly one JSON object: "
             '{"say":"one short spoken line, no speaker name","direction":{"cue":"next turn intent, at most 10 words"}}. '
             "The say text is spoken now; the cue is private, only about how the next speaker responds. "
             "It cannot establish new events, history, locations, quests, or decisions as fact.")
    if adaptive:
        extra += ("\nIn direction also set end (a JSON boolean). "
                  + ("Set end true only if this reply naturally resolves the exchange and leaves no direct question "
                     "unanswered. Otherwise set end false."
                     if may_end else "Set end false; the exchange is still developing."))
        extra += (" Use an actual local detail, job, relationship, or visible condition if supplied. "
                  "Do not drift into generic danger, philosophical speeches, or talk about an unnamed issue.")
    if cue:
        extra += ("\nPrevious private cue (optional; follow the last actual line first, never quote the cue): "
                  + cue)
    if story_cast:
        extra += ('\nIf a genuinely fitting small storyline should be raised in a later beat, direction may also contain '
                  '"story":{"kind":"debt|rivalry|friendship|worry|feud|courtship",'
                  '"between":[1,2],"seed":"a short request or offer made now"}. Omit it otherwise. '
                  'Two different attendee numbers only, no invented past event: '
                  + "; ".join(f"{i+1} {name}" for i,name in enumerate(story_cast)))
    if invalid:
        extra += "\nThe last attempt was rejected. Return valid JSON with only one spoken line."
    extra += ("\nReply to the meaning of the last speaker's line, not its wording. "
              "Never quote or complete that sentence. Add a new reason, answer, or question.")
    if copied:
        extra += " Your last try copied a previous line. Start with your own point instead."
    return step + extra


def response_schema(with_story=False, adaptive=False):
    text = {"type": "string"}
    director_fields = {"cue": text}
    if adaptive:
        director_fields["end"] = {"type": "boolean"}
    if with_story:
        director_fields["story"] = {
            "type": "object",
            "properties": {
                "kind": text, "seed": text,
                "between": {"type": "array", "items": {"type": "integer"}},
            },
            "required": ["kind", "between", "seed"], "additionalProperties": False,
        }
    return {
        "type": "object",
        "properties": {
            "say": text,
            "direction": {
                "type": "object", "properties": director_fields,
                "required": ["cue", "end"] if adaptive else ["cue"], "additionalProperties": False,
            },
        },
        "required": ["say", "direction"], "additionalProperties": False,
    }


def parse(raw, adaptive=False):
    value = json.loads(raw.strip())
    if not isinstance(value, dict) or set(value) != {"say", "direction"}:
        shape = ",".join(sorted(k for k in ("say", "direction") if isinstance(value, dict) and k in value))
        raise ValueError(f"unexpected top-level fields (recognized: {shape or 'none'})")
    say, direction = value["say"], value["direction"]
    if (not isinstance(say, str) or not say.strip() or len(say) > 300
            or len(say.splitlines()) != 1 or not isinstance(direction, dict)
            or not isinstance(direction.get("cue"), str)):
        raise ValueError(f"invalid field types or speech length: say={type(say).__name__}, "
                         f"direction={type(direction).__name__}, cue="
                         f"{type(direction.get('cue')).__name__ if isinstance(direction, dict) else 'missing'}")
    if adaptive and type(direction.get("end")) is not bool:
        raise ValueError("missing or invalid end flag")
    return (say.strip(), " ".join(_clean(direction.get("cue"), 120).split()[:10]),
            direction.get("story"), direction.get("end") is True)


def validate_story(proposal, cast, options, big_event):
    offer = next((o for o in options if o.get("kind") == "new_story"), None)
    if not offer or not isinstance(proposal, dict):
        return None
    kind = _clean(proposal.get("kind"), 24).casefold()
    seed = _clean(proposal.get("seed"), 140)
    ids = proposal.get("between")
    if (kind not in _KINDS or not seed or big_event.search(seed) or not isinstance(ids, list)
            or len(ids) != 2 or any(type(i) is not int or not 1 <= i <= len(cast) for i in ids)
            or ids[0] == ids[1]):
        return None
    names = [cast[i-1] for i in ids]
    if not all(names) or len(set(names)) != 2:
        return None
    if kind == "rivalry" and not any(set(pair) == set(names) for pair in offer.get("rivals", ())):
        return None
    return {"kind": kind, "between": names, "seed": seed}


def remember_story(scene, story):
    if story:
        with _lock:
            if len(_pending) >= 16:
                _pending.pop(next(iter(_pending)))
            _pending[scene] = (time.monotonic(), story)


def take_story(scene, options):
    with _lock:
        item = _pending.pop(scene, None)
    offer = next((o for o in options if o.get("kind") == "new_story"), None)
    if not item or not offer or time.monotonic() - item[0] > 180:
        return None
    story = item[1]
    if story["kind"] == "rivalry" and not any(set(p) == set(story["between"]) for p in offer.get("rivals", ())):
        return None
    return story
