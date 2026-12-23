"""회귀 테스트 결과를 Teams 카드로 보내는 스크립트.

- 4개 저장소(playwright·cypress·appium·maestro)의 .github/scripts/teams_card.py 는 같은 원본의 복사본이다.
  한 곳만 고치지 말고 원본을 고쳐 네 곳에 다시 복사한다.
- 표준 라이브러리만 쓴다(러너에 pip 설치가 필요 없게). Python 3.9 문법까지만 쓴다(macOS 러너 기본 버전).
- 결과 파일 읽기는 같은 폴더의 report_summary.py(Job Summary 스크립트)를 그대로 쓴다.
"""
from __future__ import annotations

import argparse
import glob
import io
import json
import os
import re
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET

# python -I 로 돌려도 같은 폴더의 report_summary.py 를 찾게 한다
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import report_summary  # noqa: E402

# 단계 결과는 실패인데 결과에는 실패가 없을 때 붙이는 메모(report_summary.main 과 같은 글자)
STEP_FAIL_NOTE = ("⚠️ 테스트 단계는 실패로 끝났는데 결과에는 실패가 없어요 — "
                  "실행이 중간에 중단됐을 수 있어요. 단계 로그를 확인하세요.")


def debug(msg):
    # 디버깅용 로그 — 카드 본문(stdout)과 섞이지 않게 stderr 로 보낸다
    print(f"[teams-card] {msg}", file=sys.stderr)


def log_safe(value):
    # 재실행 버튼에서 온 값(실행 번호 · mode)을 로그에 찍을 때 쓴다.
    # 러너는 줄 중간의 ##[명령] 도 읽으므로 영문 · 숫자 · _ · - 만 남기고 40자에서 자른다
    return re.sub(r"[^0-9A-Za-z_-]", "?", value)[:40]


def exc_text(exc):
    # 바깥에서 온 내용(파일 · API 응답)을 다루다 난 예외를 로그에 찍을 때 쓴다.
    # UnicodeDecodeError 처럼 다루던 내용이 통째로 든 예외가 있어, 이 스크립트가 쓴 문장(ValueError)과
    # 파일 · 통신 오류(OSError)만 그대로 찍고 나머지는 종류만 찍는다
    return repr(exc) if type(exc) is ValueError or isinstance(exc, OSError) else type(exc).__name__


# ── 판정 ─────────────────────────────────────────────────


def load_result(kind: str, path: str, cypress_specs: str | None = None, step_outcome: str = "",
                listed_specs: int | None = None) -> dict | None:
    """결과 파일을 읽는다. 파일이 없거나 읽다가 예외가 나면 None (예외를 밖으로 내지 않는다).

    파일 확인·파서 선택·중간 중단 메모는 report_summary.main() 과 같게 한다.
    「실패만」으로 돈 Cypress 는 전체 spec 폴더(cypress_specs) 대신 목록의 spec 수(listed_specs)와 비교한다.
    """
    try:
        result = None
        if kind == "pytest-html" and os.path.isfile(path):
            result = report_summary.parse_pytest_html(path)
        elif kind == "allure" and glob.glob(os.path.join(path, "*-result.json")):
            result = report_summary.parse_allure(path)
        elif kind == "cypress" and os.path.isdir(path):
            result = report_summary.parse_cypress(path, cypress_specs)
            ran = ran_count(kind, path, result)
            if result is not None and ran < (listed_specs or 0):
                result["notes"].append(f"⚠️ spec {listed_specs}개 중 {ran}개만 결과가 있어요 — "
                                       "실행이 중간에 멈췄을 수 있어요.")
        elif kind == "junit" and os.path.isfile(path):
            result = report_summary.parse_junit(path)
        if result is not None and step_outcome == "failure" and not result["failed"]:
            result["notes"].append(STEP_FAIL_NOTE)
    except Exception as exc:  # 결과를 못 읽어도 카드는 「결과 없음」으로 보낸다
        debug(f"결과 읽기 실패({kind}, {path}): {exc_text(exc)}")
        return None
    debug("결과 없음" if result is None else
          f"통과 {len(result['passed'])} / 실패 {len(result['failed'])} / "
          f"건너뜀 {len(result['skipped'])} / 재시도 {len(result['retried'])} / 메모 {len(result['notes'])}")
    return result


def total_count(result):
    return sum(len(result[k]) for k in ("passed", "failed", "skipped"))


def ran_count(kind, path, result):
    """돈 건수(건너뜀 포함). Cypress 는 결과가 남은 spec 수."""
    if result is None:
        return 0
    return len(glob.glob(os.path.join(path, "*.json"))) if kind == "cypress" else total_count(result)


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


RERUN_TITLES = {"failed": "재실행 - 실패만", "all": "재실행 - 전체"}   # 재실행 버튼 이름


def rerun_label(mode: str, count: int | None, target: str) -> str:
    """재실행 종류. 「실패만」은 목록 건수를 알면 붙인다(Cypress 는 spec 수)."""
    if mode != "failed" or count is None:
        return RERUN_TITLES[mode]
    unit = f"spec {count}개" if target == "cypress" else f"{count}건"
    return f"{RERUN_TITLES[mode]} ({unit})"


def trigger_label(event_name: str, run_attempt: int, mode: str = "", count: int | None = None,
                  target: str = "") -> str:
    """정보 줄 첫 칸(실행 방법). mode 는 재실행 버튼이 보낸 값이고, failed · all 이 아니면 없는 것으로 본다."""
    if mode == "failed":  # GitHub 에서 다시 돌려도(시도 2 이상) 여전히 일부만 돈다
        return rerun_label(mode, count, target)
    if run_attempt >= 2:
        return "재실행"
    if mode == "all":
        return rerun_label(mode, count, target)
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
BAND = {"pass": "good", "fail": "attention", "noresult": "attention", "cancelled": "warning", "jobfail": "warning",
        "notstarted": "warning"}
ICON = {"good": "✅", "attention": "❌", "warning": "⚠️"}
MSG_MISSING = "⚠️ 결과 파일이 없어요 — 테스트가 시작되기 전에 멈췄을 수 있어요."
MSG_EMPTY = "⚠️ 실행된 테스트가 없어요."
MSG_CANCELLED = "시간 제한을 넘었거나 실행이 취소됐어요."
MSG_JOBFAIL = "테스트는 모두 통과했지만 리포트 만들기 같은 뒤 단계가 실패했어요."
MSG_NOT_STARTED = "GitHub 서버를 배정받지 못했거나 시작 전에 취소돼서, 테스트가 돌지 않았어요."
MSG_FALLBACK = "실행 기록에서 결과를 확인하세요."
MSG_OVERRUN = "⚠️ 실패 목록보다 많은 테스트가 돌았어요"
HINT = "🔒 권한이 있는 사람만 · 3일 안에 한 번만 · 3일이 지나면 눌러도 실행되지 않아요"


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


def title_text(head, cells, tag=""):
    # tag 는 제목 뒤 괄호 — 좁은 화면에서 그 앞에서 줄이 바뀌게 보통 빈칸으로 잇는다
    return nb(head) + (f" ({nb(tag)})" if tag else "") + " — " + " · ".join(nb(c) for c in cells if c)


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
    items = [[run(nb(f"전체 {total_count(result)}"), weight="Bolder")]]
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


def rerun_button(mode: str, target: str, run_id: str) -> dict:
    """재실행 버튼. 누르면 data 가 Teams 흐름으로 간다."""
    return {"type": "Action.Submit", "title": RERUN_TITLES[mode],
            "data": {"action": "regression-rerun", "target": target, "mode": mode, "run_id": run_id}}


def hint_line():
    # 재실행 버튼이 있는 카드의 마지막 줄 — 버튼을 누르면 흐름이 이 줄(id)과 actions 만 바꾼다
    return tb(HINT, id="rerun-line", size="Small", isSubtle=True, spacing="Medium", separator=True)


def overran(meta):
    """「실패만」인데 목록보다 많이 돌았는지. 목록을 못 읽었으면(None) 하나라도 돌았을 때 그렇다고 본다."""
    return meta.get("mode") == "failed" and (meta.get("ran") or 0) > (meta.get("list_count") or 0)


def can_rerun_failed(state: str, result: dict | None, meta: dict) -> bool:
    """「재실행 - 실패만」을 보일지. 조건이 하나라도 안 맞으면 숨긴다."""
    if state != "fail" or result is None or result["notes"]:
        return False
    if not meta.get("list_ready") or meta.get("target") not in ITEM_FORMATS:
        return False
    if (meta.get("ran") or 0) < (meta.get("expected") or 0) or overran(meta):
        return False  # 결과에서 빠진 테스트가 있거나, 목록보다 많이 돌았다
    # 전체 실행에서 모두 실패했으면 「전체」와 같다. 「실패만」 실행에서는 모두 실패해도 「전체」와 다르다
    return meta.get("mode") == "failed" or bool(result["passed"])


def envelope(style, title, info, body, actions):
    head = [tb(title, size="Medium", weight="Bolder")]
    if info:
        head.append(tb(info, isSubtle=True, size="Small", spacing="None"))
    return {"type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "version": "1.4", "msteams": {"width": "Full"},
            "body": [{"type": "Container", "style": style, "bleed": True, "items": head}, *body],
            "actions": actions}


def build_card(state: str, result: dict | None, meta: dict) -> dict:
    """상태별 결과 카드(설계 7.3).

    meta: name·trigger·version·env·duration·run_url·artifact_url
    재실행 버튼용(없어도 된다): target·run_id·mode·list_count(요청받은 목록 건수)·list_ready(이번 실패 목록을 올렸는지)·
    ran(돈 건수)·expected(돌아야 할 건수). target 이나 run_id 가 비면 재실행 버튼 없이 보는 버튼만 넣는다.
    """
    style = BAND[state]
    head = f"{ICON[style]} {meta['name']} 회귀 테스트"
    duration = format_duration(meta.get("duration"))
    view = [button("실행 기록 보기", meta["run_url"])]
    report = [button("리포트 받기", meta["artifact_url"])] if meta.get("artifact_url") else []
    warning = []
    if overran(meta):  # 「실패만」이라고 적으면 전체가 돈 것을 모르게 된다
        meta = {**meta, "trigger": "재실행"}
        warning = [tb(MSG_OVERRUN, spacing="Medium")]
    # 재실행 버튼으로 돈 결과는 제목에도 적는다 — 정보 줄은 작아서, 일부만 돈 통과를 전체 통과로 오해하기 쉽다
    kind = next((t for t in RERUN_TITLES.values() if meta["trigger"].startswith(t)), "")

    if state == "pass":
        status = [f"{len(result['passed'])}/{len(result['passed']) + len(result['failed'])} 통과"]
        return envelope(style, title_text(head, status + [duration], kind), info_text(meta, result, True), warning, view)
    if state == "fail":
        status, body = [f"{len(result['failed'])}건 실패"], [summary_block(result)] + failure_blocks(result)
        view = report + view
    elif state == "noresult":
        if result is None:
            status, body = ["결과 없음"], [tb(MSG_MISSING, spacing="Medium")]
        elif len(result["passed"]) + len(result["failed"]) == 0:
            status, body = ["결과 없음"], [tb(MSG_EMPTY, spacing="Medium")]
        else:
            status, body = ["중간에 멈춤"], [summary_block(result)]
        view = report + view
    elif state == "cancelled":
        status, body = ["중단됨"], [tb(MSG_CANCELLED, spacing="Medium")]
    elif state == "notstarted":  # card_state() 가 아니라 뒤 잡(not-started 명령)이 정한다
        status, body = ["시작하지 못함"], [tb(MSG_NOT_STARTED, spacing="Medium")]
    else:  # jobfail
        status, body = ["테스트 통과", "뒤 단계 실패"], [tb(MSG_JOBFAIL, spacing="Medium")]

    body, actions = warning + body, view
    if meta.get("target") and meta.get("run_id"):  # 보는 버튼은 본문 안으로, 재실행 버튼은 카드 맨 아래로
        body += [{"type": "ActionSet", "spacing": "Medium", "actions": view}, hint_line()]
        modes = ["failed", "all"] if can_rerun_failed(state, result, meta) else ["all"]
        actions = [rerun_button(mode, meta["target"], meta["run_id"]) for mode in modes]
    return envelope(style, title_text(head, status + [duration], kind), info_text(meta, result, False), body, actions)


def fallback_card(meta: dict) -> dict:
    """결과 카드를 만들다 예외가 났을 때 보내는 대체 카드."""
    title = f"{nb(ICON['warning'] + ' ' + meta['name'] + ' 회귀 테스트')} — 결과 카드를 만들지 못했어요"
    return envelope("warning", title, "", [tb(MSG_FALLBACK, spacing="Medium")],
                    [button("실행 기록 보기", meta["run_url"])])


def webhook_body(card: dict) -> dict:
    """Teams 웹후크(Workflows 「Send webhook alerts to a chat」)에 보내는 본문."""
    return {"type": "message", "attachments": [
        {"contentType": "application/vnd.microsoft.card.adaptive", "contentUrl": None, "content": card}]}


# ── 앞 잡 판단: 이미 실행 중 · 실패 목록 없음 · 재실행 시작 ──────────

MSG_BUSY = "이번 요청은 건너뛰었어요. 실행 중인 테스트가 끝나면 결과 카드가 와요."
MSG_RERUN = "끝나면 결과 카드가 와요."
MSG_NO_LIST = "실패한 테스트 목록을 찾지 못해 실행하지 않았어요. 전체로 다시 돌려 주세요."
API_DEFAULT = "https://api.github.com"
TEST_JOB = "regression-test"   # 테스트 잡 ID — 워크플로우 6개가 같다


def find_blocker(runs: list[dict], my_id: int, my_attempt: int, ignore_id: int | None = None) -> dict | None:
    """앞선 Teams 실행(끝나지 않은 것) 가운데 ID가 가장 작은 것. 없으면 None.

    내 실행보다 ID가 작은 것만 본다(거의 동시에 두 번 눌러도 ID가 작은 쪽만 돈다).
    내가 다시 돌린 실행(run_attempt ≥ 2)이면 ID와 상관없이 끝나지 않은 다른 Teams 실행에 막힌다.
    ignore_id 는 재실행 버튼이 있던 카드의 실행 — 카드를 보낸 직후에는 아직 끝나지 않은 상태라 뺀다.
    """
    active = [r for r in runs
              if r.get("event") == "repository_dispatch" and r.get("status") != "completed"
              and r.get("id") not in (my_id, ignore_id) and (my_attempt >= 2 or (r.get("id") or 0) < my_id)]
    return min(active, key=lambda r: r["id"]) if active else None


def busy_card(name: str, blocker_url: str) -> dict:
    """「이미 실행 중」 카드 — 새 요청을 건너뛰었다고 알린다."""
    title = title_text(f"⏳ {name} 회귀 테스트", ["이미 실행 중"])
    return envelope("default", title, "", [tb(MSG_BUSY, spacing="Small")],
                    [button("실행 중인 테스트 보기", blocker_url)])


def rerun_card(name: str, label: str, run_url: str) -> dict:
    """「재실행 시작」 카드 — 재실행 버튼으로 새 실행이 시작됐다고 알린다. label 은 rerun_label() 의 글자.

    끝난 뒤에도 채팅에 그대로 남으므로(고치거나 지울 수 없다) 「~ 중」이라고 적지 않는다.
    """
    title = title_text(f"🔁 {name} 회귀 테스트", ["재실행 시작"])
    return envelope("default", title, nb(label), [tb(MSG_RERUN, spacing="Small")],
                    [button("실행 기록 보기", run_url)])


def no_list_card(name: str, target: str, run_id: str) -> dict:
    """「실패 목록 없음」 카드 — 「실패만」을 돌릴 수 없어 「전체」 버튼을 준다. run_id 는 이 카드를 보내는 실행."""
    title = title_text(f"⚠️ {name} 회귀 테스트", ["실패 목록 없음"])
    body, actions = [tb(MSG_NO_LIST, spacing="Small")], []
    if target and run_id:
        body, actions = [*body, hint_line()], [rerun_button("all", target, run_id)]
    else:  # 값이 빈 버튼은 눌러도 실행되지 않는다
        debug(f"재실행 버튼을 빼요 — 테스트나 실행 번호가 비었어요: target={target!r} run_id={run_id!r}")
    return envelope("default", title, nb(rerun_label("failed", None, target)), body, actions)


def api_get(url, token):
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "teams-card"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def run_test_job(args, run) -> dict:
    """실행의 테스트 잡 정보. 목록에 없으면 빈 사전. run 은 실행 번호(뒤에 /attempts/<시도> 를 붙일 수 있다)."""
    jobs = api_get(f"{args.api.rstrip('/')}/repos/{args.repo}/actions/runs/{run}/jobs",
                   os.environ.get("GITHUB_TOKEN", "")).get("jobs", [])
    return next((job for job in jobs if job.get("name") == TEST_JOB), {})


def test_ended(args, run_id) -> bool:
    """그 실행의 테스트가 이미 끝났는지. 결과 카드가 간 뒤에도 뒤 잡이 끝날 때까지 실행은 잠깐 더 돈다."""
    try:
        return run_test_job(args, run_id).get("status") == "completed"
    except Exception as exc:  # 모르면 아직 도는 것으로 본다
        debug(f"앞선 실행의 잡 확인 실패: {exc_text(exc)}")
        return False


def earlier_run(args, ignore_id):
    """앞선 Teams 실행(테스트가 아직 안 끝난 것). 확인이 실패하면 None — 테스트를 막지 않는다."""
    try:
        token = os.environ.get("GITHUB_TOKEN", "")
        api = args.api.rstrip("/")
        my_id = int(args.run_id)
        run = api_get(f"{api}/repos/{args.repo}/actions/runs/{my_id}", token)
        runs = api_get(f"{api}/repos/{args.repo}/actions/workflows/{run['workflow_id']}/runs"
                       f"?event=repository_dispatch&per_page=100", token).get("workflow_runs", [])
        while True:
            blocker = find_blocker(runs, my_id, to_int(args.run_attempt, 1), ignore_id)
            if blocker is None or not test_ended(args, blocker["id"]):
                return blocker
            runs = [r for r in runs if r is not blocker]
    except Exception as exc:
        debug(f"busy 확인 실패 — 막지 않아요: {exc_text(exc)}")
        return None


def busy_decision(args) -> tuple[str, dict | None]:
    """(판단, 카드). 앞선 실행 → 실패 목록 → 재실행 시작 순서로 보고 처음 맞는 것을 돌려준다."""
    mode = args.mode if args.mode in RERUN_TITLES else ""   # 모르는 값은 재실행이 아닌 것으로 본다
    runs_url = f"https://github.com/{args.repo}/actions/runs"
    source_id = int(args.source_run) if mode and re.fullmatch(r"[0-9]+", args.source_run) else None
    blocker = earlier_run(args, source_id)
    debug(f"busy 앞선실행={blocker['id'] if blocker else '없음'} mode={mode or '없음'}")
    if blocker:
        return "busy", busy_card(args.name, blocker.get("html_url") or f"{runs_url}/{blocker['id']}")
    if not mode:
        return "", None
    count = None
    if mode == "failed":
        try:
            count = len(requested_items(args.api, os.environ.get("GITHUB_TOKEN", ""), args.repo, args.run_id,
                                        args.source_run, args.list, args.target))
        except Exception as exc:  # 목록을 믿을 수 없으면 돌리지 않고 「전체」 버튼을 준다
            debug(f"실패 목록을 쓸 수 없어요: {exc_text(exc)}")
            return "nolist", no_list_card(args.name, args.target, args.run_id)
    return "rerun", rerun_card(args.name, rerun_label(mode, count, args.target), f"{runs_url}/{args.run_id}")


def busy_main(argv: list[str]) -> int:
    """앞 잡의 판단을 stdout 에 한 낱말로 쓴다: busy · nolist · rerun · 빈 줄(그냥 진행). 항상 0.

    앞의 셋이면 보낼 카드를 --out 에 먼저 쓴다. 카드를 못 쓰면 빈 줄이다.
    건너뛸지(skip)는 워크플로우가 정한다 — busy · nolist 카드를 웹후크로 보내 2xx 를 받았을 때만 건너뛴다.
    """
    parser = argparse.ArgumentParser(prog="teams_card.py busy", description="새 실행을 그대로 진행할지 판단")
    parser.add_argument("--name", required=True)
    parser.add_argument("--repo", required=True, help="owner/repo (github.repository)")
    parser.add_argument("--run-id", required=True, help="github.run_id")
    parser.add_argument("--run-attempt", default="1", help="github.run_attempt")
    parser.add_argument("--out", required=True)
    parser.add_argument("--api", default=API_DEFAULT, help="github.api_url")
    parser.add_argument("--target", default="", help="테스트(예: appium-ios)")
    # GitHub 식의 == 와 테스트 단계의 셸은 대소문자를 가리지 않는다 — 여기서도 소문자로 맞춘다(결과 카드도 같다)
    parser.add_argument("--mode", default="", type=str.lower, help="재실행 버튼이 보낸 값(failed · all)")
    parser.add_argument("--source-run", default="", help="재실행 버튼이 있던 카드의 실행 번호(버튼이 보낸 run_id)")
    parser.add_argument("--list", default="", help="mode=failed 일 때 받은 failed-tests.json")
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        debug("busy 인자 오류 — 막지 않아요")
        return 0
    decision = ""
    try:
        word, card = busy_decision(args)
        if card:
            write_card(args.out, card)
        decision = word
    except Exception as exc:
        debug(f"busy 판단 실패 — 막지 않아요: {exc!r}")
    debug(f"busy 판단={decision or '진행'}")
    print(decision)
    return 0


# ── 뒤 잡 판단: 테스트 잡이 시작하지 못함 ─────────────────────

API_WAITS = (0, 10, 20)   # 잡 정보를 못 읽었거나 아직 안 끝난 것으로 나오면 이만큼(초) 기다렸다 다시 읽는다


def not_started(job: dict) -> bool:
    """끝난 잡이 단계를 하나도 돌지 못했는지. 건너뛴 잡은 아니다.

    단계가 0개여도 서버(러너)를 받았으면 돌았던 것이다 — 25분 돈 잡의 단계 기록이 0개로 남은 적이 있다(2026-11-13).
    """
    return job.get("conclusion") != "skipped" and not job.get("steps") and not job.get("runner_id")


def ended_test_job(args) -> dict:
    """이번 시도의 끝난 테스트 잡. 서버가 모자랄 때는 GitHub 장애가 겹치기 쉬워 몇 번 다시 읽는다."""
    for wait in API_WAITS:
        time.sleep(wait)
        try:
            job = run_test_job(args, f"{args.run_id}/attempts/{args.run_attempt}")
        except Exception as exc:
            debug(f"테스트 잡 읽기 실패: {exc_text(exc)}")
            continue
        debug(f"테스트 잡: 상태={job.get('status')} 결론={job.get('conclusion')} 단계={len(job.get('steps') or [])} "
              f"서버 배정={'예' if job.get('runner_id') else '아니오'}")
        if job.get("status") == "completed":
            return job
    raise ValueError("테스트가 시작됐는지 확인하지 못했어요")


def not_started_main(argv: list[str]) -> int:
    """테스트 잡이 시작하지 못했으면 카드를 --out 에 쓴다. 항상 0.

    결과 카드는 테스트 잡의 마지막 단계가 보내므로, 그 잡이 시작조차 못 하면 아무 카드도 가지 않는다.
    """
    parser = argparse.ArgumentParser(prog="teams_card.py not-started", description="테스트가 시작하지 못했다고 알리기")
    parser.add_argument("--name", required=True, help="버튼 이름(예: Appium iOS)")
    parser.add_argument("--target", required=True, help="테스트(예: appium-ios)")
    parser.add_argument("--repo", required=True, help="owner/repo (github.repository)")
    parser.add_argument("--run-id", required=True, help="github.run_id")
    parser.add_argument("--run-attempt", default="1", help="github.run_attempt")
    parser.add_argument("--api", default=API_DEFAULT, help="github.api_url")
    parser.add_argument("--event", required=True, help="github.event_name")
    parser.add_argument("--mode", default="", type=str.lower, help="재실행 버튼이 보낸 값(failed · all)")
    parser.add_argument("--out", required=True)
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        debug("not-started 인자 오류 — 카드를 만들지 않아요")
        return 0
    try:
        stuck = not_started(ended_test_job(args))
        attempt = to_int(args.run_attempt, 1)
        send = stuck and should_send(args.event, attempt, "notstarted")
        debug(f"테스트 시작={'못 함' if stuck else '함'} 이벤트={args.event} 보냄={'예' if send else '아니오'}")
        if send:
            write_card(args.out, build_card("notstarted", None, {
                "name": args.name, "trigger": trigger_label(args.event, attempt, args.mode),
                "run_url": f"https://github.com/{args.repo}/actions/runs/{args.run_id}",
                "target": args.target, "run_id": args.run_id}))
    except Exception as exc:  # 카드 문제로 실행 결과가 바뀌지 않게 한다
        debug(f"카드를 만들지 않아요: {exc_text(exc)}")
    return 0


# ── 실패 목록 만들기 · 확인하기 (「재실행 - 실패만」) ─────────────

# 테스트별 항목 형식(전체 일치). 여기에 없는 테스트는 실패 목록을 쓰지 않는다
ITEM_FORMATS = {
    "playwright": r"tests/[\w./-]+\.py::\S.*",
    "appium-android": r"tests/android/[\w./-]+\.py::\S.*",
    "appium-ios": r"tests/ios/[\w./-]+\.py::\S.*",
    "cypress": r"cypress/e2e/saucedemo/[\w./-]+\.cy\.js",
    "maestro-android": r"\.maestro/[\w./-]+\.yaml",
}
RERUN_EVENTS = ("schedule", "repository_dispatch")   # 실패 목록을 남기는 실행


def valid_items(target: str, items: object) -> bool:
    """항목이 1개 이상이고 모두 테스트별 형식에 맞는지. 하나라도 틀리면 전체를 거부한다."""
    pattern = ITEM_FORMATS.get(target)
    if pattern is None or not isinstance(items, list) or not items:
        return False
    # splitlines 비교: 줄 나눔 글자(U+2028 등)가 중간이든 끝이든 있으면 거부한다.
    # pytest @파일은 줄마다 인자로 읽고, 빈 줄이 하나라도 생기면 폴더 전체를 돌린다
    return all(isinstance(item, str) and re.fullmatch(pattern, item) is not None
               and ".." not in item and item.splitlines() == [item] for item in items)


def failed_specs(folder):
    """Cypress: spec 자체가 못 돌았거나(error) 실패한 테스트가 있는 spec."""
    files = glob.glob(os.path.join(folder, "*.json"))
    if not files:   # 폴더가 없어도 glob 은 조용히 빈 목록을 준다 — 실패 0건과 구분한다
        raise FileNotFoundError(f"Cypress 결과 파일이 없어요: {folder}")
    specs = []
    for file in files:
        with open(file, encoding="utf-8") as fp:
            data = json.load(fp)
        states = [test.get("state") for test in data.get("tests") or []]
        if data.get("error") or any(state not in ("passed", "pending", "skipped") for state in states):
            specs.append(data.get("spec") or "")
    return specs


def failed_flows(path):
    """Maestro: 실패한 플로우 파일. 실패 기준이 결과 카드와 갈리지 않게 testcase 마다 parse_junit 에 묻는다."""
    return [case.get("file") or "" for case in ET.parse(path).getroot().iter("testcase")
            if report_summary.parse_junit(io.BytesIO(ET.tostring(case)))["failed"]]


def collect_failed(target: str, path: str) -> list[str]:
    """테스트 결과에서 실패한 것의 이름을 모은다(정렬 · 중복 제거). 형식은 확인하지 않는다."""
    if target not in ITEM_FORMATS:
        raise ValueError(f"실패 목록을 만들지 않는 테스트: {target!r}")
    if target == "cypress":
        found = failed_specs(path)
    elif target == "maestro-android":
        found = failed_flows(path)
    else:  # pytest 의 .pytest_cache/v/cache/lastfailed — 이름이 키다
        with open(path, encoding="utf-8") as fp:
            found = json.load(fp).keys()
    return sorted(set(found))


def read_failed_list(path: str, target: str) -> list[str]:
    """failed-tests.json 의 항목. 못 읽거나 target · 형식이 맞지 않으면 ValueError."""
    try:
        with open(path, encoding="utf-8") as fp:
            data = json.load(fp)
    except (OSError, ValueError) as exc:
        raise ValueError(f"실패 목록을 읽지 못했어요: {exc_text(exc)}") from exc
    if not isinstance(data, dict) or data.get("target") != target:
        raise ValueError(f"{target} 의 실패 목록이 아니에요")
    if not valid_items(target, data.get("items")):
        raise ValueError("실패 목록이 비었거나 형식에 맞지 않는 항목이 있어요")
    return data["items"]


def source_run_ok(source: dict, mine: dict) -> bool:
    """목록을 남긴 실행이 믿을 수 있는 실행인지 — 내 실행과 같은 워크플로우, main, 정기 또는 Teams 실행."""
    return (source.get("workflow_id") is not None and source["workflow_id"] == mine.get("workflow_id")
            and source.get("head_branch") == "main" and source.get("event") in RERUN_EVENTS)


def requested_items(api: str, token: str, repo: str, run_id: str, source_run: str, path: str,
                    target: str) -> list[str]:
    """source_run 이 남긴 실패 목록. 실행을 확인한 뒤에만 읽고, 문제가 있으면 예외를 낸다."""
    if not re.fullmatch(r"[0-9]+", source_run):   # 버튼에서 온 값 — 주소에 넣기 전에 확인한다
        raise ValueError(f"실행 번호가 아니에요: {log_safe(source_run)!r}")
    runs = f"{api.rstrip('/')}/repos/{repo}/actions/runs"
    if not source_run_ok(api_get(f"{runs}/{source_run}", token), api_get(f"{runs}/{run_id}", token)):
        raise ValueError(f"이 테스트의 main 정기 · Teams 실행이 아니에요: {log_safe(source_run)}")
    return read_failed_list(path, target)


def write_text(path, text):
    # 실패해도 빈 파일·깨진 파일이 남지 않게, 글자를 바꾼 뒤에 파일을 열고 쓰다가 실패하면 지운다
    data = text.encode("utf-8")
    try:
        with open(path, "wb") as fp:
            fp.write(data)
    except OSError:
        if os.path.isfile(path):
            os.remove(path)
        raise


def write_card(path, card):
    """카드를 웹후크 본문으로 쓴다. UTF-8 로 못 바꾸는 글자(반쪽만 남은 이모지)는 ? 로 바꿔 카드가 나가게 한다."""
    body = json.dumps(webhook_body(card), ensure_ascii=False)
    write_text(path, body.encode("utf-8", errors="replace").decode("utf-8"))


def failed_list_main(argv: list[str]) -> int:
    """실패한 테스트가 있으면 실패 목록(JSON)을 --out 에 쓴다. 항상 0 — 못 만들면 파일이 없을 뿐이다."""
    parser = argparse.ArgumentParser(prog="teams_card.py failed-list", description="실패한 테스트 목록 만들기")
    parser.add_argument("--target", required=True, help="테스트(예: appium-ios)")
    parser.add_argument("--path", required=True, help="lastfailed 파일 · Cypress 요약 폴더 · JUnit XML")
    parser.add_argument("--job-status", required=True, help="job.status")
    parser.add_argument("--out", required=True)
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        debug("failed-list 인자 오류 — 목록을 만들지 않아요")
        return 0
    try:
        if args.job_status == "cancelled":
            debug("중단된 실행 — 실패 목록을 만들지 않아요")
            return 0
        items = collect_failed(args.target, args.path)
        if not valid_items(args.target, items):
            debug(f"실패 목록을 만들지 않아요 — {'형식에 맞지 않는 이름이 있어요' if items else '실패 0건'}")
            return 0
        write_text(args.out, json.dumps({"target": args.target, "items": items}, ensure_ascii=False))
        debug(f"실패 목록 {len(items)}건 기록: {args.out}")
    except Exception as exc:  # 목록 문제로 잡이 실패하지 않게 한다
        debug(f"실패 목록 만들기 실패: {exc_text(exc)}")
    return 0


def check_list_main(argv: list[str]) -> int:
    """받은 실패 목록을 확인해 --out 에 한 줄에 하나씩 쓴다. 문제가 있으면 1.

    이 스크립트에서 1을 돌려주는 유일한 명령이다 — 목록을 못 믿으면 전체를 돌리지 않고 테스트 잡을 멈춘다.
    """
    parser = argparse.ArgumentParser(prog="teams_card.py check-list", description="재실행할 실패 목록 확인")
    parser.add_argument("--target", required=True, help="테스트(예: appium-ios)")
    parser.add_argument("--repo", required=True, help="owner/repo (github.repository)")
    parser.add_argument("--run-id", required=True, help="github.run_id")
    parser.add_argument("--source-run", required=True, help="목록을 남긴 실행 번호(버튼이 보낸 run_id)")
    parser.add_argument("--api", default=API_DEFAULT, help="github.api_url")
    parser.add_argument("--list", required=True, help="받은 failed-tests.json")
    parser.add_argument("--out", required=True, help="확인한 항목을 쓸 파일")
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        debug("check-list 인자 오류 — 멈춰요")
        return 1
    try:
        items = requested_items(args.api, os.environ.get("GITHUB_TOKEN", ""), args.repo, args.run_id,
                                args.source_run, args.list, args.target)
        write_text(args.out, "".join(f"{item}\n" for item in items))
        debug(f"실패 목록 확인 {len(items)}건: {args.out}")
    except Exception as exc:  # 무엇이 잘못됐든 전체를 돌리는 쪽으로 넘어가지 않게 1로 끝낸다
        debug(f"실패 목록 확인 실패 — 멈춰요: {exc_text(exc)}")
        return 1
    return 0


# ── 결과 카드의 재실행 정보 ─────────────────────────────────


def count_flows(root: str) -> int:
    """Maestro Android 전체 실행에서 돌아야 할 플로우 수. 태그에 ios 가 있는 것은 뺀다(--exclude-tags ios)."""
    count = 0
    for folder in ("smoke", "e2e", "regression"):  # config.yaml 의 실행 대상. subflows 는 재사용 조각이라 뺀다
        for file in glob.glob(os.path.join(root, folder, "*.yaml")):
            with open(file, encoding="utf-8", errors="replace") as fp:
                head = re.split(r"(?m)^---", fp.read(), maxsplit=1)[0]  # 첫 --- 앞이 설정(태그)이다
            count += not re.search(r"(?m)^\s*-\s+ios\s*$", head)
    return count


def count_items(path):
    """요청받은 실패 목록(한 줄에 하나)의 건수. 파일이 없거나 비었으면 None."""
    try:
        with open(path, encoding="utf-8") as fp:
            return sum(1 for line in fp if line.strip()) or None
    except (OSError, ValueError) as exc:
        debug(f"요청받은 실패 목록을 읽지 못했어요: {exc_text(exc)}")
        return None


def failed_list_ready(args, kind, path, result) -> bool:
    """이번 실패 목록을 올렸고, 그 건수가 카드의 실패 건수(Cypress 는 실패가 든 spec 수)와 같은지."""
    if result is None or not args.failed_list or args.failed_list_upload != "success":
        return False
    try:
        failed = len(set(failed_specs(path))) if kind == "cypress" else len(result["failed"])
        return len(read_failed_list(args.failed_list, args.target)) == failed
    except Exception as exc:  # 목록에 문제가 있어도 카드는 보낸다 — 「실패만」 버튼만 빠진다
        debug(f"실패 목록을 쓸 수 없어요: {exc_text(exc)}")
        return False


def rerun_meta(args, kind, path, result, list_count) -> dict:
    """「재실행 - 실패만」을 보일지 정하는 데 쓰는 meta."""
    expected, ready = None, failed_list_ready(args, kind, path, result)
    if args.mode == "failed":
        expected = list_count
    elif args.maestro_flows:
        try:
            expected = count_flows(args.maestro_flows)
            if not expected:
                raise ValueError(f"플로우가 0개예요: {args.maestro_flows}")
        except Exception as exc:  # 다 돌았는지 확인할 수 없다 — 카드는 보내고 「실패만」 버튼만 뺀다
            debug(f"플로우 수를 세지 못해 「재실행 - 실패만」을 넣지 않아요: {exc!r}")
            ready = False
    info = {"ran": ran_count(kind, path, result), "expected": expected, "list_ready": ready}
    debug(f"재실행 정보: mode={log_safe(args.mode) or '없음'} 요청 목록={list_count} 돈 것={info['ran']} "
          f"돌아야 할 것={expected} 실패 목록 준비={'예' if info['list_ready'] else '아니오'}")
    return info


# ── 명령줄 ───────────────────────────────────────────────

COMMANDS = {"busy": busy_main, "not-started": not_started_main, "failed-list": failed_list_main,
            "check-list": check_list_main}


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
    parser.add_argument("--target", default="", help="테스트(예: appium-ios) — 비면 재실행 버튼을 넣지 않는다")
    parser.add_argument("--run-id", default="", help="github.run_id — 비면 재실행 버튼을 넣지 않는다")
    parser.add_argument("--mode", default="", type=str.lower, help="재실행 버튼이 보낸 값(failed · all)")
    parser.add_argument("--rerun-list", default="", help="mode=failed 일 때 요청받은 목록(failed-items.txt)")
    parser.add_argument("--failed-list", default="", help="이번 실패 목록(failed-tests.json)")
    parser.add_argument("--failed-list-upload", default="", help="실패 목록 업로드 단계의 outcome")
    parser.add_argument("--maestro-flows", default="", help="Maestro Android 플로우 폴더(빠진 플로우 확인용)")
    parser.add_argument("--out", required=True, help="웹후크 본문을 쓸 파일(보낼 때만 쓴다)")
    return parser.parse_args(argv)


def to_int(text, default=None):
    text = str(text or "").strip()
    return int(text) if text.isdigit() else default


def main(argv: list[str] | None = None) -> int:
    """카드를 보낼 때만 --out 에 웹후크 본문을 쓴다. 무슨 일이 있어도 0을 돌려준다(잡 결과를 바꾸지 않게).

    첫 인자가 COMMANDS 에 있으면 그 하위 명령으로 보낸다(1을 돌려줄 수 있는 것은 check-list 하나).
    """
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv and argv[0] in COMMANDS:
        return COMMANDS[argv[0]](argv[1:])
    try:
        args = parse_args(argv)
    except SystemExit:
        debug("인자 오류 — 카드를 만들지 않아요")
        return 0
    try:
        started = to_int(args.started_at)
        attempt = to_int(args.run_attempt, 1)
        only_failed = args.mode == "failed"
        list_count = count_items(args.rerun_list) if only_failed else None
        meta = {"name": args.name, "version": args.version_text, "env": args.env_text,
                "trigger": trigger_label(args.event, attempt, args.mode, list_count, args.target),
                "duration": int(time.time()) - started if started is not None else None,
                "run_url": args.run_url, "artifact_url": args.artifact_url,
                "target": args.target, "run_id": args.run_id, "mode": args.mode, "list_count": list_count}
        try:
            kind, path = next((k, v) for k, v in (("pytest-html", args.pytest_html), ("allure", args.allure),
                                                  ("cypress", args.cypress), ("junit", args.junit)) if v)
            specs = None if only_failed else args.cypress_specs or None
            result = load_result(kind, path, specs, args.step_outcome, list_count)
            state = card_state(result, args.job_status)
            send = should_send(args.event, attempt, state)
            print(f"[teams-card] 상태={state} 이벤트={args.event} 시도={attempt} 보냄={'예' if send else '아니오'}",
                  file=sys.stderr)
            if not send:
                return 0
            card = build_card(state, result, {**meta, **rerun_meta(args, kind, path, result, list_count)})
        except Exception as exc:
            debug(f"카드 만들기 실패: {exc!r}")
            if args.event not in ("repository_dispatch", "schedule"):
                return 0
            card = fallback_card(meta)
        write_card(args.out, card)
        debug(f"웹후크 본문 기록: {args.out}")
    except Exception as exc:  # 카드 문제로 잡이 실패하지 않게 한다
        debug(f"예상하지 못한 오류: {exc!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
