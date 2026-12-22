from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def patch(rel: str, old: str, new: str) -> None:
    path = ROOT / rel
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    old = old.replace("\r\n", "\n")
    new = new.replace("\r\n", "\n")
    count = text.count(old)
    if count != 1:
        raise SystemExit(f"PATCH FAIL {rel}: expected 1 match, got {count}\n{old[:300]}")
    path.write_text(text.replace(old, new, 1), encoding="utf-8")
    print("OK", rel)


patch(
    "tests/test_router.py",
    '''            settings, store, embedder, service, router, _ = _fixture(Path(tmp))
            # даже если FAQ идеально подходит, мусор отсекается раньше
            service.create("!!!!", "ответ", process_id=PROCESS_ID)
            decision = await router.route("!!! ???")
''',
    '''            settings, store, embedder, service, router, _ = _fixture(Path(tmp))
            # даже если в FAQ есть похожая запись, мусор отсекается раньше
            store.seed(question="!!!", answer="ответ", process_id=PROCESS_ID,
                       embedding=[1.0, 0.0, 0.0])
            decision = await router.route("!!! ???")
''',
)

patch(
    "tests/test_router.py",
    '''            service.create(question, "Ответ 1", process_id=PROCESS_ID)
            service.create("Дубликат вопроса", "Ответ 2", process_id=PROCESS_ID)
            decision = await router.route(question)
            assert decision.reason == "agent_fallback", decision
            assert decision.result is None and decision.agent_called is True
            assert embedder.calls == [question], embedder.calls

            # слабое совпадение (ниже порога) → Agent
            store.entries.clear()
            service.create(question, "Ответ 1", process_id=PROCESS_ID)
            decision = await router.route(weak)
''',
    '''            service.create(question, "Ответ 1", process_id=PROCESS_ID)
            service.create("Дубликат вопроса", "Ответ 2", process_id=PROCESS_ID)
            embedder.calls.clear()
            decision = await router.route(question)
            assert decision.reason == "agent_fallback", decision
            assert decision.result is None and decision.agent_called is True
            assert embedder.calls == [question], embedder.calls

            # слабое совпадение (ниже порога) → Agent
            store.entries.clear()
            service.create(question, "Ответ 1", process_id=PROCESS_ID)
            embedder.calls.clear()
            decision = await router.route(weak)
''',
)

patch(
    "tests/test_router.py",
    '''            service.create(question, "Готовый ответ про процесс", process_id=PROCESS_ID)
            decision = await router.route(question)
            assert decision.reason == "faq", decision
''',
    '''            service.create(question, "Готовый ответ про процесс", process_id=PROCESS_ID)
            embedder.calls.clear()
            decision = await router.route(question)
            assert decision.reason == "faq", decision
''',
)

patch(
    "tests/test_router.py",
    '''            service.create(
                question, "Готовый ответ про шаг", process_id=PROCESS_ID, step_id=STEP_2
            )
            decision = await router.route(question)
''',
    '''            service.create(
                question, "Готовый ответ про шаг", process_id=PROCESS_ID, step_id=STEP_2
            )
            embedder.calls.clear()
            decision = await router.route(question)
''',
)

patch(
    "tests/test_router.py",
    '''            service.create(q1, "Ответ процесса", process_id=PROCESS_ID)
            service.create(q2, "Ответ шага", process_id=PROCESS_ID, step_id=STEP_2)

            first = await router.route(q1)
''',
    '''            service.create(q1, "Ответ процесса", process_id=PROCESS_ID)
            service.create(q2, "Ответ шага", process_id=PROCESS_ID, step_id=STEP_2)
            embedder.calls.clear()

            first = await router.route(q1)
''',
)

patch(
    "tests/test_router.py",
    '''    def encode(self, texts, **kwargs):
        self.encoded.append(list(texts))
        return np.asarray([[1.0, 0.0, 0.0] for _ in texts], dtype=np.float32)
''',
    '''    def encode(self, texts, **kwargs):
        self.encoded.append(list(texts))
        return np.asarray(
            [[1.0, 0.0, 0.0] if "оформить" in text else [0.0, 1.0, 0.0] for text in texts],
            dtype=np.float32,
        )
''',
)

patch(
    "tests/test_router.py",
    '''            assert fallback.json()["routing"]["reason"] == "agent_fallback"
            assert fallback.json()["routing"]["agent_called"] is True
            assert agent.calls and agent.calls[-1]["request_id"] == "req_agent"
''',
    '''            assert fallback.json()["routing"]["reason"] == "agent_fallback"
            assert fallback.json()["routing"]["request_id"] == "req_agent"
            assert fallback.json()["routing"]["agent_called"] is True
            assert agent.calls and agent.calls[-1]["message"] == "Совершенно новый вопрос"
''',
)

print("DONE")
