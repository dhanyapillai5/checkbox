# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Collect continuous IPv4 echo replies for runtime network checks."""

import os
import re
import selectors
import subprocess


class Traffic:
    """Drain ping without blocking on missing replies or incomplete lines."""

    def __init__(self, config, target):
        self.selector = selectors.DefaultSelector()
        try:
            self.process = subprocess.Popen(
                [
                    "ping",
                    "-4",
                    "-n",
                    "-O",
                    "-I",
                    config.get("vlan_interface") or config["bond_interface"],
                    "-i",
                    "0.1",
                    "-W",
                    "1",
                    "-w",
                    "90",
                    *(
                        ["-M", "do", "-s", str(config["mtu"] - 28)]
                        if "mtu" in config
                        else []
                    ),
                    target,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env=dict(os.environ, LC_ALL="C"),
            )
        except BaseException:
            self.selector.close()
            raise
        try:
            self.selector.register(self.process.stdout, selectors.EVENT_READ)
        except BaseException:
            self.close()
            raise
        self.buffer = b""

    def replies(self):
        replies = []
        for key, _ in self.selector.select(timeout=0.05):
            data = os.read(key.fileobj.fileno(), 65536)
            if not data:
                raise ValueError("Continuous ping ended unexpectedly")
            self.buffer += data
            while b"\n" in self.buffer:
                line, self.buffer = self.buffer.split(b"\n", 1)
                text = line.decode(errors="replace")
                print(text, flush=True)
                match = re.search(
                    r"bytes from [^ ]+: icmp_seq=(\d+) ttl=\d+ time[=<]",
                    text,
                )
                if match and "DUP!" not in text:
                    replies.append(int(match[1]))
        if self.process.poll() is not None:
            raise ValueError("Continuous ping stopped before test completion")
        return replies

    def close(self):
        try:
            if self.process.poll() is None:
                self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=3)
        finally:
            self.selector.close()
            self.process.stdout.close()
