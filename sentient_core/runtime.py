"""Shared orchestration layer for the New Vegas (xNVSE) adapter."""
from __future__ import annotations

import uuid
from typing import Sequence

from .memory import MemoryStore
from .models import BioBatchJob, ConversationScene, DialogueResponse, DialogueTurn, GameSnapshot
from .perception import build_scene
from .provider import Provider
from .scheduler import BatchScheduler
from .vision import BackgroundVisionGate


class SentientRuntime:
    """Coordinates observation, bounded background work, dialogue, and saves.

    It returns dialogue and memory data only.  Gameplay actions are deliberately
    not executed by this first release.
    """

    def __init__(self, store: MemoryStore, provider: Provider, *, max_npcs: int = 5) -> None:
        self.store = store
        self.provider = provider
        self.max_npcs = max_npcs
        self.scheduler = BatchScheduler(provider, max_entities=10)
        self.vision = BackgroundVisionGate()

    def close(self) -> None:
        self.scheduler.stop()

    def observe(self, snapshot: GameSnapshot) -> ConversationScene:
        self.store.append(
            "observation.captured",
            {"timeline_id": snapshot.timeline_id, "world_state": dict(snapshot.world_state),
             "entity_ids": [entity.entity_id for entity in snapshot.entities],
             "event_sequence": snapshot.event_sequence},
        )
        for entity in snapshot.entities:
            if entity.kind.lower() == "player":
                continue
            self.scheduler.submit(BioBatchJob(
                job_id=str(uuid.uuid4()), entity_id=entity.entity_id,
                entity_version=entity.version, job_type="bio", priority="background",
                payload={"name": entity.display_name, "kind": entity.kind,
                         "attributes": dict(entity.attributes)},
            ))
        return build_scene(snapshot, max_npcs=self.max_npcs)

    def speak(self, scene: ConversationScene, history: Sequence[DialogueTurn] = ()) -> DialogueResponse:
        self.vision.begin_chat()
        try:
            response = self.provider.generate_dialogue(scene, history)
            self.store.append("dialogue.generated", {"scene": scene.to_dict(), "response": response.to_dict()})
            return response
        finally:
            self.vision.end_chat()

    def save(self, name: str = "save", *, snapshot: GameSnapshot | None = None, quick: bool = False):
        metadata = {"snapshot": snapshot.to_dict()} if snapshot is not None else {}
        return self.store.quicksave(name=name, metadata=metadata) if quick else self.store.save(name, metadata=metadata)

    def load(self, name: str = "save", *, quick: bool = False):
        return self.store.quickload(name=name) if quick else self.store.load(name)

