from types import SimpleNamespace

from sakuramedia_movie_scrape_translate.state import DmmState, PipelineQueue


def result(title="原始标题", desc="原始简介"):
    return SimpleNamespace(
        status="success" if desc else "partial",
        title=title,
        desc=desc,
        source_url="https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=test001/",
        source_id="test001",
    )


def test_partial_result_and_canonical_number_survive_reopening(tmp_path):
    path = tmp_path / "dmm_state.sqlite3"
    DmmState(path).record_fetch_result("n0646", result(desc=""))

    cached = DmmState(path).load("n0646")
    assert cached["movie_number"] == "n0646"
    assert cached["fetch_status"] == "partial"
    assert cached["raw_title"] == "原始标题"
    assert cached["title_zh"] is None
    assert cached["raw_desc"] == ""
    assert cached["desc_zh"] == ""


def test_refetch_only_invalidates_translation_for_changed_source(tmp_path):
    state = DmmState(tmp_path / "dmm_state.sqlite3")
    state.record_fetch_result("ABP-001", result())
    state.save("ABP-001", title_zh="中文标题", desc_zh="中文简介")

    state.record_fetch_result("ABP-001", result())
    assert state.load("ABP-001")["title_zh"] == "中文标题"
    state.record_fetch_result("ABP-001", result(title="新的原始标题"))
    cached = state.load("ABP-001")
    assert cached["title_zh"] is None
    assert cached["title_attempts"] == 0
    assert cached["desc_zh"] == "中文简介"


def test_load_many_handles_missing_numbers_quotes_and_multiple_batches(tmp_path):
    state = DmmState(tmp_path / "dmm_state.sqlite3")
    numbers = [f"ABP-{index}" for index in range(1001)] + ["ABP-'quoted"]
    with state.connect() as db:
        db.executemany(
            "INSERT INTO movie_cache (movie_number, title_zh) VALUES (?, ?)",
            [(number, "" if index % 2 else None) for index, number in enumerate(numbers)],
        )
    assert state.load_many([]) == {}
    cached = state.load_many([*numbers, "missing"])
    assert set(cached) == set(numbers)
    assert cached[numbers[0]]["title_zh"] is None
    assert cached[numbers[1]]["title_zh"] == ""


def test_state_no_longer_loads_the_whole_movie_cache():
    assert not hasattr(DmmState, "load_all")


def queue_movie(movie_id, priority):
    return SimpleNamespace(
        movie_id=movie_id,
        movie_number=f"ABP-{movie_id:04}",
        values={"title": "标题", "summary": "简介"},
        owners={},
        priority=priority,
    )


def test_pipeline_queue_batches_priority_order_and_cleans_up(tmp_path):
    path = tmp_path / "dmm_queue.sqlite3"
    queue = PipelineQueue(path)
    movies = [
        queue_movie(index, (index % 3, 2020 + index % 4, index % 5))
        for index in range(1, 1202)
    ]
    for movie in movies:
        queue.enqueue("fetch", movie, attempts=1)

    batches = []
    while batch := queue.take("fetch"):
        batches.append(batch)

    expected = sorted(
        movies,
        key=lambda movie: (
            movie.priority[0],
            -movie.priority[1],
            -movie.priority[2],
            movie.movie_id,
        ),
    )
    assert [len(batch) for batch in batches] == [500, 500, 201]
    assert [row["movie_id"] for batch in batches for row in batch] == [
        movie.movie_id for movie in expected
    ]
    assert queue.take("fetch") == []
    queue.close()
    assert not path.exists()


def test_pipeline_queue_keeps_insertion_order_for_equal_priority(tmp_path):
    queue = PipelineQueue(tmp_path / "dmm_queue.sqlite3")
    movie = queue_movie(7, (1, 2020, 2))
    queue.enqueue("translation", movie, field="title", source="标题原文")
    queue.enqueue("translation", movie, field="desc", source="简介原文")

    rows = queue.take("translation")

    assert [row["field"] for row in rows] == ["title", "desc"]
    queue.close()
