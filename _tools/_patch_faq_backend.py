from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def patch(rel: str, old: str, new: str) -> None:
    path = ROOT / rel
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    old = old.replace("\r\n", "\n")
    new = new.replace("\r\n", "\n")
    count = text.count(old)
    if count != 1:
        raise SystemExit(f"PATCH FAIL {rel}: expected 1 match, got {count}\n{old[:400]}")
    path.write_text(text.replace(old, new, 1), encoding="utf-8")
    print("OK", rel)


# ---------- requests.py ----------
patch(
    "backend/app/services/requests.py",
    '''    opik_trace_id: str | None = None
    attachments_count: int = 0
''',
    '''    opik_trace_id: str | None = None
    attachments_count: int = 0
    routing: dict[str, Any] | None = None
''',
)
patch(
    "backend/app/services/requests.py",
    '''            "attachments_count": self.attachments_count,
            "stages": self.stages,
''',
    '''            "attachments_count": self.attachments_count,
            "routing": self.routing,
            "stages": self.stages,
''',
)

# ---------- admin_store.py ----------
patch(
    "backend/app/database/admin_store.py",
    '''    opik_trace_id      TEXT,
    attachments_count  INTEGER DEFAULT 0,
    stages             JSONB NOT NULL DEFAULT '[]'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_request_log_received ON request_log (received_at DESC);
''',
    '''    opik_trace_id      TEXT,
    attachments_count  INTEGER DEFAULT 0,
    routing            JSONB,
    stages             JSONB NOT NULL DEFAULT '[]'::jsonb
);

ALTER TABLE request_log ADD COLUMN IF NOT EXISTS routing JSONB;

CREATE INDEX IF NOT EXISTS idx_request_log_received ON request_log (received_at DESC);
''',
)
patch(
    "backend/app/database/admin_store.py",
    '''            "llm_calls", "tokens_in", "tokens_out", "opik_trace_id", "attachments_count", "stages",
        )
        values = []
        for column in columns:
            value = record.get(column)
            if column == "stages":
                from psycopg.types.json import Jsonb

                value = Jsonb(value or [])
            values.append(value)
''',
    '''            "llm_calls", "tokens_in", "tokens_out", "opik_trace_id", "attachments_count",
            "routing", "stages",
        )
        values = []
        for column in columns:
            value = record.get(column)
            if column in ("stages", "routing"):
                from psycopg.types.json import Jsonb

                value = Jsonb(value if value is not None else ([] if column == "stages" else None))
            values.append(value)
''',
)

# ---------- agent_client.py ----------
patch(
    "backend/app/services/agent_client.py",
    '''    def _payload(
        self,
        message: str,
        history: list[Message],
        state: dict | None,
        selected_topic: SelectedTopic | dict[str, Any] | None,
        selected_step: SelectedStep | dict[str, Any] | None,
        clarification: ClarificationContext | dict[str, Any] | None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "message": message,
            "history": [m.model_dump() for m in history],
            "state": state or None,
        }
''',
    '''    def _payload(
        self,
        message: str,
        history: list[Message],
        state: dict | None,
        selected_topic: SelectedTopic | dict[str, Any] | None,
        selected_step: SelectedStep | dict[str, Any] | None,
        clarification: ClarificationContext | dict[str, Any] | None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "message": message,
            "history": [m.model_dump() for m in history],
            "state": state or None,
        }
        if request_id:
            payload["request_id"] = request_id
''',
)
patch(
    "backend/app/services/agent_client.py",
    '''        selected_step: SelectedStep | dict[str, Any] | None = None,
        clarification: ClarificationContext | dict[str, Any] | None = None,
    ) -> AgentResult:
        """Отправить сообщение с историей и state, вернуть провалидированный ответ агента."""
        payload = self._payload(message, history, state, selected_topic, selected_step, clarification)
''',
    '''        selected_step: SelectedStep | dict[str, Any] | None = None,
        clarification: ClarificationContext | dict[str, Any] | None = None,
        request_id: str | None = None,
    ) -> AgentResult:
        """Отправить сообщение с историей и state, вернуть провалидированный ответ агента."""
        payload = self._payload(
            message, history, state, selected_topic, selected_step, clarification, request_id
        )
''',
)
patch(
    "backend/app/services/agent_client.py",
    '''        selected_step: SelectedStep | dict[str, Any] | None = None,
        clarification: ClarificationContext | dict[str, Any] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Потоковый вызов агента: события NDJSON (text_start/text_delta/text_end/image/result)."""
        payload = self._payload(message, history, state, selected_topic, selected_step, clarification)
''',
    '''        selected_step: SelectedStep | dict[str, Any] | None = None,
        clarification: ClarificationContext | dict[str, Any] | None = None,
        request_id: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Потоковый вызов агента: события NDJSON (text_start/text_delta/text_end/image/result)."""
        payload = self._payload(
            message, history, state, selected_topic, selected_step, clarification, request_id
        )
''',
)

# ---------- worker.py ----------
patch(
    "backend/app/services/worker.py",
    '''            async for event in self._agent.process_stream(
                item.text, history, state,
                selected_topic=item.selected_topic,
                selected_step=item.selected_step,
                clarification=clarification,
            ):
''',
    '''            async for event in self._agent.process_stream(
                item.text, history, state,
                selected_topic=item.selected_topic,
                selected_step=item.selected_step,
                clarification=clarification,
                request_id=record.request_id if record is not None else None,
            ):
''',
)
patch(
    "backend/app/services/worker.py",
    '''            result = await self._agent.process(
                item.text, history, state,
                selected_topic=item.selected_topic,
                selected_step=item.selected_step,
                clarification=clarification,
            )
''',
    '''            result = await self._agent.process(
                item.text, history, state,
                selected_topic=item.selected_topic,
                selected_step=item.selected_step,
                clarification=clarification,
                request_id=record.request_id if record is not None else None,
            )
''',
)
patch(
    "backend/app/services/worker.py",
    '''        if record is not None:
            record.agent_sec = agent_sec
            record.stages.append(
                make_stage(
                    "rag_agent", "SearchPlan сформирован · ответ получен", agent_sec,
                    started_at=record.started_at, finished_at=utcnow(),
                )
            )
            self._add_metrics_stages(record, result)
''',
    '''        if record is not None:
            record.agent_sec = agent_sec
            routing = getattr(result, "routing", None)
            if routing is not None:
                record.routing = routing.model_dump()
            reason = getattr(routing, "reason", None)
            if reason == "invalid":
                subtitle = "Сообщение отклонено валидатором"
            elif reason == "direct_response":
                subtitle = "Готовый ответ (правило обработки сообщений)"
            elif reason == "faq":
                subtitle = "Ответ из FAQ"
            else:
                subtitle = "SearchPlan сформирован · ответ получен"
            record.stages.append(
                make_stage(
                    "rag_agent", subtitle, agent_sec,
                    started_at=record.started_at, finished_at=utcnow(),
                )
            )
            self._add_metrics_stages(record, result)
''',
)

print("DONE")
