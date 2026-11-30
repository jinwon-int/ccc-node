"""Bounded Danso JSONL decoding; only assistant text and body-free tool events."""
from __future__ import annotations

import asyncio
import json
import uuid
from typing import TYPE_CHECKING, Any, TypeAlias

from telegram_bot.core.agent_runtime import (
    MessageCompletedEvent, TextDeltaEvent, ToolCompletedEvent, ToolStartedEvent,
)
from telegram_bot.utils.redaction import redact_credentials

if TYPE_CHECKING:
    from telegram_bot.core.agent_runtime import AgentEvent
    from telegram_bot.core.danso_skill_usage import DansoSkillReads

    # One decoded line: nothing, one event, or an interim text + completion pair.
    _Decoded: TypeAlias = "AgentEvent | list[AgentEvent] | None"

LINE_CAP = 2 * 1024 * 1024
STREAM_CAP = 32 * 1024 * 1024
TOOLS = {'read', 'write', 'edit', 'bash', 'other'}


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate progress key')
        result[key] = value
    return result


def _interim(message: dict[str, Any]) -> list[AgentEvent] | None:
    texts: list[str] = []
    calls = 0
    for block in message['content']:
        if not isinstance(block, dict):
            raise ValueError('invalid interim block')
        if block.get('type') == 'text':
            if not isinstance(block.get('text'), str):
                raise ValueError('invalid interim text')
            texts.append(block['text'])
        elif block.get('type') == 'toolCall':
            if (not isinstance(block.get('id'), str) or not block['id']
                    or not isinstance(block.get('name'), str) or not block['name']
                    or not isinstance(block.get('arguments'), dict)):
                raise ValueError('invalid interim tool call')
            calls += 1
    if not calls:
        raise ValueError('interim response requires tool calls')
    # Text blocks may split a credential at any byte boundary. Reassemble
    # fragments before redaction; inserting separators could hide a match.
    text = redact_credentials(''.join(texts)).strip()[:4096]
    return [TextDeltaEvent(text=text), MessageCompletedEvent()] if text else None


class ProgressDecoder:
    def __init__(self, skill_reads: DansoSkillReads | None = None) -> None:
        self.run_id = uuid.uuid4().hex
        self.sequence = 0
        self.active: str | None = None
        self.header = False
        self.final: str | None = None
        self.skill_reads = skill_reads

    def feed(self, line: bytes | bytearray) -> _Decoded:
        record = json.loads(line, object_pairs_hook=_object)
        event = self._feed(record)
        if self.skill_reads is not None:
            try:
                self.skill_reads.observe(record)
            except Exception:
                # Optional telemetry must not affect native event delivery.
                self.skill_reads = None
        return event

    def _feed(self, record: Any) -> _Decoded:
        if not isinstance(record, dict) or self.final is not None:
            raise ValueError('invalid progress stream')
        kind = record.get('type')
        if not self.header:
            if kind != 'session' or type(record.get('version')) is not int or record['version'] != 3:
                raise ValueError('missing progress session header')
            self.header = True
            return None
        if kind == 'danso_progress':
            return self._progress(record)
        if kind == 'custom' and record.get('customType') == 'danso.compaction.v1':
            if self.active is not None:
                raise ValueError('compaction during tool execution')
            return None
        if kind != 'message' or not isinstance(record.get('message'), dict):
            raise ValueError('invalid transcript frame')
        message = record['message']
        if message.get('role') == 'assistant' and message.get('stopReason') == 'toolUse':
            if self.active is not None or not isinstance(message.get('content'), list):
                raise ValueError('invalid interim response')
            return _interim(message)
        if message.get('role') == 'assistant' and message.get('stopReason') == 'stop':
            self._final_response(message)
        return None

    def _final_response(self, message: dict[str, Any]) -> None:
        if self.active is not None or not isinstance(message.get('content'), list):
            raise ValueError('invalid final response')
        parts = []
        for block in message['content']:
            if not isinstance(block, dict):
                raise ValueError('invalid final block')
            if block.get('type') == 'text':
                if not isinstance(block.get('text'), str):
                    raise ValueError('invalid final text')
                parts.append(block['text'])
        self.final = '\n'.join(parts).strip()

    def _progress(self, record: dict[str, Any]) -> AgentEvent:
        phase = record.get('phase')
        keys = {'type', 'version', 'sequence', 'phase', 'tool'}
        if phase == 'settled':
            keys.add('success')
        if (set(record) != keys or type(record.get('version')) is not int or record['version'] != 1
                or type(record.get('sequence')) is not int
                or not isinstance(record.get('tool'), str) or record['tool'] not in TOOLS):
            raise ValueError('invalid progress record')
        seq, tool = record['sequence'], record['tool']
        if phase == 'started':
            if self.active is not None or seq != self.sequence + 1:
                raise ValueError('invalid progress order')
            self.sequence = seq
            self.active = tool
            return ToolStartedEvent(tool_call_id=f'{self.run_id}:{seq}', tool_name=tool, arguments={})
        if phase == 'settled':
            if self.active != tool or seq != self.sequence or type(record['success']) is not bool:
                raise ValueError('invalid progress settlement')
            self.active = None
            return ToolCompletedEvent(tool_call_id=f'{self.run_id}:{seq}', tool_name=tool,
                                      result={'settled': True}, success=record['success'])
        raise ValueError('unsupported progress phase')

    def finish(self) -> bytes:
        if self.active is not None or not self.final:
            raise ValueError('incomplete progress stream')
        return self.final.encode('utf-8')


async def read_progress(
    stream: asyncio.StreamReader,
    queue: asyncio.Queue[AgentEvent],
    skill_reads: DansoSkillReads | None = None,
) -> ProgressDecoder:
    decoder = ProgressDecoder(skill_reads)
    pending = bytearray()
    total = 0
    while chunk := await stream.read(65536):
        total += len(chunk)
        if total > STREAM_CAP:
            raise ValueError('progress stream limit')
        pending.extend(chunk)
        while b'\n' in pending:
            line, _, rest = pending.partition(b'\n')
            pending = bytearray(rest)
            if len(line) > LINE_CAP:
                raise ValueError('progress line limit')
            event = decoder.feed(line)
            if event is not None:
                for item in event if isinstance(event, list) else [event]:
                    await queue.put(item)
        if len(pending) > LINE_CAP:
            raise ValueError('progress line limit')
    if pending:
        raise ValueError('truncated progress frame')
    return decoder
