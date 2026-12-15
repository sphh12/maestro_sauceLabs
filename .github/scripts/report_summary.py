#!/usr/bin/env python3
"""CI 결과를 GitHub Actions 실행 화면(Job Summary)에 표로 남긴다.

zip(아티팩트)을 내려받지 않아도 통과·실패·건너뜀·재시도 수와 실패 사유가 실행 화면에 바로 보이게 하려는 것이다.
특히 '재시도 후 통과'를 따로 세서, 초록불 뒤에 숨은 플레이키 테스트가 드러나게 한다.

같은 파일이 4개 저장소(playwright-saucedemo · cypress-saucedemo · appium_saucelabs · maestro_sauceLabs)에 있다.
고치면 네 곳을 함께 고친다. 표준 라이브러리만 쓴다(러너에 추가 설치 없음, Python 3.9+).

입력 형식(하나만 고른다)
  --pytest-html  pytest-html v4 리포트(report.html)   — 재시도는 결과 목록의 'Rerun' 으로 판단
  --allure       allure-results 폴더                 — 같은 historyId 결과가 여럿이면 재시도
  --cypress      cypress.config.js 가 spec 마다 남기는 결과 JSON 폴더 — attempts 가 2 이상이면 재시도
  --junit        JUnit XML(Maestro)                  — Maestro 는 재시도하지 않는다

요약을 못 만들어도 테스트 결과(잡 성공/실패)를 바꾸지 않도록 항상 종료 코드 0 으로 끝낸다.
"""
import argparse
import glob
import html
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

MAX_ITEMS = 30  # 목록이 너무 길어지지 않게 자른다
MAX_MESSAGE = 200


def debug(msg):
    # 디버깅용 로그 — 요약(stdout/파일)과 섞이지 않게 stderr 로 보낸다
    print(f"[summary] {msg}", file=sys.stderr)


def first_line(text):
    """실패 메시지에서 사람이 읽을 첫 줄만 남긴다."""
    for line in (text or "").splitlines():
        line = line.strip()
        if line:
            return line[:MAX_MESSAGE]
    return ""


def new_result():
    # passed/failed/skipped 는 최종 결과 기준, retried 는 '재시도 후 통과'만 센다
    return {"passed": [], "failed": [], "skipped": [], "retried": [], "notes": []}


def add(result, final, name, message="", retried=False):
    if final == "passed":
        result["passed"].append((name, ""))
        if retried:
            result["retried"].append((name, ""))
    elif final == "skipped":
        result["skipped"].append((name, message))
    else:
        result["failed"].append((name, message))


# ── 형식별 파서 ─────────────────────────────────────────────


def parse_pytest_html(path):
    """pytest-html v4 의 data-jsonblob 에서 테스트별 결과 목록을 읽는다.

    결과 목록 예: ['Rerun', 'Rerun', 'Passed'] → 마지막이 최종 결과, 'Rerun' 이 있으면 재시도.
    """
    text = Path(path).read_text(encoding="utf-8")
    match = re.search(r'data-jsonblob="([^"]*)"', text)
    if not match:
        raise ValueError("data-jsonblob 을 찾지 못했어요 (pytest-html v4 형식이 아님)")
    data = json.loads(html.unescape(match.group(1)))
    result = new_result()
    for test_id, runs in data.get("tests", {}).items():
        outcomes = [str(r.get("result", "")).lower() for r in runs]
        # 행 순서는 (단계, 결과)가 처음 나온 순서라, teardown 만 재시도되면 ['Passed', 'Rerun'] 처럼 Rerun 이 뒤에 온다.
        # 그래서 최종 결과는 'Rerun' 이 아닌 마지막 기록으로 보고, 재시도 여부는 목록 어디든 'Rerun' 이 있는지로 본다.
        settled = [o for o in outcomes if o != "rerun"]
        if not settled:
            continue
        final = {"passed": "passed", "xpassed": "passed", "skipped": "skipped", "xfailed": "skipped"}.get(settled[-1], "failed")
        # 로그는 HTML 이스케이프된 상태로 들어 있으므로 먼저 풀어 준다(안 풀면 &#x27; 가 그대로 보인다)
        last_run = [r for r in runs if str(r.get("result", "")).lower() != "rerun"][-1]
        log = html.unescape(str(last_run.get("log", "")))
        # 실패는 pytest 의 'E   ...' 줄이 핵심이고, 건너뜀은 "('파일', 줄, 'Skipped: 사유')" 안에 사유가 있다
        error_lines = [ln[1:].strip() for ln in log.splitlines() if ln.startswith("E ")]
        skip_reason = re.search(r"Skipped: (.*?)['\"]?\)?\s*$", log.strip())
        if error_lines:
            message = error_lines[0]
        elif final == "skipped" and skip_reason:
            message = skip_reason.group(1)
        else:
            message = first_line(log.strip().splitlines()[-1] if log.strip() else "")
        add(result, final, test_id, message[:MAX_MESSAGE], retried="rerun" in outcomes)
    return result


def parse_allure(folder):
    """allure-results 의 *-result.json 을 historyId 로 묶는다. 같은 테스트가 여럿이면 재시도."""
    groups = {}
    for file in glob.glob(os.path.join(folder, "*-result.json")):
        with open(file, encoding="utf-8") as fp:
            item = json.load(fp)
        key = item.get("historyId") or item.get("fullName") or item.get("name")
        groups.setdefault(key, []).append(item)
    result = new_result()
    for items in groups.values():
        items.sort(key=lambda it: it.get("stop") or 0)  # 가장 나중에 끝난 것이 최종 결과
        last = items[-1]
        status = last.get("status", "unknown")
        final = status if status in ("passed", "skipped") else "failed"  # failed·broken·unknown → 실패
        name = last.get("fullName") or last.get("name", "?")
        message = first_line((last.get("statusDetails") or {}).get("message", ""))
        if status == "broken":
            message = f"[broken] {message}"
        add(result, final, name, message, retried=len(items) > 1)
    return result


def parse_cypress(folder, spec_dir=None):
    """cypress.config.js(after:spec)가 남긴 spec 별 JSON 을 읽는다."""
    result = new_result()
    files = sorted(glob.glob(os.path.join(folder, "*.json")))
    for file in files:
        with open(file, encoding="utf-8") as fp:
            spec = json.load(fp)
        if spec.get("error"):
            # spec 자체가 돌지 못한 경우(로드 오류 등) — 테스트 단위 결과가 없으니 spec 을 실패 1건으로 센다
            add(result, "failed", f"{spec.get('spec')} (spec 전체)", first_line(spec["error"]))
        for test in spec.get("tests") or []:
            state = test.get("state")
            final = {"passed": "passed", "pending": "skipped", "skipped": "skipped"}.get(state, "failed")
            name = f"{spec.get('spec')} › {test.get('title')}"
            add(result, final, name, first_line(test.get("error", "")), retried=(test.get("attempts") or 1) > 1)
    if spec_dir:
        # 실행해야 할 spec 수와 결과가 남은 spec 수를 비교해, 중간에 멈춘 실행을 드러낸다
        expected = [p for p in Path(spec_dir).rglob("*") if re.search(r"\.cy\.[jt]s$", p.name)]
        if files and len(files) < len(expected):
            result["notes"].append(f"⚠️ spec {len(expected)}개 중 {len(files)}개만 결과가 있어요 — 실행이 중간에 멈췄을 수 있어요.")
    return result if files else None


def parse_junit(path):
    """JUnit XML(Maestro --format JUNIT)을 읽는다."""
    root = ET.parse(path).getroot()
    result = new_result()
    for case in root.iter("testcase"):
        name = case.get("name") or case.get("id") or "?"
        problem = case.find("failure")
        if problem is None:
            problem = case.find("error")
        skipped = case.find("skipped")
        status = (case.get("status") or "").upper()
        if problem is not None:
            add(result, "failed", name, first_line(problem.get("message") or problem.text))
        elif skipped is not None or status in ("CANCELED", "STOPPED", "SKIPPED"):
            reason = (skipped.get("message") or skipped.text) if skipped is not None else ""
            add(result, "skipped", name, first_line(reason or status))
        elif status in ("", "SUCCESS", "WARNING"):
            add(result, "passed", name)
        else:
            add(result, "failed", name, status)
    return result


# ── 출력 ─────────────────────────────────────────────────


def clean(text):
    # 표·목록이 깨지지 않게 줄바꿈과 파이프를 정리하고, 마크다운이 HTML 로 해석되지 않게 이스케이프한다
    return html.escape(str(text).replace("\n", " ").replace("|", "/"), quote=False)


def code(text):
    return "`" + str(text).replace("`", "'") + "`"


def render(title, result, report_hint, artifact_url, partial_open=""):
    lines = [f"### 🧪 {title}", ""]
    if result is None:
        lines += ["⚠️ **결과 파일이 없어요** — 테스트가 시작되기 전에 멈췄을 수 있어요. 아래 단계 로그를 확인하세요.", ""]
    else:
        total = len(result["passed"]) + len(result["failed"]) + len(result["skipped"])
        failed, retried = len(result["failed"]), len(result["retried"])
        if total == 0:
            lines.append("⚠️ **실행된 테스트가 없어요.**")
        elif failed:
            lines.append(f"❌ **실패 {failed}건**")
        elif result["notes"]:
            # 결과가 일부만 남은 실행은 남은 결과가 모두 통과여도 '통과'로 보이면 안 된다
            lines.append("⚠️ **실행이 중간에 멈췄어요** — 남은 결과만으로는 통과로 볼 수 없어요")
        elif retried:
            lines.append(f"⚠️ **모두 통과했지만 재시도 후 통과 {retried}건** — 플레이키 의심")
        else:
            lines.append("✅ **모두 통과**")
        lines += [""] + [note for note in result["notes"]] + ([""] if result["notes"] else [])
        lines += [
            "| 전체 | ✅ 통과 | ❌ 실패 | ⏭️ 건너뜀 | 🔁 재시도 후 통과 |",
            "|---:|---:|---:|---:|---:|",
            f"| {total} | {len(result['passed'])} | {failed} | {len(result['skipped'])} | {retried} |",
            "",
        ]
        sections = [
            ("❌ 실패 {n}건", result["failed"], False),
            ("🔁 재시도 후 통과 {n}건 — 플레이키 의심", result["retried"], False),
            ("⏭️ 건너뜀 {n}건", result["skipped"], True),  # 건너뜀은 평소에도 있으므로 접어 둔다
        ]
        for label_format, items, folded in sections:
            if not items:
                continue
            label = label_format.format(n=len(items))
            body = [f"- {code(name)}" + (f" — {clean(msg)}" if msg else "") for name, msg in items[:MAX_ITEMS]]
            if len(items) > MAX_ITEMS:
                body.append(f"- … 외 {len(items) - MAX_ITEMS}건")
            if folded:
                lines += [f"<details><summary>{label}</summary>", ""] + body + ["", "</details>", ""]
            else:
                lines += [f"**{label}**", ""] + body + [""]
    if report_hint:
        if artifact_url == "":
            # 워크플로가 URL 을 넘겼는데 비어 있음 = 업로드할 파일을 하나도 못 찾았다
            lines.append("📦 업로드된 리포트 파일이 없어요.")
        else:
            where = f"[{report_hint[0]}]({artifact_url})" if artifact_url else f"**{report_hint[0]}**"
            lines.append(f"📦 리포트: 아티팩트 {where} 내려받기 → 압축을 풀고 {code(report_hint[1])} 열기")
            if result is not None and result["notes"] and partial_open:
                lines.append(f"   실행이 중간에 멈추면 위 파일이 없을 수 있어요 — 대신 {code(partial_open)} 를 보세요.")
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description="CI 결과를 Job Summary 표로 남긴다")
    parser.add_argument("--title", required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--pytest-html")
    source.add_argument("--allure")
    source.add_argument("--cypress")
    source.add_argument("--junit")
    parser.add_argument("--cypress-specs", help="Cypress 실행 대상 spec 폴더 (중간 중단 감지용)")
    parser.add_argument("--artifact", help="리포트 아티팩트 이름")
    parser.add_argument("--open", help="아티팩트 안에서 열 파일")
    parser.add_argument("--artifact-url", default=None,
                        help="upload-artifact 의 artifact-url 출력 — 빈 값이면 업로드된 파일이 없다는 뜻")
    parser.add_argument("--step-outcome", default="",
                        help="테스트 단계의 steps.<id>.outcome — failure 인데 실패가 0건이면 중간 중단으로 본다")
    parser.add_argument("--partial-open", default="",
                        help="실행이 중간에 멈췄을 때 대신 볼 파일(예: Cypress spec 별 JSON 폴더)")
    args = parser.parse_args()

    try:
        result = None
        if args.pytest_html and os.path.isfile(args.pytest_html):
            result = parse_pytest_html(args.pytest_html)
        elif args.allure and glob.glob(os.path.join(args.allure, "*-result.json")):
            result = parse_allure(args.allure)
        elif args.cypress and os.path.isdir(args.cypress):
            result = parse_cypress(args.cypress, args.cypress_specs)
        elif args.junit and os.path.isfile(args.junit):
            result = parse_junit(args.junit)
        if result is not None and args.step_outcome == "failure" and not result["failed"]:
            # 예: 기기 연결이 끊겨 pytest 가 중간에 종료되면 남은 결과는 모두 통과·건너뜀으로만 보인다
            result["notes"].append("⚠️ 테스트 단계는 실패로 끝났는데 결과에는 실패가 없어요 — 실행이 중간에 중단됐을 수 있어요. 단계 로그를 확인하세요.")
        debug("결과 없음" if result is None else
              f"통과 {len(result['passed'])} / 실패 {len(result['failed'])} / 건너뜀 {len(result['skipped'])} / 재시도 {len(result['retried'])}")
        hint = (args.artifact, args.open) if args.artifact and args.open else None
        text = render(args.title, result, hint, args.artifact_url, args.partial_open)
    except Exception as exc:  # 요약 실패가 잡 결과를 바꾸지 않게 한다
        debug(f"요약 생성 실패: {exc!r}")
        text = f"### 🧪 {args.title}\n\n⚠️ 요약을 만들지 못했어요: {clean(exc)}\n"

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fp:
            fp.write(text)
        debug(f"Job Summary 에 기록: {summary_path}")
    else:
        print(text)  # 로컬 실행 시 화면에 출력
    return 0


if __name__ == "__main__":
    sys.exit(main())
