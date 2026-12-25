"""Every git source of the SuperBuild recipes is pinned by a full commit hash."""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
FULL_COMMIT = re.compile(r"[0-9a-f]{40}")


def superbuild_dir():
    # CI tars the branch into /code without SuperBuild, so /code holds the
    # SuperBuild of the image. The branch's own copy is the one at /src.
    branch = Path("/src/SuperBuild")
    if ROOT == Path("/code") and branch.is_dir():
        return branch
    return ROOT / "SuperBuild"


def git_pin_errors(text):
    """Say what is wrong with the git pins in the text of one recipe."""
    text = re.sub(r"(?m)(^|\s)#.*$", "", text)
    errors = []
    for value in re.findall(r"\bGIT_TAG\s+([^\s\")]+)", text):
        variable = re.fullmatch(r"\$\{(\w+)\}", value)
        pins = [value]
        if variable:
            pins = re.findall(r"\bset\(\s*%s\s+([^\s)]+)" % variable.group(1), text, re.I) or [value]
        errors += ["GIT_TAG %s is not a full commit hash" % pin
                   for pin in pins if not FULL_COMMIT.fullmatch(pin)]
    # Without GIT_TAG, CMake takes the branch master.
    for call in re.split(r"\b(?:ExternalProject_Add|FetchContent_Declare)\s*\(", text, flags=re.I)[1:]:
        source = re.search(r"\bGIT_REPOSITORY\s+(\S+)", call)
        if source and not re.search(r"\bGIT_TAG\s", call):
            errors.append("%s has no GIT_TAG" % source.group(1))
        # A shallow clone does not hold a commit that no branch or tag points to.
        if source and re.search(r"\bGIT_SHALLOW\s+(ON|TRUE|YES|1)\b", call, re.I):
            errors.append("%s is a shallow clone" % source.group(1))
    return errors


class TestGitPins(unittest.TestCase):
    def test_every_recipe_pins_full_commits(self):
        superbuild = superbuild_dir()
        recipes = [superbuild / "CMakeLists.txt", *sorted((superbuild / "cmake").glob("*.cmake"))]
        pins = 0
        for recipe in recipes:
            text = recipe.read_text()
            pins += len(re.findall(r"\bGIT_TAG\s", text))
            with self.subTest(recipe=recipe.name):
                self.assertEqual(git_pin_errors(text), [])
        self.assertGreater(pins, 0, "no git pin found in %s" % superbuild)

    def test_checker_reads_pins(self):
        commit = "0123456789abcdef0123456789abcdef01234567"
        call = "ExternalProject_Add(x\n  GIT_REPOSITORY https://example.org/x\n  %s\n)\n"
        cases = [
            ("full hash", call % ("GIT_TAG " + commit), 0),
            ("full hash with a comment", call % ("GIT_TAG %s # head of branch 370" % commit), 0),
            ("variable with a full hash", "set(PIN %s)\n" % commit + call % "GIT_TAG ${PIN}", 0),
            ("branch", call % "GIT_TAG 370", 1),
            ("tag", call % "GIT_TAG v1.5.1", 1),
            ("short hash", call % "GIT_TAG fa526e0", 1),
            ("variable with a tag", "set(PIN v1.5.1)\n" + call % "GIT_TAG ${PIN}", 1),
            ("variable set elsewhere", call % "GIT_TAG ${PIN}", 1),
            ("no tag", call % "", 1),
            ("tag in a comment only", call % ("# GIT_TAG " + commit), 1),
            ("lower case call with no tag", (call % "").replace("ExternalProject_Add", "externalproject_add"), 1),
            ("shallow clone", call % ("GIT_SHALLOW ON\n  GIT_TAG " + commit), 1),
        ]
        for name, text, errors in cases:
            with self.subTest(name):
                self.assertEqual(len(git_pin_errors(text)), errors, git_pin_errors(text))


if __name__ == "__main__":
    unittest.main()
