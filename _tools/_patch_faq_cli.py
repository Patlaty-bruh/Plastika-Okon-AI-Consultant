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
    "main.py",
    '''from rag1c.config import Settings  # noqa: E402
from rag1c.embeddings import get_embedder, warmup_embeddings  # noqa: E402
from rag1c.pipeline import index_documents  # noqa: E402
from rag1c.retrieval import DEPTHS, retrieve  # noqa: E402
from rag1c.store import KnowledgeStore  # noqa: E402
''',
    '''from agent.faq import (  # noqa: E402
    FAQService,
    build_process_faq_answer,
    build_step_faq_answer,
)
from rag1c.config import Settings  # noqa: E402
from rag1c.embeddings import get_embedder, warmup_embeddings  # noqa: E402
from rag1c.pipeline import index_documents  # noqa: E402
from rag1c.retrieval import DEPTHS, retrieve  # noqa: E402
from rag1c.store import KnowledgeStore  # noqa: E402
''',
)

patch(
    "main.py",
    '''def build_parser() -> argparse.ArgumentParser:
''',
    '''def _faq_row(entry) -> dict:
    data = entry.model_dump()
    data["embedding_size"] = len(data.pop("embedding", []))
    return data


def cmd_faq_add(args: argparse.Namespace, settings: Settings) -> int:
    service = FAQService(settings)
    with KnowledgeStore(settings) as store:
        answer = (args.answer or "").strip()
        if not answer:
            if args.step_id is not None:
                answer = build_step_faq_answer(store, args.process_id, args.step_id)
            else:
                answer = build_process_faq_answer(store, args.process_id)
    entry = service.create(
        args.question,
        answer,
        process_id=args.process_id,
        step_id=args.step_id,
    )
    print(json.dumps(_faq_row(entry), ensure_ascii=False, indent=2))
    return 0


def cmd_faq_update(args: argparse.Namespace, settings: Settings) -> int:
    service = FAQService(settings)
    active: bool | None = None
    if args.active:
        active = True
    if args.inactive:
        active = False
    entry = service.update(
        args.faq_id,
        question=args.question,
        answer=args.answer,
        process_id=args.process_id,
        step_id=args.step_id,
        step_id_provided=args.step_id is not None or args.level is not None,
        level=args.level,
        is_active=active,
    )
    if entry is None:
        print(f"FAQ #{args.faq_id} не найден.")
        return 1
    print(json.dumps(_faq_row(entry), ensure_ascii=False, indent=2))
    return 0


def cmd_faq_list(args: argparse.Namespace, settings: Settings) -> int:
    service = FAQService(settings)
    if args.query:
        outcome = service.search(args.query)
        print(
            f"FAQ-поиск: «{args.query}» | threshold={settings.faq_min_similarity} "
            f"| best={outcome.best_similarity} | ambiguous={outcome.ambiguous}"
        )
        if outcome.entry is not None:
            print(json.dumps(_faq_row(outcome.entry), ensure_ascii=False, indent=2))
        else:
            print("Уверенное однозначное совпадение не найдено — запрос уйдёт в Agent.")
        return 0
    entries = service.list(active_only=not args.all)
    if not entries:
        print("FAQ-записи не найдены.")
        return 0
    for entry in entries:
        print(
            f"#{entry.id} [{entry.level}] active={entry.is_active} "
            f"process_id={entry.process_id} step_id={entry.step_id}"
        )
        print(f"  вопрос: {entry.question}")
        print("  ответ:")
        for line in entry.answer.splitlines():
            print("    " + line)
    return 0


def cmd_faq_rebuild(args: argparse.Namespace, settings: Settings) -> int:
    service = FAQService(settings)
    entries = service.list(active_only=False)
    if args.faq_id is not None:
        entries = [entry for entry in entries if entry.id == args.faq_id]
        if not entries:
            print(f"FAQ #{args.faq_id} не найден.")
            return 1
    with KnowledgeStore(settings) as store:
        for entry in entries:
            if entry.step_id is not None:
                answer = build_step_faq_answer(store, entry.process_id, entry.step_id)
            else:
                answer = build_process_faq_answer(store, entry.process_id)
            updated = service.update(entry.id, answer=answer)
            print(f"FAQ #{entry.id}: ответ обновлён" + ("" if updated else " (не найден)"))
    return 0


def build_parser() -> argparse.ArgumentParser:
''',
)

patch(
    "main.py",
    '''    p = sub.add_parser("warmup", help="Прогреть модель эмбеддингов")
    p.set_defaults(func=cmd_warmup)
    return parser
''',
    '''    p = sub.add_parser("warmup", help="Прогреть модель эмбеддингов")
    p.set_defaults(func=cmd_warmup)

    p = sub.add_parser("faq-add", help="Добавить FAQ-запись (ответ можно не указывать — соберётся из БД)")
    p.add_argument("question")
    p.add_argument("--process-id", type=int, required=True)
    p.add_argument("--step-id", type=int, default=None)
    p.add_argument("--answer", default="", help="Готовый ответ; по умолчанию собирается из документации")
    p.set_defaults(func=cmd_faq_add)

    p = sub.add_parser("faq-update", help="Изменить/отключить FAQ-запись")
    p.add_argument("faq_id", type=int)
    p.add_argument("--question", default=None)
    p.add_argument("--answer", default=None)
    p.add_argument("--process-id", type=int, default=None)
    p.add_argument("--step-id", type=int, default=None)
    p.add_argument("--level", choices=("process", "step"), default=None)
    p.add_argument("--active", action="store_true")
    p.add_argument("--inactive", action="store_true")
    p.set_defaults(func=cmd_faq_update)

    p = sub.add_parser("faq-list", help="Показать FAQ-записи или проверить FAQ-поиск")
    p.add_argument("--all", action="store_true", help="Показать и отключённые записи")
    p.add_argument("--query", default=None, help="Проверить семантический поиск по FAQ")
    p.set_defaults(func=cmd_faq_list)

    p = sub.add_parser("faq-rebuild", help="Пересобрать готовые ответы FAQ из текущей документации")
    p.add_argument("--id", dest="faq_id", type=int, default=None)
    p.set_defaults(func=cmd_faq_rebuild)
    return parser
''',
)

print("DONE")
