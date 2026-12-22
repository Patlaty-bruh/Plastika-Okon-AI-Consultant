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


patch(
    "tests/test_backend.py",
    '''    async def process(
        self, message: str, history: list[Message], state: dict, *,
        selected_topic=None, selected_step=None, clarification=None,
    ) -> AgentResult:
        self.started.append(time.monotonic())
        self.calls.append((message, list(history), copy.deepcopy(state)))
        self.extra_calls.append({
            "selected_topic": selected_topic,
            "selected_step": selected_step,
            "clarification": clarification,
        })
''',
    '''    async def process(
        self, message: str, history: list[Message], state: dict, *,
        selected_topic=None, selected_step=None, clarification=None, request_id=None,
    ) -> AgentResult:
        self.started.append(time.monotonic())
        self.calls.append((message, list(history), copy.deepcopy(state)))
        self.extra_calls.append({
            "selected_topic": selected_topic,
            "selected_step": selected_step,
            "clarification": clarification,
            "request_id": request_id,
        })
''',
)

patch(
    "tests/test_backend.py",
    '''    async def process_stream(
        self, message, history, state, *, selected_topic=None, selected_step=None, clarification=None,
    ):
        self.started.append(time.monotonic())
        self.calls.append((message, list(history), copy.deepcopy(state)))
        self.extra_calls.append({
            "selected_topic": selected_topic,
            "selected_step": selected_step,
            "clarification": clarification,
        })
''',
    '''    async def process_stream(
        self, message, history, state, *, selected_topic=None, selected_step=None,
        clarification=None, request_id=None,
    ):
        self.started.append(time.monotonic())
        self.calls.append((message, list(history), copy.deepcopy(state)))
        self.extra_calls.append({
            "selected_topic": selected_topic,
            "selected_step": selected_step,
            "clarification": clarification,
            "request_id": request_id,
        })
''',
)

# Тест AgentClient: request_id передаётся в payload
patch(
    "tests/test_backend.py",
    '''        client = AgentClient(settings, transport=httpx.MockTransport(handler))
        try:
            result = await client.process("вопрос", [Message(role="user", content="старое")], {"current_topic": None})
        finally:
            await client.aclose()
        assert result.status == "success" and result.attachments[0].type == "image"
        assert seen[0]["message"] == "вопрос" and seen[0]["history"][0]["content"] == "старое"
''',
    '''        client = AgentClient(settings, transport=httpx.MockTransport(handler))
        try:
            result = await client.process(
                "вопрос", [Message(role="user", content="старое")], {"current_topic": None},
                request_id="req_client_1",
            )
        finally:
            await client.aclose()
        assert result.status == "success" and result.attachments[0].type == "image"
        assert seen[0]["message"] == "вопрос" and seen[0]["history"][0]["content"] == "старое"
        assert seen[0]["request_id"] == "req_client_1"
''',
)

# Новый тест: routing сохраняется в request_log (Redis-like FakeAdminStore)
patch(
    "tests/test_backend.py",
    '''# ---------- запуск ----------
''',
    '''@test
def routing_is_saved_to_request_log() -> None:
    """Результат маршрутизации сохраняется в записи request_log вместе с request_id."""
    from agent.schemas import RoutingInfo

    async def run() -> None:
        saved: list[dict] = []

        class FakeAdminStore:
            def save_request(self, row):
                saved.append(row)

            def touch_user(self, *args, **kwargs):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            store = FakeStore()
            telegram = FakeTelegram()
            agent = FakeStreamAgent(lambda msg, hist, state, topic, clar: _stream_events(
                [], state=state,
            ))

            async def handler(msg, hist, state, topic, clar):
                result = AgentResult(
                    status="success", message="Ответ из FAQ",
                    routing=RoutingInfo(
                        request_id="req_route", reason="faq", validation_result="valid",
                        faq_id=7, similarity=0.91, agent_called=False,
                        timings={"validation_sec": 0.001},
                    ),
                )
                async for event in _stream_events([], state=state):
                    yield event
                yield {"type": "result", "result": result.model_dump()}

            agent = FakeStreamAgent(handler)
            settings = _settings(Path(tmp))
            from backend.app.services.worker import MessageWorker
            worker = MessageWorker(settings, agent=agent, telegram=telegram, store=store,
                                   admin_store=FakeAdminStore())
            from backend.app.services.polling import new_request_id
            from backend.app.services.requests import RequestRecord, utcnow
            record = RequestRecord(
                request_id="req_route", chat_id=CHAT_ID, user_id=USER_ID,
                user_name="Имя", username="user", message="привет из FAQ", received_at=utcnow(),
            )
            from backend.app.services.worker import IncomingMessage
            await worker.handle_message(IncomingMessage(
                update_id=1, chat_id=CHAT_ID, text="привет из FAQ", user_id=USER_ID,
                record=record,
            ))
            assert saved, "запись не сохранена"
            row = saved[-1]
            assert row["request_id"] == "req_route"
            assert row["routing"]["reason"] == "faq"
            assert row["routing"]["faq_id"] == 7
            assert row["routing"]["agent_called"] is False
            assert row["agent_status"] == "success"
            assert any(stage["key"] == "rag_agent" and "FAQ" in stage["subtitle"]
                       for stage in row["stages"]), row["stages"]
            assert agent.extra_calls[0]["request_id"] == "req_route"

    asyncio.run(run())


# ---------- запуск ----------
''',
)

print("DONE")
