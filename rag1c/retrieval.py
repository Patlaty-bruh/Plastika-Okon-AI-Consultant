"""Гибридный поиск (retrieval) по базе знаний документации 1С:ERP.

Поиск сочетает два сигнала:
  * векторный — косинусная близость эмбеддингов запроса и документов;
  * ключевые слова — полнотекстовый поиск PostgreSQL (`to_tsvector('russian', ...)`,
    `plainto_tsquery`, `ts_rank_cd`): сначала по всем значимым словам запроса, затем (если
    совпадений нет) хотя бы по одному слову.

Слои разделены:
  * embedding запроса — `Embedder.embed_query` (rag1c/embeddings.py);
  * векторный/ключевой поиск и выборка связанных сущностей — SQL в `KnowledgeStore` (rag1c/store.py);
  * объединение выдач (`_merge_hybrid`) и сборка структурированного результата — этот модуль.

Точка входа: `retrieve(query, depth, ...) -> RetrievalResult`.

Глубина поиска:
  * `overview` — поиск по эмбеддингам процессов: процесс, описание, исходный документ;
  * `step`     — поиск по чанкам: найденные чанки, полное содержание родительских шагов,
                 все изображения этих шагов, процесс и исходный документ;
  * `detail`   — поиск по чанкам: найденные фрагменты, краткая информация о родительском шаге
                 (без полного содержания), изображения шага, процесс и исходный документ.

Ситуация «ничего не найдено» — это `status="not_found"` (не исключение).
Технические ошибки (embedding, подключение к БД, SQL, формат вектора) логируются и
пробрасываются как `RetrievalError` с сохранением исходной причины (`raise ... from exc`).

Поиск можно ограничить конкретным процессом (`process_id`): тогда вектора сравниваются только
внутри этого процесса (для `overview` — сам процесс, для `step`/`detail` — его чанки), и результаты
из других процессов в выдачу не попадают. Если `process_id` не задан — поиск идёт по всей базе.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

import numpy as np
import psycopg

from rag1c.config import Settings
from rag1c.embeddings import Embedder, get_embedder
from rag1c.store import KnowledgeStore

log = logging.getLogger(__name__)

DEPTHS = ("overview", "step", "detail")
DEFAULT_LIMITS = {"overview": 5, "step": 5, "detail": 3}


class RetrievalError(Exception):
    """Техническая ошибка поиска; не смешивается с «ничего не найдено»."""


class EmbeddingError(RetrievalError):
    """Не удалось получить или проверить embedding запроса."""


class RetrievalStorageError(RetrievalError):
    """Ошибка подключения к БД или выполнения SQL-запроса."""


# ---------- структура результата ----------


@dataclass
class SourceFile:
    process_id: int
    source_file_name: str
    source_file_path: str


@dataclass
class RetrievedProcess:
    id: int
    title: str
    description: str | None
    source_file_name: str
    source_file_path: str
    similarity: float


@dataclass
class RetrievedChunk:
    id: int
    step_id: int
    process_id: int
    order_number: int
    content: str
    similarity: float


@dataclass
class RetrievedStep:
    id: int
    process_id: int
    order_number: int
    title: str
    short_description: str | None
    content: str | None  # полное содержание шага; на глубине `detail` не заполняется
    previous_step_id: int | None
    next_step_id: int | None
    similarity: float | None


@dataclass
class RetrievedImage:
    id: int
    step_id: int
    order_number: int
    image_path: str
    description: str | None
    caption: str | None
    highlights: str | None


@dataclass
class RetrievalResult:
    status: str  # "success" | "not_found"
    depth: str
    query: str
    message: str
    process_id: int | None = None  # процесс, которым был ограничен поиск (None — вся база)
    processes: list[RetrievedProcess] = field(default_factory=list)
    chunks: list[RetrievedChunk] = field(default_factory=list)
    steps: list[RetrievedStep] = field(default_factory=list)
    images: list[RetrievedImage] = field(default_factory=list)
    source_files: list[SourceFile] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "depth": self.depth,
            "query": self.query,
            "message": self.message,
            "process_id": self.process_id,
            "processes": [asdict(p) for p in self.processes],
            "chunks": [asdict(c) for c in self.chunks],
            "steps": [asdict(s) for s in self.steps],
            "images": [asdict(i) for i in self.images],
            "source_files": [asdict(f) for f in self.source_files],
        }


# ---------- embedding запроса ----------


def _validate_query_vector(vector: object, dimension: int) -> np.ndarray:
    """Проверить формат вектора запроса: одномерный, нужной длины, конечный, не нулевой."""
    try:
        arr = np.asarray(vector, dtype=np.float32)
    except (TypeError, ValueError) as exc:
        log.error("Некорректный формат embedding запроса: %s", exc)
        raise EmbeddingError(f"Некорректный формат embedding запроса: {exc}") from exc
    if arr.ndim != 1 or arr.shape[0] != dimension:
        message = (
            f"Некорректный формат embedding запроса: ожидался вектор длины {dimension}, "
            f"получено shape={arr.shape}"
        )
        log.error(message)
        raise EmbeddingError(message)
    if not np.all(np.isfinite(arr)):
        message = "Некорректный формат embedding запроса: есть NaN/Inf"
        log.error(message)
        raise EmbeddingError(message)
    norm = float(np.linalg.norm(arr))
    if norm < 1e-6:
        message = "Некорректный формат embedding запроса: нулевой вектор"
        log.error(message)
        raise EmbeddingError(message)
    return arr / norm


def _embed_query(embedder: Embedder, query: str, dimension: int) -> np.ndarray:
    try:
        raw = embedder.embed_query(query)
    except Exception as exc:  # noqa: BLE001 — любая ошибка модели = EmbeddingError
        log.exception("Не удалось получить embedding запроса")
        raise EmbeddingError(f"Не удалось получить embedding запроса: {exc}") from exc
    return _validate_query_vector(raw, dimension)


def _embed_queries(embedder: Embedder, queries: list[str], dimension: int) -> list[np.ndarray]:
    """Векторы нескольких запросов одним батчем модели (если поддержиса батч)."""
    if not queries:
        return []
    try:
        if hasattr(embedder, "embed_queries"):
            raw_vectors = list(embedder.embed_queries(queries))
        else:
            raw_vectors = [embedder.embed_query(query) for query in queries]
    except Exception as exc:  # noqa: BLE001 — любая ошибка модели = EmbeddingError
        log.exception("Не удалось получить embedding запросов")
        raise EmbeddingError(f"Не удалось получить embedding запросов: {exc}") from exc
    if len(raw_vectors) != len(queries):
        message = (
            f"Модель вернула {len(raw_vectors)} векторов на {len(queries)} запросов"
        )
        log.error(message)
        raise EmbeddingError(message)
    return [_validate_query_vector(vector, dimension) for vector in raw_vectors]


# ---------- обращения к БД ----------


def _storage_call(description: str, func, *args, **kwargs):
    try:
        return func(*args, **kwargs)
    except (psycopg.Error, OSError) as exc:
        log.exception("Ошибка БД (%s)", description)
        raise RetrievalStorageError(
            "Не удалось получить данные из базы знаний: база данных недоступна. "
            "Попробуйте повторить запрос позже. "
            f"Для разработчика: {description}: {exc}"
        ) from exc


def _open_store(settings: Settings) -> KnowledgeStore:
    try:
        return KnowledgeStore(settings)
    except (psycopg.Error, OSError) as exc:
        log.exception("Не удалось подключиться к БД")
        raise RetrievalStorageError(
            "Не удалось подключиться к базе знаний: база данных недоступна. "
            "Проверьте, что PostgreSQL запущен, и повторите запрос позже. "
            f"Для разработчика: подключение к PostgreSQL ({settings.postgres_host}:{settings.postgres_port}, "
            f"база {settings.postgres_db}): {exc}"
        ) from exc


# ---------- поиск ----------


def _not_found(depth: str, query: str, message: str, process_id: int | None = None) -> RetrievalResult:
    log.info("Поиск (%s) по запросу %r: ничего не найдено", depth, query)
    return RetrievalResult(
        status="not_found", depth=depth, query=query, message=message, process_id=process_id
    )


def _scope_description(process_id: int | None) -> str:
    """Область поиска: вся база или конкретный процесс."""
    return "вся база" if process_id is None else f"process_id={process_id}"


def _not_found_message(query: str, details: str) -> str:
    """Текст «ничего не найдено»: понятный пользователю и с деталями для разработчика."""
    return (
        f"По запросу «{query}» в документации ничего не найдено. "
        "Уточните формулировку или название операции в 1С. "
        f"Для разработчика: {details}."
    )


# Понижающий коэффициент для ключевых совпадений «по любому слову» (запасной режим OR).
PARTIAL_MATCH_FACTOR = 0.6
# Значение ts_rank_cd, которое считается «сильной» ключевой находкой (даёт полный балл lexical_weight):
# ключевой балл нормируется в абсолютном масштабе, а не относительно лучшего совпадения запроса.
LEXICAL_REFERENCE_RANK = 0.4


def _merge_hybrid(
    dense_hits: list[dict],
    lexical_hits: list[dict],
    *,
    threshold: float,
    lexical_weight: float,
    limit: int,
) -> list[dict]:
    """Объединить векторную и ключевую выдачи в один ранжированный список без дублей.

    Итоговая релевантность (`similarity`) — максимум из косинусной близости и ключевого балла
    `lexical_weight * min(1, ts_rank_cd / LEXICAL_REFERENCE_RANK)`. Ключевой балл считается
    в абсолютном масштабе: слабое совпадение по случайному слову не становится лидером выдачи
    только потому, что оказалось лучшим среди прочих. В выдачу попадают элементы с итоговой
    релевантностью не ниже `threshold`.

    Ключевые совпадения «по любому слову» (`match="any"`, запасной режим, когда совпадений по
    всем словам нет) — не самостоятельный сигнал: они получают понижающий коэффициент
    `PARTIAL_MATCH_FACTOR` и попадают в выдачу только при опоре на векторный поиск
    (косинусная близость не ниже `threshold`), иначе случайное общее слово давало бы находку
    на любой запрос.
    """
    dense_by_id = {h["id"]: h for h in dense_hits}
    lexical_by_id = {h["id"]: h for h in lexical_hits}

    merged: dict[int, dict] = {}
    for item_id in dense_by_id.keys() | lexical_by_id.keys():
        dense_similarity = float(dense_by_id[item_id]["similarity"]) if item_id in dense_by_id else 0.0
        lexical_row = lexical_by_id.get(item_id)
        lexical_similarity = 0.0
        if lexical_row is not None:
            rank = float(lexical_row["rank"])
            lexical_similarity = lexical_weight * min(1.0, rank / LEXICAL_REFERENCE_RANK)
            if lexical_row.get("match") == "any":
                if dense_similarity < threshold:
                    continue
                lexical_similarity *= PARTIAL_MATCH_FACTOR
        similarity = max(dense_similarity, lexical_similarity)
        if similarity < threshold:
            continue
        row = dict(dense_by_id.get(item_id) or lexical_row)
        row.pop("rank", None)
        row.pop("match", None)
        row["similarity"] = similarity
        merged[item_id] = row

    hits = sorted(merged.values(), key=lambda h: (-float(h["similarity"]), h["id"]))
    return hits[:limit]


def _hybrid_hits(
    store: KnowledgeStore,
    dense: list[dict],
    query: str,
    limit: int,
    min_similarity: float,
    process_id: int | None,
    use_lexical: bool,
    lexical_weight: float,
    lexical_search,
    description: str,
) -> list[dict]:
    """Векторная выдача + ключевая выдача → один ранжированный список."""
    lexical: list[dict] = []
    if use_lexical:
        lexical = _storage_call(description, lexical_search, query, limit=limit, process_id=process_id)
    hits = _merge_hybrid(
        dense, lexical, threshold=min_similarity, lexical_weight=lexical_weight, limit=limit
    )
    log.info(
        "%s: векторных=%d, ключевых=%d, в выдаче=%d", description, len(dense), len(lexical), len(hits)
    )
    return hits


def _search_processes(
    store: KnowledgeStore,
    vector: np.ndarray,
    query: str,
    limit: int,
    min_similarity: float,
    process_id: int | None,
    *,
    use_lexical: bool,
    lexical_weight: float,
) -> RetrievalResult:
    dense = _storage_call(
        "поиск процессов", store.search_processes, vector, limit=limit, process_id=process_id
    )
    hits = _hybrid_hits(
        store, dense, query, limit, min_similarity, process_id, use_lexical, lexical_weight,
        store.search_processes_lexical, "поиск процессов по ключевым словам",
    )
    if not hits:
        return _not_found(
            "overview",
            query,
            _not_found_message(
                query,
                f"поиск процессов, глубина overview, область: {_scope_description(process_id)}, "
                f"порог сходства {min_similarity:.2f}, ключевые слова "
                f"{'включены' if use_lexical else 'выключены'}, найдено 0",
            ),
            process_id,
        )
    processes = [
        RetrievedProcess(
            id=h["id"],
            title=h["title"],
            description=h["description"],
            source_file_name=h["source_file_name"],
            source_file_path=h["source_file_path"],
            similarity=round(float(h["similarity"]), 4),
        )
        for h in hits
    ]
    source_files = [
        SourceFile(
            process_id=h["id"],
            source_file_name=h["source_file_name"],
            source_file_path=h["source_file_path"],
        )
        for h in hits
    ]
    return RetrievalResult(
        status="success",
        depth="overview",
        query=query,
        message=(
            f"Найдено процессов: {len(processes)} "
            f"(лучшее совпадение {hits[0]['similarity']:.3f})."
        ),
        process_id=process_id,
        processes=processes,
        source_files=source_files,
    )


def _search_chunks(
    store: KnowledgeStore,
    vector: np.ndarray,
    query: str,
    depth: str,
    limit: int,
    min_similarity: float,
    process_id: int | None,
    *,
    use_lexical: bool,
    lexical_weight: float,
) -> RetrievalResult:
    dense = _storage_call(
        "поиск чанков", store.search_chunks, vector, limit=limit, process_id=process_id
    )
    hits = _hybrid_hits(
        store, dense, query, limit, min_similarity, process_id, use_lexical, lexical_weight,
        store.search_chunks_lexical, "поиск чанков по ключевым словам",
    )
    if not hits:
        return _not_found(
            depth,
            query,
            _not_found_message(
                query,
                f"поиск фрагментов, глубина {depth}, область: {_scope_description(process_id)}, "
                f"порог сходства {min_similarity:.2f}, ключевые слова "
                f"{'включены' if use_lexical else 'выключены'}, найдено 0",
            ),
            process_id,
        )

    chunks = [
        RetrievedChunk(
            id=h["id"],
            step_id=h["step_id"],
            process_id=h["process_id"],
            order_number=h["order_number"],
            content=h["content"],
            similarity=round(float(h["similarity"]), 4),
        )
        for h in hits
    ]

    step_ids = list(dict.fromkeys(h["step_id"] for h in hits))
    process_ids = list(dict.fromkeys(h["process_id"] for h in hits))
    step_rows = _storage_call("извлечение шагов", store.get_steps_by_ids, step_ids)
    image_rows = _storage_call("извлечение изображений", store.get_images_by_step_ids, step_ids)
    process_rows = _storage_call("извлечение процессов", store.get_processes_by_ids, process_ids)

    best_by_step: dict[int, float] = {}
    for h in hits:
        best_by_step[h["step_id"]] = max(best_by_step.get(h["step_id"], 0.0), float(h["similarity"]))
    best_by_process: dict[int, float] = {}
    for h in hits:
        best_by_process[h["process_id"]] = max(
            best_by_process.get(h["process_id"], 0.0), float(h["similarity"])
        )

    full_step = depth == "step"
    steps = [
        RetrievedStep(
            id=row["id"],
            process_id=row["process_id"],
            order_number=row["order_number"],
            title=row["title"],
            short_description=row["short_description"],
            content=row["content"] if full_step else None,
            previous_step_id=row["previous_step_id"],
            next_step_id=row["next_step_id"],
            similarity=round(best_by_step.get(row["id"], 0.0), 4),
        )
        for row in step_rows
    ]
    images = [
        RetrievedImage(
            id=row["id"],
            step_id=row["step_id"],
            order_number=row["order_number"],
            image_path=row["image_path"],
            description=row["description"],
            caption=row["caption"],
            highlights=row["highlights"],
        )
        for row in image_rows
    ]
    processes = [
        RetrievedProcess(
            id=row["id"],
            title=row["title"],
            description=row["description"],
            source_file_name=row["source_file_name"],
            source_file_path=row["source_file_path"],
            similarity=round(best_by_process.get(row["id"], 0.0), 4),
        )
        for row in process_rows
    ]
    source_files = [
        SourceFile(
            process_id=row["id"],
            source_file_name=row["source_file_name"],
            source_file_path=row["source_file_path"],
        )
        for row in process_rows
    ]

    message = (
        f"Найдено фрагментов: {len(chunks)}; шагов: {len(steps)}; изображений: {len(images)} "
        f"(лучшее совпадение {hits[0]['similarity']:.3f})."
    )
    if not images:
        message += " Изображений у найденных шагов нет — текст найден, это не ошибка."

    return RetrievalResult(
        status="success",
        depth=depth,
        query=query,
        message=message,
        process_id=process_id,
        processes=processes,
        chunks=chunks,
        steps=steps,
        images=images,
        source_files=source_files,
    )


def _run_search(
    store: KnowledgeStore,
    depth: str,
    vector: np.ndarray,
    text: str,
    limit: int,
    threshold: float,
    process_id: int | None,
    settings: Settings,
) -> RetrievalResult:
    """Выполнить поиск по уже открытому соединению (выбор strategy по глубине)."""
    use_lexical = settings.search_hybrid_enabled
    lexical_weight = settings.search_lexical_weight
    if depth == "overview":
        return _search_processes(
            store, vector, text, limit, threshold, process_id,
            use_lexical=use_lexical, lexical_weight=lexical_weight,
        )
    return _search_chunks(
        store, vector, text, depth, limit, threshold, process_id,
        use_lexical=use_lexical, lexical_weight=lexical_weight,
    )


def _resolve_params(
    depth: str,
    limit: int | None,
    min_similarity: float | None,
    process_id: int | None,
    settings: Settings | None,
) -> tuple[Settings, int, float]:
    """Проверить аргументы поиска и подставить значения по умолчанию."""
    if depth not in DEPTHS:
        raise ValueError(f"Неизвестная глубина поиска: {depth!r}. Допустимо: {', '.join(DEPTHS)}")
    if process_id is not None and (
        isinstance(process_id, bool) or not isinstance(process_id, int) or process_id <= 0
    ):
        raise ValueError(
            f"process_id должен быть положительным целым числом или None: {process_id!r}"
        )
    settings = settings or Settings()
    limit = DEFAULT_LIMITS[depth] if limit is None else limit
    if limit <= 0:
        raise ValueError("limit должен быть положительным числом")
    threshold = settings.search_min_similarity if min_similarity is None else min_similarity
    return settings, limit, threshold


def _empty_query_result(depth: str, query: str, process_id: int | None) -> RetrievalResult:
    return _not_found(
        depth,
        query,
        "Пустой запрос: нечего искать. Уточните вопрос. "
        f"Для разработчика: глубина {depth}, область: {_scope_description(process_id)}.",
        process_id,
    )


def _log_search(depth: str, process_id: int | None, text: str, result: RetrievalResult) -> None:
    log.info(
        "Поиск (%s, process_id=%s) по запросу %r: status=%s, процессов=%d, чанков=%d, шагов=%d, изображений=%d",
        depth, process_id, text, result.status, len(result.processes), len(result.chunks),
        len(result.steps), len(result.images),
    )


def retrieve(
    query: str,
    depth: str = "step",
    *,
    limit: int | None = None,
    min_similarity: float | None = None,
    process_id: int | None = None,
    settings: Settings | None = None,
    embedder: Embedder | None = None,
    store: KnowledgeStore | None = None,
    vector: np.ndarray | None = None,
) -> RetrievalResult:
    """Найти релевантные документации фрагменты по текстовому запросу.

    :param query: текст запроса пользователя.
    :param depth: `overview` | `step` | `detail` — глубина извлечения данных.
    :param limit: число результатов векторного поиска (по умолчанию 5/5/3 для overview/step/detail).
    :param min_similarity: минимальная косинусная близость (по умолчанию из настроек).
    :param process_id: ограничить поиск одним процессом (None — поиск по всей базе).
    :param settings: настройки; по умолчанию читаются из `.env`.
    :param embedder: готовый `Embedder` (иначе берётся общий из `get_embedder`).
    :param store: готовое подключение `KnowledgeStore` (иначе открывается и закрывается здесь).
    :param vector: готовый embedding запроса (тогда модель не вызывается).
    """
    settings, limit, threshold = _resolve_params(depth, limit, min_similarity, process_id, settings)

    text = (query or "").strip()
    if not text:
        return _empty_query_result(depth, query or "", process_id)

    if vector is None:
        embedder = embedder or get_embedder(settings)
        vector = _embed_query(embedder, text, settings.embedding_dim)
    else:
        vector = _validate_query_vector(vector, settings.embedding_dim)

    if store is None:
        # обычный `with` гарантирует закрытие соединения при любой ошибке внутри поиска
        with _open_store(settings) as own_store:
            result = _run_search(
                own_store, depth, vector, text, limit, threshold, process_id, settings
            )
    else:
        result = _run_search(store, depth, vector, text, limit, threshold, process_id, settings)
    _log_search(depth, process_id, text, result)
    return result


def retrieve_many(
    queries: Sequence[str],
    depth: str = "step",
    *,
    limit: int | None = None,
    min_similarity: float | None = None,
    process_id: int | None = None,
    settings: Settings | None = None,
    embedder: Embedder | None = None,
    store: KnowledgeStore | None = None,
) -> list[RetrievalResult]:
    """Несколько поисковых запросов за один проход: один батч эмбеддингов и одно соединение.

    Возвращает список результатов в том же порядке, что и `queries`.
    """
    settings, limit, threshold = _resolve_params(depth, limit, min_similarity, process_id, settings)
    texts = [(query or "").strip() for query in queries]
    non_empty = [text for text in texts if text]
    if non_empty:
        embedder = embedder or get_embedder(settings)
        vectors = _embed_queries(embedder, non_empty, settings.embedding_dim)
        vector_iter = iter(vectors)
        text_vectors: list[np.ndarray | None] = [next(vector_iter) if text else None for text in texts]
    else:
        text_vectors = [None] * len(texts)

    def search_all(active_store: KnowledgeStore) -> list[RetrievalResult]:
        results: list[RetrievalResult] = []
        for text, vector in zip(texts, text_vectors):
            if not text or vector is None:
                results.append(_empty_query_result(depth, text, process_id))
                continue
            result = _run_search(
                active_store, depth, vector, text, limit, threshold, process_id, settings
            )
            _log_search(depth, process_id, text, result)
            results.append(result)
        return results

    if store is None:
        with _open_store(settings) as own_store:
            return search_all(own_store)
    return search_all(store)
