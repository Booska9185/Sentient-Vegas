"""Provider protocol and deterministic local implementation."""

from __future__ import annotations

import hashlib
import json
from typing import Protocol, Sequence

from .models import (
    BatchItemResponse,
    BatchResponse,
    BioBatchJob,
    ConversationScene,
    DialogueResponse,
    DialogueTurn,
    ResponseMetadata,
)


class Provider(Protocol):
    """The only provider contract needed by the first release."""

    name: str

    def generate_dialogue(
        self, scene: ConversationScene, history: Sequence[DialogueTurn] = ()
    ) -> DialogueResponse:
        ...

    def process_batch(self, jobs: Sequence[BioBatchJob]) -> BatchResponse:
        ...


def _request_id(kind: str, value: object) -> str:
    encoded = json.dumps({"kind": kind, "value": value}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:24]


class FakeProvider:
    """Deterministic provider used by tests and local development only."""

    name = "fake"
    model = "fake-v1"

    def __init__(self) -> None:
        self.dialogue_calls = 0
        self.batch_calls = 0
        self.batch_sizes = []
        self.batch_jobs = []

    def generate_dialogue(
        self, scene: ConversationScene, history: Sequence[DialogueTurn] = ()
    ) -> DialogueResponse:
        self.dialogue_calls += 1
        speaker_id = scene.npc_ids[0] if scene.npc_ids else scene.player_id
        audience = ",".join(scene.participant_ids) or "nobody"
        mode = "direct" if scene.detected_player else "overheard"
        text = "[%s/%s] %s addresses %s (history=%d)" % (
            mode,
            scene.scene_id,
            speaker_id,
            audience,
            len(history),
        )
        metadata = ResponseMetadata(
            request_id=_request_id("dialogue", scene.to_dict()),
            provider=self.name,
            model=self.model,
            deterministic=True,
        )
        return DialogueResponse(
            response_id=metadata.request_id,
            scene_id=scene.scene_id,
            speaker_id=speaker_id,
            text=text,
            metadata=metadata,
        )

    def process_batch(self, jobs: Sequence[BioBatchJob]) -> BatchResponse:
        jobs = tuple(jobs)
        if len({job.entity_id for job in jobs}) > 10:
            raise ValueError("a provider batch may contain at most 10 entities")
        self.batch_calls += 1
        self.batch_sizes.append(len(jobs))
        self.batch_jobs.append(jobs)
        request_value = [job.to_dict() for job in jobs]
        metadata = ResponseMetadata(
            request_id=_request_id("batch", request_value),
            provider=self.name,
            model=self.model,
            deterministic=True,
        )
        items = tuple(
            BatchItemResponse(
                entity_id=job.entity_id,
                entity_version=job.entity_version,
                job_type=job.job_type,
                result={
                    "summary": "%s:%s:v%d" % (job.job_type, job.entity_id, job.entity_version),
                    "payload": dict(job.payload),
                },
            )
            for job in jobs
        )
        return BatchResponse(
            response_id=metadata.request_id,
            items=items,
            metadata=metadata,
        )
