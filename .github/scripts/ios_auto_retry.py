"""서버를 배정받지 못해 시작하지 못한 정기 실행을 같은 실행으로 한 번만 다시 돌린다.

- ios-auto-retry.yml 이 30분 기다린 뒤 부른다. 그 사이에 바뀐 것이 있을 수 있어, 다시 돌리기 직전에 상태를 새로 읽는다.
- 종료 코드 0 = 다시 돌렸거나 돌릴 필요가 없음 · 1 = 다시 돌리지 않음(워크플로가 「시작하지 못함」 카드를 보낸다).
- appium_saucelabs 와 maestro_sauceLabs 의 이 파일은 같은 복사본이다. 고치면 두 곳을 함께 고친다.
- 표준 라이브러리만 쓴다. GitHub API 읽기와 '시작 못 함' 판정은 teams_card.py 의 것을 그대로 쓴다.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import time
import urllib.request

# python -I 로 돌려도 같은 폴더의 teams_card.py 를 찾게 한다
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import teams_card  # noqa: E402

WAITS = (0, 20, 60)   # 확인이나 요청이 실패하면 이만큼(초) 기다렸다 처음부터 다시 한다


def run_id_text(text: str) -> str:
    if not re.fullmatch(r"[0-9]+", text):
        raise argparse.ArgumentTypeError("실행 번호는 숫자만 쓸 수 있어요")
    return text


def check(args, token: str) -> tuple[int, str] | None:
    """다시 돌리지 않을 때의 (종료 코드, 이유). None 이면 다시 돌린다. 상태를 확인하지 못하면 예외를 낸다."""
    actions = f"{args.api.rstrip('/')}/repos/{args.repo}/actions"
    run = teams_card.api_get(f"{actions}/runs/{args.run_id}", token)
    if run["event"] != "schedule":
        return 0, "정기 실행이 아니에요"
    if run["run_attempt"] >= 2:
        return 0, "이미 다시 돌린 실행이에요"
    job = teams_card.run_test_job(args, f"{args.run_id}/attempts/1")
    if run["status"] != "completed" or job.get("status") != "completed":
        raise ValueError("실행이 끝났는지 확인하지 못했어요")
    if not teams_card.not_started(job):
        return 0, "테스트가 시작된 실행이에요"
    if run["conclusion"] == "cancelled":   # 서버를 못 받은 실행의 결론은 failure 다(2026-12 의 13건 모두)
        return 1, "사람이나 다른 실행이 취소한 실행이에요"
    # 정기 · 수동 실행은 같은 동시 실행 그룹이라, 도는 중에 다시 돌리면 그 실행이 취소될 수 있다(Teams 실행은 그룹이 따로다)
    runs = teams_card.api_get(f"{actions}/workflows/{run['workflow_id']}/runs?branch={run['head_branch']}&per_page=50",
                              token)["workflow_runs"]
    for other in runs:
        if other["id"] != run["id"] and other["status"] != "completed" and other["event"] != "repository_dispatch":
            return 1, f"다른 실행({other['id']})이 돌고 있어요"
    return None


def request_rerun(args, token: str) -> None:
    request = urllib.request.Request(
        f"{args.api.rstrip('/')}/repos/{args.repo}/actions/runs/{args.run_id}/rerun", method="POST",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "ios-auto-retry"})
    with urllib.request.urlopen(request, timeout=15):
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="시작하지 못한 정기 실행을 한 번만 다시 돌리기")
    parser.add_argument("--repo", required=True, help="owner/repo (github.repository)")
    parser.add_argument("--run-id", required=True, type=run_id_text, help="다시 돌릴 실행 번호")
    parser.add_argument("--api", default=teams_card.API_DEFAULT, help="github.api_url")
    args = parser.parse_args(argv)
    token = os.environ.get("GITHUB_TOKEN", "")
    for wait in WAITS:
        time.sleep(wait)
        try:
            # 요청이 오류로 끝나도 실제로는 시작됐을 수 있어, 다시 시도할 때마다 상태부터 본다
            stop = check(args, token)
            if stop is None:
                request_rerun(args, token)
        except Exception as exc:
            print(f"[auto-retry] 실패: {teams_card.exc_text(exc)}", file=sys.stderr)
            continue
        if stop is None:
            print("다시 돌렸어요 — 결과는 같은 실행의 2차 시도에 남아요")
            return 0
        code, reason = stop
        print(f"다시 돌리지 않아요 — {reason}")
        return code
    print("다시 돌리지 못했어요")
    return 1


if __name__ == "__main__":
    sys.exit(main())
