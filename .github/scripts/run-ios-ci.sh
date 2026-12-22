#!/usr/bin/env bash
# iOS CI 전용 실행 스크립트 — macOS 러너에서 시뮬레이터를 고르고 부팅한 뒤,
# 소프트키보드 우회(idb Escape 루프)를 걸고 Maestro iOS 플로우를 돌린다.
#
# 로컬용 run_checkout_ios.sh 를 그대로 쓰지 않는 이유:
#   - 그 스크립트는 zsh 전용 문법(${0:A:h})과 python3.10 하드코딩에 의존한다.
#   - UDID 를 인자로 받는데, 러너에서는 어떤 시뮬이 설치돼 있는지 미리 알 수 없다.
set -euo pipefail

APP_ZIP="${IOS_APP_PATH:?IOS_APP_PATH 가 필요하다}"
EXTRACT_DIR="apps/ios/extracted"

echo "::group::시뮬레이터 선택"
# 기종을 '가장 최신'으로 폴백하지 않고 iPhone 17 이 없으면 즉시 실패시킨다.
# checkout_ios.yaml 은 이름 없는 입력란을 iPhone 17(393x852) 기준 절대좌표로 탭하므로,
# 다른 기종에서 돌리면 엉뚱한 좌표를 눌러 '앱 회귀'처럼 보이는 오탐 실패가 난다.
# 60분을 태우고 잘못된 신호를 주느니, 무엇이 없는지 바로 알리고 멈추는 편이 낫다.
SIM_INFO="$(python3 - <<'PY'
import json, subprocess, sys

TARGET = "iPhone 17"   # 좌표 보정 기준 기종 ('17 Pro' 등은 해상도가 달라 제외)

out = subprocess.run(
    ["xcrun", "simctl", "list", "devices", "available", "--json"],
    capture_output=True, text=True, check=True,
).stdout
data = json.loads(out)

matches, others = [], []
for runtime, devices in data.get("devices", {}).items():
    if "iOS" not in runtime:
        continue
    ver_str = runtime.split("iOS-")[-1].replace("-", ".")
    for d in devices:
        if not d.get("isAvailable"):
            continue
        name = d.get("name", "")
        if not name.startswith("iPhone"):
            continue
        (matches if name == TARGET else others).append((ver_str, name, d["udid"]))

if not matches:
    print(f"좌표 보정 기준 기종 '{TARGET}' 을 러너에서 찾지 못했다.", file=sys.stderr)
    print("러너에 있는 iPhone 시뮬:", file=sys.stderr)
    for v, n, _ in sorted(others):
        print(f"  - {n} (iOS {v})", file=sys.stderr)
    print("대응: 좌표를 재보정하거나(Todo.md 참고) runs-on 을 특정 macOS 이미지로 고정할 것.", file=sys.stderr)
    raise SystemExit(1)

# 버전 문자열을 정수 튜플로 파싱해 비교한다.
# 튜플을 그대로 max() 에 넣으면 버전이 같을 때 '이름 사전순' 비교로 넘어가
# "iPhone SE (3rd generation)" 가 "iPhone 16 Pro Max" 를 이기는 함정이 있다.
best = max(matches, key=lambda c: tuple(int(x) for x in c[0].split(".")))
print(f"{best[2]}\t{best[1]}\t{best[0]}")
PY
)"
IOS_UDID="$(echo "$SIM_INFO" | cut -f1)"
IOS_NAME="$(echo "$SIM_INFO" | cut -f2)"
IOS_VER="$(echo "$SIM_INFO" | cut -f3)"
echo "선택: $IOS_NAME (iOS $IOS_VER) / udid=$IOS_UDID"
echo "::endgroup::"

echo "::group::시뮬레이터 부팅"
xcrun simctl boot "$IOS_UDID" || true   # 이미 부팅된 경우 비-0 이므로 무시
xcrun simctl bootstatus "$IOS_UDID" -b
xcrun simctl list devices booted
echo "::endgroup::"

echo "::group::앱 설치"
rm -rf "$EXTRACT_DIR" && mkdir -p "$EXTRACT_DIR"
unzip -q "$APP_ZIP" -d "$EXTRACT_DIR"
# 릴리스 zip 내부의 .app 이름에 의존하지 않도록 탐색해서 찾는다
APP_BUNDLE="$(find "$EXTRACT_DIR" -maxdepth 3 -name "*.app" -type d | head -1)"
if [ -z "$APP_BUNDLE" ]; then
  echo "zip 안에서 .app 번들을 찾지 못했다"; find "$EXTRACT_DIR" -maxdepth 3 | head -20; exit 1
fi
echo "설치 대상: $APP_BUNDLE"
xcrun simctl install "$IOS_UDID" "$APP_BUNDLE"
echo "::endgroup::"

echo "::group::idb 준비 (소프트키보드 우회용)"
# 이 앱은 키보드를 내리는 표준 동작이 없고 'To Payment'/'Review Order' 버튼이 키보드 뒤에 고정된다.
# Maestro 의 hideKeyboard 로도 안 닫혀서, HID Escape(keycode 41) 를 반복 전송해 내린다.
# ⚠️ 루프는 '곧' 내릴 뿐 탭 순간에 '이미' 내려가 있다는 보장이 없다(idb 호출마다 파이썬이 새로 떠
#    실제 주기는 0.12초보다 길다). 탭 전 동기화는 flow 의 subflows/ios-keyboard-hidden.yaml 이 맡는다.
brew tap facebook/fb >/dev/null
# 최신 Homebrew 는 서드파티 tap 의 formula 를 기본적으로 거부한다(실측):
#   "Refusing to load formula facebook/fb/idb-companion from untrusted tap facebook/fb."
# 로컬 Mac 은 설치 시점에 이미 신뢰돼 있어 드러나지 않는 CI 전용 차이다.
# tap 전체가 아니라 필요한 formula 만 좁게 신뢰한다.
brew trust --formula facebook/fb/idb-companion
brew install idb-companion
# fb-idb 는 워크플로의 setup-python(3.10) 인터프리터에 설치된다.
# 러너 기본 python3(Homebrew) 를 쓰면 PEP 668 externally-managed 에러가 나고,
# 신 버전 파이썬에서는 로컬에서 이미 겪은 asyncio 이슈로 idb 런타임이 죽는다.
python3 -m pip install --quiet fb-idb
python3 -m pip show fb-idb >/dev/null

if ! command -v idb >/dev/null 2>&1; then
  echo "idb 실행 파일을 찾을 수 없다. PATH=$PATH"; exit 1
fi
idb connect "$IOS_UDID"
# 키 이벤트가 실제로 전달되는지 한 번 검사한다.
# 이걸 생략하면 Escape 루프가 조용히 no-op 이 되고, 키보드에 가려진 'To Payment' 를
# Maestro 가 못 찾아 '앱 회귀'처럼 보이는 실패가 난다(원인 추적이 매우 어려움).
if ! idb ui key 41 --udid "$IOS_UDID"; then
  echo "idb HID 키 전송 실패 — 키보드 우회가 동작하지 않으므로 중단한다."
  exit 1
fi
echo "idb 키 전송 확인 완료"
echo "::endgroup::"

echo "::group::iOS 플로우 실행"
# Escape 루프를 백그라운드로 띄운 뒤 Maestro 를 돌리고, 끝나면 반드시 정리한다.
# 루프는 idb 호출마다 시각·소요·결과를 ESC_LOG 에 남긴다(아티팩트 업로드 대상).
#   키보드가 대기 상한 넘게 안 내려가는 실패의 원인(루프 정지 vs 키보드 무반응)을 가르는 근거다 — ios_esc_loop.py 참고.
#   예전 쉘 루프는 출력을 /dev/null 로 버려 실패해도 근거가 남지 않았다.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ESC_LOG="ios-esc-loop.log"
MAESTRO_OUT="maestro-output.txt"      # 화면 출력 사본 — 드라이버가 안 뜬 실패는 여기에만 남는다
ATTEMPT1_DIR="artifacts-ios-attempt1"  # 재시도하면 1차 기록을 여기로 옮긴다(아티팩트 업로드 대상)
ESC_PID=""
stop_esc_loop() {
  [ -n "$ESC_PID" ] || return 0
  # SIGTERM 을 받으면 루프가 진행 중인 호출을 끊고 요약을 쓴 뒤 끝난다.
  # 끝날 때까지 기다려야 요약이 잘리지 않고, 다음 업로드 스텝이 완성된 로그를 가져간다.
  # 단 무한정 기다리지 않는다(최대 10초 뒤 강제 종료) — 여기서 막히면 job timeout(60분)까지 가서
  # '취소'로 처리되고, 업로드 스텝(!cancelled())이 건너뛰어져 리포트까지 사라진다.
  # (EXIT trap 안이라 실패해도 스크립트 종료 코드 = Maestro 결과가 바뀌지 않게 || true)
  # kill -0 로 생존을 폴링하지 않고 wait 로 직접 기다린다 — 끝났어도 회수 전이면 kill -0 이 '살아 있음'으로 답해
  # 늘 상한까지 기다리게 된다(로컬 실측). 상한은 따로 띄운 감시 프로세스가 kill -9 로 건다.
  # 감시 프로세스의 출력은 /dev/null 로 끊는다 — 감시 프로세스를 죽여도 그 안의 sleep 은 남는데,
  # 그 sleep 이 스텝 출력 파이프를 붙잡으면 러너가 다음 스텝을 약 5초 늦게 시작한다(검증 런 42576946492 실측).
  # 남은 sleep 은 /dev/null 만 쥐므로 무해하다. sleep 만 따로 죽이면(pkill) 서브셸이 다음 명령으로 넘어가
  # 이미 회수된 PID 에 kill -9 를 보낼 수 있어(코드 리뷰), '&&' 로 묶어 sleep 이 끝까지 잔 경우에만 kill 하게 한다.
  kill "$ESC_PID" 2>/dev/null || true
  ( sleep 10 && kill -9 "$ESC_PID" ) >/dev/null 2>&1 &
  local watchdog=$!
  wait "$ESC_PID" 2>/dev/null || true
  kill "$watchdog" 2>/dev/null || true
  ESC_PID=""
}
trap stop_esc_loop EXIT

start_esc_loop() {
  python3 "$SCRIPT_DIR/ios_esc_loop.py" "$IOS_UDID" "$ESC_LOG" &
  ESC_PID=$!
  # 루프가 시작 직후 죽었으면(경로·import 오류 등) Maestro 가 키보드 우회 없이 돌아
  # 'To Payment' 를 못 찾는 '앱 회귀'처럼 보이는 실패가 난다(위 idb 키 전송 확인이 막으려던 상황). 여기서 멈춘다.
  sleep 2
  if ! kill -0 "$ESC_PID" 2>/dev/null; then
    echo "Escape 루프가 시작 직후 종료됐다 — 키보드 우회가 동작하지 않으므로 중단한다."
    cat "$ESC_LOG" 2>/dev/null || true
    return 1
  fi
}

# Maestro 를 한 번 돌리고 종료 코드를 MAESTRO_EXIT 에 남긴다
run_maestro() {
  set +e
  maestro --device "$IOS_UDID" test \
    --include-tags ios \
    --format JUNIT \
    --output report-ios.xml \
    --debug-output artifacts-ios \
    --flatten-debug-output \
    .maestro 2>&1 | tee "$MAESTRO_OUT"
  MAESTRO_EXIT=${PIPESTATUS[0]}
  set -e
}

# 명령에 시간 상한(초)을 건다 — macOS 에는 timeout 명령이 없다.
# 시뮬레이터가 고장 난 상태에서 복구 명령이 멈추면 job timeout(60분)까지 가서 리포트까지 사라진다.
limit() { perl -e 'alarm shift; exec @ARGV or exit 127' "$@"; }

# 시뮬레이터를 껐다 켜고 키보드 우회까지 다시 준비한다. 하나라도 안 되면 실패(1)를 돌려준다.
# 초기화(erase)는 하지 않는다 — 앱을 다시 설치하고 첫 부팅 작업(Data Migration)도 다시 해야 해서 더 오래 걸린다.
recover_simulator() {
  pkill -f "xcodebuild test-without-building" || true   # 1차에서 남은 드라이버 실행
  limit 30 idb kill || true                             # 꺼진 시뮬레이터에 붙어 있는 companion 정리
  limit 60 xcrun simctl shutdown "$IOS_UDID" || true
  limit 60 xcrun simctl boot "$IOS_UDID" || true        # 이미 켜져 있으면 비-0 — 판정은 bootstatus 로 한다
  limit 420 xcrun simctl bootstatus "$IOS_UDID" -b \
    && limit 60 idb connect "$IOS_UDID" \
    && limit 60 idb ui key 41 --udid "$IOS_UDID"
}

note() { echo "$1"; echo "$1" >> "${GITHUB_STEP_SUMMARY:-/dev/null}"; }

start_esc_loop
run_maestro
echo "::endgroup::"

# 드라이버가 안 뜨거나 도중에 끊긴 실패만 1회 재시도한다. 앱 동작이 달라서 난 실패는 재시도하지 않는다(ios_driver_failure.py).
if [ "$MAESTRO_EXIT" -ne 0 ] && REASON="$(python3 "$SCRIPT_DIR/ios_driver_failure.py" report-ios.xml "$MAESTRO_OUT")"; then
  echo "::group::드라이버 문제로 재시도 — $REASON"
  stop_esc_loop
  if recover_simulator; then
    mkdir -p "$ATTEMPT1_DIR"
    for f in artifacts-ios/* report-ios.xml "$ESC_LOG" "$MAESTRO_OUT"; do
      if [ -e "$f" ]; then mv "$f" "$ATTEMPT1_DIR/"; fi
    done
    start_esc_loop
    run_maestro
    if [ "$MAESTRO_EXIT" -eq 0 ]; then RETRY="재시도 후 통과"; else RETRY="재시도도 실패"; fi
    # 뒤 단계(Teams 결과 카드)가 읽는다
    echo "IOS_DRIVER_RETRY=$RETRY" >> "${GITHUB_ENV:-/dev/null}"
    note "🔁 **$RETRY** — 1차 실패: $REASON (1차 기록: 아티팩트의 \`$ATTEMPT1_DIR/\`)"
  else
    note "⚠️ **재시도하지 못했어요** — 시뮬레이터를 다시 켜지 못했어요. 1차 실패: $REASON"
  fi
  echo "::endgroup::"
fi

echo "maestro exit=$MAESTRO_EXIT"
exit "$MAESTRO_EXIT"
