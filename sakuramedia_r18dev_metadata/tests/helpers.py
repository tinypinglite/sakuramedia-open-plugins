from __future__ import annotations

import importlib.util
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BUILDER_PATH = REPO_ROOT / ".github" / "scripts" / "build_r18dev_dataset.py"


def load_builder_module():
    spec = importlib.util.spec_from_file_location("build_r18dev_dataset", BUILDER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclass 在 Python 3.10 下通过 sys.modules 解析前向引用。
    import sys

    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class DummyI18n:
    def __init__(self, locale: str = "zh-CN") -> None:
        self.locale = locale

    def t(self, key: str, default: str | None = None, **params) -> str:
        template = default if default is not None else key
        return template.format(**params) if params else template


class DummyReporter:
    def __init__(self) -> None:
        self.events: list[dict[str, object]] = []

    def emit(
        self,
        *,
        current: int,
        total: int,
        text: str,
        summary_patch: dict[str, object] | None = None,
    ) -> None:
        self.events.append(
            {
                "current": current,
                "total": total,
                "text": text,
                "summary_patch": summary_patch,
            }
        )


SAMPLE_PG_DUMP = r"""--
-- PostgreSQL database dump
--

COPY public.derived_maker (id, name_en, name_ja) FROM stdin;
3152	S1 NO.1 STYLE	エスワン ナンバーワンスタイル
40136	Prestige	プレステージ
40413	Amateur Pussies	しろうとまんまん
99999	Hollywood Studio	ハリウッド
\.

COPY public.derived_series (id, name_en, name_ja) FROM stdin;
200	Best Series	最高シリーズ
\.

COPY public.derived_director (id, name_kanji, name_kana, name_romaji) FROM stdin;
101625	苺原	いちごはら	Ichigohara
\.

COPY public.derived_actress (id, name_romaji, image_url, name_kanji, name_kana) FROM stdin;
1006229	Tsukasa Aoi	aoi_tukasa.jpg	葵つかさ	あおいつかさ
1060823	Sayaka Otoshiro	otosiro_sayaka.jpg	乙白さやか	おとしろさやか
1024000	Kaname Otori	otori.jpg	凰かなめ	おおとりかなめ
\.

COPY public.derived_category (id, name_en, name_ja) FROM stdin;
48	Uniform	制服
102	Beautiful Tits	美乳
5001	Creampie	中出し
\.

COPY public.machine_translation (id, source_ja, target_en, "timestamp") FROM stdin;
1	ゆず	yuzu (species of aromatic Asiatic citron)	2026-01-01 00:00:00+00
\.

COPY public.derived_video (content_id, dvd_id, title_en, title_ja, comment_en, comment_ja, runtime_mins, release_date, sample_url, maker_id, label_id, series_id, jacket_full_url, jacket_thumb_url, gallery_full_first, gallery_full_last, gallery_thumb_first, gallery_thumb_last, site_id, service_code) FROM stdin;
ssis00001	SSIS-001	English Title One	日本語タイトル\t第一弾	\N	\N	147	2021-02-19	\N	3152	1	200	digital/video/ssis00001/ssis00001pl	\N	digital/video/ssis00001/ssis00001jp-1	digital/video/ssis00001/ssis00001jp-3	\N	\N	2	digital
ssis001	SSIS-001	\N	日本語タイトル\t第一弾	\N	\N	150	2021-02-19	\N	3152	1	200	mono/movie/adult/ssis001/ssis001pl	\N	\N	\N	\N	\N	2	mono
118abp00539	ABP-539	Losing Your Virginity With Kaname Ohtori 10	\N	\N	\N	204	2016-11-25	\N	40136	2	\N	digital/video/118abp00539/118abp00539pl	\N	digital/video/118abp00539/118abp00539jp-1	digital/video/118abp00539/118abp00539jp-2	\N	\N	2	digital
118abp539	ABP-539	\N	凰かなめの極上筆おろし 10	\N	\N	200	2016-11-25	\N	40136	2	\N	mono/movie/adult/118abp539/118abp539pl	\N	\N	\N	\N	\N	2	mono
118abp539r	ABP539	\N	凰かなめの極上筆おろし 10	\N	\N	200	2017-01-25	\N	40136	2	\N	rental/video/118abp539r/118abp539rpl	\N	\N	\N	\N	\N	2	rental
simm729	\N	\N	ゆず	\N	\N	87	2023-12-24	\N	40413	3	\N	digital/amateur/simm729/simm729jp	\N	digital/amateur/simm729/simm729jp-001	digital/amateur/simm729/simm729jp-003	\N	\N	2	digital
nonav00001	NONAV-001	General Movie	一般映画	\N	\N	120	2022-01-01	\N	99999	\N	\N	mono/movie/nonav00001/pl	\N	\N	\N	\N	\N	1	mono
ebook00001	EBK-001	Photo Book	写真集	\N	\N	0	2024-01-01	\N	3152	\N	\N	ebook/001/pl	\N	\N	\N	\N	\N	2	ebook
\.

COPY public.derived_video_actress (content_id, actress_id, ordinality, release_date) FROM stdin;
ssis00001	1060823	2	2021-02-19
ssis00001	1006229	1	2021-02-19
118abp539	1024000	1	2016-11-25
nonav00001	1006229	1	2022-01-01
\.

COPY public.derived_video_director (content_id, director_id) FROM stdin;
ssis00001	101625
\.

COPY public.derived_video_category (content_id, category_id, release_date) FROM stdin;
ssis00001	102	2021-02-19
simm729	48	2023-12-24
simm729	5001	2023-12-24
\.
"""
