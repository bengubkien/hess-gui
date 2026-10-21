"""Ask the power supply every question the GUI asks, and print the raw replies.

The UDP5000 manual is a first revision with errors in it. This sends each query
the driver uses, in the driver's own spelling, and prints exactly what comes
back, with the error queue checked after every one. A wrong spelling, a reply
the driver cannot parse, or silence shows up here before the GUI relies on it:

    python -m tools.probe_psu                   # the first /dev/usbtmc* found
    python -m tools.probe_psu /dev/usbtmc1
    python -m tools.probe_psu virtual           # the virtual supply, to compare

It only asks. Nothing is written, the output is not touched, and the front panel
is not locked. Disconnect the supply in the GUI first: two programs asking at
once would get each other's answers.
"""
import sys

from gui.psu.protocol import (ERROR_DRAIN, ERROR_QUERY, FAULT_BITS, IDENTIFY,
                              MEASURE, OUTPUT, QUESTIONABLE, RATINGS,
                              REGULATION, SETTINGS, TRIPPED, UsbtmcLink, _flag,
                              _number, devices)
from gui.psu.virtual_supply import VIRTUAL_SUPPLY_LABEL, VirtualSupplyLink

#: Question -> how the driver reads its answer.
KINDS = {IDENTIFY: "identity",
         **{header + "?": kind for _key, header, kind in SETTINGS},
         MEASURE: "measure", REGULATION: "regulation", OUTPUT + "?": bool,
         **{query: "trip" for _name, query in TRIPPED},
         QUESTIONABLE: "status"}

_BITS = ((0, "CV"), (1, "CC")) + FAULT_BITS


def _ask(link, line: str) -> str:
    link.write((line + "\n").encode("ascii"))
    return link.read().decode("ascii", "replace").strip()


def _error_code(reply: str):
    try:
        return int(reply.split(",")[0])
    except ValueError:
        return None


def _check(line: str, reply: str):
    """(note, problem): what the reply means, or why the driver would choke."""
    kind = KINDS[line]
    if kind == "identity":
        fields = [field.strip() for field in reply.split(",")]
        model = fields[1] if len(fields) > 1 else ""
        if model in RATINGS:
            return f"a {model}, which the GUI knows", None
        return "", f"the GUI only connects to {', '.join(RATINGS)}"
    if kind is float:
        value = _number(reply)
        return (f"= {value:g}", None) if value is not None else (
            "", "not a number")
    if kind in (bool, "trip"):
        value = _flag(reply)
        if value is None:
            return "", "not ON, OFF, 1 or 0"
        words = ("tripped", "not tripped") if kind == "trip" else ("on", "off")
        return words[0] if value else words[1], None
    if kind == "measure":
        values = [_number(text) for text in reply.split(",")]
        if len(values) == 3 and None not in values:
            return "{:g} V, {:g} A, {:g} W".format(*values), None
        return "", "not three comma-separated numbers"
    if kind == "regulation":
        return ("", None) if reply.upper() in ("CV", "CC") else (
            "", "not CV or CC")
    value = _number(reply)                                  # the status word
    if value is None:
        return "", "not a number"
    names = [name for bit, name in _BITS if int(value) >> bit & 1]
    return ", ".join(names) or "nothing set", None


def _open(args):
    """(link, label), or None after saying why not."""
    if args and args[0] == "virtual":
        return VirtualSupplyLink(), VIRTUAL_SUPPLY_LABEL
    found = devices()
    path = args[0] if args else (found[0][1] if found else None)
    if path is None:
        print("No /dev/usbtmc* found. Is the supply plugged in by USB? If it "
              "is, load the driver: sudo modprobe usbtmc", file=sys.stderr)
        return None
    try:
        link = UsbtmcLink(path)
    except ImportError:
        print("USBTMC needs Linux. Try: python -m tools.probe_psu virtual",
              file=sys.stderr)
        return None
    except OSError as exc:
        print(f"Could not open {path}: {exc}", file=sys.stderr)
        if isinstance(exc, PermissionError):
            print("Install deploy/99-usbtmc.rules (see README) and replug the "
                  "supply.", file=sys.stderr)
        return None
    return link, next((label for label, p in found if p == path), path)


def main():
    opened = _open(sys.argv[1:])
    if opened is None:
        return 1
    link, label = opened
    print(f"# {label}")
    print("# asking only: nothing is written and the output is not touched")
    problems = []
    try:
        stale = []
        for _ in range(ERROR_DRAIN):
            reply = _ask(link, ERROR_QUERY)
            if _error_code(reply) in (0, None):
                break
            stale.append(reply)
        if stale:
            print(f"(cleared {len(stale)} old error(s) first: "
                  f"{'; '.join(stale)})")

        for line in KINDS:
            reply = _ask(link, line)
            note, problem = _check(line, reply) if reply else ("", "no reply")
            print(f"{line:18} <- {reply or '(nothing)'}"
                  + (f"   {note}" if note else ""))
            error = _ask(link, ERROR_QUERY)
            if _error_code(error) not in (0, None):
                problem = f"{problem}; {error}" if problem else error
                print(f"{'':18}    error queue: {error}")
            if problem:
                print(f"{'':18}    PROBLEM: {problem}")
                problems.append(f"{line}: {problem}")
    finally:
        link.close()

    print()
    if not problems:
        print(f"All {len(KINDS)} questions answered in a form the GUI reads.")
        return 0
    print(f"{len(problems)} question(s) to look at:")
    for problem in problems:
        print(f"  {problem}")
    print("A wrong spelling is fixed in the command table near the top of "
          "gui/psu/protocol.py.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
