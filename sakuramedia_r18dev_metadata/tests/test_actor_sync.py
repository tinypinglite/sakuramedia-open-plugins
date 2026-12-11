from __future__ import annotations

import gzip
import sqlite3
from pathlib import Path

import httpx
import pytest
from src.plugins import PluginActorMovieQuery, PluginActorRef

from sakuramedia_r18dev_metadata.actor_sync import (
    ActorIndexError,
    R18DevActorIndex,
    R18DevActorMovieSource,
    R18DevActorStateStore,
    actor_index_path,
    actor_state_path,
    extract_standard_movie_number,
    split_actress_variants,
)
from sakuramedia_r18dev_metadata.dataset import DatasetSyncService, dataset_db_path
from sakuramedia_r18dev_metadata.jobs import build_jobs
from sakuramedia_r18dev_metadata.source import R18DevMetadataSource

from .helpers import SAMPLE_PG_DUMP, DummyI18n, DummyReporter, load_builder_module


class _FakeClock:
    def __init__(self, current: float = 1_700_000_000.0) -> None:
        self.current = current

    def __call__(self) -> float:
        self.current += 10.0
        return self.current


def _create_dataset(
    db_path: Path,
    *,
    actresses: list[tuple[int, str | None, str | None]],
    videos: list[tuple[str, str | None, str | None, str | None, str | None, str | None, str | None]],
    dump_date: str = "2026-12-08",
    built_at: str = "2026-12-13T09:10:53Z",
) -> None:
    """构造与线上 schema_version=1 完全一致的本地只读测试数据集。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.unlink(missing_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE _meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
            CREATE TABLE makers (id INTEGER PRIMARY KEY, name_ja TEXT, name_en TEXT);
            CREATE TABLE series (id INTEGER PRIMARY KEY, name_ja TEXT, name_en TEXT);
            CREATE TABLE directors (id INTEGER PRIMARY KEY, name_kanji TEXT, name_romaji TEXT);
            CREATE TABLE actresses (id INTEGER PRIMARY KEY, name_kanji TEXT, name_romaji TEXT);
            CREATE TABLE categories (id INTEGER PRIMARY KEY, name_ja TEXT, name_en TEXT);
            CREATE TABLE videos (
                content_id TEXT PRIMARY KEY,
                dvd_id TEXT,
                dvd_key TEXT,
                title_ja TEXT,
                title_en TEXT,
                release_date TEXT,
                runtime_mins INTEGER,
                maker_id INTEGER,
                series_id INTEGER,
                jacket_path TEXT,
                gallery_spec TEXT,
                actress_ids TEXT,
                director_ids TEXT,
                category_ids TEXT
            ) WITHOUT ROWID;
            CREATE INDEX idx_videos_dvd_key ON videos(dvd_key) WHERE dvd_key IS NOT NULL;
            """
        )
        conn.executemany(
            "INSERT INTO _meta (key, value) VALUES (?, ?)",
            [
                ("schema_version", "1"),
                ("dump_date", dump_date),
                ("built_at", built_at),
                ("video_count", str(len(videos))),
            ],
        )
        conn.executemany(
            "INSERT INTO actresses (id, name_kanji, name_romaji) VALUES (?, ?, ?)",
            actresses,
        )
        conn.executemany(
            "INSERT INTO videos ("
            "content_id, dvd_id, dvd_key, title_ja, title_en, release_date, "
            "runtime_mins, maker_id, series_id, jacket_path, gallery_spec, "
            "actress_ids, director_ids, category_ids"
            ") VALUES (?, ?, ?, ?, ?, ?, 120, NULL, NULL, ?, NULL, ?, NULL, NULL)",
            [
                (cid, dvd_id, dvd_key, title_ja, None, rel, jacket, aids)
                for cid, dvd_id, dvd_key, title_ja, rel, jacket, aids in videos
            ],
        )
        conn.commit()
    finally:
        conn.close()


def _query(
    *,
    actor_id: int = 1,
    name: str = "葵つかさ",
    alias_names: list[str] | None = None,
    gender: int = 1,
    cursor: str | None = None,
    mode: str = "incremental",
) -> PluginActorMovieQuery:
    return PluginActorMovieQuery(
        actor=PluginActorRef(
            actor_id=actor_id,
            name=name,
            alias_names=alias_names or [],
            gender=gender,
        ),
        cursor=cursor,
        mode=mode,
    )


def _actor_source(
    data_dir: Path,
    *,
    page_size: int = 200,
    clock: _FakeClock | None = None,
) -> tuple[R18DevActorMovieSource, R18DevActorIndex, R18DevActorStateStore]:
    index = R18DevActorIndex(data_dir=data_dir, i18n=DummyI18n())
    store = R18DevActorStateStore(actor_state_path(data_dir))
    source = R18DevActorMovieSource(
        actor_index=index,
        state_store=store,
        page_size=page_size,
        clock=clock or _FakeClock(),
    )
    return source, index, store


def test_split_actress_variants_handles_aliases_without_stripping_amateur_ages() -> None:
    assert split_actress_variants("河北彩伽（河北彩花）") == (
        "河北彩伽（河北彩花）",
        "河北彩伽",
        "河北彩花",
    )
    assert split_actress_variants("よしい美希（伊沢涼子、吉井美希）") == (
        "よしい美希（伊沢涼子、吉井美希）",
        "よしい美希",
        "伊沢涼子",
        "吉井美希",
    )
    assert split_actress_variants("Miki Yoshii (Ryoko Izawa, Miki Yoshii)") == (
        "Miki Yoshii (Ryoko Izawa, Miki Yoshii)",
        "Miki Yoshii",
        "Ryoko Izawa",
    )
    # 素人年龄标注（如 Mei(22)）必须整体保留，绝不能拆出短名 Mei 导致误匹配。
    assert split_actress_variants("Mei(22)") == ("Mei(22)",)
    assert split_actress_variants("白石麻里子（仮）") == (
        "白石麻里子（仮）",
        "白石麻里子",
    )


def test_extract_standard_movie_number_derives_2026_cids_and_filters_variants() -> None:
    # 历史有 dvd_id 的正片与衍生 SKU
    assert extract_standard_movie_number("ssis00001", "SSIS-001", "正片") == (
        "SSIS-001",
        "SSIS-1",
    )
    assert extract_standard_movie_number("9ofje600", "9OFJE-600", "正片") is None
    assert extract_standard_movie_number("88ssis063", "88SSIS-063", "正片") is None
    assert (
        extract_standard_movie_number("dklulu421", "DKLULU-421", "【FANZA限定】特典")
        is None
    )
    assert extract_standard_movie_number("104bshd14dod", "BSHD-014DOD", "正片") is None

    # 2026-02 起无 dvd_id 的各大厂正片推导
    assert extract_standard_movie_number("snos00535", None, "正片") == (
        "SNOS-535",
        "SNOS-535",
    )
    assert extract_standard_movie_number("118abf406", None, "正片") == (
        "ABF-406",
        "ABF-406",
    )
    assert extract_standard_movie_number("1start00677", None, "正片") == (
        "START-677",
        "START-677",
    )
    assert extract_standard_movie_number("h_346rebd01030", None, "正片") == (
        "REBD-1030",
        "REBD-1030",
    )
    assert extract_standard_movie_number("13dsvr00123", None, "正片") == (
        "3DSVR-123",
        "3DSVR-123",
    )
    assert extract_standard_movie_number("55t3800077", None, "正片") == (
        "T38-077",
        "T38-77",
    )
    # 正常厂牌（TKD / DKRA / 2DFDM）不能被误杀
    assert extract_standard_movie_number("tkd00055", None, "正片") == (
        "TKD-055",
        "TKD-55",
    )
    assert extract_standard_movie_number("dkra00301", None, "正片") == (
        "DKRA-301",
        "DKRA-301",
    )
    assert extract_standard_movie_number("2dfdm00075", None, "正片") == (
        "DFDM-075",
        "DFDM-75",
    )

    # 2026+ 衍生 SKU（蓝光/特典/BOD/AI重制/プレコレ）过滤
    assert extract_standard_movie_number("9snos535", None, "正片") is None
    assert extract_standard_movie_number("k9snos422", None, "正片") is None
    assert extract_standard_movie_number("118ftktabf406", None, "正片") is None
    assert extract_standard_movie_number("mida942bod", None, "正片") is None
    assert extract_standard_movie_number("1start677ec", None, "正片") is None
    assert extract_standard_movie_number("77ssis334", None, "正片") is None
    assert extract_standard_movie_number("1masd00022ai", None, "正片") is None
    assert extract_standard_movie_number("setbd001", "SETBD-001", "【数量限定】套装") is None


def test_missing_dataset_and_male_actor_return_none_and_corrupted_raises(
    tmp_path: Path,
) -> None:
    empty_dir = tmp_path / "empty"
    source, _, _ = _actor_source(empty_dir)
    assert source.fetch_actor_movies(_query()) is None

    broken_dir = tmp_path / "broken"
    broken_dir.mkdir(parents=True)
    dataset_db_path(broken_dir).write_bytes(b"corrupted-sqlite")
    broken_source, _, _ = _actor_source(broken_dir)
    # 男优直接返回 None，甚至不触碰损坏数据集。
    assert broken_source.fetch_actor_movies(_query(gender=2)) is None
    with pytest.raises(ActorIndexError, match="corrupted"):
        broken_source.fetch_actor_movies(_query(gender=1))


def test_actor_name_matching_scripts_aliases_romaji_swap_and_multi_id_merge(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    _create_dataset(
        data_dir / "r18dev.sqlite3",
        actresses=[
            (1044864, "河北彩伽（河北彩花）", "Saika Kawakita"),
            (1030262, "三上悠亜", "Yua Mikami"),
            (1032668, "橋本ありな", "Arina Hashimoto"),
            (1078619, "新ありな", None),
            (1023593, None, "Mei(22)"),
        ],
        videos=[
            # 河北彩伽：digital + mono 同番号应去重合并为 SNOS-535，9snos535 蓝光应过滤
            ("snos00535", None, None, "正片", "2026-12-18", "digital/video/snos00535/snos00535pl", "1044864"),
            ("snos535", None, None, "正片", "2026-12-22", "mono/movie/adult/snos535/snos535ps", "1044864"),
            ("9snos535", None, None, "正片 （ブルーレイディスク）", "2026-12-22", "mono/movie/adult/9snos535/9snos535ps", "1044864"),
            ("k9snos422", None, None, "【数量限定】正片", "2026-11-25", "mono/movie/adult/k9snos422/k9snos422ps", "1044864"),
            # 三上悠亜：测试简体字与罗马音名序互换
            ("ssis00001", "SSIS-001", "SSIS-1", "正片", "2023-05-01", "digital/video/ssis00001/ssis00001pl", "1030262"),
            # 改名多 ID 合并（橋本ありな + 新ありな），其中 OFJE-710 跨两 ID 应只输出一次
            ("mida00490", "MIDA-490", "MIDA-490", "正片", "2025-12-12", "digital/video/mida00490/mida00490pl", "1078619"),
            ("ofje00710", None, None, "合集", "2026-06-26", "digital/video/ofje00710/ofje00710pl", "1032668,1078619"),
            ("ipx00100", "IPX-100", "IPX-100", "旧片", "2020-01-01", "digital/video/ipx00100/ipx00100pl", "1032668"),
            # 素人年龄标注不应误匹配短名 Mei
            ("100tv001", "AAA-001", "AAA-1", "素人", "2024-01-01", "digital/amateur/100tv001/100tv001jp", "1023593"),
        ],
    )
    source, _, _ = _actor_source(data_dir)

    # 括号别名精确命中
    saika = source.fetch_actor_movies(_query(actor_id=1, name="河北彩花"))
    assert saika is not None
    assert saika.movie_numbers == ["SNOS-535"]
    assert saika.next_cursor is None

    # 简体名 -> 日文新字体（三上悠亚 -> 三上悠亜）
    yua_zh = source.fetch_actor_movies(_query(actor_id=2, name="三上悠亚"))
    assert yua_zh is not None
    assert yua_zh.movie_numbers == ["SSIS-001"]

    # 两词罗马音名序互换兜底（Mikami Yua -> Yua Mikami）
    yua_en = source.fetch_actor_movies(_query(actor_id=3, name="Mikami Yua"))
    assert yua_en is not None
    assert yua_en.movie_numbers == ["SSIS-001"]

    # 改名多 ID 合并并去重，按发行日倒序
    arina = source.fetch_actor_movies(
        _query(actor_id=4, name="新ありな", alias_names=["桥本ありな"])
    )
    assert arina is not None
    assert arina.movie_numbers == ["OFJE-710", "MIDA-490", "IPX-100"]

    # 素人 Mei(22) 不能误匹配短名 Mei
    assert source.fetch_actor_movies(_query(actor_id=5, name="Mei")) is None


def test_pagination_first_full_incremental_lookback_and_state_resets(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    _create_dataset(
        data_dir / "r18dev.sqlite3",
        actresses=[(1006229, "葵つかさ", "Tsukasa Aoi")],
        videos=[
            ("ssis00004", "SSIS-004", "SSIS-4", "片4", "2026-06-15", "digital/video/ssis00004/ssis00004pl", "1006229"),
            ("ssis00003", "SSIS-003", "SSIS-3", "片3", "2026-05-20", "digital/video/ssis00003/ssis00003pl", "1006229"),
            ("ssis00002", "SSIS-002", "SSIS-2", "片2", "2026-04-01", "digital/video/ssis00002/ssis00002pl", "1006229"),
            ("ssis00001", "SSIS-001", "SSIS-1", "片1", "2025-01-01", "digital/video/ssis00001/ssis00001pl", "1006229"),
        ],
    )
    source, _, store = _actor_source(data_dir, page_size=2)

    # 首次即使传 incremental 也自动走全量分页；未翻完前不写 full_synced_at。
    page1 = source.fetch_actor_movies(_query(actor_id=10, mode="incremental"))
    assert page1 is not None
    assert page1.movie_numbers == ["SSIS-004", "SSIS-003"]
    assert page1.next_cursor == "2"
    mid_state = store.get(10)
    assert mid_state is not None and mid_state.full_synced_at is None

    page2 = source.fetch_actor_movies(
        _query(actor_id=10, mode="incremental", cursor=page1.next_cursor)
    )
    assert page2 is not None
    assert page2.movie_numbers == ["SSIS-002", "SSIS-001"]
    assert page2.next_cursor is None
    done_state = store.get(10)
    assert done_state is not None
    assert done_state.full_synced_at is not None
    assert done_state.latest_release_date == "2026-06-15"

    # 后续 incremental 按 latest_release_date(2026-06-15) - 30 天 = 2026-05-16 截断。
    inc = source.fetch_actor_movies(_query(actor_id=10, mode="incremental"))
    assert inc is not None
    assert inc.movie_numbers == ["SSIS-004", "SSIS-003"]
    assert inc.next_cursor is None

    # 显式 mode="full" 强制重新全量。
    full_p1 = source.fetch_actor_movies(_query(actor_id=10, mode="full"))
    assert full_p1 is not None
    assert full_p1.movie_numbers == ["SSIS-004", "SSIS-003"]
    assert full_p1.next_cursor == "2"
    full_p2 = source.fetch_actor_movies(
        _query(actor_id=10, mode="full", cursor=full_p1.next_cursor)
    )
    assert full_p2 is not None
    assert full_p2.movie_numbers == ["SSIS-002", "SSIS-001"]

    # 演员别名变更会重置状态，重新触发全量。
    changed = source.fetch_actor_movies(
        _query(actor_id=10, alias_names=["葵司"], mode="incremental")
    )
    assert changed is not None
    assert changed.next_cursor == "2"

    # 非法游标抛出 ValueError。
    with pytest.raises(ValueError):
        source.fetch_actor_movies(_query(actor_id=10, cursor="bad"))
    with pytest.raises(ValueError):
        source.fetch_actor_movies(_query(actor_id=10, cursor="-1"))


def test_incremental_returns_empty_page_when_no_movies_after_cutoff_and_rebuilds_on_dataset_update(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    db_file = data_dir / "r18dev.sqlite3"
    _create_dataset(
        db_file,
        actresses=[(1064982, "八掛うみ", "Umi Yatsugake")],
        videos=[
            ("118abf406", None, None, "月刊ハメ撮り", "2026-12-18", "mono/movie/adult/118abf406/118abf406ps", "1064982"),
            ("118ftktabf406", None, None, "【FANZA限定】特典", "2026-12-18", "mono/movie/adult/118ftktabf406/118ftktabf406ps", "1064982"),
        ],
        dump_date="2026-12-08",
    )
    source, index, store = _actor_source(data_dir)
    first = source.fetch_actor_movies(_query(actor_id=20, name="八掛うみ"))
    assert first is not None
    assert first.movie_numbers == ["ABF-406"]

    # 闭环检查：R18DevMetadataSource 能通过派生索引反查 2026+ 无 dvd_id 的 Prestige 新片 ABF-406。
    meta_source = R18DevMetadataSource(
        data_dir=data_dir,
        timeout_seconds=10,
        i18n=DummyI18n("zh-CN"),
        actor_index=index,
        client=httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(404))),
    )
    draft = meta_source.fetch_metadata("ABF-406")
    assert draft is not None
    assert draft.movie_number == "ABF-406"
    assert draft.source_id == "118abf406"
    assert draft.title == "月刊ハメ撮り"
    meta_source.client.close()

    # 若推进 latest_release_date 到更晚日期，增量无新片时应返回空页（已识别），而非 None。
    saved = store.get(20)
    assert saved is not None
    store.save(
        20,
        type(saved)(
            fingerprint=saved.fingerprint,
            resolved_actress_ids=saved.resolved_actress_ids,
            full_synced_at=saved.full_synced_at,
            last_synced_at=saved.last_synced_at,
            latest_release_date="2027-06-01",
            pending_latest_release_date=None,
        ),
    )
    empty_inc = source.fetch_actor_movies(_query(actor_id=20, name="八掛うみ"))
    assert empty_inc is not None
    assert empty_inc.movie_numbers == []
    assert empty_inc.next_cursor is None

    # 上游数据集更新后新增 ABF-411，索引应自动重建并查到新片。
    _create_dataset(
        db_file,
        actresses=[(1064982, "八掛うみ", "Umi Yatsugake")],
        videos=[
            ("118abf411", None, None, "新作411", "2027-06-05", "mono/movie/adult/118abf411/118abf411ps", "1064982"),
            ("118abf406", None, None, "月刊ハメ撮り", "2026-12-18", "mono/movie/adult/118abf406/118abf406ps", "1064982"),
        ],
        dump_date="2026-12-15",
        built_at="2026-12-15T05:10:00Z",
    )
    updated_inc = source.fetch_actor_movies(_query(actor_id=20, name="八掛うみ"))
    assert updated_inc is not None
    assert updated_inc.movie_numbers == ["ABF-411"]
    assert updated_inc.next_cursor is None

    # 数据集新增该演员的改名/拆分 actress_id 时，自动重置全量水位以补齐老片。
    _create_dataset(
        db_file,
        actresses=[
            (1064982, "八掛うみ", "Umi Yatsugake"),
            (1099999, "八掛うみ", "Umi Yatsugake"),
        ],
        videos=[
            ("118abf411", None, None, "新作411", "2027-06-05", "mono/movie/adult/118abf411/118abf411ps", "1064982"),
            ("118abf406", None, None, "月刊ハメ撮り", "2026-12-18", "mono/movie/adult/118abf406/118abf406ps", "1064982"),
            ("118abw001", "ABW-001", "ABW-1", "旧作001", "2020-11-01", "mono/movie/adult/118abw001/118abw001ps", "1099999"),
        ],
        dump_date="2026-12-22",
        built_at="2026-12-22T05:10:00Z",
    )
    refilled = source.fetch_actor_movies(_query(actor_id=20, name="八掛うみ"))
    assert refilled is not None
    assert refilled.movie_numbers == ["ABF-411", "ABF-406", "ABW-001"]
    assert refilled.next_cursor is None


def test_sync_job_builds_actor_index_automatically(tmp_path: Path) -> None:
    builder = load_builder_module()
    dump_gz = tmp_path / "r18dotdev_dump_2026-12-08.sql.gz"
    with gzip.open(dump_gz, "wt", encoding="utf-8") as handle:
        handle.write(SAMPLE_PG_DUMP)
    dist_dir = tmp_path / "dist"
    manifest = builder.build_dataset(
        dump_path=dump_gz,
        output_dir=dist_dir,
        download_url="https://assets.example.test/r18dev.sqlite3.gz",
        min_videos=1,
    )
    gz_bytes = (dist_dir / "r18dev.sqlite3.gz").read_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/dataset-manifest.json"):
            return httpx.Response(200, json=manifest)
        if request.url.path.endswith("/r18dev.sqlite3.gz"):
            return httpx.Response(200, content=gz_bytes)
        return httpx.Response(404)

    data_dir = tmp_path / "plugin-data"
    client = httpx.Client(transport=httpx.MockTransport(handler))
    sync_service = DatasetSyncService(
        data_dir=data_dir,
        manifest_url="https://assets.example.test/dataset-manifest.json",
        timeout_seconds=10,
        download_timeout_seconds=60,
        i18n=DummyI18n(),
        client=client,
    )
    actor_index = R18DevActorIndex(data_dir=data_dir, i18n=DummyI18n())
    jobs = build_jobs(sync_service, actor_index=actor_index)
    result = jobs[0].handler(DummyReporter(), {})
    assert result["status"] == "updated"
    assert actor_index_path(data_dir).is_file()
    client.close()
