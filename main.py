"""CLI RAG-базы знаний по документации 1С:ERP.

Команды:
  init-db                  — применить миграции БД (migrations/*.sql)
  index [--doc X] [--all]  — разобрать документацию, построить чанки и эмбеддинги
  show [--doc X]           — показать содержимое БД (процессы → шаги → чанки → изображения)
  search-process "запрос"  — поиск процессов по эмбеддингам
  search-chunk "запрос"    — поиск чанков (с ID шага и процесса)
  stats                    — сводные счётчики БД
  warmup                   — прогреть модель эмбеддингов (загрузка в память при старте)
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent.faq import (  # noqa: E402
    FAQService,
    build_process_faq_answer,
    build_process_question,
    build_step_faq_answer,
    build_step_question,
)
from rag1c.config import Settings  # noqa: E402
from rag1c.embeddings import get_embedder, warmup_embeddings  # noqa: E402
from rag1c.pipeline import index_documents  # noqa: E402
from rag1c.retrieval import DEPTHS, retrieve  # noqa: E402
from rag1c.store import KnowledgeStore  # noqa: E402


def setup_logging(settings: Settings) -> None:
    settings.log_file.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(sys.stderr),
            logging.FileHandler(settings.log_file, encoding="utf-8"),
        ],
    )
    # transformers/sentence-transformers сыплют предупреждениями — оставляем только ошибки
    for noisy in (
        "httpx", "httpx2", "urllib3", "huggingface_hub", "sentence_transformers",
        "transformers", "filelock",
    ):
        logging.getLogger(noisy).setLevel(logging.ERROR)


def cmd_init_db(args: argparse.Namespace, settings: Settings) -> int:
    with KnowledgeStore(settings) as store:
        applied = store.apply_migrations()
        print("Применены миграции:", ", ".join(applied))
        print("Статистика БД:", store.stats())
    return 0


def cmd_index(args: argparse.Namespace, settings: Settings) -> int:
    stats = index_documents(settings, name_filter=args.doc, force=args.force)
    print(
        f"Документов найдено: {stats.documents_found}; обработано: {stats.processed}; "
        f"пропущено (без изменений): {stats.skipped}; ошибок: {stats.failed}"
    )
    print(
        f"Записано: процессов={stats.processes}, шагов={stats.steps}, "
        f"чанков={stats.chunks}, изображений={stats.images}"
    )
    if stats.errors:
        print("Ошибки разбора:")
        for err in stats.errors:
            print(" -", err)
        return 1
    return 0


def cmd_show(args: argparse.Namespace, settings: Settings) -> int:
    with KnowledgeStore(settings) as store:
        processes = store.list_processes(args.doc)
        if not processes:
            print("Процессы не найдены.")
            return 1
        for row in processes:
            print("=" * 100)
            print(f"ПРОЦЕСС #{row['id']}: {row['title']}")
            print(f"  файл: {row['source_file_path']}")
            print(
                f"  шагов={row['step_count']}, чанков={row['chunk_count']}, "
                f"изображений={row['image_count']}, эмбеддинг процесса={row['has_embedding']}"
            )
            tree = store.get_process_tree(row["id"])
            if tree["description"]:
                print(f"  Описание: {tree['description']}")
            for step in tree["steps"]:
                print("-" * 90)
                print(
                    f"  ШАГ #{step['id']} (порядок {step['order_number']}): {step['title']}  "
                    f"[prev={step['previous_step_id']}, next={step['next_step_id']}]"
                )
                print(f"    краткое описание: {step['short_description']}")
                print("    содержание:")
                for line in step["content"].splitlines():
                    print("      " + line)
                print(f"    чанков: {len(step['chunks'])}")
                for chunk in step["chunks"]:
                    print(f"      ЧАНК #{chunk['id']} (порядок {chunk['order_number']}, "
                          f"эмбеддинг={chunk['has_embedding']}):")
                    for line in chunk["content"].splitlines():
                        print("        " + line)
                print(f"    изображений: {len(step['images'])}")
                for img in step["images"]:
                    print(
                        f"      ИЗОБРАЖЕНИЕ #{img['id']} (порядок {img['order_number']}): "
                        f"{img['image_path']}"
                    )
                    print(f"        описание: {img['description']}")
    return 0


def cmd_search(args: argparse.Namespace, settings: Settings) -> int:
    embedder = get_embedder(settings)
    vec = embedder.embed_query(args.query)
    with KnowledgeStore(settings) as store:
        if args.command == "search-process":
            hits = store.search_processes(vec, limit=args.k)
            print(f"Поиск по процессам (запрос: «{args.query}»):")
            for h in hits:
                print(f"  [{h['similarity']:.3f}] ПРОЦЕСС #{h['id']}: {h['title']}\n"
                      f"      файл: {h['source_file_name']}")
                if h["description"]:
                    print(f"      описание: {h['description']}")
        else:
            hits = store.search_chunks(vec, limit=args.k)
            print(f"Поиск по чанкам (запрос: «{args.query}»):")
            for h in hits:
                print(f"  [{h['similarity']:.3f}] ЧАНК #{h['id']} | ШАГ #{h['step_id']} "
                      f"(шаг {h['step_order']}: {h['step_title']}) | "
                      f"ПРОЦЕСС #{h['process_id']}: {h['process_title']}")
                for line in h["content"].splitlines():
                    print("      " + line)
    return 0


def cmd_stats(args: argparse.Namespace, settings: Settings) -> int:
    with KnowledgeStore(settings) as store:
        print("Статистика БД:", store.stats())
        meta = store.get_embedding_meta()
        print("Модель эмбеддингов:", meta)
    return 0


def cmd_warmup(args: argparse.Namespace, settings: Settings) -> int:
    started = time.monotonic()
    warmup_embeddings(settings)
    print(f"Модель эмбеддингов загружена и прогрета за {time.monotonic() - started:.1f} с")
    return 0


def cmd_retrieve(args: argparse.Namespace, settings: Settings) -> int:
    result = retrieve(
        args.query,
        args.depth,
        limit=args.k,
        min_similarity=args.min_similarity,
        process_id=args.process_id,
        settings=settings,
    )
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0 if result.status == "success" else 1


def _faq_row(entry) -> dict:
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


def _faq_sync_step_labels(answer: str, steps: list[dict]) -> str:
    """Обновить заголовки шагов в готовом ответе (формат «Шаг N. Название»)."""
    import re

    labels = {
        int(step["order_number"]): f"Шаг {int(step['order_number'])}. {step.get('title') or ''}"
        for step in steps
        if step.get("order_number") is not None
    }
    lines = []
    for line in answer.splitlines():
        match = re.match(r"^Шаг\s+(\d+)\.\s*(.*)$", line)
        if match and int(match.group(1)) in labels:
            line = labels[int(match.group(1))]
        lines.append(line)
    return "\n".join(lines)


def cmd_faq_seed(args: argparse.Namespace, settings: Settings) -> int:
    """Создать/обновить готовые ответы по шагам выбранных процессов (или всех процессов)."""
    service = FAQService(settings)
    with KnowledgeStore(settings) as store:
        if args.process_id:
            processes = store.get_processes_by_ids(list(args.process_id))
        else:
            processes = store.list_processes()
        created = 0
        updated = 0
        for process in processes:
            process_id = int(process["id"])
            title = str(process.get("title") or "").strip()
            if not title:
                continue
            process_question = (
                args.process_question.format(title=title)
                if args.process_question
                else build_process_question(title)
            )
            process_answer = build_process_faq_answer(store, process_id)
            existing_process = next(
                (entry for entry in service.list(active_only=False)
                 if entry.level == "process" and entry.process_id == process_id),
                None,
            )
            if existing_process is None:
                service.create(process_question, process_answer, process_id=process_id)
                created += 1
            elif existing_process.question != process_question:
                service.update(
                    existing_process.id, question=process_question, answer=process_answer
                )
                updated += 1
            elif existing_process.answer != process_answer:
                service.update(existing_process.id, answer=process_answer)
                updated += 1

            tree = store.get_process_tree(process_id)
            steps = tree.get("steps", []) if tree else []
            for step in steps:
                step_id = int(step["id"])
                order_number = int(step.get("order_number") or 0)
                step_title = str(step.get("title") or "").strip()
                if not step_title:
                    continue
                if args.limit_buttons and args.limit_buttons <= 10 and order_number > args.limit_buttons:
                    continue
                step_question = (
                    args.step_question.format(
                        order=order_number, title=step_title, process=title
                    )
                    if args.step_question
                    else build_step_question(step_title, process_title=title)
                )
                step_answer = build_step_faq_answer(store, process_id, step_id)
                step_answer = _faq_sync_step_labels(step_answer, steps)
                existing_step = next(
                    (entry for entry in service.list(active_only=False)
                     if entry.level == "step" and entry.step_id == step_id),
                    None,
                )
                if existing_step is None:
                    service.create(
                        step_question, step_answer, process_id=process_id, step_id=step_id
                    )
                    created += 1
                elif existing_step.question != step_question:
                    service.update(
                        existing_step.id, question=step_question, answer=step_answer
                    )
                    updated += 1
                elif existing_step.answer != step_answer:
                    service.update(existing_step.id, answer=step_answer)
                    updated += 1
            print(f"  процесс {process_id}: {title} — шагов {len(steps)}")
    print(f"FAQ-записи синхронизированы: создано {created}, обновлено {updated}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="RAG-база знаний по документации 1С:ERP")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init-db", help="Применить миграции БД")
    p.set_defaults(func=cmd_init_db)

    p = sub.add_parser("index", help="Разобрать документы и записать в БД")
    p.add_argument("--doc", default=None, help="Фильтр по названию файла (подстрока)")
    p.add_argument("--all", action="store_true", help="Обработать всю документацию")
    p.add_argument("--force", action="store_true", help="Переиндексировать даже без изменений")
    p.set_defaults(func=cmd_index)

    p = sub.add_parser("show", help="Показать содержимое БД")
    p.add_argument("--doc", default=None, help="Фильтр по названию процесса/файла (подстрока)")
    p.set_defaults(func=cmd_show)

    for name, func, help_text in (
        ("search-process", cmd_search, "Поиск процессов"),
        ("search-chunk", cmd_search, "Поиск чанков"),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("query")
        p.add_argument("-k", type=int, default=5)
        p.set_defaults(func=func)

    p = sub.add_parser("retrieve", help="Семантический поиск (overview | step | detail)")
    p.add_argument("query")
    p.add_argument("--depth", choices=DEPTHS, default="step")
    p.add_argument("-k", type=int, default=None, help="Число результатов векторного поиска")
    p.add_argument(
        "--min-similarity", type=float, default=None,
        help="Минимальная косинусная близость (по умолчанию из настроек)",
    )
    p.add_argument(
        "--process-id", type=int, default=None,
        help="Ограничить поиск одним процессом (по умолчанию — вся база)",
    )
    p.set_defaults(func=cmd_retrieve)

    p = sub.add_parser("stats", help="Сводные счётчики БД")
    p.set_defaults(func=cmd_stats)

    p = sub.add_parser("warmup", help="Прогреть модель эмбеддингов")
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

    p = sub.add_parser(
        "faq-seed",
        help="Создать/обновить готовые ответы FAQ по процессам и всем их шагам",
    )
    p.add_argument(
        "--process-id", type=int, action="append", default=None,
        help="ID процесса (можно повторять); по умолчанию — все процессы",
    )
    p.add_argument(
        "--process-question", default=None,
        help="Шаблон вопроса уровня процесса (поддерживает {title}); по умолчанию — естественный вопрос",
    )
    p.add_argument(
        "--step-question", default=None,
        help="Шаблон вопроса шага (поддерживает {order}, {title}, {process}); по умолчанию — естественный вопрос",
    )
    p.add_argument(
        "--limit-buttons", type=int, default=0,
        help="0 — все шаги процесса; N — включить только первые N шагов",
    )
    p.set_defaults(func=cmd_faq_seed)
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
        except Exception:  # noqa: BLE001
            pass
    settings = Settings()
    setup_logging(settings)
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args, settings)
    except Exception as exc:  # noqa: BLE001
        logging.getLogger("main").error("Ошибка выполнения: %s", exc)
        return 2


if __name__ == "__main__":
    sys.exit(main())
