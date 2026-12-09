from datetime import datetime

import pytest

from gyakusan.extract import (extract_candidate, extract_companies, extract_deadlines,
                              guess_kind)


@pytest.mark.parametrize("text, expected", [
    ("2026年12月13日23:59までに提出", datetime(2026, 12, 13, 23, 59)),
    ("締切: 2026/12/13 23:59", datetime(2026, 12, 13, 23, 59)),
    ("締切 2026/12/3", datetime(2026, 12, 3, 23, 59)),
    ("２０２６年１２月１０日（木）１７時００分まで", datetime(2026, 12, 10, 17, 0)),
    ("2026年12月10日(木) 12時まで", datetime(2026, 12, 10, 12, 0)),
    ("2026年12月10日 午後5時30分まで", datetime(2026, 12, 10, 17, 30)),
    ("2026/12/10 24:00 締切", datetime(2026, 12, 10, 23, 59)),
    ("期限は2026年12月10日正午", datetime(2026, 12, 10, 12, 0)),
])
def test_deadline_formats(text, expected):
    assert extract_deadlines(text)[0].deadline == expected


def test_deadline_keyword_wins_over_other_dates():
    text = "配信日: 2026/12/01\n\n【提出締切】\n2026年12月13日 23:59"
    assert extract_deadlines(text)[0].deadline == datetime(2026, 12, 13, 23, 59)


@pytest.mark.parametrize("text", ["日付なし", "2026/02/30まで", "12月13日まで", "2026/12-13"])
def test_no_valid_date(text):
    assert extract_deadlines(text) == []
    assert extract_candidate(text) is None


def test_companies_exclude_platforms():
    text = "株式会社マイナビ\n株式会社サンプルより\nテスト商事株式会社の選考"
    assert extract_companies(text) == ["株式会社サンプル", "テスト商事株式会社"]


def test_kind():
    assert guess_kind("エントリーシート提出") == "ES"
    assert guess_kind("SPI受検のお願い") == "aptitude"
    assert guess_kind("NEWS") == "other"


def test_candidate_with_mock_llm():
    found = extract_candidate(
        "株式会社サンプルです。ESを2026/12/13 23:59までに提出。\nhttps://example.com/my。")
    assert (found.company, found.kind, found.source_url) == (
        "株式会社サンプル", "ES", "https://example.com/my")


def test_invalid_llm_values_fall_back_to_regex():
    class Broken:
        def extract(self, text, hint):
            return {"company": "", "kind": "??", "deadline": "tomorrow"}

    found = extract_candidate("株式会社サンプル ES 締切 2026/12/13", llm=Broken())
    assert (found.company, found.kind) == ("株式会社サンプル", "ES")
    assert found.deadline == datetime(2026, 12, 13, 23, 59)
