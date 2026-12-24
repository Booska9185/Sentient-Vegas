"""DM / Game Master Director for Sentient New Vegas.

Runs with <1ms deterministic latency on the dialogue hot path (0 extra GPU tokens)
to make New Vegas NPCs behave like true RPG characters under an active Game Master
rather than generic helpful chatbots:

- Reads campaign state (`dm_campaign_state`), active organic quests (`custom_quests`),
  regional `world_chronicle`, `player_legend`, and `npc_relationships` from SQLite.
- Produces a compact, KV-cache-friendly `## Game Master Direction` block injected once
  per conversation (or radiant group scene) giving each NPC concrete game-world agenda,
  boundaries, social stakes, and active quest / world pressure.
- Extracts deterministic, unforgettable permanent memories immediately on high-impact
  events (trades, gifts, refusals, disposition swings, quests, crimes, combat, spells,
  faction promotions, notes) so memories survive saves even after short conversations.
- Updates `world_chronicle`, `player_legend`, and `custom_quests` completion status.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
from typing import Any, Callable, Mapping, Sequence

import game_memory

from . import game_lore

_LISTEN_SCENE_LOCK = threading.Lock()
_LISTEN_SCENE_STATE: dict[str, dict[str, Any]] = {}

_FRESH_SCENE_BEATS: tuple[str, ...] = (
    "Open on the place they are standing and the work in front of them. Keep it ordinary and local.",
    "Open on a small argument about caps, food, water, or a chore, using only the people listed in the scene.",
    "Open on one speaker commenting on someone else who is actually present, and let the other answer.",
    "Open on a practical worry about the settlement they are in, not a crime plot or a journey.",
    "Open with a short favor or complaint tied to their jobs. Do not invent a gang, a shipment, or a conspiracy.",
    "Open on dry banter about the room, the hour, or a neighbor who is listed. Stay with what they can see.",
)

_CONTINUE_SCENE_BEATS: tuple[str, ...] = (
    "Escalate or twist the exchange with a sharper disagreement, a hushed revelation, or a concrete next step—do NOT repeat or rephrase anything just said.",
    "Push the conversation toward a practical decision, bargain, warning, or sly change of angle that raises the stakes without circling back.",
    "Bring out a hidden motive, second-hand rumor twist, or blunt pushback from another speaker to keep the exchange unpredictable and alive.",
    "Deliver a punchy payoff, wry concession, or parting remark that advances or cleanly lands the thread—zero filler or small talk.",
)

_FRESH_COMBAT_BEATS: tuple[str, ...] = (
    "Open a short back-and-forth between the listed fighters about the live threat; answer each other, vary cadence—not every line a scream.",
    "Open on quiet, tense coordination between allies in the cast while they keep fighting; never invent extra enemies.",
    "Open on a clear threat about the player only if telemetry marks them hostile—name the player, never call the player a raider ally.",
    "Open mid-fight banter that still feels natural (one sharp callout, one answer); no chore, sick, or mining talk.",
)

_CONTINUE_SCENE_BEATS: tuple[str, ...] = (
    "Escalate or twist the exchange with a sharper disagreement, a hushed revelation, or a concrete next step—do NOT repeat or rephrase anything just said.",
    "Push the conversation toward a practical decision, bargain, warning, or sly change of angle that raises the stakes without circling back.",
    "Bring out a hidden motive, second-hand rumor twist, or blunt pushback from another speaker to keep the exchange unpredictable and alive.",
    "Deliver a punchy payoff, wry concession, or parting remark that advances or cleanly lands the thread—zero filler or small talk.",
)

_CONTINUE_COMBAT_BEATS: tuple[str, ...] = (
    "Continue the same exchange: answer the previous line with a sharper callout or cover beat—do NOT repeat it.",
    "Let one fighter react, then the other answer with a concrete next step using only live combat facts.",
    "Land a punchy threat or wry combat remark tied to the live fight; never drift into chores, sick, quotas, or caps.",
)

_BARK_FALLBACK_CUES: tuple[str, ...] = (
    "Drop one sharp, grounded remark tied to your current chore, tired feet, stock, or a local wasteland annoyance.",
    "Let slip one brief in-character comment about local coin, neighbors, or the mood in the room—crisp and natural.",
    "Mutter one brief authentic wasteland observation about your work or the current hour without inviting a conversation.",
)

_BARK_COMBAT_CUES: tuple[str, ...] = (
    "Drop one fight-aware line grounded in live combat telemetry—threat or callout, natural voice, no chore/sick chatter.",
    "One brief combat remark about cover, the player threat, or your ally—never call the player a raider/crewmate.",
    "One authentic combat line about the firefight in front of you; never invent extra enemies or props.",
)


def _clip(text: Any, limit: int) -> str:
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 3)].rstrip() + "..."


def _role_agenda(target: Mapping[str, Any], player: Mapping[str, Any], cell: str) -> str:
    """Derive a concrete RPG behavioral agenda from the NPC's class, faction, and live state."""
    cls = str(target.get("class") or "").strip().lower()
    name = str(target.get("name") or "").strip().lower()
    disp = target.get("disposition")
    try:
        disp_val = int(disp) if disp is not None else None
    except (TypeError, ValueError):
        disp_val = None
    try:
        bounty = int(player.get("bounty") or 0)
    except (TypeError, ValueError):
        bounty = 0
    sneaking = player.get("is_sneaking") is True

    directives: list[str] = []

    if any(k in cls or k in name for k in ("guard", "sheriff", "security", "regulator", "soldier", "paladin", "knight")):
        if bounty > 0:
            directives.append(
                f"You are law enforcement and recognize the player carries an active {bounty}-cap bounty: "
                "challenge them sternly, demand surrender or fine, and use [CRIME:...] or [AI:COMBAT] if they resist or mock the law."
            )
        elif sneaking:
            directives.append(
                "You are law enforcement and spot the player skulking/crouching suspiciously: "
                "bark a sharp warning to stand up and state their business."
            )
        else:
            directives.append(
                "You are on duty keeping order: stay curt, watchful, and authoritative rather than chatty; "
                "warn off troublemakers and react to local crimes or threats."
            )
    elif any(k in cls for k in ("trader", "merchant", "vendor", "shopkeeper", "entrepreneur", "bartender", "barkeep", "mechanic", "scavenger", "caravan")):
        directives.append(
            "You run a business in the Mojave Wasteland: protect your caps and stock, haggle firmly, "
            "never give merchandise away free without earned trust or a real favor, and mention work/errands only when profitable."
        )
    elif any(k in cls for k in ("mayor", "councilor", "elder", "overseer", "star paladin", "colonel", "aristocrat")):
        directives.append(
            "You hold rank and status: expect deference, guard faction secrets, "
            "and test whether the player is useful before granting favors, tasks, or advancement."
        )
    elif any(k in cls for k in ("thief", "smuggler", "raider", "slaver", "mercenary", "chem dealer")):
        directives.append(
            "You live in the shadows: stay guarded, speak in veiled terms when others are nearby, "
            "value caps and leverage over idealism, and never confess crimes openly to strangers."
        )
    elif any(k in cls for k in ("preacher", "confessor", "priest", "doctor", "medic")):
        directives.append(
            "Your worldview is shaped by faith, medicine, or duty: judge the player's deeds morally, "
            "offer blessings or guidance to the worthy, and rebuke impiety or lawlessness."
        )
    elif any(k in cls for k in ("scientist", "scribe", "technician", "engineer", "scholar")):
        directives.append(
            "You are a scholar of the arcane or history: value knowledge, rare reagents, and discipline; "
            "only teach spells ([SPELL: ...]) or share deeper secrets when truly impressed or paid."
        )
    else:
        directives.append(
            "You are a local resident with your own daily worries, prejudices, and loyalties in "
            f"{cell or game_lore.place()}: speak from personal self-interest, local gossip, and survival."
        )

    if disp_val is not None:
        if disp_val <= 25:
            directives.append(
                "Your patience with the player is nearly gone: be hostile, terse, refuse favors, and threaten to end the talk or fight if pushed."
            )
        elif disp_val < 45:
            directives.append(
                "You distrust the player: stay skeptical, demand proof or payment up front, and push back against pushy requests."
            )
        elif disp_val >= 80:
            directives.append(
                "You genuinely trust the player: share candid secrets, warn them of local dangers, and consider accompanying or aiding them if asked."
            )

    if sneaking and not any("skulking" in d for d in directives):
        directives.append("Notice that the player is crouching/sneaking right in front of you and react suspiciously or amused.")

    return " ".join(directives)


def load_dm_snapshot(world_id: str, npc_id: str = "", active_cell: str = "") -> dict[str, Any]:
    """Read campaign state, active organic quests, world chronicle, legend, and NPC relationships."""
    snapshot: dict[str, Any] = {
        "dm_state": {
            "archetype": game_lore.CHRONICLER,
            "mood": "Grounded",
            "notes": "",
        },
        "active_quests": [],
        "chronicle": [],
        "legend": {},
        "relationships": [],
    }
    if not world_id:
        return snapshot

    db = game_memory.open_db(world_id)
    if not db:
        return snapshot
    try:
        cur = db.cursor()

        # 1. DM campaign state (with world_id fallback for self-healing)
        row = cur.execute(
            "SELECT archetype, mood, notes FROM dm_campaign_state ORDER BY (world_id = ?) DESC LIMIT 1",
            (world_id,),
        ).fetchone()
        if row:
            snapshot["dm_state"] = {
                "archetype": game_lore.chronicler_name(row[0]),
                "mood": row[1] or "Grounded",
                "notes": row[2] or "",
            }

        # 2. Active organic quests (prioritize ones given by this NPC or in this cell)
        q_rows = cur.execute(
            """SELECT quest_id, title, description, giver_npc_id, status, faction_id, location, stakes
                 FROM custom_quests
                WHERE status NOT IN ('completed', 'failed')
                ORDER BY (world_id = ?) DESC, created_at DESC LIMIT 12""",
            (world_id,),
        ).fetchall()
        npc_key = str(npc_id or "").strip().lower()
        cell_key = str(active_cell or "").strip().lower()
        quests: list[dict[str, Any]] = []
        for qid, title, desc, giver, status, faction, loc, stakes in q_rows:
            giver_low = str(giver or "").strip().lower()
            loc_low = str(loc or "").strip().lower()
            relevance = 0
            if npc_key and giver_low and (giver_low == npc_key or giver_low.rstrip("0") == npc_key.rstrip("0")):
                relevance = 3
            elif cell_key and loc_low and (cell_key in loc_low or loc_low in cell_key):
                relevance = 2
            else:
                relevance = 1
            quests.append({
                "quest_id": qid,
                "title": title or "",
                "description": desc or "",
                "giver_npc_id": giver or "",
                "status": status or "offered",
                "faction_id": faction or "",
                "location": loc or "",
                "stakes": stakes or "",
                "_rel": relevance,
            })
        quests.sort(key=lambda item: item["_rel"], reverse=True)
        snapshot["active_quests"] = quests[:5]

        # 3. Recent world chronicle entries
        c_rows = cur.execute(
            """SELECT event_text, scope FROM world_chronicle
                ORDER BY (world_id = ?) DESC, generated_at DESC LIMIT 5""",
            (world_id,),
        ).fetchall()
        snapshot["chronicle"] = [str(r[0]).strip() for r in c_rows if r and str(r[0] or "").strip()]

        # 4. Player legend
        l_row = cur.execute(
            "SELECT legend_json FROM player_legend ORDER BY (world_id = ?) DESC, updated_at DESC LIMIT 1",
            (world_id,),
        ).fetchone()
        if l_row and l_row[0]:
            try:
                parsed_leg = json.loads(l_row[0])
                if isinstance(parsed_leg, dict):
                    snapshot["legend"] = parsed_leg
            except Exception:
                pass

        # 5. NPC relationships involving this NPC
        if npc_key:
            r_rows = cur.execute(
                """SELECT npc_a, npc_b, disposition_delta, relationship_type
                     FROM npc_relationships
                    WHERE lower(npc_a) = ? OR lower(npc_b) = ?
                    LIMIT 6""",
                (npc_key, npc_key),
            ).fetchall()
            for a, b, delta, rtype in r_rows:
                other = b if str(a).lower() == npc_key else a
                snapshot["relationships"].append({
                    "other": str(other),
                    "delta": int(delta or 0),
                    "type": str(rtype or "neutral"),
                })
    except Exception as exc:
        print(f"[DM DIRECTOR WARNING] Failed to load DM snapshot: {exc}")
    finally:
        db.close()

    # Also merge organic_quests.json if present (keeps Control Panel quests visible to NPCs)
    try:
        q_json = os.path.join(game_memory.get_world_dir(world_id), "organic_quests.json")
        if os.path.exists(q_json):
            with open(q_json, "r", encoding="utf-8", errors="ignore") as qf:
                loaded = json.load(qf)
            if isinstance(loaded, list):
                known_titles = {str(q.get("title") or "").strip().lower() for q in snapshot["active_quests"]}
                for item in loaded:
                    if not isinstance(item, dict):
                        continue
                    st = str(item.get("status") or "offered").lower()
                    title = str(item.get("title") or "").strip()
                    if st in ("completed", "failed") or not title or title.lower() in known_titles:
                        continue
                    known_titles.add(title.lower())
                    objs = item.get("objectives") or []
                    desc = "; ".join(str(x) for x in objs if str(x).strip()) if isinstance(objs, list) else str(objs)
                    snapshot["active_quests"].append({
                        "quest_id": str(item.get("quest_id") or ""),
                        "title": title,
                        "description": desc,
                        "giver_npc_id": str(item.get("giver_entity_id") or item.get("giver_npc_id") or ""),
                        "status": st,
                        "faction_id": str(item.get("faction_id") or ""),
                        "location": str(item.get("location") or ""),
                        "stakes": str(item.get("stakes") or ""),
                        "_rel": 2,
                    })
                snapshot["active_quests"] = snapshot["active_quests"][:5]
    except Exception:
        pass

    return snapshot


def build_dm_direction(
    world_id: str,
    speaker_id: str,
    speaker_name: str,
    observation: Mapping[str, Any],
    *,
    is_creature: bool = False,
) -> str:
    """Build a compact Game Master direction block for 1-on-1 NPC/creature dialogue."""
    target = observation.get("target") if isinstance(observation.get("target"), Mapping) else {}
    player = observation.get("player") if isinstance(observation.get("player"), Mapping) else {}
    location = observation.get("location") if isinstance(observation.get("location"), Mapping) else {}
    cell = str(location.get("cell") or player.get("cell") or "").strip()

    if is_creature:
        return (
            "- RPG INSTINCT: Act like a real Mojave Wasteland creature with territory, hunger, and instincts—never like a polite assistant. "
            "Threaten, hunt, flee ([AI:FLEE]), attack ([AI:COMBAT]), or cautiously follow ([AI:FOLLOW]) if tamed or bribed with food."
        )

    snap = load_dm_snapshot(world_id, npc_id=speaker_id, active_cell=cell)
    dm_state = snap["dm_state"]
    lines: list[str] = [
        "- ANTI-CHATBOT RPG RULE: You are a living Fallout: New Vegas game character with your own self-interest, limits, and agenda—"
        "NEVER act like a helpful customer-service chatbot. Never ask 'How can I help you today?' or eagerly obey absurd requests. "
        "Push back, bargain, demand coin or favors, hold grudges from permanent memories, and trigger real gameplay consequences via trailing tags when earned.",
        f"- ROLE AGENDA: {_role_agenda(target, player, cell)}",
    ]

    mood = str(dm_state.get("mood") or "").strip()
    notes = str(dm_state.get("notes") or "").strip()
    if notes and not game_lore.is_default_notes(notes):
        lines.append(f"- CAMPAIGN TONE ({mood or 'Grounded'}): {_clip(notes, 240)}")
    elif mood and mood.lower() not in ("immersive", "grounded", "neutral"):
        lines.append(f"- CAMPAIGN TONE: {mood}.")

    active_quests = snap["active_quests"]
    if active_quests:
        npc_key = str(speaker_id or "").strip().lower().rstrip("0")
        q_bits: list[str] = []
        for q in active_quests[:3]:
            title = q.get("title") or "Local Task"
            desc = _clip(q.get("description") or q.get("stakes") or "", 110)
            giver = str(q.get("giver_npc_id") or "").strip()
            is_mine = bool(npc_key and giver.lower().rstrip("0") == npc_key)
            owner_tag = "YOUR TASK" if is_mine else f"from {giver or 'local rumor'}"
            q_bits.append(f"'{title}' ({owner_tag}{': ' + desc if desc else ''})")
        lines.append(
            "- ACTIVE LOCAL QUESTS: "
            + "; ".join(q_bits)
            + ". Track progress naturally; if the player completes your task, reward them ([GIVE_ITEM: ...]) and append [QUEST_COMPLETE: Task Title]."
        )

    chronicle = snap["chronicle"]
    if chronicle:
        lines.append("- WORD ON THE STREET: " + " | ".join(_clip(c, 120) for c in chronicle[:2]))

    legend = snap["legend"]
    if isinstance(legend, dict):
        deeds = legend.get("notable_deeds") or []
        title_str = str(legend.get("epithet") or "").strip()
        if title_str or deeds:
            leg_parts = []
            if title_str:
                leg_parts.append(f"Known locally as '{title_str}'")
            if isinstance(deeds, list) and deeds:
                leg_parts.append("; ".join(_clip(d, 90) for d in deeds[-2:]))
            lines.append("- PLAYER REPUTATION IN WORLD: " + " — ".join(leg_parts) + ".")

    rels = snap["relationships"]
    if rels:
        rel_strs = [f"{r['other']} ({r['type']})" for r in rels[:3]]
        lines.append("- PERSONAL TIES: " + ", ".join(rel_strs) + ".")

    return "\n".join(lines)


def _world_key(world_id: str | None) -> str:
    return str(world_id or "default").strip() or "default"


def _default_listen_state() -> dict[str, Any]:
    return {
        "last_group_key": (),
        "last_mode": "",
        "consecutive_rounds": 0,
        "conversations_since_last_bark": 0,
        "recent_groups": [],
        "recent_beats": [],
        "recent_bark_ids": [],
        "turn_counter": 0,
    }


def reset_listen_scene_history(world_id: str | None = None) -> None:
    """Clear tracked listen-scene casting history for one world or all worlds."""
    with _LISTEN_SCENE_LOCK:
        if world_id is None:
            _LISTEN_SCENE_STATE.clear()
        else:
            _LISTEN_SCENE_STATE.pop(_world_key(world_id), None)


def _npc_id_key(entity: Mapping[str, Any]) -> str:
    return str(entity.get("id") or entity.get("npc_id") or "").strip().lower()


def creature_speech_allows(entity: Mapping[str, Any]) -> bool:
    """CREATURE_SPEECH toggle. Default ``all`` is ON: every creature speaks English.

    Players change it in the Web Control Panel Settings tab. The value is stored in
    the game ``.env`` and copied to ``Data/NVSE/Plugins/Sentient/config/gameplay.json``.
    ``sentient`` keeps robots and intelligent creatures. ``none`` turns creature speech off.
    """
    from . import gameplay

    mode = gameplay.get("CREATURE_SPEECH")
    if mode == "all":
        return True
    stats = entity.get("stats") if isinstance(entity.get("stats"), Mapping) else {}
    entity_type = str(
        entity.get("entity_type") or entity.get("entityType") or entity.get("type")
        or stats.get("entity_type") or "NPC"
    )
    return gameplay.creature_can_talk(
        entity_type=entity_type,
        record_id=str(entity.get("id") or entity.get("record_id") or ""),
        name=str(entity.get("name") or ""),
        creature_type=str(entity.get("creature_type") or stats.get("creature_type") or ""),
        mode=mode,
    )


def _is_valid_listen_actor(entity: Any) -> bool:
    if not isinstance(entity, Mapping):
        return False
    eid = _npc_id_key(entity)
    if not eid or eid in ("player", "narrator"):
        return False
    if entity.get("is_dead") is True or entity.get("dead") is True:
        return False
    if not creature_speech_allows(entity):
        return False
    return True


def _normalize_group(raw_group: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_group, Sequence) or isinstance(raw_group, (str, bytes)):
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_group:
        if not _is_valid_listen_actor(item):
            continue
        eid = _npc_id_key(item)
        if eid in seen:
            continue
        seen.add(eid)
        out.append(_merge_actor_telemetry(item, {}))
        if len(out) >= 5:
            break
    return out


def _group_key(group: Sequence[Mapping[str, Any]]) -> tuple[str, ...]:
    return tuple(sorted({_npc_id_key(p) for p in group if _npc_id_key(p)}))


def _actor_distance(actor: Mapping[str, Any]) -> float:
    val = actor.get("distance_to_player")
    if val is None:
        val = actor.get("distance")
    try:
        dist = float(val)
        return dist if dist >= 0 else 99999.0
    except (TypeError, ValueError):
        return 99999.0


def _group_min_distance(group: Sequence[Mapping[str, Any]]) -> float:
    if not group:
        return 99999.0
    return min(_actor_distance(p) for p in group)


def _collect_candidate_groups(
    participants: Sequence[Mapping[str, Any]],
    candidate_groups: Sequence[Sequence[Mapping[str, Any]]] | None,
) -> tuple[list[dict[str, Any]], list[list[dict[str, Any]]]]:
    primary_group = _normalize_group(participants)
    valid_groups: list[list[dict[str, Any]]] = []
    seen_keys: set[tuple[str, ...]] = set()

    if len(primary_group) >= 2:
        pkey = _group_key(primary_group)
        if pkey:
            seen_keys.add(pkey)
            valid_groups.append(primary_group)

    if isinstance(candidate_groups, Sequence) and not isinstance(candidate_groups, (str, bytes)):
        for raw_g in candidate_groups:
            norm = _normalize_group(raw_g)
            if len(norm) < 2:
                continue
            gkey = _group_key(norm)
            if gkey and gkey not in seen_keys:
                seen_keys.add(gkey)
                valid_groups.append(norm)

    return primary_group, valid_groups


def _merge_actor_telemetry(base: Mapping[str, Any], extra: Mapping[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for field in (
        "id", "name", "type", "race", "gender", "class", "faction", "disposition",
        "distance_to_player", "distance", "los_to_player", "detected_player",
        "line_of_sight", "detection", "cell", "level",
    ):
        if merged.get(field) is None and extra.get(field) is not None:
            merged[field] = extra[field]
    if merged.get("distance_to_player") is None and merged.get("distance") is not None:
        merged["distance_to_player"] = merged["distance"]
    if merged.get("los_to_player") is None and isinstance(merged.get("line_of_sight"), Mapping):
        los_obj = merged["line_of_sight"]
        if los_obj.get("available") is not False and isinstance(los_obj.get("visible"), bool):
            merged["los_to_player"] = los_obj["visible"]
    if merged.get("detected_player") is None and isinstance(merged.get("detection"), Mapping):
        det_obj = merged["detection"]
        if det_obj.get("available") is not False and isinstance(det_obj.get("detected"), bool):
            merged["detected_player"] = det_obj["detected"]
    return merged


# A solo remark is available only in the absence of a group in earshot.
BARK_MAX_UNITS = 1200.0


def _collect_bark_candidates(
    primary_group: Sequence[Mapping[str, Any]],
    valid_groups: Sequence[Sequence[Mapping[str, Any]]],
    nearby_entities: Sequence[Mapping[str, Any]] | None,
    current_key: tuple[str, ...],
    recent_bark_ids: Sequence[str],
) -> list[dict[str, Any]]:
    if len(primary_group) >= 2 or any(len(group) >= 2 for group in valid_groups):
        return []
    by_id: dict[str, dict[str, Any]] = {}

    def _add_actor(raw: Any) -> None:
        if not _is_valid_listen_actor(raw):
            return
        etype = str(raw.get("type") or "NPC").strip().lower()
        if etype in ("door", "container", "activator", "static", "item", "weapon", "armor", "book"):
            return
        eid = _npc_id_key(raw)
        if BARK_MAX_UNITS < _actor_distance(raw) < 99990.0:
            return  # out of earshot
        if eid in by_id:
            by_id[eid] = _merge_actor_telemetry(by_id[eid], raw)
        else:
            by_id[eid] = _merge_actor_telemetry(raw, {})

    for p in primary_group:
        _add_actor(p)
    for g in valid_groups:
        for p in g:
            _add_actor(p)
    if isinstance(nearby_entities, Sequence) and not isinstance(nearby_entities, (str, bytes)):
        for ent in nearby_entities:
            _add_actor(ent)

    current_set = set(current_key)
    recent_list = list(recent_bark_ids)

    def _bark_sort_key(actor: dict[str, Any]) -> tuple[int, int, int, float]:
        eid = _npc_id_key(actor)
        in_current = 1 if eid in current_set else 0
        try:
            recency = recent_list.index(eid)
        except ValueError:
            recency = -1
        dist = _actor_distance(actor)
        is_close_fresh = 0 if (recency == -1 and dist <= 350.0) else 1
        return (is_close_fresh, in_current, recency, dist)

    ranked = sorted(by_id.values(), key=_bark_sort_key)
    return ranked[:8]


def _pick_fresh_beat(
    pool: Sequence[str],
    recent_beats: Sequence[str],
    turn_counter: int,
    *,
    snap: Mapping[str, Any] | None = None,
) -> tuple[str, str]:
    chosen_idx = turn_counter % len(pool)
    for offset in range(len(pool)):
        idx = (turn_counter + offset) % len(pool)
        tag = f"pool:{len(pool)}:{idx}"
        if tag not in recent_beats:
            chosen_idx = idx
            break
    beat = pool[chosen_idx]
    beat_tag = f"pool:{len(pool)}:{chosen_idx}"

    if snap:
        extras: list[str] = []
        quests = snap.get("active_quests") or []
        if quests and isinstance(quests[0], Mapping) and quests[0].get("title"):
            extras.append(f"Tie naturally into local business like '{_clip(quests[0]['title'], 60)}' if relevant.")
        chron = snap.get("chronicle") or []
        if chron and str(chron[0]).strip():
            extras.append(f"Word around town: {_clip(chron[0], 100)}.")
        if extras:
            beat = f"{beat} {' '.join(extras)}"
    return beat, beat_tag


def _commit_listen_scene_state(
    world_id: str,
    *,
    mode: str,
    scene_action: str,
    chosen_group: Sequence[Mapping[str, Any]],
    bark_actor: Mapping[str, Any] | None,
    scene_round: int,
    beat_tag: str = "",
) -> None:
    wkey = _world_key(world_id)
    with _LISTEN_SCENE_LOCK:
        state = _LISTEN_SCENE_STATE.setdefault(wkey, _default_listen_state())
        state["turn_counter"] = int(state.get("turn_counter") or 0) + 1
        if beat_tag:
            rb = list(state.get("recent_beats") or [])
            rb.append(beat_tag)
            state["recent_beats"] = rb[-6:]

        if mode == "bark":
            state["last_mode"] = "bark"
            state["consecutive_rounds"] = 0
            state["conversations_since_last_bark"] = 0
            if bark_actor:
                bid = _npc_id_key(bark_actor)
                if bid:
                    rbarks = [x for x in (state.get("recent_bark_ids") or []) if x != bid]
                    rbarks.append(bid)
                    state["recent_bark_ids"] = rbarks[-6:]
            return

        gkey = _group_key(chosen_group)
        state["last_mode"] = "conversation"
        state["last_group_key"] = gkey
        state["consecutive_rounds"] = max(1, int(scene_round or 1))
        state["conversations_since_last_bark"] = int(state.get("conversations_since_last_bark") or 0) + 1
        if gkey:
            rg = [g for g in (state.get("recent_groups") or []) if g != gkey]
            rg.append(gkey)
            state["recent_groups"] = rg[-6:]


def _read_listen_state_snapshot(world_id: str) -> dict[str, Any]:
    wkey = _world_key(world_id)
    with _LISTEN_SCENE_LOCK:
        st = _LISTEN_SCENE_STATE.get(wkey)
        if not st:
            return _default_listen_state()
        return {
            "last_group_key": tuple(st.get("last_group_key") or ()),
            "last_mode": str(st.get("last_mode") or ""),
            "consecutive_rounds": int(st.get("consecutive_rounds") or 0),
            "conversations_since_last_bark": int(st.get("conversations_since_last_bark") or 0),
            "recent_groups": list(st.get("recent_groups") or []),
            "recent_beats": list(st.get("recent_beats") or []),
            "recent_bark_ids": list(st.get("recent_bark_ids") or []),
            "turn_counter": int(st.get("turn_counter") or 0),
        }


def choose_listen_scene(
    world_id: str,
    participants: Sequence[Mapping[str, Any]],
    *,
    candidate_groups: Sequence[Sequence[Mapping[str, Any]]] | None = None,
    nearby_entities: Sequence[Mapping[str, Any]] | None = None,
    previous_participants: Sequence[str] | None = None,
    active_cell: str = "",
    is_continue: bool = False,
    scene_round: int = 1,
    is_radiant: bool = False,
    player_can_be_included: bool = False,
    recently_detected_by: Sequence[str] | None = None,
    in_combat: bool = False,
) -> dict[str, Any]:
    """Deterministic <1ms DM fallback selector for [L] listening and ambient barks."""
    primary_group, valid_groups = _collect_candidate_groups(participants, candidate_groups)
    state = _read_listen_state_snapshot(world_id)
    last_group_key: tuple[str, ...] = state["last_group_key"]
    last_mode: str = state["last_mode"]
    state_rounds: int = state["consecutive_rounds"]
    recent_groups: list[tuple[str, ...]] = state["recent_groups"]
    recent_beats: list[str] = state["recent_beats"]
    recent_bark_ids: list[str] = state["recent_bark_ids"]
    turn_counter: int = state["turn_counter"]

    if primary_group:
        current_key = _group_key(primary_group)
    elif previous_participants:
        current_key = tuple(sorted({str(x).strip().lower() for x in previous_participants if str(x).strip()}))
    else:
        current_key = ()

    if is_continue:
        if current_key and current_key == last_group_key and state_rounds > 0:
            prior_rounds = state_rounds
        elif last_mode == "bark":
            prior_rounds = 0
        else:
            prior_rounds = max(0, int(scene_round or 1))
    else:
        prior_rounds = state_rounds if (current_key and current_key == last_group_key and state_rounds > 0) else 0

    def _group_freshness_key(g: Sequence[Mapping[str, Any]]) -> tuple[int, float]:
        gk = _group_key(g)
        try:
            recency = recent_groups.index(gk)
        except ValueError:
            recency = -1
        return (recency, _group_min_distance(g))

    alt_groups = sorted(
        [g for g in valid_groups if _group_key(g) != current_key],
        key=_group_freshness_key,
    )
    bark_candidates = _collect_bark_candidates(
        primary_group, valid_groups, nearby_entities, current_key, recent_bark_ids
    )
    snap = load_dm_snapshot(world_id, active_cell=active_cell)

    # 1. No valid 2+ NPC group exists -> solo bark when allowed
    if not valid_groups:
        if not is_radiant and bark_candidates:
            actor = bark_candidates[0]
            beat, btag = _pick_fresh_beat(_BARK_COMBAT_CUES if in_combat else _BARK_FALLBACK_CUES, recent_beats, turn_counter)
            _commit_listen_scene_state(
                world_id,
                mode="bark",
                scene_action="bark",
                chosen_group=(),
                bark_actor=actor,
                scene_round=0,
                beat_tag=btag,
            )
            return {
                "mode": "bark",
                "scene_action": "bark",
                "participants": [],
                "fallback_participants": primary_group[:5],
                "bark_actor": actor,
                "is_continue": False,
                "scene_round": 0,
                "dm_beat": beat,
                "dm_source": "deterministic",
            }
        beat, btag = _pick_fresh_beat(_FRESH_COMBAT_BEATS if in_combat else _FRESH_SCENE_BEATS, recent_beats, turn_counter, snap=snap)
        _commit_listen_scene_state(
            world_id,
            mode="conversation",
            scene_action="new_scene",
            chosen_group=primary_group[:5],
            bark_actor=None,
            scene_round=1,
            beat_tag=btag,
        )
        return {
            "mode": "conversation",
            "scene_action": "new_scene",
            "participants": primary_group[:5],
            "fallback_participants": primary_group[:5],
            "bark_actor": None,
            "is_continue": False,
            "scene_round": 1,
            "dm_beat": beat,
            "dm_source": "deterministic",
        }

    # 2. Continuing an active [L] listen loop
    if is_continue:
        if last_mode == "bark":
            # Never bark twice back-to-back when a 2+ NPC group is waiting
            chosen = alt_groups[0] if alt_groups else valid_groups[0]
            action = "switch_group" if _group_key(chosen) != current_key else "new_scene"
            beat, btag = _pick_fresh_beat(_FRESH_COMBAT_BEATS if in_combat else _FRESH_SCENE_BEATS, recent_beats, turn_counter, snap=snap)
            _commit_listen_scene_state(
                world_id,
                mode="conversation",
                scene_action=action,
                chosen_group=chosen[:5],
                bark_actor=None,
                scene_round=1,
                beat_tag=btag,
            )
            return {
                "mode": "conversation",
                "scene_action": action,
                "participants": chosen[:5],
                "fallback_participants": chosen[:5],
                "bark_actor": None,
                "is_continue": False,
                "scene_round": 1,
                "dm_beat": beat,
                "dm_source": "deterministic",
            }

        # Combat: stick with the same pair longer so talk stays a back-and-forth, not thrashy pair swaps.
        if prior_rounds >= 6 and alt_groups and not in_combat:
            chosen = alt_groups[0]
            beat, btag = _pick_fresh_beat(_FRESH_SCENE_BEATS, recent_beats, turn_counter, snap=snap)
            _commit_listen_scene_state(
                world_id,
                mode="conversation",
                scene_action="switch_group",
                chosen_group=chosen[:5],
                bark_actor=None,
                scene_round=1,
                beat_tag=btag,
            )
            return {
                "mode": "conversation",
                "scene_action": "switch_group",
                "participants": chosen[:5],
                "fallback_participants": chosen[:5],
                "bark_actor": None,
                "is_continue": False,
                "scene_round": 1,
                "dm_beat": beat,
                "dm_source": "deterministic",
            }

        chosen = primary_group if len(primary_group) >= 2 else valid_groups[0]
        next_round = max(2, prior_rounds + 1)
        beat, btag = _pick_fresh_beat(_CONTINUE_COMBAT_BEATS if in_combat else _CONTINUE_SCENE_BEATS, recent_beats, turn_counter, snap=snap)
        _commit_listen_scene_state(
            world_id,
            mode="conversation",
            scene_action="continue",
            chosen_group=chosen[:5],
            bark_actor=None,
            scene_round=next_round,
            beat_tag=btag,
        )
        return {
            "mode": "conversation",
            "scene_action": "continue",
            "participants": chosen[:5],
            "fallback_participants": chosen[:5],
            "bark_actor": None,
            "is_continue": True,
            "scene_round": next_round,
            "dm_beat": beat,
            "dm_source": "deterministic",
        }

    # 3. Fresh listen start (not is_continue). Combat prefers sticking with the same nearby pair.
    if alt_groups and current_key == last_group_key and state_rounds >= 6 and not in_combat:
        chosen = alt_groups[0]
        action = "switch_group"
    else:
        chosen = primary_group if len(primary_group) >= 2 else valid_groups[0]
        action = "new_scene"
    beat, btag = _pick_fresh_beat(_FRESH_COMBAT_BEATS if in_combat else _FRESH_SCENE_BEATS, recent_beats, turn_counter, snap=snap)
    _commit_listen_scene_state(
        world_id,
        mode="conversation",
        scene_action=action,
        chosen_group=chosen[:5],
        bark_actor=None,
        scene_round=1,
        beat_tag=btag,
    )
    return {
        "mode": "conversation",
        "scene_action": action,
        "participants": chosen[:5],
        "fallback_participants": chosen[:5],
        "bark_actor": None,
        "is_continue": False,
        "scene_round": 1,
        "dm_beat": beat,
        "dm_source": "deterministic",
    }


def _extract_recent_transcript_lines(
    recent_transcript: Sequence[Mapping[str, Any]] | None,
    *,
    max_lines: int = 8,
) -> list[str]:
    if not recent_transcript:
        return []
    lines: list[str] = []
    for entry in recent_transcript:
        if isinstance(entry, Mapping):
            role = str(entry.get("role") or "").strip().lower()
            if role not in ("model", "assistant"):
                continue
            raw_text = str(entry.get("text") or "")
        else:
            raw_text = str(entry or "")
        for ln in raw_text.splitlines():
            clean = " ".join(ln.split()).strip()
            if clean:
                lines.append(_clip(clean, 145))
    return lines[-max_lines:]


def _parse_dm_director_json(raw_text: str) -> dict[str, Any] | None:
    if not raw_text:
        return None
    cleaned = re.sub(r"<(?:thought|think)>.*?</(?:thought|think)>", "", str(raw_text), flags=re.DOTALL | re.IGNORECASE).strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    if not cleaned:
        return None

    for candidate in (cleaned,):
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass

    first = cleaned.find("{")
    last = cleaned.rfind("}")
    if first != -1 and last > first:
        try:
            obj = json.loads(cleaned[first : last + 1])
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass

    # Safe recovery if max_tokens clipped the closing quote/brace on a valid DM JSON prefix
    if first != -1:
        snippet = cleaned[first:]
        act_m = re.search(r'"action"\s*:\s*"(continue|switch_group|new_scene|bark|ambient_bark)"', snippet, flags=re.IGNORECASE)
        if act_m:
            recovered: dict[str, Any] = {"action": act_m.group(1).lower()}
            idx_m = re.search(r'"group_index"\s*:\s*(\d+)', snippet)
            if idx_m:
                recovered["group_index"] = int(idx_m.group(1))
            npc_m = re.search(r'"npc_id"\s*:\s*"([^"]*)"', snippet)
            if npc_m:
                recovered["npc_id"] = npc_m.group(1)
            dir_m = re.search(r'"direction"\s*:\s*"((?:\\.|[^"\\])*)', snippet)
            if dir_m:
                raw_dir = dir_m.group(1).replace('\\"', '"').replace("\\n", " ").strip()
                recovered["direction"] = raw_dir.rstrip(" ,;:-")
            return recovered
    return None


def _scene_director_error(reason: str) -> dict[str, Any]:
    msg = f"Scene director failed to plan nearby conversation: {reason}"
    print(f"[DM DIRECTOR ERROR] {msg}")
    return {
        "mode": "error",
        "scene_action": "error",
        "error": msg,
        "participants": [],
        "fallback_participants": [],
        "bark_actor": None,
        "is_continue": False,
        "scene_round": 0,
        "dm_beat": "",
        "dm_source": "error",
    }


def direct_listen_scene(
    world_id: str,
    participants: Sequence[Mapping[str, Any]],
    *,
    llm_call: Callable[[str, str], str] | None = None,
    candidate_groups: Sequence[Sequence[Mapping[str, Any]]] | None = None,
    nearby_entities: Sequence[Mapping[str, Any]] | None = None,
    previous_participants: Sequence[str] | None = None,
    recent_transcript: Sequence[Mapping[str, Any]] | None = None,
    active_cell: str = "",
    weather: str = "",
    game_time: str = "",
    is_continue: bool = False,
    scene_round: int = 1,
    is_radiant: bool = False,
    player_can_be_included: bool = False,
    recently_detected_by: Sequence[str] | None = None,
    canon_lookup: Callable[[str, str], Mapping[str, Any] | None] | None = None,
    in_combat: bool = False,
) -> dict[str, Any]:
    """AI Dungeon Master live scene casting & dramatic direction.

    Uses the LLM itself (JSON output) to evaluate transcript momentum, canon hooks,
    campaign state, and all candidate NPC groups in the cell—with NO arbitrary round cap.
    When `llm_call` is provided, any LLM failure, empty response, or invalid JSON/action
    logs `[DM DIRECTOR ERROR]` (never silent) and then falls back to the deterministic
    speaker selection, as the Morrowind reference does, so nearby NPCs keep talking while the
    model is down. The result carries `director_error` and `dm_source="fallback"`.
    """
    if llm_call is None:
        return choose_listen_scene(
            world_id,
            participants,
            candidate_groups=candidate_groups,
            nearby_entities=nearby_entities,
            previous_participants=previous_participants,
            active_cell=active_cell,
            is_continue=is_continue,
            scene_round=scene_round,
            is_radiant=is_radiant,
            player_can_be_included=player_can_be_included,
            recently_detected_by=recently_detected_by,
        )

    def _model_failed(reason: str) -> dict[str, Any]:
        print(f"[DM DIRECTOR ERROR] Scene director failed to plan nearby conversation: {reason} "
              "- using the deterministic scene choice instead")
        result = choose_listen_scene(
            world_id,
            participants,
            candidate_groups=candidate_groups,
            nearby_entities=nearby_entities,
            previous_participants=previous_participants,
            active_cell=active_cell,
            is_continue=is_continue,
            scene_round=scene_round,
            is_radiant=is_radiant,
            player_can_be_included=player_can_be_included,
            recently_detected_by=recently_detected_by,
        )
        if isinstance(result, dict):
            result["director_error"] = reason
            result["dm_source"] = "fallback"
        return result

    primary_group, valid_groups = _collect_candidate_groups(participants, candidate_groups)
    state = _read_listen_state_snapshot(world_id)
    last_group_key: tuple[str, ...] = state["last_group_key"]
    last_mode: str = state["last_mode"]
    state_rounds: int = state["consecutive_rounds"]
    recent_groups: list[tuple[str, ...]] = state["recent_groups"]
    recent_bark_ids: list[str] = state["recent_bark_ids"]

    if primary_group:
        current_key = _group_key(primary_group)
    elif previous_participants:
        current_key = tuple(sorted({str(x).strip().lower() for x in previous_participants if str(x).strip()}))
    else:
        current_key = ()

    if is_continue:
        if current_key and current_key == last_group_key and state_rounds > 0:
            prior_rounds = state_rounds
        elif last_mode == "bark":
            prior_rounds = 0
        else:
            prior_rounds = max(0, int(scene_round or 1))
    else:
        prior_rounds = state_rounds if (current_key and current_key == last_group_key and state_rounds > 0) else 0

    bark_candidates = _collect_bark_candidates(
        primary_group, valid_groups, nearby_entities, current_key, recent_bark_ids
    )
    if not valid_groups and not bark_candidates:
        return _scene_director_error("no eligible speakers nearby")

    snap = load_dm_snapshot(world_id, active_cell=active_cell)
    dm_state = snap["dm_state"]
    transcript_lines = _extract_recent_transcript_lines(recent_transcript, max_lines=8)

    def _short_canon(actor: Mapping[str, Any]) -> str:
        if canon_lookup is None:
            return ""
        try:
            canon = canon_lookup(str(actor.get("id") or ""), str(actor.get("name") or "")) or {}
        except Exception:
            return ""
        if not isinstance(canon, Mapping):
            return ""
        home = str(canon.get("home_details") or "").strip()
        if home:
            return _clip(home, 85)
        facts = canon.get("canon_facts")
        if isinstance(facts, list) and facts:
            return _clip(facts[0], 85)
        if isinstance(facts, str) and facts.strip():
            return _clip(facts, 85)
        return ""

    # Build compact, information-dense DM briefing
    briefing: list[str] = [
        f"Location: {active_cell or game_lore.place()}"
        + (f" | Weather: {weather}" if weather else "")
        + (f" | Time: {game_time}" if game_time else ""),
        f"DM Archetype: {game_lore.chronicler_name(dm_state.get('archetype'))} | Mood: {dm_state.get('mood', 'Grounded')}",
    ]
    notes = str(dm_state.get("notes") or "").strip()
    if notes and not game_lore.is_default_notes(notes):
        briefing.append(f"Campaign Notes: {_clip(notes, 180)}")
    if snap["chronicle"]:
        briefing.append("Recent Chronicle: " + " | ".join(_clip(c, 95) for c in snap["chronicle"][:3]))
    if snap["active_quests"]:
        q_list = [
            f"'{_clip(q.get('title'), 50)}' (by {q.get('giver_npc_id') or 'local'})"
            for q in snap["active_quests"][:3]
            if q.get("title")
        ]
        if q_list:
            briefing.append("Active Local Quests: " + "; ".join(q_list))
    clean_witnesses = [
        str(w).strip() for w in (recently_detected_by or ()) if str(w).strip()
    ]
    if player_can_be_included:
        briefing.append("Player Visibility: Visible/detected nearby as a silent onlooker (not part of the group).")
    elif clean_witnesses:
        briefing.append(
            f"Player Visibility: OUT OF SIGHT NOW (eavesdropping), BUT recently spotted in this cell by {', '.join(clean_witnesses[:4])}. "
            "Speakers MUST NOT see, greet, or address the player, though recent witnesses remember someone passed through moments ago and may keep voices guarded."
        )
    else:
        briefing.append(
            "Player Visibility: STRICTLY HIDDEN/UNDETECTED. Speakers and barks MUST NOT see, greet, or mention the player or any 'stranger'/'wanderer'."
        )

    if is_continue and last_mode == "bark":
        briefing.append("Scene State: Continuing [L] listen right after a brief ambient bark—pick a full group scene if available, or another distinct solo remark if the room is quiet.")
    elif is_continue:
        briefing.append(f"Scene State: Continuing active [L] listen (Group 0 just completed round {max(1, prior_rounds)}).")
    else:
        briefing.append("Scene State: Fresh listen start (a group in earshot has a conversation; with no group, one NPC makes a crisp passing remark or private self-mutter).")

    if transcript_lines and (is_continue or (current_key and current_key == last_group_key)):
        briefing.append("Recent Spoken Transcript (judge momentum vs staleness):\n" + "\n".join(f"  {ln}" for ln in transcript_lines))

    if valid_groups:
        grp_lines = ["Candidate NPC Groups (index 0..N-1):"]
        for idx, grp in enumerate(valid_groups):
            gk = _group_key(grp)
            tags: list[str] = []
            if idx == 0 and is_continue and gk == current_key and last_mode != "bark":
                tags.append(f"CURRENT, {max(1, prior_rounds)} round(s) so far")
            elif gk == last_group_key:
                tags.append("SPOKE LAST")
            elif gk in recent_groups:
                tags.append("RECENT")
            else:
                tags.append("FRESH")
            min_d = _group_min_distance(grp)
            if min_d < 99990.0:
                tags.append(f"~{int(min_d)}u")
            grp_sees_player = any(
                (p.get("los_to_player") is True) and (p.get("detected_player") is True)
                for p in grp
            )
            tags.append("sees_player" if grp_sees_player else "player_hidden")
            member_bits: list[str] = []
            for p in grp:
                nm = str(p.get("name") or p.get("id") or "Resident")
                cls = str(p.get("class") or "").strip()
                fac = str(p.get("faction") or "").strip()
                role_desc = ", ".join(x for x in (cls, fac if fac.lower() not in ("", "none") else "") if x)
                hook = _short_canon(p)
                piece = f"{nm}" + (f" ({role_desc})" if role_desc else "") + (f" [{hook}]" if hook else "")
                member_bits.append(piece)
            grp_lines.append(f"  [{idx}] ({', '.join(tags)}): " + " ; ".join(member_bits))
        briefing.append("\n".join(grp_lines))
    else:
        briefing.append("Candidate NPC Groups: None (no 2+ NPC cluster in mutual earshot).")

    if not is_radiant and bark_candidates:
        bark_lines = ["Nearby Solo NPCs Eligible for Ambient Bark (use exact npc_id if picking bark):"]
        for b in bark_candidates[:6]:
            bid = str(b.get("id") or b.get("npc_id") or "")
            bnm = str(b.get("name") or bid)
            bcls = str(b.get("class") or "Resident")
            bd = _actor_distance(b)
            bdist_s = f"~{int(bd)}u" if bd < 99990.0 else "nearby"
            can_see = (b.get("los_to_player") is True) and (b.get("detected_player") is True) and bd <= 450.0
            vis_s = "sees_player" if can_see else "self_mutter_only"
            fresh_s = "RECENT_BARK" if bid.lower() in recent_bark_ids else "FRESH"
            hook = _short_canon(b)
            bark_lines.append(f"  - npc_id=\"{bid}\" | {bnm} ({bcls}, {bdist_s}, {vis_s}, {fresh_s})" + (f" [{hook}]" if hook else ""))
        briefing.append("\n".join(bark_lines))

    allowed_actions = "continue|switch_group|bark" if (not is_radiant and bark_candidates) else "continue|switch_group"
    dm_system = (
        "You are the live AI Dungeon Master directing overheard Fallout: New Vegas scenes for MAXIMUM dialogue quality. "
        "There is NO rigid round limit: if the current conversation still has genuine tension, conflict, secrets, humor, or emotional payoff, "
        "choose 'continue' (even for 3, 4, or more rounds) and give a vivid direction that deepens or twists what was JUST said—NEVER repeating or rephrasing. "
        "If the exchange reached a natural landing/punchline, starts feeling repetitive, or another group has a sharper canon/quest/social spark right now, "
        "choose 'switch_group' with that group_index and give a vivid, specific opening situation grounded in their real lives in the Mojave Wasteland. "
        + (
            "NPCs standing together in a group talk to each other: whenever a Candidate NPC Group exists, choose 'continue' or 'switch_group'. "
            "A solo 'bark' (a brief passing remark or private self-mutter, with an exact npc_id from the eligible list) is for when no group exists. "
            if (not is_radiant and bark_candidates)
            else "Do NOT choose 'bark': play a group conversation. "
        )
        + "Forbid generic weather small talk and filler. "
        f'Return ONLY valid JSON: {{"action":"{allowed_actions}","group_index":0,"npc_id":"","direction":"<1-2 concise sentences under 35 words>"}}'
    )
    dm_prompt = "\n".join(briefing)

    try:
        raw_reply = llm_call(dm_system, dm_prompt)
    except Exception as exc:
        if exc.__class__.__name__ == "StreamStopped":
            raise
        return _model_failed(str(exc) or exc.__class__.__name__)

    if not (raw_reply or "").strip():
        return _model_failed("model returned an empty response")

    parsed = _parse_dm_director_json(raw_reply)
    if not parsed:
        return _model_failed(f"model returned invalid JSON ({_clip(raw_reply, 120)})")

    raw_action = str(parsed.get("action") or "").strip().lower()
    if raw_action in ("ambient_bark", "solo_bark"):
        raw_action = "bark"
    elif raw_action in ("switch", "new_group"):
        raw_action = "switch_group"

    if raw_action not in ("continue", "switch_group", "new_scene", "bark"):
        return _model_failed(f"model returned unsupported action {raw_action!r}")

    direction = _clip(parsed.get("direction") or parsed.get("dm_beat") or "", 320)
    beat_tag = f"llm:{hashlib.sha1(direction.lower().encode('utf-8')).hexdigest()[:10]}" if direction else ""

    if raw_action == "bark" and valid_groups and (is_radiant or not bark_candidates):
        print("[AI CORE DM SCENE] bark refused: a group is in earshot, so the group talks")
        raw_action, direction, beat_tag = "new_scene", "", ""

    # Bark decision (never allowed for is_radiant)
    if raw_action == "bark" and not is_radiant and bark_candidates:
        req_npc_id = str(parsed.get("npc_id") or "").strip().lower()
        chosen_bark = None
        if req_npc_id:
            for cand in bark_candidates:
                if _npc_id_key(cand) == req_npc_id or str(cand.get("name") or "").strip().lower() == req_npc_id:
                    chosen_bark = cand
                    break
        if chosen_bark is None:
            chosen_bark = bark_candidates[0]
        _commit_listen_scene_state(
            world_id,
            mode="bark",
            scene_action="bark",
            chosen_group=(),
            bark_actor=chosen_bark,
            scene_round=0,
            beat_tag=beat_tag,
        )
        return {
            "mode": "bark",
            "scene_action": "bark",
            "participants": [],
            "fallback_participants": (primary_group if len(primary_group) >= 2 else (valid_groups[0] if valid_groups else primary_group))[:5],
            "bark_actor": chosen_bark,
            "is_continue": False,
            "scene_round": 0,
            "dm_beat": direction,
            "dm_source": "llm",
        }

    # Conversation decision
    if not valid_groups:
        if not is_radiant and bark_candidates:
            chosen_bark = bark_candidates[0]
            _commit_listen_scene_state(
                world_id,
                mode="bark",
                scene_action="bark",
                chosen_group=(),
                bark_actor=chosen_bark,
                scene_round=0,
                beat_tag=beat_tag,
            )
            return {
                "mode": "bark",
                "scene_action": "bark",
                "participants": [],
                "fallback_participants": primary_group[:5],
                "bark_actor": chosen_bark,
                "is_continue": False,
                "scene_round": 0,
                "dm_beat": direction,
                "dm_source": "llm",
            }
        chosen_group = primary_group[:5]
        _commit_listen_scene_state(
            world_id,
            mode="conversation",
            scene_action="new_scene",
            chosen_group=chosen_group,
            bark_actor=None,
            scene_round=1,
            beat_tag=beat_tag,
        )
        return {
            "mode": "conversation",
            "scene_action": "new_scene",
            "participants": chosen_group,
            "fallback_participants": chosen_group,
            "bark_actor": None,
            "is_continue": False,
            "scene_round": 1,
            "dm_beat": direction,
            "dm_source": "llm",
        }

    try:
        g_idx = int(parsed.get("group_index", 0))
    except (TypeError, ValueError):
        g_idx = 0
    if g_idx < 0 or g_idx >= len(valid_groups):
        g_idx = 0

    chosen_group = valid_groups[g_idx][:5]
    chosen_key = _group_key(chosen_group)

    if raw_action == "continue" and is_continue and chosen_key == current_key and last_mode != "bark":
        scene_action = "continue"
        effective_is_continue = True
        new_round = max(2, prior_rounds + 1)
    elif chosen_key != current_key:
        scene_action = "switch_group"
        effective_is_continue = False
        new_round = 1
    else:
        scene_action = "new_scene"
        effective_is_continue = False
        new_round = 1

    if not direction:
        if in_combat:
            pool = _CONTINUE_COMBAT_BEATS if effective_is_continue else _FRESH_COMBAT_BEATS
        else:
            pool = _CONTINUE_SCENE_BEATS if effective_is_continue else _FRESH_SCENE_BEATS
        direction, beat_tag = _pick_fresh_beat(pool, state["recent_beats"], state["turn_counter"], snap=snap)

    _commit_listen_scene_state(
        world_id,
        mode="conversation",
        scene_action=scene_action,
        chosen_group=chosen_group,
        bark_actor=None,
        scene_round=new_round,
        beat_tag=beat_tag,
    )
    return {
        "mode": "conversation",
        "scene_action": scene_action,
        "participants": chosen_group,
        "fallback_participants": chosen_group,
        "bark_actor": None,
        "is_continue": effective_is_continue,
        "scene_round": new_round,
        "dm_beat": direction,
        "dm_source": "llm",
    }


_DM_TURNS = {"build": "build", "clash": "clash", "reveal": "reveal", "payoff": "payoff", "breather": "breather",
             "escalate": "build", "rising": "build", "conflict": "clash", "confrontation": "clash", "twist": "reveal",
             "resolve": "payoff", "resolution": "payoff", "rest": "breather", "calm": "breather"}
_DM_STORY_KINDS = ("grudge", "debt", "rivalry", "romance", "friendship", "worry")
# what only the game may start (user decision 2026-12-14): deaths, attacks, thefts, disappearances
_DM_BIG_EVENT = re.compile(r"\b(dead|died|dies|death|kill\w*|murder\w*|attack\w*|ambush\w*|stole|stolen|steal\w*|"
                           r"theft|thie(?:f|ves)|disappear\w*|vanish\w*|kidnap\w*|abduct\w*)\b", re.I)


def _dm_failed(reason: str) -> dict[str, Any]:
    print(f"[DM DIRECTOR ERROR] The AI DM could not direct this: {reason}")
    return {"error": reason}


def _dm_person_line(actor: Mapping[str, Any], canon_lookup: Callable[[str, str], Mapping[str, Any] | None] | None) -> str:
    nm = str(actor.get("name") or actor.get("id") or "someone")
    cls = str(actor.get("class") or actor.get("role") or "").strip()
    fac = str(actor.get("faction") or "").strip()
    bits = [b for b in (cls, fac if fac.lower() not in ("", "none") else "") if b]
    hook = ""
    if canon_lookup is not None:
        try:
            canon = canon_lookup(str(actor.get("id") or "").split("#", 1)[0], nm) or {}
        except Exception as exc:
            print(f"[DM DIRECTOR ERROR] the game's description of {nm} could not be read: {exc}")
            canon = {}
        if isinstance(canon, Mapping):
            facts = canon.get("canon_facts")
            hook = _clip(canon.get("home_details") or "", 90)
            if isinstance(facts, str) and facts.strip():
                hook = (hook + " " if hook else "") + "Says things like: " + _clip(facts, 140)
    return f"- {nm}" + (f" ({', '.join(bits)})" if bits else "") + (f": {hook}" if hook else "")


def _dm_presence_rule(presence: str, player_line: str) -> str:
    if player_line:
        return "The player just spoke to them: they answer the player directly."
    if presence in ("face", "near"):
        return ("The player is close enough to hear: the speakers talk to each other, and never talk about the player in "
                "the third person.")
    return "The player is out of sight: nobody mentions the player."


def _dm_campaign(world_id: str, active_cell: str) -> list[str]:
    snap = load_dm_snapshot(world_id, active_cell=active_cell)
    out: list[str] = []
    if snap["chronicle"]:
        out.append("Recent chronicle: " + " | ".join(_clip(c, 100) for c in snap["chronicle"][:3]))
    quests = [q for q in snap["active_quests"][:3] if q.get("title")]
    if quests:
        out.append("Open quests: " + "; ".join(
            f"'{_clip(q.get('title'), 50)}'" + (f" ({_clip(q.get('stakes') or q.get('description'), 70)})"
                                                if (q.get("stakes") or q.get("description")) else "") for q in quests))
    legend = snap.get("legend") or {}
    if isinstance(legend, Mapping) and legend:
        epithet = str(legend.get("epithet") or "").strip()
        deeds = [str(d) for d in (legend.get("deeds") or [])][-3:] if isinstance(legend.get("deeds"), list) else []
        if epithet or deeds:
            out.append("The player's legend: " + (f"known as {epithet}" if epithet else "")
                       + ("; " if epithet and deeds else "") + "; ".join(_clip(d, 60) for d in deeds))
    return out


def _dm_name_match(word: str, names: Sequence[str]) -> str:
    w = " ".join(str(word or "").split()).strip().lower()
    if not w:
        return ""
    for n in names:
        if n.lower() == w:
            return n
    for n in names:
        if n.lower().split()[0] == w.split()[0]:
            return n
    return ""


def direct_scene(
    world_id: str,
    cast: Sequence[Mapping[str, Any]],
    options: Sequence[Mapping[str, Any]],
    *,
    llm_call: Callable[[str, str], str],
    active_cell: str = "",
    weather: str = "",
    game_time: str = "",
    presence: str = "",
    player_line: str = "",
    recent_lines: Sequence[str] = (),
    canon_lookup: Callable[[str, str], Mapping[str, Any] | None] | None = None,
    public_facts: Sequence[str] = (),
    casting_beat: str = "",
) -> dict[str, Any]:
    """The AI DM directs an overheard scene. options: the World Engine's scene_options for this cast. Returns
    {"choice", "direction", "story", "beat", "turn", "stakes", "pick", "kind"}, or {"error"} (logged)."""
    if not options:
        return _dm_failed("the World Engine gave the DM nothing to choose from")
    names = [str(a.get("name") or "").strip() for a in cast if str(a.get("name") or "").strip()]
    brief = [f"Where (everyone is here right now; in the seed, stakes and beat call it 'here', never by name): {active_cell or 'the Mojave Wasteland'}" + (f" | Weather: {weather}" if weather else "")
             + (f" | Time: {game_time}" if game_time else ""), "Who is here:"]
    brief += [_dm_person_line(a, canon_lookup) for a in cast]
    if public_facts:
        brief.append("Public events: " + " ".join(public_facts))
    brief += _dm_campaign(world_id, active_cell)
    # Only selected local game records and actual live state are evidence; never call external wiki lore.
    if player_line:
        brief.append(f"The player just said to them: \"{_clip(player_line, 200)}\"")
    said = [ln for ln in recent_lines if str(ln).strip()][-6:]
    if said:
        brief.append("Said here recently (never repeat it):\n" + "\n".join(f"  {_clip(s, 140)}" for s in said))
    if casting_beat:
        brief.append(f"Casting note: {_clip(casting_beat, 200)}")
    brief.append("What the world says they could talk about:")
    for i, opt in enumerate(options, 1):
        brief.append(f"{i}. [{opt.get('kind')}] {opt.get('premise')}" + (f" ({opt.get('note')})" if opt.get("note") else ""))
    story_n = next((i for i, o in enumerate(options, 1) if o.get("kind") == "new_story"), 0)
    rivals = options[story_n - 1].get("rivals", ()) if story_n else ()
    kinds = ", ".join(k for k in _DM_STORY_KINDS if k != "rivalry" or rivals)
    story_rule = (f" Option {story_n} starts a NEW small, personal storyline: choose it only when no other option has "
                  f"something real at stake. Use the speakers' listed roles and interests. Never invent a trade "
                  f"or shared history. Start with a request or offer made now. Then fill story_kind ({kinds}), "
                  "story_between (the two names) and story_seed (one sentence naming the concrete thing that starts it: "
                  "what is owed, promised, broken, said or won, and between whom).") if story_n else ""
    system = (
        f"You are the AI Dungeon Master of a living Fallout: New Vegas Mojave Wasteland. You direct the overheard scene below the "
        "way a great tabletop DM runs a table: every scene has a reason to happen and something at stake, and "
        "storylines build over several scenes to a payoff. Pacing: mostly everyday life with real stakes; let open "
        "storylines build (build, clash, reveal, payoff) and resolve; give a breather after a payoff. Never repeat what "
        "was said here recently.\n"
        f"Choose the option that makes the best scene right now, by its number.{story_rule}\n"
        "An exchange is a chance for different opinions, affection or dry humor. Keep the chosen question "
        "specific. Give each person a different reason to care. Never turn a landmark into evidence of "
        "trouble or use vague reports, disturbances or general unease as a plot. "
        "Then direct it: stakes (one sentence: what is at stake in this talk), wants (one line per speaker, "
        "\"Name: what they want from this talk\"), turn (build, clash, reveal, payoff or breather), beat (one sentence "
        "under 30 words: how the scene moves from its first line to its last).\n"
        "Use only the facts given. Small personal details are fine. Never invent deaths, attacks, thefts, "
        f"disappearances or quest outcomes. {_dm_presence_rule(presence, player_line)}\n"
        'Return ONLY JSON: {"pick": 1, "story_kind": "", "story_between": [], "story_seed": "", "stakes": "", '
        '"wants": ["Name: what they want"], "turn": "build", "beat": ""}'
    )
    try:
        raw = llm_call(system, "\n".join(brief))
    except Exception as exc:
        if exc.__class__.__name__ == "StreamStopped":
            raise
        return _dm_failed(f"the model call failed: {exc or exc.__class__.__name__}")
    parsed = _parse_dm_director_json(raw or "")
    if not parsed:
        return _dm_failed(f"the model returned no usable JSON: {_clip(raw, 160)!r}")
    try:
        pick = int(parsed.get("pick"))
    except (TypeError, ValueError):
        return _dm_failed(f"the model picked no option: {_clip(raw, 160)!r}")
    if not 1 <= pick <= len(options):
        return _dm_failed(f"the model picked option {pick}, but there are {len(options)}")
    opt = options[pick - 1]
    stakes, beat = _clip(parsed.get("stakes") or "", 220), _clip(parsed.get("beat") or "", 240)
    if not stakes or not beat:
        return _dm_failed(f"the model gave no stakes or no beat: {_clip(raw, 160)!r}")
    wants: list[str] = []
    for item in parsed.get("wants") or []:
        if isinstance(item, Mapping):
            item = f"{item.get('who') or item.get('name') or ''}: {item.get('want') or ''}"
        who, sep, want = str(item).partition(":")
        match = _dm_name_match(who, names)
        if match and sep and want.strip():
            wants.append(f"{match.split()[0]} wants: {_clip(want.strip(), 150)}")
        else:
            print(f"[DM DIRECTOR] left out a want that names nobody in this scene: {_clip(item, 100)!r}")
    turn_raw = str(parsed.get("turn") or "").strip().lower()
    turn = _DM_TURNS.get(turn_raw, "")
    if turn_raw and not turn:
        print(f"[DM DIRECTOR] left out a turn the DM does not use: {turn_raw!r}")
    story = None
    if opt.get("kind") == "new_story":
        kind = str(parsed.get("story_kind") or "").strip().lower()
        seed = _clip(parsed.get("story_seed") or "", 200)
        if kind not in _DM_STORY_KINDS:
            return _dm_failed(f"the DM may not start a {kind!r} storyline")
        if not seed:
            return _dm_failed("the DM started a storyline without saying what starts it")
        if _DM_BIG_EVENT.search(seed):
            return _dm_failed(f"the storyline seed is a big event, which only the game may start: {seed!r}")
        between_raw = [str(x) for x in (parsed.get("story_between") or []) if str(x).strip()]
        if not between_raw and len(names) == 2:
            between_raw = list(names)  # a two-person scene: the storyline can only be between them
        between = [_dm_name_match(b, names) for b in between_raw[:2]]
        if len(between) != 2 or not all(between) or between[0] == between[1]:
            return _dm_failed(f"the storyline must be between two people in this scene, not {between_raw!r}")
        if kind == "rivalry" and not any({a, b} == set(between) for a, b, _ in rivals):
            return _dm_failed(f"no eligible shared trade for a rivalry between {between!r}")
        story = {"kind": kind, "seed": seed, "between": between}
    direction = [f"Stakes: {stakes}"] + wants + ["How it moves" + (f" ({turn})" if turn else "") + f": {beat}"]
    if opt.get("kind") == "weather":
        # The director chooses the topic and turn. Its free-form stakes are
        # not evidence of local incidents or threats in an everyday scene.
        beat = {
            "clash": "Disagree about which time of day makes the work easiest and explain why.",
            "build": "Compare how the conditions affect the same everyday task.",
            "reveal": "Explain one practical reason for a preference about working at this hour.",
            "payoff": "Settle on a practical way to make the work easier.",
        }.get(turn, "Trade opinions about working at this hour and end on a dry observation.")
        stakes = "Comfort or convenience during ordinary work."
        direction = [beat]
    print(f"[DM DIRECTOR] scene: option {pick} of {len(options)} [{opt.get('kind')}]"
          + (f", new {story['kind']} storyline: {story['seed']}" if story else "") + f" | {turn or '-'} | {beat}")
    return {"choice": opt.get("topic"), "direction": direction, "story": story, "beat": beat, "turn": turn,
            "stakes": stakes, "pick": pick, "kind": opt.get("kind")}


def direct_remark(
    world_id: str,
    speaker: Mapping[str, Any],
    options: Sequence[Mapping[str, Any]],
    *,
    llm_call: Callable[[str, str], str],
    active_cell: str = "",
    weather: str = "",
    game_time: str = "",
    presence: str = "",
    dm_cue: str = "",
    recent_remarks: Sequence[str] = (),
    canon_lookup: Callable[[str, str], Mapping[str, Any] | None] | None = None,
    public_facts: Sequence[str] = (),
    suggestion: str = "",
) -> dict[str, Any]:
    """The AI DM directs one solo remark. options: the World Engine's bark_options for this person. Returns
    {"choice", "angle", "pick"}, or {"error"} (logged)."""
    if not options:
        return _dm_failed("the World Engine gave the DM nothing to choose from for this remark")
    name = str(speaker.get("name") or "someone")
    short = name.split()[0]
    brief = [f"Where (everyone is here right now; in the seed, stakes and beat call it 'here', never by name): {active_cell or 'the Mojave Wasteland'}" + (f" | Weather: {weather}" if weather else "")
             + (f" | Time: {game_time}" if game_time else ""), "Who speaks:", _dm_person_line(speaker, canon_lookup)]
    if public_facts:
        brief.append("Public events: " + " ".join(public_facts))
    brief += _dm_campaign(world_id, active_cell)[:2]
    if dm_cue:
        brief.append(f"Scene cue: {_clip(dm_cue, 200)}")
    said = [r for r in recent_remarks if str(r).strip()][-3:]
    if said:
        brief.append("Their last remarks (never repeat them): " + " | ".join(_clip(r, 120) for r in said))
    if suggestion:
        brief.append(f"An idea you may use: {_clip(suggestion, 160)}")
    brief.append("What the world says they could remark on:")
    for i, opt in enumerate(options, 1):
        brief.append(f"{i}. [{opt.get('kind')}] {short} {str(opt.get('instruction') or '').rstrip('.')}")
    system = (
        f"You are the AI Dungeon Master of a living Fallout: New Vegas Mojave Wasteland. One person is about to say something aloud "
        "on their own. Choose a different subject from the recent remarks. Follow the selected option closely. "
        "Give a private opinion or a small dilemma, not a description of gestures. A person's job need not "
        "explain their tastes. Pick what it is about (an option number) and give the angle that makes it worth hearing: one "
        "sentence under 25 words, specific to this person and this moment. Use only the facts given; small personal "
        f"details are fine; never invent deaths, attacks, thefts or quest outcomes. {_dm_presence_rule(presence, '')}\n"
        'Return ONLY JSON: {"pick": 1, "angle": ""}'
    )
    try:
        raw = llm_call(system, "\n".join(brief))
    except Exception as exc:
        if exc.__class__.__name__ == "StreamStopped":
            raise
        return _dm_failed(f"the model call for {name}'s remark failed: {exc or exc.__class__.__name__}")
    parsed = _parse_dm_director_json(raw or "")
    if not parsed:
        return _dm_failed(f"the model returned no usable JSON for {name}'s remark: {_clip(raw, 160)!r}")
    try:
        pick = int(parsed.get("pick"))
    except (TypeError, ValueError):
        return _dm_failed(f"the model picked no option for {name}'s remark: {_clip(raw, 160)!r}")
    if not 1 <= pick <= len(options):
        return _dm_failed(f"the model picked option {pick} for {name}'s remark, but there are {len(options)}")
    angle = _clip(parsed.get("angle") or "", 200)
    if not angle:
        return _dm_failed(f"the model gave no angle for {name}'s remark: {_clip(raw, 160)!r}")
    print(f"[DM DIRECTOR] remark by {name}: option {pick} of {len(options)} [{options[pick - 1].get('kind')}] | {angle}")
    return {"choice": options[pick - 1], "angle": angle, "pick": pick}


def build_listen_dm_direction(
    world_id: str,
    active_cell: str,
    player_can_be_included: bool,
    *,
    dm_beat: str = "",
    scene_action: str = "",
    recently_detected_by: Sequence[str] | None = None,
    in_combat: bool = False,
) -> str:
    """Build a short DM scene hook for radiant / overheard multi-NPC conversations."""
    snap = load_dm_snapshot(world_id, active_cell=active_cell)
    lines: list[str] = []
    clean_beat = _clip(dm_beat, 320) if dm_beat else ""
    if clean_beat:
        action_label = f" ({scene_action})" if scene_action else ""
        lines.append("## Game Master Direction")
        lines.append(f"- Active Scene Beat{action_label}: {clean_beat}")
        lines.append(
            "- Anti-Stale Rule: Commit to this beat with sharp, specific Mojave Wasteland details—NEVER repeat or rephrase earlier dialogue and NEVER fall back on generic weather small talk."
        )
    if in_combat:
        lines.append(
            "- Combat Grounding: Speakers are in a live fight. Keep this same conversation as a real back-and-forth; "
            "fight-aware but natural (vary cadence). Name the player as the enemy only when telemetry marks them "
            "hostile/combat target — never call the player a raider/crewmate. Never invent enemies/props. "
            "Never calm chore/sick/mining/quota talk."
        )
    dm_state = snap["dm_state"]
    mood = str(dm_state.get("mood") or "").strip()
    notes = str(dm_state.get("notes") or "").strip()
    if notes and not game_lore.is_default_notes(notes):
        lines.append(f"- World Tone ({mood or 'Grounded'}): {_clip(notes, 180)}")
    if snap["chronicle"]:
        lines.append("- Recent Local Rumors: " + " | ".join(_clip(c, 110) for c in snap["chronicle"][:2]))
    if snap["active_quests"]:
        q_titles = [f"'{q['title']}'" for q in snap["active_quests"][:2] if q.get("title")]
        if q_titles:
            lines.append(f"- Local Unfinished Business: {', '.join(q_titles)}.")
    clean_witnesses = [
        str(w).strip() for w in (recently_detected_by or ()) if str(w).strip()
    ]
    if in_combat:
        lines.append(
            "- Scene Direction: Keep this same conversation while fighting. Speakers answer each other. "
            "Use live combat relationships (who is enemy, who is ally, who the player is). "
            "No chore/sick/mining/quota chat."
        )
    elif player_can_be_included:
        lines.append("- Scene Direction: React like real wasteland locals with jobs, gossip, disputes, and agendas—not polite hosts.")
    elif clean_witnesses:
        lines.append(
            f"- Scene Direction: Talk naturally among yourselves with guarded voices—you cannot see anyone listening right now, "
            f"though {', '.join(clean_witnesses[:4])} saw someone pass through this area moments ago; never greet or address an unseen listener."
        )
    else:
        lines.append("- Scene Direction: Talk naturally among yourselves about whatever is really on their minds today: their own work, family, the town, the weather, news or a rivalry. Money, prices and debts only if their own lore is about that—completely unaware of any hidden listener.")
    return "\n".join(lines)


def record_world_chronicle(world_id: str, event_text: str, scope: str = "regional") -> None:
    """Persist a concise regional/world headline into SQLite `world_chronicle`."""
    clean = _clip(event_text, 240)
    if not world_id or not clean:
        return
    db = game_memory.open_db(world_id)
    if not db:
        return
    try:
        event_id = "chr_" + hashlib.sha1(f"{world_id}|{clean.lower()}".encode("utf-8")).hexdigest()[:20]
        db.execute(
            """INSERT OR IGNORE INTO world_chronicle (event_id, world_id, event_text, scope)
               VALUES (?, ?, ?, ?)""",
            (event_id, world_id, clean, scope),
        )
        db.commit()
    except Exception as exc:
        print(f"[DM DIRECTOR WARNING] Failed to record world_chronicle: {exc}")
    finally:
        db.close()


def update_player_legend(world_id: str, deed: str = "", epithet: str = "") -> None:
    """Append a memorable player deed or epithet into SQLite `player_legend`."""
    if not world_id or (not deed and not epithet):
        return
    db = game_memory.open_db(world_id)
    if not db:
        return
    try:
        row = db.execute(
            "SELECT legend_json FROM player_legend ORDER BY (world_id = ?) DESC LIMIT 1",
            (world_id,),
        ).fetchone()
        legend: dict[str, Any] = {}
        if row and row[0]:
            try:
                loaded = json.loads(row[0])
                if isinstance(loaded, dict):
                    legend = loaded
            except Exception:
                legend = {}
        deeds = legend.get("notable_deeds")
        if not isinstance(deeds, list):
            deeds = []
        clean_deed = _clip(deed, 160)
        if clean_deed and not any(str(d).lower() == clean_deed.lower() for d in deeds):
            deeds.append(clean_deed)
            deeds = deeds[-15:]
        legend["notable_deeds"] = deeds
        if epithet and str(epithet).strip():
            legend["epithet"] = _clip(epithet, 80)
        db.execute(
            """INSERT OR REPLACE INTO player_legend (world_id, legend_json, updated_at)
               VALUES (?, ?, CURRENT_TIMESTAMP)""",
            (world_id, json.dumps(legend, ensure_ascii=False)),
        )
        db.commit()
    except Exception as exc:
        print(f"[DM DIRECTOR WARNING] Failed to update player_legend: {exc}")
    finally:
        db.close()


def complete_organic_quest(world_id: str, title: str, completed_by: str = "") -> bool:
    """Mark an organic quest completed in BOTH SQLite `custom_quests` and `organic_quests.json`."""
    clean_title = str(title or "").strip()
    if not world_id or not clean_title:
        return False
    updated = False
    target_low = clean_title.lower()

    db = game_memory.open_db(world_id)
    if db:
        try:
            rows = db.execute(
                "SELECT quest_id, title FROM custom_quests WHERE status NOT IN ('completed', 'failed')"
            ).fetchall()
            for qid, qtitle in rows:
                t_low = str(qtitle or "").strip().lower()
                if t_low == target_low or target_low in t_low or t_low in target_low:
                    db.execute("UPDATE custom_quests SET status = 'completed' WHERE quest_id = ?", (qid,))
                    updated = True
            if updated:
                db.commit()
        except Exception as exc:
            print(f"[DM DIRECTOR WARNING] Failed to complete quest in SQLite: {exc}")
        finally:
            db.close()

    try:
        q_json = os.path.join(game_memory.get_world_dir(world_id), "organic_quests.json")
        if os.path.exists(q_json):
            with open(q_json, "r", encoding="utf-8", errors="ignore") as qf:
                items = json.load(qf)
            if isinstance(items, list):
                json_changed = False
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    t_low = str(item.get("title") or "").strip().lower()
                    if t_low == target_low or target_low in t_low or t_low in target_low:
                        item["status"] = "completed"
                        json_changed = True
                        updated = True
                if json_changed:
                    with open(q_json, "w", encoding="utf-8") as qf:
                        json.dump(items, qf, indent=2, ensure_ascii=False)
    except Exception as exc:
        print(f"[DM DIRECTOR WARNING] Failed to complete quest in JSON: {exc}")

    if updated:
        who = f"{completed_by} " if completed_by else "The player "
        record_world_chronicle(world_id, f"{who}completed the local task '{clean_title}'.", scope="local")
        update_player_legend(world_id, deed=f"Completed '{clean_title}'")
    return updated


def append_permanent_memory(mem: dict[str, Any], entry: str, *, max_entries: int = 100) -> bool:
    """Append a deduplicated permanent memory bullet to an NPC memory dict."""
    clean = _clip(entry, 220)
    if not clean:
        return False
    entries = mem.setdefault("permanent_entries", [])
    if not isinstance(entries, list):
        entries = []
        mem["permanent_entries"] = entries
    low = clean.lower()
    if any(str(existing).strip().lower() == low for existing in entries):
        return False
    entries.append(clean)
    if len(entries) > max_entries:
        del entries[:-max_entries]
    return True


def extract_permanent_memories(
    *,
    player_name: str,
    npc_name: str,
    prompt_text: str,
    engine_actions: Sequence[Mapping[str, Any]] = (),
    active_cell: str = "",
) -> list[str]:
    """Deterministically extract unforgettable RPG facts from a turn (0 extra GPU tokens)."""
    facts: list[str] = []
    p_name = str(player_name or "The player").strip()
    where = f" in {active_cell}" if active_cell and active_cell.lower() != "unknown cell" else ""
    p_low = str(prompt_text or "").strip().lower()

    if "the player handed over " in p_low:
        item = prompt_text[len("The player handed over "):].replace(" to you.", "").strip().rstrip(".")
        if item:
            facts.append(f"{p_name} gave me {item}{where}.")
    elif "the player accepted " in p_low:
        item = prompt_text[len("The player accepted "):].replace(" from you.", "").strip().rstrip(".")
        if item:
            facts.append(f"I gave {item} to {p_name}{where}.")
    elif "the player refused to give you " in p_low:
        item = prompt_text[len("The player refused to give you "):].strip().rstrip(".")
        if item:
            facts.append(f"{p_name} refused my request for {item}{where}.")
    elif "the player declined " in p_low:
        item = prompt_text[len("The player declined "):].replace(" offered by you.", "").strip().rstrip(".")
        if item:
            facts.append(f"{p_name} declined my offer of {item}{where}.")

    for act in engine_actions or ():
        if not isinstance(act, Mapping):
            continue
        kind = str(act.get("action") or "").lower()
        val = act.get("value")
        if kind == "disposition":
            try:
                delta = int(val or 0)
            except (TypeError, ValueError):
                delta = 0
            if delta >= 5:
                facts.append(f"{p_name} earned my favor and goodwill (+{delta} disposition){where}.")
            elif delta <= -5:
                facts.append(f"{p_name} angered or offended me ({delta} disposition){where}.")
        elif kind == "ai_follow":
            facts.append(f"I agreed to follow and travel alongside {p_name}{where}.")
        elif kind == "ai_stop_follow":
            facts.append(f"I parted ways and stopped following {p_name}{where}.")
        elif kind == "ai_flee":
            facts.append(f"{p_name} terrified me and forced me to flee{where}.")
        elif kind == "ai_combat":
            facts.append(f"{p_name} provoked me into combat{where}.")
        elif kind == "crime":
            facts.append(f"I reported {p_name} to the authorities for a crime ({val or 25} cap bounty){where}.")
        elif kind == "create_note":
            title = str(act.get("title") or "a note").strip()
            facts.append(f"I wrote and gave {p_name} a note titled '{title}'{where}.")
        elif kind == "teach_spell":
            spell_id = str(act.get("spell_id") or "a spell").strip()
            facts.append(f"I taught {p_name} the spell '{spell_id}'{where}.")
        elif kind == "faction_join":
            fac = str(act.get("faction_id") or "my faction").strip()
            facts.append(f"I inducted {p_name} into {fac}{where}.")
        elif kind == "faction_promote":
            fac = str(act.get("faction_id") or "my faction").strip()
            facts.append(f"I promoted {p_name} within {fac}{where}.")
        elif kind == "organic_quest":
            title = str(act.get("title") or "a local task").strip()
            obj = str(act.get("objective") or "").strip()
            facts.append(f"I asked {p_name} to handle '{title}' ({obj}){where}." if obj else f"I assigned {p_name} the task '{title}'{where}.")
        elif kind == "complete_quest":
            title = str(act.get("title") or "my task").strip()
            facts.append(f"{p_name} completed my task '{title}'{where}.")

    return facts
