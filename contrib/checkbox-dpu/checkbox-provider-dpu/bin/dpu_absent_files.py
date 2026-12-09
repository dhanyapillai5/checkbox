#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Read-only assertion that candidate policy files were removed."""

import os
from pathlib import Path
import sys


def check_absent(value):
    paths = value.split()
    if not paths or len(set(paths)) != len(paths):
        raise ValueError("Supply unique paths in DPU_ABSENT_FILES")
    for path in paths:
        parsed = Path(path)
        if (
            not parsed.is_absolute()
            or str(parsed) != path
            or ".." in parsed.parts
            or path == "/"
        ):
            raise ValueError("Require normalized absolute file paths: " + path)
    passed = True
    for path in paths:
        print("Expected absent: " + path)
        try:
            Path(path).lstat()
        except FileNotFoundError:
            print("PASS: absent " + path)
        else:
            print("FAIL: present " + path)
            passed = False
    return 0 if passed else 1


def main():
    try:
        return check_absent(os.environ.get("DPU_ABSENT_FILES", ""))
    except (OSError, UnicodeError, ValueError) as exc:
        print("FAIL: {}".format(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
