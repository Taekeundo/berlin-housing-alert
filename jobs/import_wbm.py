"""직접 저장한 WBM 목록 HTML 을 가져와 DB 에 반영하고, 이어서 알림 작업을 실행한다.

사용법:
    python -m jobs.import_wbm 파일.html [파일2.html ...]   # 가져오기 + 알림
    python -m jobs.import_wbm --dry-run 파일.html          # DB 변경 없이 파싱 결과만 확인
    python -m jobs.import_wbm --no-notify 파일.html        # 가져오기만

WBM 사이트에 접속하지 않는다. 저장한 파일은 항상 부분 목록으로 반영하므로
파일에 없는 기존 매물은 누락으로 세지 않고 마감하지 않는다.

종료 코드
    0  정상 (WBS 불명확으로 건너뛴 매물이 있어도 정상)
    2  일부 매물에 필수 값 오류가 있어 그 매물은 가져오지 못함
    3  페이지 구조를 인식하지 못해 가져오기 전체 실패 (DB 변경 없음)
    그 밖의 값은 알림 작업의 종료 코드 (jobs.notify 참고)
"""

import argparse
import sys

import storage
from collectors.base import CollectionError
from collectors.wbm import WbmSavedPageCollector
from config import load_config
from formatting import decimal, euro
from jobs import notify
from jobs.collect import run_collection
from jobs.lock import AlreadyRunning, exclusive_lock

EXIT_OK = 0
EXIT_ITEM_ERRORS = 2
EXIT_STRUCTURE = 3


def print_report(report):
    print(f"페이지에서 찾은 매물 {report.items_found}건 → 가져올 매물 {len(report.listings)}건, "
          f"건너뜀 {len(report.skipped)}건, 오류 {len(report.errors)}건")
    for label, reason in report.skipped:
        print(f"  [건너뜀] {label}: {reason}")
    for label, reason in report.errors:
        print(f"  [오류]   {label}: {reason}")
    for label, note in report.notes:
        print(f"  [참고]   {label}: {note}")


def print_listings(listings):
    for listing in listings:
        wbs = ("WBS " + "/".join(listing.wbs_categories) if listing.wbs_categories else "WBS 등급 미표기") \
            if listing.is_wbs else "WBS 불필요"
        size = f"{decimal(listing.size_m2)} m²" if listing.size_m2 else "– m²"
        print(
            f"- {listing.external_id} | {listing.title}\n"
            f"  지역 {listing.district_raw or '미확인'} · 우편번호 {listing.postal_code or '미확인'} · "
            f"{listing.address or '주소 미확인'}\n"
            f"  {wbs} · 월세(관리비 포함) {euro(listing.rent_warm)} · 관리비 제외 미확인 · "
            f"{size} · 방 {decimal(listing.rooms)}\n"
            f"  {listing.url}"
        )


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m jobs.import_wbm", description=__doc__.splitlines()[0])
    parser.add_argument("files", nargs="+", help="브라우저에서 저장한 WBM 목록 HTML 파일")
    parser.add_argument("--dry-run", action="store_true", help="DB 를 바꾸지 않고 파싱 결과만 출력")
    parser.add_argument("--no-notify", action="store_true", help="가져온 뒤 알림 작업을 실행하지 않음")
    args = parser.parse_args(argv)

    collector = WbmSavedPageCollector(args.files)

    if args.dry_run:
        try:
            result = collector.collect()
        except CollectionError as error:
            print(f"가져오기 실패: {error}")
            return EXIT_STRUCTURE
        print_report(collector.report)
        print_listings(result.listings)
        print("(dry-run: DB 는 변경하지 않았습니다)")
        return EXIT_ITEM_ERRORS if collector.report.errors else EXIT_OK

    config = load_config()
    try:
        with exclusive_lock(config.database_path.with_name("collect.lock")):
            conn = storage.connect(config.database_path)
            storage.init_db(conn)
            summary = run_collection(conn, collector, config.close_after_missed_runs)
            failure = None if summary else conn.execute(
                "SELECT error FROM collection_runs WHERE source = ? ORDER BY id DESC LIMIT 1",
                (collector.name,),
            ).fetchone()["error"]
            conn.close()
    except AlreadyRunning:
        print("다른 수집 작업이 실행 중입니다. 잠시 후 다시 실행해 주세요.")
        return 1

    if summary is None:
        print(f"가져오기 실패 (DB 변경 없음): {failure}")
        return EXIT_STRUCTURE

    print_report(collector.report)
    print(f"반영: 신규 {len(summary.new_ids)}건, 기존 매물 갱신 {summary.updated}건, "
          f"재활성 {summary.reopened}건 (부분 목록이므로 누락·마감 처리 없음)")
    code = EXIT_ITEM_ERRORS if collector.report.errors else EXIT_OK

    if args.no_notify:
        return code
    notify_code = notify.main()
    return code or notify_code


if __name__ == "__main__":
    sys.exit(main())
