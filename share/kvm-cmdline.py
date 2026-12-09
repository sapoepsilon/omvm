#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""The kernel command line switches the macOS-guest KVM patches need, kept in
omvm's limine-entry-tool drop-in (bin/omvm `omvm kvm-params`).

    kvm-cmdline.py apply < DROP-IN > NEW   both switches on (=1), once each
    kvm-cmdline.py undo  < DROP-IN > NEW   both switches gone; exit 3 if nothing is left

The patched kernel keeps both behaviours off unless the command line turns
them on: kvm.emulate_nisv_ldst=1 and kvm.apple_pauth=1 (boot time only).

The drop-in holds `KERNEL_CMDLINE[default]+="..."` lines, the form
omarchy-settings' own omarchy-defaults.conf uses; limine-entry-tool appends
each drop-in's value to the default line every Limine entry boots with (a
kernel's own KERNEL_CMDLINE key would replace its whole command line instead).
Only the two `kvm.` words change: any value they have (`=0`, `=N`, none) is
replaced by `=1` in place, a repeat is dropped, every other line is kept as
written (a line that holds a switch keeps its words, single-spaced). Either
quote style and a trailing `# comment` are recognised. A missing switch goes on the first such line, or on a new line
when there is none. `undo` removes exactly these two words, any value, and a
line left empty; exit 3 says only comments and blank lines remain (omvm then
removes the file).
"""
import re
import sys

PARAMS = ("kvm.emulate_nisv_ldst", "kvm.apple_pauth")
HEADER = ("# omvm: macOS-guest KVM switches, off by default in the patched kernel.\n"
          "# Written by `omvm kvm-params apply`; `omvm kvm-params undo` takes them out.\n")
# PREFIX (through the opening quote), VALUE, and the closing quote with any
# trailing whitespace or comment; either quote style.
LINE = re.compile(r'^(?P<prefix>\s*KERNEL_CMDLINE\[("?)default\2\]\s*\+?=\s*(?P<q>["\']))'
                  r'(?P<value>(?:(?!(?P=q))[^\n])*)(?P<suffix>(?P=q)\s*(?:#.*)?)$')


def param_of(word):
    """The switch WORD sets (kvm.apple_pauth, kvm.apple_pauth=0, ...), or None.
    The kernel treats '-' and '_' in parameter names alike."""
    name = word.split("=", 1)[0].replace("-", "_")
    return name if name in PARAMS else None


def edit(text, mode):
    lines = text.splitlines(keepends=True)
    seen, first = set(), None
    out = []
    for line in lines:
        body = line.rstrip("\n")
        m = LINE.match(body)
        if not m:
            out.append(line)
            continue
        words = []
        for word in m.group("value").split():
            p = param_of(word)
            if p is None:
                words.append(word)
            elif mode == "apply" and p not in seen:
                seen.add(p)
                words.append(p + "=1")
        if mode == "undo" and not words and m.group("value").split():
            continue   # a line that held only the switches
        if first is None:
            first = len(out)
        if words == m.group("value").split():
            out.append(line)   # no switch on it: kept byte for byte
        else:
            out.append(m.group("prefix") + " ".join(words) + m.group("suffix") + line[len(body):])
    if mode == "apply":
        missing = [p + "=1" for p in PARAMS if p not in seen]
        if missing and first is not None:
            m = LINE.match(out[first].rstrip("\n"))
            words = m.group("value").split() + missing
            nl = out[first][len(out[first].rstrip("\n")):]
            out[first] = m.group("prefix") + " ".join(words) + m.group("suffix") + nl
        elif missing:
            if not out:
                out.append(HEADER)
            elif not out[-1].endswith("\n"):
                out[-1] += "\n"
            out.append('KERNEL_CMDLINE[default]+="%s"\n' % " ".join(missing))
    return "".join(out)


def main(argv):
    if len(argv) != 2 or argv[1] not in ("apply", "undo"):
        print("usage: kvm-cmdline.py apply|undo < DROP-IN", file=sys.stderr)
        return 2
    new = edit(sys.stdin.read(), argv[1])
    sys.stdout.write(new)
    if argv[1] == "undo" and all(not l.strip() or l.lstrip().startswith("#") for l in new.splitlines()):
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
