import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "nightly-merge.py")

spec = importlib.util.spec_from_file_location("nightly_merge", SCRIPT)
nightly = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nightly)

HEAD = "a" * 40
MASTER = "b" * 40
GOOD_JOBS = [{"name": n, "conclusion": "success"} for n in nightly.DRY_RUN_JOBS]

# A stand-in for the gh command line tool. It answers from a JSON world file
# and appends every call to a log, one JSON array per line.
FAKE_GH = textwrap.dedent("""\
    #!/usr/bin/env python3
    import json, os, sys
    args = sys.argv[1:]
    with open(os.environ["FAKE_GH_LOG"], "a") as f:
        f.write(json.dumps(args) + "\\n")
    with open(os.environ["FAKE_GH_WORLD"]) as f:
        world = json.load(f)
    def out(value):
        print(json.dumps(value))
        sys.exit(0)
    if args[:2] == ["issue", "list"]:
        out(world.get("issues", []))
    if args[:2] == ["issue", "view"]:
        if args[2] in world.get("issue_view_fails", []):
            print("issue view failed", file=sys.stderr)
            sys.exit(1)
        out({"state": world.get("issue_states", {}).get(args[2], "OPEN")})
    if args[:2] == ["issue", "close"]:
        if args[2] in world.get("issue_close_fails", []):
            print("issue close failed", file=sys.stderr)
            sys.exit(1)
        sys.exit(0)
    if args[:2] == ["pr", "list"]:
        out(world.get("prs", []))
    if args[:2] == ["pr", "view"]:
        if args[args.index("--json") + 1] == "closingIssuesReferences":
            if args[2] in world.get("post_merge_view_fails", []):
                print("post-merge view failed", file=sys.stderr)
                sys.exit(1)
            post = world.get("post_merge_closing_issues", {})
            if args[2] in post:
                out({"closingIssuesReferences": post[args[2]]})
            out({"closingIssuesReferences": world["pr"][args[2]].get("closingIssuesReferences", [])})
        out(world["pr"][args[2]])
    if args[:2] == ["run", "list"]:
        out(world.get("runs", {}).get(args[args.index("--commit") + 1], []))
    if args[:2] == ["run", "view"]:
        out({"jobs": world.get("jobs", {}).get(args[2], [])})
    if args[:2] == ["pr", "merge"]:
        if args[2] in world.get("merge_fails", []):
            print("merge refused", file=sys.stderr)
            sys.exit(1)
        sys.exit(0)
    if args[:2] == ["pr", "comment"]:
        sys.exit(0)
    if args[0] == "api":
        print(world["master"])
        sys.exit(0)
    print("unexpected call: %s" % args, file=sys.stderr)
    sys.exit(3)
    """)


def issue_ref(number, owner="AIDroneMap", name="aidm"):
    return {"number": number, "repository": {"owner": {"login": owner}, "name": name}}


def snapshot(files, decision="APPROVED", rollup=None, head=HEAD, closing_issues=None):
    data = {
        "headRefOid": head,
        "reviewDecision": decision,
        "statusCheckRollup": rollup if rollup is not None else [{"name": "DCO", "conclusion": "SUCCESS"}],
        "files": [{"path": f} for f in files],
    }
    if closing_issues is not None:
        data["closingIssuesReferences"] = closing_issues
    return data


class TestRules(unittest.TestCase):
    def test_build_inputs(self):
        for f in ("SuperBuild/CMakeLists.txt", "docker/gcc", "Dockerfile", "gpu.Dockerfile",
                  "configure.sh", "configure.py", "requirements.txt"):
            self.assertTrue(nightly.changes_build_inputs([f]), f)
        for f in ("modules/mesh.py", "docs/Dockerfile.md", "docs/configure.py", "tests/test_mesh.py"):
            self.assertFalse(nightly.changes_build_inputs([f]), f)

    def test_ci_code(self):
        self.assertTrue(nightly.changes_ci_code([".github/workflows/release.yml"]))
        self.assertTrue(nightly.changes_ci_code(["scripts/smoke-test.sh"]))
        self.assertFalse(nightly.changes_ci_code(["SuperBuild/CMakeLists.txt"]))

    def test_checks_not_green(self):
        rollup = [
            {"name": "a", "conclusion": "SUCCESS"},
            {"name": "b", "conclusion": "SKIPPED"},
            {"context": "c", "state": "SUCCESS"},
            {"name": "d", "conclusion": None, "status": "IN_PROGRESS"},
            {"name": "e", "conclusion": "FAILURE"},
        ]
        self.assertEqual(nightly.checks_not_green(rollup), ["d", "e"])

    def test_not_ready(self):
        self.assertEqual(nightly.not_ready(snapshot(["Dockerfile"]), True), [])
        reasons = nightly.not_ready(snapshot(["Dockerfile"], decision="REVIEW_REQUIRED",
                                             rollup=[{"name": "x", "conclusion": "FAILURE"}]), False)
        self.assertEqual(len(reasons), 3)

    def test_linked_issues(self):
        data = snapshot(["Dockerfile"], closing_issues=[
            issue_ref(217),
            issue_ref(216),
            issue_ref(216),
            issue_ref(99, owner="AIDroneMap", name="other"),
            {"number": True},
        ])
        self.assertEqual(nightly.linked_issues(data, "aidronemap/aidm"), [216, 217])
        self.assertEqual(nightly.linked_issues({}, "AIDroneMap/aidm"), [])

    def test_nightly_merge_job_permissions(self):
        workflow = os.path.join(ROOT, ".github", "workflows", "release.yml")
        with open(workflow) as f:
            lines = f.read().splitlines()
        writers = []
        current = None
        for line in lines:
            if line.startswith("  ") and not line.startswith("    ") and line.endswith(":"):
                current = line.strip()[:-1]
            elif line.strip() == "issues: write" and current:
                writers.append(current)
        self.assertEqual(writers, ["nightly-merge", "nightly-report"])


class TestMergeReady(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        bindir = os.path.join(self.tmp.name, "bin")
        os.makedirs(bindir)
        gh = os.path.join(bindir, "gh")
        with open(gh, "w") as f:
            f.write(FAKE_GH)
        os.chmod(gh, os.stat(gh).st_mode | stat.S_IEXEC)
        self.world = os.path.join(self.tmp.name, "world.json")
        self.log = os.path.join(self.tmp.name, "calls.log")
        self.output = os.path.join(self.tmp.name, "output")
        self.env = dict(os.environ, PATH=bindir + os.pathsep + os.environ["PATH"],
                        FAKE_GH_WORLD=self.world, FAKE_GH_LOG=self.log,
                        GH_TOKEN="x", GH_REPO="AIDroneMap/aidm", GITHUB_OUTPUT=self.output)

    def run_script(self, world):
        base = {"master": MASTER, "runs": {HEAD: [{"databaseId": 7}]}, "jobs": {"7": GOOD_JOBS}}
        base.update(world)
        with open(self.world, "w") as f:
            json.dump(base, f)
        p = subprocess.run([sys.executable, "-I", SCRIPT], env=self.env, capture_output=True, text=True)
        calls = []
        if os.path.exists(self.log):
            with open(self.log) as f:
                calls = [json.loads(line) for line in f]
        output = ""
        if os.path.exists(self.output):
            with open(self.output) as f:
                output = f.read()
        return p, calls, output

    def merges(self, calls):
        return [c for c in calls if c[:2] == ["pr", "merge"]]

    def closes(self, calls):
        return [c for c in calls if c[:2] == ["issue", "close"]]

    def test_ready_pull_request_is_merged_at_its_snapshot_head(self):
        p, calls, output = self.run_script({
            "prs": [{"number": 5, "isDraft": False}],
            "pr": {"5": snapshot(["SuperBuild/CMakeLists.txt", "CHANGELOG.md"])},
        })
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.merges(calls), [["pr", "merge", "5", "--merge", "--match-head-commit", HEAD]])
        self.assertIn("sha=%s\nmerged=#5\n" % MASTER, output)

    def test_one_snapshot_per_pull_request(self):
        # The files and the head come from the same request, so a push between
        # two requests cannot pair new code with old files (review of #66).
        _, calls, _ = self.run_script({
            "prs": [{"number": 5, "isDraft": False}],
            "pr": {"5": snapshot(["Dockerfile"])},
        })
        merge_index = calls.index(self.merges(calls)[0])
        views = [c for c in calls[:merge_index] if c[:2] == ["pr", "view"]]
        self.assertEqual(len(views), 1)
        self.assertIn("headRefOid,reviewDecision,statusCheckRollup,files", views[0])

    def test_ci_code_is_never_merged(self):
        _, calls, output = self.run_script({
            "prs": [{"number": 5, "isDraft": False}],
            "pr": {"5": snapshot(["Dockerfile", ".github/workflows/release.yml"])},
        })
        self.assertEqual(self.merges(calls), [])
        self.assertIn("merged=\n", output)

    def test_other_changes_are_left_alone(self):
        _, calls, _ = self.run_script({
            "prs": [{"number": 5, "isDraft": False}, {"number": 6, "isDraft": True}],
            "pr": {"5": snapshot(["modules/mesh.py"])},
        })
        self.assertEqual(self.merges(calls), [])
        self.assertNotIn(["pr", "view", "6"], [c[:3] for c in calls])

    def test_not_approved_or_red_is_not_merged(self):
        _, calls, _ = self.run_script({
            "prs": [{"number": 5, "isDraft": False}, {"number": 6, "isDraft": False}],
            "pr": {
                "5": snapshot(["Dockerfile"], decision="REVIEW_REQUIRED"),
                "6": snapshot(["Dockerfile"], rollup=[{"name": "Unit tests", "conclusion": "FAILURE"}]),
            },
        })
        self.assertEqual(self.merges(calls), [])

    def test_dry_run_that_skipped_its_builds_does_not_count(self):
        skipped = [{"name": n, "conclusion": "skipped"} for n in nightly.DRY_RUN_JOBS]
        _, calls, _ = self.run_script({
            "prs": [{"number": 5, "isDraft": False}],
            "pr": {"5": snapshot(["Dockerfile"])},
            "jobs": {"7": skipped},
        })
        self.assertEqual(self.merges(calls), [])

    def test_dry_run_missing_a_windows_job_does_not_count(self):
        for missing in ("windows-x64", "windows-x64-cuda"):
            jobs = [j for j in GOOD_JOBS if j["name"] != missing]
            _, calls, _ = self.run_script({
                "prs": [{"number": 5, "isDraft": False}],
                "pr": {"5": snapshot(["Dockerfile"])},
                "jobs": {"7": jobs},
            })
            self.assertEqual(self.merges(calls), [], missing)

    def test_dry_run_with_a_failed_windows_job_does_not_count(self):
        jobs = [dict(j, conclusion="failure") if j["name"] == "windows-x64-cuda" else j for j in GOOD_JOBS]
        _, calls, _ = self.run_script({
            "prs": [{"number": 5, "isDraft": False}],
            "pr": {"5": snapshot(["Dockerfile"])},
            "jobs": {"7": jobs},
        })
        self.assertEqual(self.merges(calls), [])

    def test_no_dry_run_on_the_head(self):
        _, calls, _ = self.run_script({
            "prs": [{"number": 5, "isDraft": False}],
            "pr": {"5": snapshot(["Dockerfile"])},
            "runs": {},
        })
        self.assertEqual(self.merges(calls), [])

    def test_open_nightly_failed_issue_stops_merging(self):
        p, calls, output = self.run_script({
            "issues": [{"number": 99}],
            "prs": [{"number": 5, "isDraft": False}],
            "pr": {"5": snapshot(["Dockerfile"])},
        })
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual([c for c in calls if c[0] == "pr"], [])
        self.assertIn("sha=%s" % MASTER, output)

    def test_refused_merge_gets_a_comment_and_the_run_goes_on(self):
        p, calls, output = self.run_script({
            "prs": [{"number": 5, "isDraft": False}, {"number": 6, "isDraft": False}],
            "pr": {"5": snapshot(["Dockerfile"]), "6": snapshot(["docker/gcc"])},
            "merge_fails": ["5"],
        })
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(["pr", "comment", "5"], [c[:3] for c in calls])
        self.assertIn("merged=#6\n", output)

    def test_too_many_files_is_left_for_a_maintainer(self):
        files = ["SuperBuild/f%d" % i for i in range(nightly.MAX_FILES)]
        _, calls, _ = self.run_script({
            "prs": [{"number": 5, "isDraft": False}],
            "pr": {"5": snapshot(files)},
        })
        self.assertEqual(self.merges(calls), [])

    def test_merged_pull_request_closes_linked_issues(self):
        p, calls, output = self.run_script({
            "prs": [{"number": 5, "isDraft": False}],
            "pr": {"5": snapshot(["Dockerfile"], closing_issues=[issue_ref(217), issue_ref(216)])},
        })
        self.assertEqual(p.returncode, 0, p.stderr)
        closes = self.closes(calls)
        self.assertEqual([c[2] for c in closes], ["216", "217"])
        for call in closes:
            self.assertIn("#5", call[call.index("--comment") + 1])
        self.assertIn("merged=#5\n", output)

    def test_already_closed_and_other_repo_issues_are_skipped(self):
        p, calls, _ = self.run_script({
            "prs": [{"number": 5, "isDraft": False}],
            "pr": {"5": snapshot(["Dockerfile"], closing_issues=[
                issue_ref(216),
                issue_ref(217),
                issue_ref(99, owner="AIDroneMap", name="other"),
            ])},
            "issue_states": {"216": "OPEN", "217": "CLOSED"},
        })
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual([c[2] for c in self.closes(calls)], ["216"])
        views = [c[2] for c in calls if c[:2] == ["issue", "view"]]
        self.assertEqual(views, ["216", "217"])

    def test_failed_merge_does_not_close_linked_issues(self):
        p, calls, output = self.run_script({
            "prs": [{"number": 5, "isDraft": False}, {"number": 6, "isDraft": False}],
            "pr": {
                "5": snapshot(["Dockerfile"], closing_issues=[issue_ref(216)]),
                "6": snapshot(["docker/gcc"], closing_issues=[issue_ref(217)]),
            },
            "merge_fails": ["5"],
        })
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual([c[2] for c in calls if c[:2] == ["issue", "view"]], ["217"])
        self.assertEqual([c[2] for c in self.closes(calls)], ["217"])
        self.assertIn("merged=#6\n", output)

    def test_failed_issue_close_or_view_does_not_stop_other_closes_or_merges(self):
        p, calls, output = self.run_script({
            "prs": [{"number": 5, "isDraft": False}, {"number": 6, "isDraft": False}],
            "pr": {
                "5": snapshot(["Dockerfile"], closing_issues=[
                    issue_ref(216), issue_ref(217), issue_ref(218),
                ]),
                "6": snapshot(["docker/gcc"], closing_issues=[issue_ref(219)]),
            },
            "issue_view_fails": ["216"],
            "issue_close_fails": ["217"],
        })
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual([c[2] for c in self.closes(calls)], ["217", "218", "219"])
        self.assertIn("could not read linked issue #216", p.stdout)
        self.assertIn("could not close linked issue #217", p.stdout)
        self.assertIn("merged=#5 #6\n", output)

    def test_link_removed_before_merge_is_not_closed(self):
        p, calls, output = self.run_script({
            "prs": [{"number": 5, "isDraft": False}],
            "pr": {"5": snapshot(["Dockerfile"], closing_issues=[issue_ref(216), issue_ref(217)])},
            "post_merge_closing_issues": {"5": [issue_ref(217), issue_ref(218)]},
        })
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual([c[2] for c in calls if c[:2] == ["issue", "view"]], ["217", "218"])
        self.assertEqual([c[2] for c in self.closes(calls)], ["217", "218"])
        self.assertIn("merged=#5\n", output)

    def test_failed_post_merge_link_read_skips_closure_and_continues(self):
        p, calls, output = self.run_script({
            "prs": [{"number": 5, "isDraft": False}, {"number": 6, "isDraft": False}],
            "pr": {
                "5": snapshot(["Dockerfile"], closing_issues=[issue_ref(216)]),
                "6": snapshot(["docker/gcc"], closing_issues=[issue_ref(217)]),
            },
            "post_merge_view_fails": ["5"],
        })
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual([c[2] for c in self.closes(calls)], ["217"])
        self.assertIn("could not read linked issues after merge", p.stdout)
        self.assertIn("merged=#5 #6\n", output)


if __name__ == "__main__":
    unittest.main()
