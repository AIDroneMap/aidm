"""Make the point spacing of the pinned FPCFilter the same in every run.

Usage: patch_fpcfilter.py <FPCFilter source folder>

FPCFilter takes the spacing from 10,000 sampled points: the most frequent
distance, in whole centimeters. It drew the points at random, with a new seed
in every run and from one generator that its threads shared without a lock.
When two distances are almost equally frequent, the spacing changed between
runs on the same cloud, and the elevation model with it. The points are now
taken at even steps through the cloud. Of two distances that are equally
frequent the smaller one counts, where the order of a hash table decided.

Every text replaced must occur exactly once. If one does not, the script
stops the build and writes nothing. It accepts a file it has already patched.
"""

import sys
from pathlib import Path


SOURCE = "fastoutlierfilter.hpp"

REPAIRS = [
    ("            std::unordered_map<uint64_t, size_t> dist_map;\n",
     "            std::map<uint64_t, size_t> dist_map;\n"),
    ("""\
            std::random_device rd;
            std::mt19937_64 gen(rd());
            std::uniform_int_distribution<size_t> randomDis(
                0, np - 1
            );
""", ""),
    ("                    const size_t idx = randomDis(gen);\n",
     "                    const size_t idx = i * np / SAMPLES;\n"),
]


def repair(content):
    """Return content with every repair applied once, or stop the build."""
    # Git for Windows can check the file out with CRLF line endings
    newline = "\r\n" if b"\r\n" in content else "\n"
    pairs = [tuple(text.replace("\n", newline).encode() for text in pair) for pair in REPAIRS]
    if all(before not in content and (not after or content.count(after) == 1) for before, after in pairs):
        return content
    for before, after in pairs:
        if content.count(before) != 1:
            raise SystemExit(f"FPCFilter source changed; check {SOURCE} before building. "
                             f"Not found exactly once:\n{before.decode()}")
        content = content.replace(before, after)
    return content


def main(source):
    path = source / SOURCE
    content = path.read_bytes()
    repaired = repair(content)
    if repaired != content:
        path.write_bytes(repaired)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
