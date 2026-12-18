"""회귀 테스트 결과를 Teams 카드로 보내는 스크립트.

- 4개 저장소(playwright·cypress·appium·maestro)의 .github/scripts/teams_card.py 는 같은 원본의 복사본이다.
  한 곳만 고치지 말고 원본을 고쳐 네 곳에 다시 복사한다.
- 표준 라이브러리만 쓴다(러너에 pip 설치가 필요 없게). Python 3.9 문법까지만 쓴다(macOS 러너 기본 버전).
- 결과 파일 읽기는 같은 폴더의 report_summary.py(Job Summary 스크립트)를 그대로 쓴다.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sys
import time
import urllib.request

# python -I 로 돌려도 같은 폴더의 report_summary.py 를 찾게 한다
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import report_summary  # noqa: E402

# 단계 결과는 실패인데 결과에는 실패가 없을 때 붙이는 메모(report_summary.main 과 같은 글자)
STEP_FAIL_NOTE = ("⚠️ 테스트 단계는 실패로 끝났는데 결과에는 실패가 없어요 — "
                  "실행이 중간에 중단됐을 수 있어요. 단계 로그를 확인하세요.")


def debug(msg):
    # 디버깅용 로그 — 카드 본문(stdout)과 섞이지 않게 stderr 로 보낸다
    print(f"[teams-card] {msg}", file=sys.stderr)


# ── 판정 ─────────────────────────────────────────────────


def load_result(kind: str, path: str, cypress_specs: str | None = None, step_outcome: str = "") -> dict | None:
    """결과 파일을 읽는다. 파일이 없거나 읽다가 예외가 나면 None (예외를 밖으로 내지 않는다).

    파일 확인·파서 선택·중간 중단 메모는 report_summary.main() 과 같게 한다.
    """
    try:
        result = None
        if kind == "pytest-html" and os.path.isfile(path):
            result = report_summary.parse_pytest_html(path)
        elif kind == "allure" and glob.glob(os.path.join(path, "*-result.json")):
            result = report_summary.parse_allure(path)
        elif kind == "cypress" and os.path.isdir(path):
            result = report_summary.parse_cypress(path, cypress_specs)
        elif kind == "junit" and os.path.isfile(path):
            result = report_summary.parse_junit(path)
        if result is not None and step_outcome == "failure" and not result["failed"]:
            result["notes"].append(STEP_FAIL_NOTE)
    except Exception as exc:  # 결과를 못 읽어도 카드는 「결과 없음」으로 보낸다
        debug(f"결과 읽기 실패({kind}, {path}): {exc!r}")
        return None
    debug("결과 없음" if result is None else
          f"통과 {len(result['passed'])} / 실패 {len(result['failed'])} / "
          f"건너뜀 {len(result['skipped'])} / 재시도 {len(result['retried'])} / 메모 {len(result['notes'])}")
    return result


def card_state(result: dict | None, job_status: str) -> str:
    """카드 상태: pass | fail | noresult | cancelled | jobfail (위에서부터 처음 맞는 것)."""
    if job_status == "cancelled":
        return "cancelled"
    if result is None or len(result["passed"]) + len(result["failed"]) == 0:
        return "noresult"
    if result["failed"]:
        return "fail"
    if result["notes"]:
        return "noresult"  # 실패 0건인데 메모가 있으면 중간에 멈춘 실행이다
    if job_status == "failure":
        return "jobfail"
    return "pass"


def should_send(event_name: str, run_attempt: int, state: str) -> bool:
    """카드를 보낼지. Teams 실행은 항상, 정기 실행은 통과가 아닐 때만, 다시 돌린 실행은 항상 보낸다."""
    if event_name not in ("repository_dispatch", "schedule"):
        return False
    if run_attempt >= 2 or event_name == "repository_dispatch":
        return True
    return state != "pass"


def trigger_label(event_name: str, run_attempt: int) -> str:
    """정보 줄 첫 칸(실행 방법)."""
    if run_attempt >= 2:
        return "재실행"
    return {"repository_dispatch": "수동 실행", "schedule": "정기 실행"}.get(event_name, "")


def format_duration(seconds: int | None) -> str | None:
    """걸린 시간: 3분 12초 / 1시간 02분. 모르면 None."""
    if seconds is None or seconds < 0:
        return None
    if seconds < 3600:
        return f"{seconds // 60}분 {seconds % 60:02d}초"
    return f"{seconds // 3600}시간 {seconds % 3600 // 60:02d}분"


def bar_counts(passed: int, failed: int, skipped: int, cells: int = 20) -> tuple[int, int, int]:
    """막대 칸 수(통과, 실패, 건너뜀). 실패·건너뜀은 1건이라도 있으면 최소 1칸, 통과 칸은 나머지."""
    total = passed + failed + skipped
    if total <= 0:
        return (0, 0, 0)

    def half_up(n):
        # n * cells / total 을 반 올림 — 정수 계산이라 소수 오차가 없다
        return (2 * n * cells + total) // (2 * total)

    min_f = 1 if failed else 0
    min_s = 1 if skipped else 0
    fail_cells = max(half_up(failed), min_f)
    skip_cells = max(half_up(skipped), min_s)
    # 실패·건너뜀 칸이 전체를 넘으면 건너뜀부터 1칸씩 줄인다(0이 아닌 것은 1칸 아래로 안 내림)
    while fail_cells + skip_cells > cells and (skip_cells > min_s or fail_cells > min_f):
        if skip_cells > min_s:
            skip_cells -= 1
        else:
            fail_cells -= 1
    return (max(cells - fail_cells - skip_cells, 0), fail_cells, skip_cells)


# ── 카드 ─────────────────────────────────────────────────

NBSP = " "
MAX_FAILURES = 5     # 실패 목록에 보일 최대 개수
MAX_REASON = 120     # 실패 사유 글자 수
BAND = {"pass": "good", "fail": "attention", "noresult": "attention", "cancelled": "warning", "jobfail": "warning"}
ICON = {"good": "✅", "attention": "❌", "warning": "⚠️"}
MSG_MISSING = "⚠️ 결과 파일이 없어요 — 테스트가 시작되기 전에 멈췄을 수 있어요."
MSG_EMPTY = "⚠️ 실행된 테스트가 없어요."
MSG_CANCELLED = "시간 제한을 넘었거나 실행이 취소됐어요."
MSG_JOBFAIL = "테스트는 모두 통과했지만 리포트 만들기 같은 뒤 단계가 실패했어요."
MSG_FALLBACK = "실행 기록에서 결과를 확인하세요."


def nb(text):
    # 칸 안의 공백은 줄바꿈 없는 공백 — 줄은 칸 사이(「 — 」·「 · 」·「 / 」)에서만 바뀐다
    return text.replace(" ", NBSP)


def literal(text):
    # 바깥에서 온 글자(테스트 이름·사유·메모·버전)에 실행 키워드가 있으면 바꾼다(흐름이 다시 깨어나지 않게)
    return str(text or "").replace("리그레션", "회귀")


def tb(text, **opts):
    return {"type": "TextBlock", "text": text, "wrap": True, **opts}


def run(text, **opts):
    # TextRun 은 마크다운을 해석하지 않는다 — 바깥에서 온 글자는 여기에 넣는다
    return {"type": "TextRun", "text": text, **opts}


def rich(inlines, **opts):
    return {"type": "RichTextBlock", "inlines": inlines, **opts}


def title_text(head, cells):
    return f"{nb(head)} — " + " · ".join(nb(c) for c in cells if c)


def info_text(meta, result, with_counts):
    cells = [meta.get("trigger", "")]
    if with_counts and result is not None:
        if result["retried"]:
            cells.append(f"플리키 {len(result['retried'])}")
        if result["skipped"]:
            cells.append(f"건너뜀 {len(result['skipped'])}")
    cells += [literal(meta.get("version")), literal(meta.get("env"))]
    return " · ".join(nb(c) for c in cells if c)


def bar_block(result):
    p, f, s = bar_counts(len(result["passed"]), len(result["failed"]), len(result["skipped"]))
    runs = [run("■" * p, color="Good"), run("■" * f, color="Attention"), run("■" * s, isSubtle=True)]
    return rich([r for r in runs if r["text"]])  # 빈 칸 TextRun 은 넣지 않는다


def count_line(result):
    items = [[run(nb(f"전체 {sum(len(result[k]) for k in ('passed', 'failed', 'skipped'))}"), weight="Bolder")]]
    passed = [run(nb(f"통과 {len(result['passed'])}"), color="Good", weight="Bolder")]
    if result["retried"]:
        passed.append(run(nb(f" (플리키 {len(result['retried'])})"), color="Warning"))
    items.append(passed)
    items.append([run(nb(f"실패 {len(result['failed'])}"), color="Attention", weight="Bolder")])
    if result["skipped"]:
        items.append([run(nb(f"건너뜀 {len(result['skipped'])}"), isSubtle=True)])
    inlines = []
    for i, item in enumerate(items):
        if i:
            inlines.append(run(" / ", isSubtle=True))
        inlines += item
    return rich(inlines, spacing="Small")


def summary_block(result):
    # 메모 줄 → 막대 → 개수 줄
    items = [rich([run(literal(n))]) for n in result["notes"]]
    items += [bar_block(result), count_line(result)]
    return {"type": "Container", "spacing": "Medium", "items": items}


def failure_blocks(result):
    failed = result["failed"]
    blocks = [tb("실패한 테스트", weight="Bolder", spacing="Medium")]
    for name, reason in failed[:MAX_FAILURES]:
        reason = report_summary.first_line(literal(reason))[:MAX_REASON]
        detail = [rich([run(literal(name), weight="Bolder")])]
        if reason:
            detail.append(rich([run(reason, fontType="Monospace", size="Small", isSubtle=True)], spacing="None"))
        blocks.append({"type": "ColumnSet", "spacing": "Small", "columns": [
            {"type": "Column", "width": "auto", "items": [tb("✕", color="Attention", weight="Bolder")]},
            {"type": "Column", "width": "stretch", "items": detail}]})
    if len(failed) > MAX_FAILURES:
        blocks.append(tb(f"외 {len(failed) - MAX_FAILURES}건", isSubtle=True, spacing="Small"))
    return blocks


def button(title, url):
    return {"type": "Action.OpenUrl", "title": title, "url": url}


def envelope(style, title, info, body, actions):
    head = [tb(title, size="Medium", weight="Bolder")]
    if info:
        head.append(tb(info, isSubtle=True, size="Small", spacing="None"))
    return {"type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "version": "1.4", "msteams": {"width": "Full"},
            "body": [{"type": "Container", "style": style, "bleed": True, "items": head}, *body],
            "actions": actions}


def build_card(state: str, result: dict | None, meta: dict) -> dict:
    """상태별 결과 카드(설계 7.3). meta: name·trigger·version·env·duration·run_url·artifact_url."""
    style = BAND[state]
    head = f"{ICON[style]} {meta['name']} 회귀 테스트"
    duration = format_duration(meta.get("duration"))
    run_url = meta["run_url"]
    rerun = [button("실행 기록 보기", run_url), button("재실행", run_url)]
    report = [button("리포트 받기", meta["artifact_url"])] if meta.get("artifact_url") else []

    if state == "pass":
        status = [f"{len(result['passed'])}/{len(result['passed']) + len(result['failed'])} 통과"]
        return envelope(style, title_text(head, status + [duration]), info_text(meta, result, True), [],
                        [button("실행 기록 보기", run_url)])
    info = info_text(meta, result, False)
    if state == "fail":
        status, body = [f"{len(result['failed'])}건 실패"], [summary_block(result)] + failure_blocks(result)
        actions = report + rerun
    elif state == "noresult":
        if result is None:
            status, body = ["결과 없음"], [tb(MSG_MISSING, spacing="Medium")]
        elif len(result["passed"]) + len(result["failed"]) == 0:
            status, body = ["결과 없음"], [tb(MSG_EMPTY, spacing="Medium")]
        else:
            status, body = ["중간에 멈춤"], [summary_block(result)]
        actions = report + rerun
    elif state == "cancelled":
        status, body, actions = ["중단됨"], [tb(MSG_CANCELLED, spacing="Medium")], rerun
    else:  # jobfail
        status, body, actions = ["테스트 통과", "뒤 단계 실패"], [tb(MSG_JOBFAIL, spacing="Medium")], rerun
    return envelope(style, title_text(head, status + [duration]), info, body, actions)


def fallback_card(meta: dict) -> dict:
    """결과 카드를 만들다 예외가 났을 때 보내는 대체 카드."""
    title = f"{nb(ICON['warning'] + ' ' + meta['name'] + ' 회귀 테스트')} — 결과 카드를 만들지 못했어요"
    return envelope("warning", title, "", [tb(MSG_FALLBACK, spacing="Medium")],
                    [button("실행 기록 보기", meta["run_url"])])


def webhook_body(card: dict) -> dict:
    """Teams 웹후크(Workflows 「Send webhook alerts to a chat」)에 보내는 본문."""
    return {"type": "message", "attachments": [
        {"contentType": "application/vnd.microsoft.card.adaptive", "contentUrl": None, "content": card}]}


# ── 같은 테스트 중복 요청 건너뛰기 (설계 14절) ─────────────────

MSG_BUSY = "이번 요청은 건너뛰었어요. 실행 중인 테스트가 끝나면 결과 카드가 와요."
API_DEFAULT = "https://api.github.com"


def find_blocker(runs: list[dict], my_id: int, my_attempt: int) -> dict | None:
    """앞선 Teams 실행(끝나지 않은 것) 가운데 ID가 가장 작은 것. 없으면 None.

    내 실행보다 ID가 작은 것만 본다(거의 동시에 두 번 눌러도 ID가 작은 쪽만 돈다).
    내가 다시 돌린 실행(run_attempt ≥ 2)이면 ID와 상관없이 끝나지 않은 다른 Teams 실행에 막힌다.
    """
    active = [r for r in runs
              if r.get("event") == "repository_dispatch" and r.get("status") != "completed"
              and r.get("id") != my_id and (my_attempt >= 2 or (r.get("id") or 0) < my_id)]
    return min(active, key=lambda r: r["id"]) if active else None


def busy_card(name: str, blocker_url: str) -> dict:
    """「이미 실행 중」 카드 — 새 요청을 건너뛰었다고 알린다."""
    title = title_text(f"⏳ {name} 회귀 테스트", ["이미 실행 중"])
    return envelope("default", title, "", [tb(MSG_BUSY, spacing="Small")],
                    [button("실행 중인 테스트 보기", blocker_url)])


def api_get(url, token):
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "teams-card"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def busy_main(argv: list[str]) -> int:
    """앞선 Teams 실행이 있으면 「이미 실행 중」 카드를 --out 에 쓴다. 항상 0.

    건너뛸지(skip)는 워크플로우가 정한다 — 이 카드를 웹후크로 보내 2xx 를 받았을 때만 건너뛴다.
    확인이 실패하면 카드를 쓰지 않으므로 테스트를 막지 않는다.
    """
    parser = argparse.ArgumentParser(prog="teams_card.py busy", description="같은 테스트의 앞선 Teams 실행 확인")
    parser.add_argument("--name", required=True)
    parser.add_argument("--repo", required=True, help="owner/repo (github.repository)")
    parser.add_argument("--run-id", required=True, help="github.run_id")
    parser.add_argument("--run-attempt", default="1", help="github.run_attempt")
    parser.add_argument("--out", required=True)
    parser.add_argument("--api", default=API_DEFAULT, help="github.api_url")
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        debug("busy 인자 오류 — 막지 않아요")
        return 0
    try:
        token = os.environ.get("GITHUB_TOKEN", "")
        api = args.api.rstrip("/")
        my_id = int(args.run_id)
        run = api_get(f"{api}/repos/{args.repo}/actions/runs/{my_id}", token)
        runs = api_get(f"{api}/repos/{args.repo}/actions/workflows/{run['workflow_id']}/runs"
                       f"?event=repository_dispatch&per_page=100", token).get("workflow_runs", [])
        blocker = find_blocker(runs, my_id, to_int(args.run_attempt, 1))
        print(f"[teams-card] busy 앞선실행={blocker['id'] if blocker else '없음'} 카드={'예' if blocker else '아니오'}",
              file=sys.stderr)
        if blocker:
            url = blocker.get("html_url") or f"https://github.com/{args.repo}/actions/runs/{blocker['id']}"
            with open(args.out, "w", encoding="utf-8") as fp:
                json.dump(webhook_body(busy_card(args.name, url)), fp, ensure_ascii=False)
    except Exception as exc:  # 확인이 실패하면 테스트를 막지 않는다(카드 파일 없음)
        debug(f"busy 확인 실패 — 막지 않아요: {exc!r}")
    return 0


# ── 명령줄 ───────────────────────────────────────────────


def parse_args(argv):
    parser = argparse.ArgumentParser(description="회귀 테스트 결과를 Teams 카드(웹후크 본문)로 만든다")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--pytest-html")
    source.add_argument("--allure")
    source.add_argument("--cypress")
    source.add_argument("--junit")
    parser.add_argument("--cypress-specs", default="")
    parser.add_argument("--step-outcome", default="")
    parser.add_argument("--name", required=True, help="버튼 이름(예: Appium iOS)")
    parser.add_argument("--event", default="", help="github.event_name")
    parser.add_argument("--run-attempt", default="1", help="github.run_attempt")
    parser.add_argument("--job-status", default="success", help="job.status")
    parser.add_argument("--started-at", default="", help="시작 시각(초) — 비면 걸린 시간 생략")
    parser.add_argument("--version-text", default="")
    parser.add_argument("--env-text", default="")
    parser.add_argument("--run-url", required=True)
    parser.add_argument("--artifact-url", default="")
    parser.add_argument("--out", required=True, help="웹후크 본문을 쓸 파일(보낼 때만 쓴다)")
    return parser.parse_args(argv)


def to_int(text, default=None):
    text = str(text or "").strip()
    return int(text) if text.isdigit() else default


def main(argv: list[str] | None = None) -> int:
    """카드를 보낼 때만 --out 에 웹후크 본문을 쓴다. 무슨 일이 있어도 0을 돌려준다(잡 결과를 바꾸지 않게).

    첫 인자가 busy 면 중복 요청 확인(busy_main)으로 보낸다.
    """
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["busy"]:
        return busy_main(argv[1:])
    try:
        args = parse_args(argv)
    except SystemExit:
        debug("인자 오류 — 카드를 만들지 않아요")
        return 0
    try:
        started = to_int(args.started_at)
        meta = {"name": args.name, "trigger": "", "version": args.version_text, "env": args.env_text,
                "duration": int(time.time()) - started if started is not None else None,
                "run_url": args.run_url, "artifact_url": args.artifact_url}
        attempt = to_int(args.run_attempt, 1)
        meta["trigger"] = trigger_label(args.event, attempt)
        try:
            kind, path = next((k, v) for k, v in (("pytest-html", args.pytest_html), ("allure", args.allure),
                                                  ("cypress", args.cypress), ("junit", args.junit)) if v)
            result = load_result(kind, path, args.cypress_specs or None, args.step_outcome)
            state = card_state(result, args.job_status)
            send = should_send(args.event, attempt, state)
            print(f"[teams-card] 상태={state} 이벤트={args.event} 시도={attempt} 보냄={'예' if send else '아니오'}",
                  file=sys.stderr)
            if not send:
                return 0
            card = build_card(state, result, meta)
        except Exception as exc:
            debug(f"카드 만들기 실패: {exc!r}")
            if args.event not in ("repository_dispatch", "schedule"):
                return 0
            card = fallback_card(meta)
        with open(args.out, "w", encoding="utf-8") as fp:
            json.dump(webhook_body(card), fp, ensure_ascii=False)
        debug(f"웹후크 본문 기록: {args.out}")
    except Exception as exc:  # 카드 문제로 잡이 실패하지 않게 한다
        debug(f"예상하지 못한 오류: {exc!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
