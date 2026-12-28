"""ios_auto_retry.py 검사 — 가짜 GitHub API 서버를 띄워 실제 요청까지 본다.

실행: python3 -m unittest discover -s .github/scripts/tests
"""
import contextlib
import io
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ios_auto_retry  # noqa: E402

REPO, RUN, WORKFLOW = "someone/some-repo", 1000, 77
UNASSIGNED = {"name": "regression-test", "status": "completed", "conclusion": "cancelled", "steps": [], "runner_id": 0}
STARTED = {**UNASSIGNED, "conclusion": "failure", "steps": [{"name": "Set up job"}], "runner_id": 5}


class FakeGitHub:
    """실행 · 잡 · 목록 조회와 재실행 요청에 답하고, 받은 재실행 요청 수를 센다."""

    def __init__(self):
        self.run = {"id": RUN, "event": "schedule", "run_attempt": 1, "status": "completed",
                    "conclusion": "failure", "workflow_id": WORKFLOW, "head_branch": "main"}
        self.jobs = [UNASSIGNED]
        self.others = []
        self.rerun_codes = [201]      # 재실행 요청에 차례로 줄 응답(마지막 값은 되풀이)
        self.accept_on_error = False  # 오류로 답했지만 실제로는 재실행이 시작된 경우
        self.reruns = 0
        self.tokens = set()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def reply(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                fake.tokens.add(self.headers.get("Authorization"))
                path, _, query = self.path.partition("?")
                base = f"/repos/{REPO}/actions"
                if path == f"{base}/runs/{RUN}":
                    return self.reply(200, fake.run)
                if path == f"{base}/runs/{RUN}/attempts/1/jobs":
                    return self.reply(200, {"jobs": fake.jobs})
                if path == f"{base}/workflows/{WORKFLOW}/runs":
                    branch = parse_qs(query).get("branch", [None])[0]
                    return self.reply(200, {"workflow_runs": [r for r in (fake.run, *fake.others)
                                                              if branch in (None, r["head_branch"])]})
                return self.reply(404, {})

            def do_POST(self):
                fake.tokens.add(self.headers.get("Authorization"))
                if self.path != f"/repos/{REPO}/actions/runs/{RUN}/rerun":
                    return self.reply(404, {})
                code = fake.rerun_codes[min(fake.reruns, len(fake.rerun_codes) - 1)]
                fake.reruns += 1
                if code == 201 or fake.accept_on_error:
                    fake.run = {**fake.run, "run_attempt": 2, "status": "queued", "conclusion": None}
                return self.reply(code, {})

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class AutoRetryTest(unittest.TestCase):
    def setUp(self):
        self.github = FakeGitHub()
        self.addCleanup(self.github.close)

    def retry(self, run_id=str(RUN)):
        """(종료 코드, 재실행 요청 수, 출력)"""
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "t0ken"}), mock.patch.object(ios_auto_retry, "WAITS", (0, 0, 0)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = ios_auto_retry.main(["--repo", REPO, "--run-id", run_id, "--api", self.github.url])
        return code, self.github.reruns, out.getvalue()

    def other(self, run_id, event="workflow_dispatch", status="in_progress", conclusion=None, branch="main"):
        return {"id": run_id, "event": event, "status": status, "conclusion": conclusion, "head_branch": branch}

    def test_reruns_scheduled_run_that_never_started(self):
        code, reruns, out = self.retry()
        self.assertEqual((code, reruns), (0, 1), out)
        self.assertEqual(self.github.tokens, {"Bearer t0ken"})

    def test_reruns_only_once(self):
        self.github.run["run_attempt"] = 2
        code, reruns, out = self.retry()
        self.assertEqual((code, reruns), (0, 0), out)

    def test_does_not_rerun_when_test_had_started(self):
        self.github.jobs = [STARTED]
        code, reruns, out = self.retry()
        self.assertEqual((code, reruns), (0, 0), out)

    def test_does_not_rerun_other_events(self):
        for event in ("repository_dispatch", "workflow_dispatch"):
            self.github.run["event"] = event
            code, reruns, out = self.retry()
            self.assertEqual((code, reruns), (0, 0), f"{event}\n{out}")

    # 아래에서 종료 코드 1 은 '다시 돌리지 않았으니 카드를 보내라'는 뜻이다

    def test_does_not_cancel_running_test(self):
        # Appium 은 정기 · 수동 실행이 같은 동시 실행 그룹이라, 도는 중에 다시 돌리면 그 실행이 취소된다.
        # 예전 실행을 사람이 다시 돌렸을 수도 있어 번호가 더 작은 실행도 본다
        for run_id, event, status in ((RUN + 1, "workflow_dispatch", "in_progress"), (RUN + 1, "schedule", "queued"),
                                      (RUN - 1, "workflow_dispatch", "in_progress")):
            self.github.others = [self.other(run_id, event, status)]
            code, reruns, out = self.retry()
            self.assertEqual((code, reruns), (1, 0), f"{run_id} {event} {status}\n{out}")

    def test_reruns_when_other_runs_are_not_affected(self):
        for name, other in (("Teams 실행은 다른 그룹", self.other(RUN + 1, "repository_dispatch")),
                            ("다른 브랜치", self.other(RUN + 1, branch="feature")),
                            ("이미 끝난 실행", self.other(RUN + 1, status="completed", conclusion="success"))):
            with self.subTest(name):
                self.github.run.update(run_attempt=1, status="completed", conclusion="failure")
                self.github.reruns, self.github.others = 0, [other]
                self.assertEqual(self.retry()[:2], (0, 1))

    def test_does_not_revive_run_cancelled_by_person(self):   # 서버를 못 받은 실행의 결론은 failure 다
        self.github.run["conclusion"] = "cancelled"
        code, reruns, out = self.retry()
        self.assertEqual((code, reruns), (1, 0), out)

    def test_tries_again_after_temporary_error(self):
        self.github.rerun_codes = [502, 201]
        self.assertEqual(self.retry()[:2], (0, 2))

    def test_fails_when_rerun_is_refused(self):
        self.github.rerun_codes = [403]
        code, reruns, out = self.retry()
        self.assertEqual((code, reruns), (1, 3), out)

    def test_error_reply_but_rerun_started(self):
        self.github.rerun_codes, self.github.accept_on_error = [502], True
        code, reruns, out = self.retry()
        self.assertEqual((code, reruns), (0, 1), out)

    def test_fails_when_state_is_unknown(self):   # 확인하지 못한 것을 '시작 못 함'으로 보고 돌리지 않는다
        self.github.jobs = []
        self.assertEqual(self.retry()[:2], (1, 0))
        self.github.jobs = [UNASSIGNED]
        self.github.run.update(status="in_progress", conclusion=None)
        self.assertEqual(self.retry()[:2], (1, 0))

    def test_rejects_bad_run_id(self):
        for bad in ("", "abc", "1/../2", "1000 "):
            with self.subTest(bad), self.assertRaises(SystemExit) as caught:
                self.retry(bad)
            self.assertNotEqual(caught.exception.code, 0)
        self.assertEqual(self.github.reruns, 0)


if __name__ == "__main__":
    unittest.main()
