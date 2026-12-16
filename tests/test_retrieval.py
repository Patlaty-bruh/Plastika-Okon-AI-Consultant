"""Минимальный тестовый сценарий для retrieval (rag1c/retrieval.py).

Запуск:  .venv\\Scripts\\python tests\\test_retrieval.py

Проверки 1–6, 8, 9 работают с реальной БД и моделью эмбеддингов (нужны поднятый PostgreSQL
и проиндексированная документация). Проверки 7 и 10 (технические ошибки, слияние выдач) —
на заглушках, без БД и без модели.
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import psycopg

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from rag1c.config import Settings  # noqa: E402
from rag1c.retrieval import (  # noqa: E402
    PARTIAL_MATCH_FACTOR,
    EmbeddingError,
    RetrievalStorageError,
    _merge_hybrid,
    retrieve,
    retrieve_many,
)
from rag1c.store import KnowledgeStore  # noqa: E402

TESTS = []


def test(func):
    TESTS.append(func)
    return func


def _all_image_paths_exist(result) -> bool:
    return all((PROJECT_ROOT / image.image_path).exists() for image in result.images)


# ---------- 1. поиск подходящего процесса (overview) ----------


@test
def test_overview_finds_process(settings: Settings) -> None:
    res = retrieve("Как оформить производство без заказа?", "overview", limit=3, settings=settings)
    assert res.status == "success", res.message
    assert res.depth == "overview"
    assert res.processes, "нет найденных процессов"
    top = res.processes[0]
    assert "производств" in top.title.lower() and "без заказа" in top.title.lower(), top.title
    assert top.description, "у процесса нет описания"
    assert top.similarity > 0.6, top.similarity
    # на глубине overview чанки/шаги/изображения не извлекаются
    assert res.chunks == [] and res.steps == [] and res.images == []
    # 5. возврат исходного файла
    assert res.source_files, "нет source_files"
    assert res.source_files[0].source_file_name.endswith(".docx")
    assert (settings.docs_dir / res.source_files[0].source_file_path).exists(), (
        res.source_files[0].source_file_path
    )


# ---------- 2. поиск подходящего шага (step) ----------


@test
def test_step_finds_step_with_content_and_images(settings: Settings) -> None:
    res = retrieve(
        "как списать ТМЦ из эксплуатации при поломке", "step", limit=3, settings=settings
    )
    assert res.status == "success", res.message
    assert res.depth == "step"
    assert res.chunks, "нет найденных чанков"
    assert res.steps, "нет родительских шагов"
    # у каждого чанка есть родительский шаг и процесс
    step_ids = {s.id for s in res.steps}
    process_ids = {p.id for p in res.processes}
    for chunk in res.chunks:
        assert chunk.step_id in step_ids, chunk
        assert chunk.process_id in process_ids, chunk
    # на глубине step шаг отдаётся с полным содержанием
    for step in res.steps:
        assert step.content, f"у шага {step.id} нет полного содержания"
        assert step.process_id in process_ids
    # связи соседних шагов сохранены
    assert any(s.previous_step_id or s.next_step_id for s in res.steps)


# ---------- 3. поиск конкретного фрагмента (detail) ----------


@test
def test_detail_returns_fragments_only(settings: Settings) -> None:
    res = retrieve(
        "какое поле указывает цеховую кладовую в заказе материалов",
        "detail",
        limit=3,
        settings=settings,
    )
    assert res.status == "success", res.message
    assert res.depth == "detail"
    assert res.chunks, "нет найденных фрагментов"
    assert res.steps, "нет информации о родительском шаге"
    for step in res.steps:
        assert step.content is None, "на глубине detail полное содержание шага не отдаётся"
        assert step.title, "у шага нет названия"
    # фрагменты несут текст и похожесть
    assert all(c.content and c.similarity > 0 for c in res.chunks)


# ---------- 4. возврат связанных изображений ----------


@test
def test_images_are_returned_and_exist_on_disk(settings: Settings) -> None:
    res = retrieve(
        "Добавить выпускаемую продукцию в производство без заказа", "step", limit=2,
        settings=settings,
    )
    assert res.status == "success", res.message
    assert res.images, "у найденных шагов нет изображений"
    step_ids = {s.id for s in res.steps}
    for image in res.images:
        assert image.step_id in step_ids, "изображение не относится к найденным шагам"
        assert image.image_path and image.description, image
    assert _all_image_paths_exist(res), "файл изображения отсутствует на диске"
    # у шага с несколькими изображениями возвращаются все, по порядку
    counts: dict[int, list[int]] = {}
    for image in res.images:
        counts.setdefault(image.step_id, []).append(image.order_number)
    assert any(len(v) > 1 for v in counts.values()), counts
    assert any(v == sorted(v) for v in counts.values()), counts


@test
def test_no_images_is_not_an_error(settings: Settings) -> None:
    # берём чанк шага, у которого нет ни одного изображения, и ищем по его же тексту
    with KnowledgeStore(settings) as store:
        row = store._conn.execute(  # noqa: SLF001
            """
            SELECT c.content FROM chunks c
            JOIN steps s ON s.id = c.step_id
            WHERE NOT EXISTS (SELECT 1 FROM images i WHERE i.step_id = s.id)
            ORDER BY length(c.content)
            LIMIT 1
            """
        ).fetchone()
    assert row is not None, "в БД нет шагов без изображений для проверки"
    res = retrieve(row[0], "step", limit=1, min_similarity=0.0, settings=settings)
    assert res.status == "success", res.message
    assert res.chunks and res.steps
    assert res.images == [], "у шага нет изображений, но они появились в результате"
    assert "не ошибка" in res.message


# ---------- 6. ничего не найдено ----------


@test
def test_not_found_for_irrelevant_query(settings: Settings) -> None:
    res = retrieve("рецепт борща с капустой", "step", settings=settings)
    assert res.status == "not_found", res.message
    assert res.processes == [] and res.chunks == [] and res.steps == []
    assert res.images == [] and res.source_files == []
    assert "не найдено" in res.message


@test
def test_not_found_for_empty_query(settings: Settings) -> None:
    res = retrieve("   ", "overview", settings=settings)
    assert res.status == "not_found"
    assert "Пустой запрос" in res.message


@test
def test_not_found_overview_for_irrelevant_query(settings: Settings) -> None:
    res = retrieve("настроить телеграм бота на python", "overview", settings=settings)
    assert res.status == "not_found", res.message
    assert res.processes == []


@test
def test_invalid_depth_raises(settings: Settings) -> None:
    try:
        retrieve("запрос", "unknown", settings=settings)
    except ValueError as exc:
        assert "Неизвестная глубина" in str(exc)
    else:
        raise AssertionError("ожидалась ValueError")


# ---------- 7. технические ошибки ----------


class _BrokenEmbedder:
    def embed_query(self, text: str) -> np.ndarray:
        raise RuntimeError("модель недоступна")


class _WrongShapeEmbedder:
    def embed_query(self, text: str) -> np.ndarray:
        return np.ones(3, dtype=np.float32)


class _NanEmbedder:
    def embed_query(self, text: str) -> np.ndarray:
        vec = np.ones(1024, dtype=np.float32)
        vec[0] = np.nan
        return vec


class _ZeroEmbedder:
    def embed_query(self, text: str) -> np.ndarray:
        return np.zeros(1024, dtype=np.float32)


class _BrokenStore:
    def search_processes(self, *args, **kwargs):
        raise psycopg.OperationalError("connection lost")

    def search_chunks(self, *args, **kwargs):
        raise psycopg.OperationalError("connection lost")


class _GoodEmbedder:
    def embed_query(self, text: str) -> np.ndarray:
        return np.ones(1024, dtype=np.float32) / np.sqrt(1024)


@test
def test_embedding_error_keeps_cause(settings: Settings) -> None:
    # ошибка модели — исходная причина сохраняется
    try:
        retrieve("запрос", "step", settings=settings, embedder=_BrokenEmbedder())
    except EmbeddingError as exc:
        assert isinstance(exc.__cause__, RuntimeError), exc.__cause__
    else:
        raise AssertionError("ожидалась EmbeddingError")
    # некорректный формат вектора — тоже EmbeddingError (своей причины нет)
    for fake in (_WrongShapeEmbedder(), _NanEmbedder(), _ZeroEmbedder()):
        try:
            retrieve("запрос", "step", settings=settings, embedder=fake)
        except EmbeddingError as exc:
            assert "Некорректный формат embedding" in str(exc), str(exc)
        else:
            raise AssertionError(f"ожидалась EmbeddingError для {type(fake).__name__}")


@test
def test_db_error_keeps_cause(settings: Settings) -> None:
    try:
        retrieve("запрос", "step", settings=settings, embedder=_GoodEmbedder(), store=_BrokenStore())
    except RetrievalStorageError as exc:
        assert isinstance(exc.__cause__, psycopg.OperationalError), exc.__cause__
    else:
        raise AssertionError("ожидалась RetrievalStorageError")


@test
def test_db_connection_error_keeps_cause(settings: Settings) -> None:
    bad = settings.model_copy(update={"postgres_port": 1})  # заведомо закрытый порт
    try:
        retrieve("запрос", "overview", settings=bad, embedder=_GoodEmbedder())
    except RetrievalStorageError as exc:
        assert exc.__cause__ is not None
    else:
        raise AssertionError("ожидалась RetrievalStorageError")


@test
def test_db_error_is_not_not_found(settings: Settings) -> None:
    try:
        retrieve("запрос", "step", settings=settings, embedder=_GoodEmbedder(), store=_BrokenStore())
    except RetrievalStorageError:
        return
    except Exception as exc:  # noqa: BLE001
        raise AssertionError(f"неожиданное исключение: {type(exc).__name__}: {exc}") from exc
    raise AssertionError("техническая ошибка не должна превращаться в результат поиска")


# ---------- 8. поиск в рамках процесса (process_id) ----------


@test
def test_scoped_step_returns_only_process(settings: Settings) -> None:
    res = retrieve("как добавить продукцию", "step", limit=5, process_id=4, settings=settings)
    assert res.status == "success", res.message
    assert res.process_id == 4
    assert res.chunks, "нет найденных фрагментов"
    assert all(c.process_id == 4 for c in res.chunks), {c.process_id for c in res.chunks}
    assert all(s.process_id == 4 for s in res.steps), {s.process_id for s in res.steps}


@test
def test_scoped_overview_returns_only_process(settings: Settings) -> None:
    res = retrieve("как оформить производство без заказа", "overview", limit=5, process_id=3, settings=settings)
    assert res.status == "success", res.message
    assert res.process_id == 3
    assert res.processes, "нет найденных процессов"
    assert all(p.id == 3 for p in res.processes), [p.id for p in res.processes]
    assert res.source_files and all(f.process_id == 3 for f in res.source_files)


class _ClosableBrokenStore:
    """Store, который падает при поиске; считает вызовы close()."""

    closed = 0

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def __enter__(self) -> "_ClosableBrokenStore":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        type(self).closed += 1

    def search_processes(self, *args, **kwargs):
        raise psycopg.OperationalError("connection lost")

    def search_chunks(self, *args, **kwargs):
        raise psycopg.OperationalError("connection lost")


@test
def test_own_store_is_closed_on_db_error(settings: Settings) -> None:
    import rag1c.retrieval as retrieval_module

    original = retrieval_module.KnowledgeStore
    _ClosableBrokenStore.closed = 0
    retrieval_module.KnowledgeStore = _ClosableBrokenStore
    try:
        try:
            retrieve("запрос", "step", settings=settings, embedder=_GoodEmbedder())
        except RetrievalStorageError:
            pass
        else:
            raise AssertionError("ожидалась RetrievalStorageError")
        assert _ClosableBrokenStore.closed >= 1, "соединение с БД не закрыто при ошибке поиска"
    finally:
        retrieval_module.KnowledgeStore = original


@test
def test_db_error_message_is_clear_and_has_dev_details(settings: Settings) -> None:
    try:
        retrieve("запрос", "step", settings=settings, embedder=_GoodEmbedder(), store=_BrokenStore())
    except RetrievalStorageError as exc:
        text = str(exc)
        assert "база данных недоступна" in text, text
        assert "Для разработчика" in text, text
    else:
        raise AssertionError("ожидалась RetrievalStorageError")


@test
def test_scoped_search_can_be_empty(settings: Settings) -> None:
    res = retrieve("рецепт борща", "step", limit=5, process_id=3, settings=settings)
    assert res.status == "not_found", res.status
    assert "ничего не найдено" in res.message, res.message
    assert "Для разработчика" in res.message, res.message
    assert "process_id=3" in res.message, res.message
    assert res.process_id == 3


@test
def test_global_search_not_limited(settings: Settings) -> None:
    res = retrieve("как оформить производство без заказа", "overview", limit=5, settings=settings)
    assert res.status == "success", res.message
    assert res.process_id is None
    assert len({p.id for p in res.processes}) >= 2, "глобальный поиск должен возвращать разные процессы"


@test
def test_invalid_process_id(settings: Settings) -> None:
    for bad in (0, -1, True):
        try:
            retrieve("как добавить продукцию", "step", process_id=bad, settings=settings)
        except ValueError:
            pass
        else:
            raise AssertionError(f"process_id={bad!r} должен вызывать ValueError")


# ---------- 9. гибридный поиск: ключевые слова + вектор ----------


@test
def test_lexical_finds_exact_code(settings: Settings) -> None:
    # артикул/код есть в тексте, но не является словарным словом — его находит ключевой поиск
    res = retrieve("07000.Белый_Створка", "detail", limit=3, settings=settings)
    assert res.status == "success", res.message
    assert res.chunks, "нет найденных фрагментов"
    assert any("07000" in c.content for c in res.chunks), "совпадение по коду не найдено"
    assert res.chunks[0].similarity == max(c.similarity for c in res.chunks)


@test
def test_lexical_finds_by_keyword(settings: Settings) -> None:
    res = retrieve("штапик", "detail", limit=3, settings=settings)
    assert res.status == "success", res.message
    assert any("штапик" in c.content.lower() for c in res.chunks), "совпадение по слову не найдено"


@test
def test_lexical_respects_process_scope(settings: Settings) -> None:
    with KnowledgeStore(settings) as store:
        found = store.search_chunks_lexical("07000", limit=5, process_id=4)
        empty = store.search_chunks_lexical("07000", limit=5, process_id=10)
    assert found, "в процессе 4 должны быть совпадения по коду 07000"
    assert all(h["process_id"] == 4 for h in found), {h["process_id"] for h in found}
    assert empty == [], "поиск в рамках процесса 10 не должен возвращать чужие фрагменты"
    assert all(h["match"] in ("all", "any") for h in found)


@test
def test_hybrid_can_be_disabled(settings: Settings) -> None:
    vectors_only = settings.model_copy(update={"search_hybrid_enabled": False})
    hybrid = retrieve("07000.Белый_Створка", "detail", limit=3, settings=settings)
    dense = retrieve("07000.Белый_Створка", "detail", limit=3, settings=vectors_only)
    assert hybrid.status == "success" and dense.status == "success", dense.message
    assert hybrid.chunks[0].similarity >= dense.chunks[0].similarity, (
        hybrid.chunks[0].similarity,
        dense.chunks[0].similarity,
    )
    assert any("07000" in c.content for c in hybrid.chunks), "ключевое совпадение потеряно в гибриде"


@test
def test_semantic_results_not_lost_in_hybrid(settings: Settings) -> None:
    # запрос без точных ключевых совпадений: порядок задаёт векторный поиск
    res = retrieve("закрытие месяца", "overview", limit=5, settings=settings)
    assert res.status == "success", res.message
    assert res.processes
    assert "закрыт" in res.processes[0].title.lower(), res.processes[0].title
    assert res.processes[0].similarity < settings.search_lexical_weight, res.processes[0].similarity


# ---------- 10. слияние векторной и ключевой выдач (без БД и модели) ----------


@test
def test_merge_hybrid_merges_and_ranks(settings: Settings) -> None:
    dense = [
        {"id": 1, "title": "A", "similarity": 0.60},
        {"id": 2, "title": "B", "similarity": 0.20},  # ниже порога и нет в ключевой выдаче
        {"id": 3, "title": "C", "similarity": 0.50},
    ]
    lexical = [
        {"id": 4, "title": "D", "rank": 0.8, "match": "all"},
        {"id": 3, "title": "C", "rank": 0.2, "match": "all"},
    ]
    hits = _merge_hybrid(dense, lexical, threshold=0.45, lexical_weight=0.85, limit=10)
    assert [h["id"] for h in hits] == [4, 1, 3], [h["id"] for h in hits]
    by_id = {h["id"]: h for h in hits}
    assert by_id[4]["similarity"] == 0.85, by_id[4]
    assert by_id[3]["similarity"] == 0.50, by_id[3]  # вектор (0.50) выше ключевого балла (0.85 * 0.2/0.4 = 0.425)
    assert by_id[1]["similarity"] == 0.60, by_id[1]
    assert all("rank" not in h and "match" not in h for h in hits), hits
    assert len(hits) == len({h["id"] for h in hits}), "дубликаты не объединены"


@test
def test_merge_hybrid_partial_match_is_discounted(settings: Settings) -> None:
    # совпадение «по любому слову» требует опоры на векторный поиск и получает пониженный вес
    lexical = [{"id": 1, "title": "A", "rank": 1.0, "match": "any"}]
    supported = _merge_hybrid(
        [{"id": 1, "title": "A", "similarity": 0.46}], lexical,
        threshold=0.45, lexical_weight=0.85, limit=5,
    )
    assert supported and supported[0]["similarity"] == 0.85 * PARTIAL_MATCH_FACTOR, supported
    assert _merge_hybrid([], lexical, threshold=0.45, lexical_weight=0.85, limit=5) == []


@test
def test_merge_hybrid_when_no_lexical(settings: Settings) -> None:
    dense = [{"id": 1, "similarity": 0.9}, {"id": 2, "similarity": 0.1}]
    hits = _merge_hybrid(dense, [], threshold=0.45, lexical_weight=0.85, limit=5)
    assert [h["id"] for h in hits] == [1], hits
    assert _merge_hybrid([], [], threshold=0.45, lexical_weight=0.85, limit=5) == []


@test
def test_merge_hybrid_weak_lexical_not_admitted(settings: Settings) -> None:
    # слабое ключевое совпадение (низкий ts_rank_cd) не становится находкой само по себе
    weak = [{"id": 7, "title": "X", "rank": 0.02, "match": "all"}]
    assert _merge_hybrid([], weak, threshold=0.45, lexical_weight=0.85, limit=5) == []
    # и не обгоняет сильную векторную находку
    hits = _merge_hybrid(
        [{"id": 1, "similarity": 0.80}], weak, threshold=0.45, lexical_weight=0.85, limit=5
    )
    assert [h["id"] for h in hits] == [1], hits
    assert hits[0]["similarity"] == 0.80, hits[0]


# ---------- 11. батч запросов (retrieve_many) ----------


class _BatchEmbedder:
    def __init__(self) -> None:
        self.batch_calls: list[list[str]] = []
        self.single_calls: list[str] = []

    def _vec(self) -> np.ndarray:
        return np.ones(1024, dtype=np.float32) / np.sqrt(1024)

    def embed_query(self, text: str) -> np.ndarray:
        self.single_calls.append(text)
        return self._vec()

    def embed_queries(self, texts: list[str]) -> np.ndarray:
        self.batch_calls.append(list(texts))
        return np.stack([self._vec() for _ in texts])


class _CountingEmptyStore:
    """Store без данных: считает, сколько раз к нему обращались."""

    def __init__(self) -> None:
        self.search_calls = 0

    def search_chunks(self, *args, **kwargs):
        self.search_calls += 1
        return []

    def search_chunks_lexical(self, *args, **kwargs):
        self.search_calls += 1
        return []


@test
def test_retrieve_many_embeds_in_one_batch_and_reuses_store(settings: Settings) -> None:
    embedder = _BatchEmbedder()
    store = _CountingEmptyStore()
    results = retrieve_many(
        ["запрос первый", "запрос второй", "запрос третий"],
        "step",
        settings=settings,
        embedder=embedder,
        store=store,
    )
    assert len(results) == 3
    assert all(res.status == "not_found" for res in results), [r.status for r in results]
    assert embedder.batch_calls == [["запрос первый", "запрос второй", "запрос третий"]], embedder.batch_calls
    assert embedder.single_calls == [], "поодиночке эмбеддинги считаться не должны"
    # на каждый запрос — по два обращения к store (векторный + ключевой поиск), одно соединение
    assert store.search_calls == 6, store.search_calls


@test
def test_retrieve_many_skips_empty_queries(settings: Settings) -> None:
    embedder = _BatchEmbedder()
    store = _CountingEmptyStore()
    results = retrieve_many(
        ["запрос", "   "], "step", settings=settings, embedder=embedder, store=store
    )
    assert results[0].status == "not_found" and "Пустой запрос" in results[1].message
    assert embedder.batch_calls == [["запрос"]], embedder.batch_calls
    assert store.search_calls == 2, store.search_calls


@test
def test_retrieve_with_ready_vector_does_not_call_embedder(settings: Settings) -> None:
    vector = np.ones(1024, dtype=np.float32) / np.sqrt(1024)
    result = retrieve(
        "запрос",
        "step",
        settings=settings,
        embedder=_BrokenEmbedder(),
        store=_CountingEmptyStore(),
        vector=vector,
    )
    assert result.status == "not_found", result.status


# ---------- запуск ----------


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
        except Exception:  # noqa: BLE001
            pass
    settings = Settings()
    failed = 0
    for func in TESTS:
        try:
            func(settings)
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL {func.__name__}: {type(exc).__name__}: {exc}")
        else:
            print(f"PASS {func.__name__}")
    print(f"\nИтого: {len(TESTS) - failed} из {len(TESTS)} проверок пройдено")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
