"""Regression tests for add-odometer / list-odometer delta_km.

불변식: 각 계기판 기록의 delta_km = (date, id) 순서에서 바로 앞 기록과의 reading 차이.
- 같은 날짜의 기존 기록도 "바로 앞"이 될 수 있다 (당일 반복 입력).
- 소급 입력은 미래 날짜 기록을 참조하지 않는다.
- 수치 감소는 보정·거부 없이 음수 delta_km으로 드러낸다.
- 직전 기록이 없으면 delta_km/prev_* 키를 출력하지 않는다.

모든 테스트는 conftest의 autouse fixture로 tmp_path의 임시 SQLite DB만 사용한다.
"""

import json
import random
import sys

import pytest

import bookkeeper
from tests.conftest import make_args


def _out(capsys):
    return json.loads(capsys.readouterr().out.strip())


@pytest.fixture
def add(capsys):
    def _add(d, reading, note=None):
        bookkeeper.cmd_add_odometer(make_args(date=d, reading=reading, note=note))
        return _out(capsys)
    return _add


@pytest.fixture
def listing(capsys):
    def _list(limit=20):
        bookkeeper.cmd_list_odometer(make_args(limit=limit))
        return _out(capsys)
    return _list


def _expected_deltas():
    """DB 전체를 (date, id) 순으로 읽어 Python으로 독립 계산한 {id: delta or None}."""
    conn = bookkeeper.get_db()
    rows = conn.execute("SELECT id, date, reading FROM odometer").fetchall()
    conn.close()
    rows = sorted(rows, key=lambda r: (r["date"], r["id"]))
    out, prev = {}, None
    for r in rows:
        out[r["id"]] = None if prev is None else r["reading"] - prev
        prev = r["reading"]
    return out


def _assert_list_matches_invariant(listing, limit=1000):
    expected = _expected_deltas()
    for rec in listing(limit)["records"]:
        if expected[rec["id"]] is None:
            assert "delta_km" not in rec, rec
        else:
            assert rec["delta_km"] == expected[rec["id"]], rec


# ---------------------------------------------------------------------------
# add-odometer: 직전 기록 선택
# ---------------------------------------------------------------------------

class TestAddOdometerPrev:
    def test_same_day_repeat_uses_latest_same_day_row(self, add):
        """2026-12-03 사전 검증 재현: 80km가 아니라 30km여야 한다."""
        add("2026-12-02", 10000)
        add("2026-12-03", 10050)
        r = add("2026-12-03", 10080)
        assert r["prev_reading"] == 10050
        assert r["prev_date"] == "2026-12-03"
        assert r["delta_km"] == 30

    def test_three_same_day_entries_chain(self, add):
        add("2026-12-02", 10000)
        add("2026-12-03", 10050)
        add("2026-12-03", 10080)
        r = add("2026-12-03", 10090)
        assert (r["prev_reading"], r["delta_km"]) == (10080, 10)

    def test_second_entry_on_first_ever_date(self, add):
        add("2026-12-02", 10000)
        r = add("2026-12-02", 10030)
        assert (r["prev_reading"], r["prev_date"], r["delta_km"]) == (10000, "2026-12-02", 30)

    def test_date_change(self, add):
        add("2026-12-02", 10000)
        r = add("2026-12-03", 10050)
        assert (r["prev_reading"], r["prev_date"], r["delta_km"]) == (10000, "2026-12-02", 50)

    def test_backfill_into_gap_ignores_future_rows(self, add):
        add("2026-12-01", 10000)
        add("2026-12-05", 10200)
        r = add("2026-12-03", 10100)
        assert (r["prev_reading"], r["prev_date"], r["delta_km"]) == (10000, "2026-12-01", 100)

    def test_backfill_into_existing_date(self, add):
        add("2026-12-02", 10000)
        add("2026-12-03", 10050)
        add("2026-12-04", 10120)
        r = add("2026-12-03", 10080)
        assert (r["prev_reading"], r["prev_date"], r["delta_km"]) == (10050, "2026-12-03", 30)

    def test_before_first_record_has_no_prev(self, add):
        add("2026-12-05", 10000)
        r = add("2026-12-01", 9900)
        assert "prev_reading" not in r and "prev_date" not in r and "delta_km" not in r

    def test_same_day_decrease_is_negative(self, add):
        add("2026-12-02", 10000)
        add("2026-12-03", 10050)
        r = add("2026-12-03", 10040)
        assert (r["prev_reading"], r["delta_km"]) == (10050, -10)

    def test_next_day_decrease_is_negative(self, add):
        add("2026-12-02", 10050)
        r = add("2026-12-03", 10040)
        assert r["delta_km"] == -10

    def test_same_reading_same_day_is_zero(self, add):
        add("2026-12-02", 10000)
        add("2026-12-03", 10050)
        r = add("2026-12-03", 10050)
        assert (r["prev_reading"], r["delta_km"]) == (10050, 0)

    def test_first_record_on_empty_db(self, add):
        r = add("2026-12-03", 10000, note="first")
        assert r == {"action": "odometer_added", "date": "2026-12-03",
                     "reading": 10000, "note": "first"}

    @pytest.mark.parametrize("bad", [0, -1])
    def test_non_positive_reading_rejected_without_insert(self, bad, capsys):
        with pytest.raises(SystemExit) as exc:
            bookkeeper.cmd_add_odometer(make_args(date="2026-12-03", reading=bad))
        assert exc.value.code == 1
        assert "error" in _out(capsys)
        conn = bookkeeper.get_db()
        n = conn.execute("SELECT COUNT(*) FROM odometer").fetchone()[0]
        conn.close()
        assert n == 0


# ---------------------------------------------------------------------------
# list-odometer: limit 경계와 재계산
# ---------------------------------------------------------------------------

class TestListOdometer:
    def test_empty_db(self, listing):
        assert listing() == {"records": [], "count": 0}

    def test_limit_1_still_has_delta(self, add, listing):
        add("2026-12-02", 10000)
        add("2026-12-03", 10050)
        add("2026-12-03", 10080)
        out = listing(1)
        assert out["count"] == 1
        assert out["records"][0]["reading"] == 10080
        assert out["records"][0]["delta_km"] == 30

    def test_limit_2_last_row_has_delta(self, add, listing):
        add("2026-12-02", 10000)
        add("2026-12-03", 10050)
        add("2026-12-04", 10120)
        recs = listing(2)["records"]
        assert [r["delta_km"] for r in recs] == [70, 50]

    def test_default_limit_20_all_rows_have_delta(self, add, listing):
        for i in range(25):
            add(f"2026-11-{i + 1:02d}", 10000 + i * 20)
        out = listing()
        assert out["count"] == 20
        assert all(r["delta_km"] == 20 for r in out["records"])

    def test_oldest_row_in_full_listing_has_no_delta_key(self, add, listing):
        add("2026-12-02", 10000, note="n")
        add("2026-12-03", 10050)
        recs = listing()["records"]
        assert list(recs[0].keys()) == ["id", "date", "reading", "note", "created_at", "delta_km"]
        assert list(recs[1].keys()) == ["id", "date", "reading", "note", "created_at"]
        assert recs[1]["note"] == "n"

    def test_backfill_recomputes_following_row(self, add, listing):
        """소급 입력 뒤 12-04 delta가 70 → 40으로 조회 시 재계산된다 (저장값 아님)."""
        add("2026-12-02", 10000)
        add("2026-12-03", 10050)
        add("2026-12-04", 10120)
        assert listing(1)["records"][0]["delta_km"] == 70
        add("2026-12-03", 10080)
        recs = listing()["records"]
        assert [(r["date"], r["id"], r["reading"], r.get("delta_km")) for r in recs] == [
            ("2026-12-04", 3, 10120, 40),
            ("2026-12-03", 4, 10080, 30),
            ("2026-12-03", 2, 10050, 50),
            ("2026-12-02", 1, 10000, None),
        ]
        assert sum(r.get("delta_km", 0) for r in recs) == 120


# ---------------------------------------------------------------------------
# add ↔ list 일관성
# ---------------------------------------------------------------------------

class TestAddListConsistency:
    def test_random_sequence_add_delta_equals_list_delta(self, add, listing):
        """임의 순서(소급·당일반복·감소 포함) 입력마다 add의 delta가 list의 해당 row delta와 같다."""
        rng = random.Random(20261203)
        for _ in range(60):
            d = f"2026-12-{rng.randint(1, 10):02d}"
            r = add(d, rng.randint(9000, 11000))
            row = max(listing(1000)["records"], key=lambda x: x["id"])  # 방금 넣은 row
            assert (row["date"], row["reading"]) == (d, r["reading"])
            assert r.get("delta_km") == row.get("delta_km")
            _assert_list_matches_invariant(listing)


# ---------------------------------------------------------------------------
# CLI 진입점 (argparse 경유, 임시 DB)
# ---------------------------------------------------------------------------

class TestOdometerCLI:
    def test_cli_same_day_repeat(self, monkeypatch, capsys):
        def run(*argv):
            monkeypatch.setattr(sys, "argv", ["bookkeeper.py", *argv])
            bookkeeper.main()
            return _out(capsys)

        run("add-odometer", "--date", "2026-12-02", "--reading", "10000")
        run("add-odometer", "--date", "2026-12-03", "--reading", "10050")
        r = run("add-odometer", "--date", "2026-12-03", "--reading", "10080")
        assert r["delta_km"] == 30
        out = run("list-odometer", "--limit", "1")
        assert out["records"][0]["delta_km"] == 30
