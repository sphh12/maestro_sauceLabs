#!/usr/bin/env python3
"""Maestro iOS 실패가 '드라이버 문제'인지 가른다 — run-ios-ci.sh 가 1회 재시도할지 정하는 데 쓴다.

드라이버(시뮬레이터 안에서 화면을 읽고 누르는 XCTest 프로세스)는 느린 러너에서 뜨지 않거나 도중에 죽는다(CHANGELOG 2026-12-22).
이때만 재시도한다. 화면·값이 달라서 난 실패(Assertion 등)가 하나라도 있으면 재시도하지 않는다 — 앱 회귀를 가리지 않으려는 것이다.

종료 코드 0 = 드라이버 문제(사유를 한 줄로 출력), 1 = 그 밖의 실패이거나 판단할 수 없음(재시도하지 않는다)
사용법: python3 ios_driver_failure.py <JUnit XML> <maestro 화면 출력 파일>
"""
import os
import re
import sys

from report_summary import parse_junit

NOT_READY = "IOSDriverTimeoutException"                           # 화면 출력에만 남는다(이때는 JUnit XML 이 없다)
UNREACHABLE = re.compile(r"^Device (became )?unreachable", re.I)  # JUnit 실패 메시지


def driver_failure(report, output):
    """드라이버 문제면 사유, 아니면 빈 문자열."""
    if os.path.isfile(report):
        failed = parse_junit(report)["failed"]
        lost = bool(failed) and all(UNREACHABLE.match(message) for _, message in failed)
        return "테스트 도중 드라이버 연결이 끊겼어요" if lost else ""
    with open(output, encoding="utf-8", errors="replace") as fp:
        return "드라이버가 제한 시간 안에 뜨지 않았어요" if NOT_READY in fp.read() else ""


if __name__ == "__main__":
    try:
        reason = driver_failure(sys.argv[1], sys.argv[2])
    except Exception as e:  # 판단하지 못하면 재시도하지 않고 원래 실패를 그대로 둔다
        print(f"드라이버 문제인지 판단하지 못했다: {e!r}", file=sys.stderr)
        reason = ""
    if reason:
        print(reason)
    sys.exit(0 if reason else 1)
