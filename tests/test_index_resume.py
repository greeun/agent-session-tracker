"""이어 읽기 인덱싱, 병렬 검색, 파일 탐색.

- 덧붙이기만 한 transcript 는 캐시 항목에서 이어 읽고, 그 결과는 전체를 다시 읽은
  결과와 같아야 한다(claude·codex 모두).
- 덧붙이기가 아닌 변경(내용 재작성, 축소, 쓰다 만 마지막 줄)은 전체를 다시 읽는다.
- `ast search` 의 병렬 경로는 순차 경로와 같은 결과를 같은 순서로 낸다.
- `_walk_files` 는 rglob 과 같은 파일을 찾는다(subagents 제외, 하위 심볼릭 링크 디렉터리는 rglob 처럼 따라가지 않음).
"""
import argparse
import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("tracker_resume", _REPO / "tracker.py")
tk = importlib.util.module_from_spec(_spec)
sys.modules["tracker_resume"] = tk
_spec.loader.exec_module(tk)

SID = "11111111-2222-3333-4444-555555555555"
CODEX_SID = "019a0000-0000-7000-8000-000000000001"


def _claude(etype, ts, text, **extra):
    return json.dumps({"type": etype, "timestamp": ts, "cwd": "/repo/app",
                       "message": {"content": text}, **extra}) + "\n"


def _codex_msg(role, ts, text):
    return json.dumps({"type": "response_item", "timestamp": ts,
                       "payload": {"type": "message", "role": role,
                                   "content": [{"type": "input_text",
                                                "text": text}]}}) + "\n"


class _Counting:
    """load_session_meta(전체 파싱) 호출 횟수."""

    def __init__(self):
        self.n = 0
        self._orig = tk.load_session_meta

    def __enter__(self):
        def counted(path, fast=True):
            self.n += 1
            return self._orig(path, fast=fast)
        tk.load_session_meta = counted
        return self

    def __exit__(self, *exc):
        tk.load_session_meta = self._orig
        return False


class _Base(unittest.TestCase):
    def setUp(self):
        self._jobs = os.environ.get("AST_JOBS")
        os.environ["AST_JOBS"] = "1"
        self.addCleanup(self._restore_jobs)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        saved = (tk.PROJECTS_DIR, tk.CODEX_SESSIONS_DIR, tk.CODEX_LOCKS_DIR,
                 tk.CACHE_DIR, tk.CACHE_PATH)
        self.addCleanup(self._restore, saved)
        tk.PROJECTS_DIR = self.root / "projects"
        tk.CODEX_SESSIONS_DIR = self.root / "codex_sessions"
        tk.CODEX_LOCKS_DIR = self.root / "codex_locks"
        tk.CACHE_DIR = self.root / "home"
        tk.CACHE_DIR.mkdir()
        tk.CACHE_PATH = tk.CACHE_DIR / "index.json"
        self.proj = tk.PROJECTS_DIR / "-repo-app"
        self.proj.mkdir(parents=True)

    def _restore(self, saved):
        (tk.PROJECTS_DIR, tk.CODEX_SESSIONS_DIR, tk.CODEX_LOCKS_DIR,
         tk.CACHE_DIR, tk.CACHE_PATH) = saved

    def _restore_jobs(self):
        if self._jobs is None:
            os.environ.pop("AST_JOBS", None)
        else:
            os.environ["AST_JOBS"] = self._jobs

    def _entries(self):
        return json.loads(tk.CACHE_PATH.read_text())["entries"]

    @staticmethod
    def _fields(m):
        return (m.session_id, m.cwd, m.first_ts, m.msg_count, m.first_user_msg,
                m.git_branch, m.entrypoint, m.agent,
                sorted((p["repo"], p["number"]) for p in m.prs))

    def _reference(self, path):
        """같은 파일을 캐시 없이 처음부터 읽은 결과."""
        return tk.load_session_meta(path, fast=True)


class TestClaudeResume(_Base):
    def setUp(self):
        super().setUp()
        self.path = self.proj / f"{SID}.jsonl"
        # 첫 user 메시지는 wrapper 라 first_user_msg 가 비어 있는 상태로 캐시된다.
        self.path.write_text(
            _claude("user", "2026-06-01T00:00:00Z", "<command-name>/x</command-name>")
            + _claude("assistant", "2026-06-01T00:00:01Z",
                      "see https://github.com/o/r/pull/1"),
            encoding="utf-8")
        tk.load_all_sessions()

    def test_append_resumes_and_matches_full_parse(self):
        with self.path.open("a", encoding="utf-8") as f:
            f.write(_claude("user", "2026-06-01T00:00:02Z", "real question",
                            gitBranch="dev", entrypoint="cli"))
            f.write(_claude("assistant", "2026-06-01T00:00:03Z",
                            "https://github.com/o/r/pull/1 and "
                            "https://github.com/o/r/pull/2"))
        with _Counting() as c:
            rows = tk.load_all_sessions()
        self.assertEqual(c.n, 0, "덧붙인 파일을 전체 재파싱했다")
        self.assertEqual(self._fields(rows[0]),
                         self._fields(self._reference(self.path)))
        self.assertEqual(rows[0].msg_count, 4)
        self.assertEqual(rows[0].first_user_msg, "real question")
        res = self._entries()[str(self.path)]["resume"]
        self.assertEqual(res["offset"], self.path.stat().st_size)

    def test_rewrite_that_grows_reparses_in_full(self):
        data = self.path.read_bytes().replace(b"pull/1", b"pull/9")
        self.path.write_bytes(data + _claude(
            "user", "2026-06-01T00:00:02Z", "q").encode())
        with _Counting() as c:
            rows = tk.load_all_sessions()
        self.assertEqual(c.n, 1)
        self.assertEqual([p["number"] for p in rows[0].prs], [9])

    def test_half_written_line_is_never_counted_twice(self):
        line = _claude("assistant", "2026-06-01T00:00:02Z", "partial")
        with self.path.open("a", encoding="utf-8") as f:
            f.write(line[:-1])          # 줄바꿈 없이 끝난 상태로 인덱싱
        rows = tk.load_all_sessions()
        self.assertEqual(rows[0].msg_count, 3)
        self.assertNotIn("resume", self._entries()[str(self.path)])
        with self.path.open("a", encoding="utf-8") as f:
            f.write("\n")
        rows = tk.load_all_sessions()
        self.assertEqual(rows[0].msg_count, 3)

    def test_parse_mode_change_does_not_resume(self):
        entry = self._entries()[str(self.path)]
        self.assertIs(entry["resume"]["fast"], True)
        st = self.path.stat()
        with self.path.open("a", encoding="utf-8") as f:
            f.write(_claude("user", "2026-06-01T00:00:02Z", "q"))
        self.assertEqual(tk._resume_point(entry, self.path.stat(), False,
                                          self.path), 0)
        self.assertEqual(tk._resume_point(entry, self.path.stat(), True,
                                          self.path), st.st_size)


class TestShrinkKeepsSession(_Base):
    def test_shrunk_file_is_reindexed_from_scratch(self):
        path = self.proj / f"{SID}.jsonl"
        path.write_text(_claude("user", "2026-06-01T00:00:00Z", "a")
                        + _claude("assistant", "2026-06-01T00:00:01Z", "b"),
                        encoding="utf-8")
        tk.load_all_sessions()
        path.write_text(_claude("user", "2026-06-01T00:00:00Z", "a"),
                        encoding="utf-8")
        with _Counting() as c:
            rows = tk.load_all_sessions()
        self.assertEqual(c.n, 1)
        self.assertEqual(rows[0].msg_count, 1)


class TestCodexResume(_Base):
    def test_append_resumes_and_keeps_header_fields(self):
        d = tk.CODEX_SESSIONS_DIR / "2026/06/01"
        d.mkdir(parents=True)
        path = d / f"rollout-2026-06-01T00-00-00-{CODEX_SID}.jsonl"
        head = json.dumps({"type": "session_meta", "timestamp": "2026-06-01T00:00:00Z",
                           "payload": {"id": CODEX_SID, "cwd": "/repo/app",
                                       "source": "cli",
                                       "git": {"branch": "main"}}}) + "\n"
        path.write_text(head + _codex_msg("user", "2026-06-01T00:00:01Z", "hello"),
                        encoding="utf-8")
        tk.load_all_sessions()
        with path.open("a", encoding="utf-8") as f:
            f.write(_codex_msg("assistant", "2026-06-01T00:00:02Z", "hi"))
        with _Counting() as c:
            rows = tk.load_all_sessions()
        self.assertEqual(c.n, 0)
        self.assertEqual(self._fields(rows[0]),
                         self._fields(self._reference(path)))
        self.assertEqual((rows[0].cwd, rows[0].git_branch, rows[0].entrypoint),
                         ("/repo/app", "main", "cli"))


class TestParallelSearch(_Base):
    def _search(self, jobs, query="needle"):
        os.environ["AST_JOBS"] = jobs
        args = argparse.Namespace(query=query, ignore_case=True, cwd=None,
                                  limit=0, origin="all", agent="all",
                                  device="all")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = tk.cmd_search(args)
        self.assertEqual(rc, 0)
        return buf.getvalue()

    def test_parallel_matches_sequential(self):
        for i in range(12):
            text = "needle here" if i % 3 == 0 else "hay"
            (self.proj / f"{i:08d}-0000-0000-0000-000000000000.jsonl").write_text(
                _claude("user", f"2026-06-01T00:00:{i:02d}Z", text),
                encoding="utf-8")
        seq = self._search("1")
        par = self._search("4")
        self.assertEqual(seq, par)
        self.assertIn("4 session(s) matched", par)

    def test_search_files_keeps_input_order(self):
        paths = []
        for i in range(6):
            p = self.proj / f"{i:08d}-0000-0000-0000-000000000000.jsonl"
            p.write_text(_claude("user", "2026-06-01T00:00:00Z", "needle"),
                         encoding="utf-8")
            paths.append(p)
        os.environ["AST_JOBS"] = "3"
        regex = tk.compile_query("needle", True)
        self.assertEqual([m.path for m, _ in tk._search_files(paths, regex)],
                         paths)


class TestWalkFiles(_Base):
    def test_matches_rglob_and_prunes_subagents(self):
        # 하위 심볼릭 링크 디렉터리(-linked)는 rglob 과 똑같이 건너뛴다.
        (self.proj / f"{SID}.jsonl").write_text("{}\n")
        sub = self.proj / SID / "subagents"
        sub.mkdir(parents=True)
        (sub / "agent-a.jsonl").write_text("{}\n")
        (self.proj / "notes.txt").write_text("x")
        linked = self.root / "elsewhere" / "-linked"
        linked.mkdir(parents=True)
        (linked / "x.jsonl").write_text("{}\n")
        (tk.PROJECTS_DIR / "-linked").symlink_to(linked)

        want_all = sorted(tk.PROJECTS_DIR.rglob("*.jsonl"))
        got_all = sorted(tk._walk_files(tk.PROJECTS_DIR, ".jsonl"))
        self.assertEqual(got_all, want_all)
        self.assertEqual(
            tk._claude_session_files(),
            sorted(p for p in want_all if "subagents" not in p.parts))
        self.assertEqual(tk._claude_session_files(include_subagents=True),
                         want_all)
        self.assertNotIn(tk.PROJECTS_DIR / "-linked" / "x.jsonl", got_all)

    def test_symlinked_root_is_walked(self):
        real = self.root / "real_projects" / "-p"
        real.mkdir(parents=True)
        (real / "a.jsonl").write_text("{}\n")
        link = self.root / "linked_root"
        link.symlink_to(self.root / "real_projects")
        self.assertEqual(list(tk._walk_files(link, ".jsonl")),
                         [link / "-p" / "a.jsonl"])


if __name__ == "__main__":
    unittest.main()


class TestParallelResume(_Base):
    def test_appends_resume_through_the_pool(self):
        paths = []
        for i in range(8):
            p = self.proj / f"{i:08d}-0000-0000-0000-000000000000.jsonl"
            p.write_text(_claude("user", "2026-06-01T00:00:00Z", f"q{i}"),
                         encoding="utf-8")
            paths.append(p)
        os.environ["AST_JOBS"] = "3"
        tk.load_all_sessions()
        for i, p in enumerate(paths):
            with p.open("a", encoding="utf-8") as f:
                for k in range(i + 1):
                    f.write(_claude("assistant", f"2026-06-01T00:01:{k:02d}Z",
                                    f"https://github.com/o/r/pull/{k + 1}"))
        rows = {m.path: m for m in tk.load_all_sessions()}
        for p in paths:
            self.assertEqual(self._fields(rows[p]), self._fields(self._reference(p)))
            self.assertIn("resume", self._entries()[str(p)])


class TestParallelFulltextScan(_Base):
    def _metas(self):
        metas = []
        for i in range(20):
            p = self.proj / f"{i:08d}-0000-0000-0000-000000000000.jsonl"
            p.write_text(_claude("user", "2026-06-01T00:00:00Z",
                                 "needle" if i % 4 == 0 else "hay"),
                         encoding="utf-8")
            metas.append(tk.load_session_meta(p))
        return metas

    def _run(self, metas, jobs):
        os.environ["AST_JOBS"] = jobs
        scan = tk.FulltextScan(metas, "needle")
        for _ in range(2000):
            if scan.step(budget_s=0.05):
                break
        self.assertTrue(scan.done)
        self.assertEqual(scan.pos, scan.total)
        return scan

    def test_pool_finds_what_the_sequential_scan_finds(self):
        metas = self._metas()
        seq = self._run(metas, "1")
        par = self._run(metas, "3")
        self.assertIsNone(seq._pending)
        self.assertIsNotNone(par._pending)       # the pool path really ran
        self.assertEqual(par.hits, seq.hits)
        self.assertEqual(len(par.hits), 5)
        self.assertNotIn(par, tk.FulltextScan._open)

    def test_close_all_stops_an_abandoned_scan(self):
        os.environ["AST_JOBS"] = "3"
        scan = tk.FulltextScan(self._metas(), "needle")
        scan.step(budget_s=0.0)
        tk.FulltextScan.close_all()
        self.assertIsNone(scan._pool)
        self.assertEqual(tk.FulltextScan._open, set())
