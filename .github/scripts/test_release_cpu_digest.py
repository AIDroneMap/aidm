from pathlib import Path
import unittest


WORKFLOW = Path(__file__).resolve().parents[1] / "workflows/release.yml"
STEPS = ("Push by digest", "Check that the pushed image is the tested one")
WINDOWS_JOBS = ("windows-x64", "windows-x64-cuda")


def step_condition(source, name):
    selected = False
    for line in source.splitlines():
        if line.startswith("      - name: "):
            selected = line.removeprefix("      - name: ") == name
        if selected and line.startswith("        if: "):
            return line.removeprefix("        if: ")
    raise AssertionError(f"No condition found for {name}")


def job_lines(source, name):
    """Return the lines of the job name, from its key to the next job."""
    lines = source.splitlines()
    start = lines.index(f"  {name}:")
    end = start + 1
    while end < len(lines) and not (lines[end].startswith("  ") and lines[end][2:3].isalnum()):
        end += 1
    return lines[start:end]


def job_condition(source, name):
    for line in job_lines(source, name):
        if line.startswith("    if: "):
            return line.removeprefix("    if: ")
    raise AssertionError(f"No condition found for the job {name}")


def job_runs(condition, mode):
    """Evaluate a job condition for a successful check job in mode, with no
    dispatch input set, as on the schedule, a tag push or a plain dry run."""
    expression = condition.removeprefix("${{ ").removesuffix(" }}")
    for clause in expression.split(" && "):
        if clause in ("!cancelled()", "needs.check.result == 'success'"):
            continue
        if clause.startswith("inputs."):
            return False
        for operator in (" == ", " != "):
            variable, found, literal = clause.partition(operator)
            if found and variable == "needs.check.outputs.mode":
                if not (literal.startswith("'") and literal.endswith("'")):
                    raise AssertionError(f"Expected a quoted value in {clause}")
                if (mode == literal[1:-1]) != (operator == " == "):
                    return False
                break
        else:
            raise AssertionError(f"Unsupported job condition clause: {clause}")
    return True


def selected(condition, publish, image):
    values = {"needs.check.outputs.publish": publish, "matrix.name": image}
    matches = []
    for clause in condition.split(" || "):
        variable, operator, literal = clause.partition(" == ")
        if operator != " == " or variable not in values:
            raise AssertionError(f"Unsupported image selection clause: {clause}")
        if not (literal.startswith("'") and literal.endswith("'")):
            raise AssertionError(f"Expected a quoted value in {clause}")
        matches.append(values[variable] == literal[1:-1])
    return any(matches)


class TestReleaseCPUDigest(unittest.TestCase):
    def setUp(self):
        self.source = WORKFLOW.read_text()

    def test_dry_run_retains_and_verifies_both_amd64_images(self):
        for step in STEPS:
            condition = step_condition(self.source, step)
            for image in ("cpu-amd64", "gpu-amd64"):
                with self.subTest(step=step, image=image):
                    self.assertTrue(selected(condition, "false", image))

    def test_dry_run_does_not_push_arm64(self):
        for step in STEPS:
            with self.subTest(step=step):
                self.assertFalse(selected(step_condition(self.source, step), "false", "cpu-arm64"))

    def test_release_still_retains_and_verifies_every_image(self):
        for step in STEPS:
            condition = step_condition(self.source, step)
            for image in ("cpu-amd64", "cpu-arm64", "gpu-amd64"):
                with self.subTest(step=step, image=image):
                    self.assertTrue(selected(condition, "true", image))

    def test_push_and_verification_select_the_same_images(self):
        self.assertEqual(*(step_condition(self.source, step) for step in STEPS))


class TestReleaseWindowsJobs(unittest.TestCase):
    def setUp(self):
        self.source = WORKFLOW.read_text()

    def test_nightly_skips_both_windows_jobs(self):
        for job in WINDOWS_JOBS:
            with self.subTest(job=job):
                self.assertFalse(job_runs(job_condition(self.source, job), "nightly"))

    def test_dry_run_and_publish_run_both_windows_jobs(self):
        for job in WINDOWS_JOBS:
            for mode in ("dry-run", "publish"):
                with self.subTest(job=job, mode=mode):
                    self.assertTrue(job_runs(job_condition(self.source, job), mode))

    def test_a_failed_windows_job_fails_the_run(self):
        for job in WINDOWS_JOBS:
            with self.subTest(job=job):
                lines = job_lines(self.source, job)
                self.assertFalse([line for line in lines if line.strip().startswith("continue-on-error:")])

    def test_no_dispatch_input_gates_the_windows_jobs(self):
        dispatch = self.source[:self.source.index("\njobs:\n")]
        self.assertNotIn("\n      windows:\n", dispatch)


if __name__ == "__main__":
    unittest.main()
