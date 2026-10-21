import pytest

import storage
from collectors.base import CollectionError, CollectionResult, Listing
from jobs.collect import run_collection

SOURCE = "fake"


def make_listing(external_id, **overrides):
    values = dict(
        source=SOURCE,
        external_id=external_id,
        url=f"https://example.org/{external_id}",
        title=f"WBS 140 - Wohnung {external_id}",
        is_wbs=True,
        wbs_categories=("140",),
        district_raw="Spandau",
        rent_warm=600.0,
    )
    values.update(overrides)
    return Listing(**values)


class FakeCollector:
    name = SOURCE

    def __init__(self):
        self.next = CollectionResult(listings=[], complete=True)

    def returns(self, *listings, complete=True):
        self.next = CollectionResult(listings=list(listings), complete=complete)

    def fails(self, error):
        self.next = error

    def collect(self):
        if isinstance(self.next, Exception):
            raise self.next
        return self.next


@pytest.fixture
def conn():
    connection = storage.connect(":memory:")
    storage.init_db(connection)
    yield connection
    connection.close()


@pytest.fixture
def collector():
    return FakeCollector()


def run(conn, collector, now="2026-10-20T10:00:00+00:00"):
    return run_collection(conn, collector, close_after_missed_runs=2, now=now)


def listing_row(conn, external_id):
    return storage.get_listing_by_external_id(conn, SOURCE, external_id)


def test_first_run_marks_all_listings_new(conn, collector):
    collector.returns(make_listing("A"), make_listing("B"))

    summary = run(conn, collector)

    assert len(summary.new_ids) == 2
    row = listing_row(conn, "A")
    assert row["is_active"] == 1
    assert row["first_seen_run_id"] == summary.run_id
    assert storage.get_run(conn, summary.run_id)["status"] == "success"


def test_second_run_detects_only_new_listing(conn, collector):
    collector.returns(make_listing("A"))
    run(conn, collector)
    collector.returns(make_listing("A"), make_listing("B"))

    summary = run(conn, collector)

    assert [storage.get_listing(conn, i)["external_id"] for i in summary.new_ids] == ["B"]
    assert summary.updated == 1


def test_seen_listing_is_updated(conn, collector):
    collector.returns(make_listing("A", rent_warm=600.0))
    run(conn, collector, now="2026-10-20T10:00:00+00:00")
    collector.returns(make_listing("A", rent_warm=650.0))
    run(conn, collector, now="2026-10-20T11:00:00+00:00")

    row = listing_row(conn, "A")
    assert row["rent_warm"] == 650.0
    assert row["first_seen"] == "2026-10-20T10:00:00+00:00"
    assert row["last_seen"] == "2026-10-20T11:00:00+00:00"


def test_wbs_and_district_fields_are_stored(conn, collector):
    collector.returns(
        make_listing("A", wbs_categories=("160", "180", "220"), district_raw="Staaken"),
        make_listing("B", is_wbs=False, wbs_categories=(), district_raw="Unbekanntes Viertel"),
    )
    run(conn, collector)

    a, b = listing_row(conn, "A"), listing_row(conn, "B")
    assert (a["is_wbs"], a["wbs_categories"]) == (1, "160,180,220")
    assert (a["district_raw"], a["district"]) == ("Staaken", "Spandau")
    assert (b["is_wbs"], b["wbs_categories"]) == (0, "")
    assert (b["district_raw"], b["district"]) == ("Unbekanntes Viertel", None)


def test_listing_closes_after_consecutive_successful_misses(conn, collector):
    collector.returns(make_listing("A"), make_listing("B"))
    run(conn, collector)
    collector.returns(make_listing("A"))

    first = run(conn, collector)
    assert (first.missed, first.closed) == (1, 0)
    assert listing_row(conn, "B")["is_active"] == 1

    second = run(conn, collector, now="2026-10-20T12:00:00+00:00")
    assert (second.missed, second.closed) == (1, 1)
    row = listing_row(conn, "B")
    assert row["is_active"] == 0
    assert row["closed_at"] == "2026-10-20T12:00:00+00:00"


def test_reappearing_listing_resets_missed_count(conn, collector):
    collector.returns(make_listing("A"), make_listing("B"))
    run(conn, collector)
    collector.returns(make_listing("A"))
    run(conn, collector)
    collector.returns(make_listing("A"), make_listing("B"))
    run(conn, collector)
    collector.returns(make_listing("A"))
    run(conn, collector)

    row = listing_row(conn, "B")
    assert row["missed_runs"] == 1
    assert row["is_active"] == 1


def test_closed_listing_reopens_without_being_new(conn, collector):
    collector.returns(make_listing("A"))
    run(conn, collector)
    collector.returns()
    run(conn, collector)
    run(conn, collector)
    assert listing_row(conn, "A")["is_active"] == 0

    collector.returns(make_listing("A"))
    summary = run(conn, collector)

    assert summary.new_ids == []
    assert summary.reopened == 1
    row = listing_row(conn, "A")
    assert (row["is_active"], row["missed_runs"], row["closed_at"]) == (1, 0, None)


@pytest.mark.parametrize(
    "failure",
    [
        CollectionError("HTTP 503"),
        TimeoutError("timed out"),
        CollectionResult(listings=[], complete=False),
        CollectionResult(listings=[make_listing("A", url="")], complete=True),
    ],
    ids=["collector-error", "unexpected-exception", "incomplete", "invalid-listing"],
)
def test_failed_run_does_not_touch_listings(conn, collector, failure):
    collector.returns(make_listing("A"), make_listing("B"))
    run(conn, collector)
    collector.returns(make_listing("A"))
    run(conn, collector)  # B 누락 1회

    if isinstance(failure, Exception):
        collector.fails(failure)
    else:
        collector.next = failure
    summary = run(conn, collector)

    assert summary is None
    failed_run = conn.execute("SELECT * FROM collection_runs ORDER BY id DESC LIMIT 1").fetchone()
    assert failed_run["status"] == "failed"
    assert failed_run["error"]
    for external_id, missed in (("A", 0), ("B", 1)):
        row = listing_row(conn, external_id)
        assert (row["is_active"], row["missed_runs"]) == (1, missed)


def test_failed_runs_between_misses_do_not_close(conn, collector):
    collector.returns(make_listing("A"), make_listing("B"))
    run(conn, collector)
    collector.returns(make_listing("A"))
    run(conn, collector)
    for _ in range(3):
        collector.fails(CollectionError("Seite nicht erreichbar"))
        run(conn, collector)

    assert listing_row(conn, "B")["is_active"] == 1


def test_one_invalid_listing_fails_whole_run(conn, collector):
    collector.returns(make_listing("A"), make_listing("B", title="  "))

    assert run(conn, collector) is None
    assert conn.execute("SELECT COUNT(*) FROM listings").fetchone()[0] == 0


def test_empty_complete_result_counts_as_successful_miss(conn, collector):
    collector.returns(make_listing("A"))
    run(conn, collector)
    collector.returns()

    summary = run(conn, collector)

    assert summary.missed == 1


def test_other_sources_are_not_marked_missing(conn, collector):
    other = FakeCollector()
    other.name = "other"
    other.returns(make_listing("X", source="other"))
    run(conn, other)

    collector.returns(make_listing("A"))
    run(conn, collector)
    run(conn, collector)

    row = storage.get_listing_by_external_id(conn, "other", "X")
    assert (row["is_active"], row["missed_runs"]) == (1, 0)


def test_started_at_is_run_start_and_first_seen_is_commit_time(conn, collector):
    times = iter(["2026-10-20T10:00:00+00:00", "2026-10-20T10:03:00+00:00"])
    collector.returns(make_listing("A"))

    summary = run_collection(conn, collector, close_after_missed_runs=2, clock=lambda: next(times))

    run_row = storage.get_run(conn, summary.run_id)
    assert run_row["started_at"] == "2026-10-20T10:00:00+00:00"
    assert run_row["finished_at"] == "2026-10-20T10:03:00+00:00"
    row = listing_row(conn, "A")
    assert row["first_seen"] == row["last_seen"] == "2026-10-20T10:03:00+00:00"


def test_existing_listing_first_seen_is_not_changed_by_later_runs(conn, collector):
    collector.returns(make_listing("A"))
    run(conn, collector, now="2026-10-20T10:00:00+00:00")
    times = iter(["2026-10-20T11:00:00+00:00", "2026-10-20T11:05:00+00:00"])
    collector.returns(make_listing("A"), make_listing("B"))

    run_collection(conn, collector, close_after_missed_runs=2, clock=lambda: next(times))

    assert listing_row(conn, "A")["first_seen"] == "2026-10-20T10:00:00+00:00"
    assert listing_row(conn, "A")["last_seen"] == "2026-10-20T11:05:00+00:00"
    assert listing_row(conn, "B")["first_seen"] == "2026-10-20T11:05:00+00:00"
