"""@brief CLI entry point for the HESS bench web server.
@ingroup server

Run with `python -m gui`, then open the address it prints:

@verbatim
    python -m gui --set-password        choose the password, once
    python -m gui [--host H] [--port P] [--data DIR]
                  [--firmware POF] [--loader PROGRAM]
@endverbatim

The data directory holds the password hash and the `captures/` folder. The
firmware image is what FLASH writes to the board with the named loader.
"""
import argparse
import getpass
import signal
import sys
from pathlib import Path

from gui.bench import Bench
from gui.flasher import Flasher
from gui.server import App, Hub, hash_password, make_server


def main():
    parser = argparse.ArgumentParser(prog="python -m gui",
                                     description="HESS bench web interface")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--data", type=Path, default=Path.home() / "hess",
                        help="password and captures (default: ~/hess)")
    parser.add_argument("--set-password", action="store_true",
                        help="choose the password and exit")
    parser.add_argument("--firmware", type=Path,
                        default=Path.home() / "boost-fw" / "boost.pof",
                        help="image FLASH writes (default: ~/boost-fw/boost.pof)")
    parser.add_argument("--loader", default="openFPGALoader",
                        help="openFPGALoader program (default: on the PATH)")
    args = parser.parse_args()
    password_file = args.data / "password"

    if args.set_password:
        first = getpass.getpass("New password: ")
        if not first or first != getpass.getpass("Again: "):
            sys.exit("Passwords empty or different; nothing changed.")
        args.data.mkdir(parents=True, exist_ok=True)
        password_file.write_text(hash_password(first) + "\n")
        password_file.chmod(0o600)
        print(f"Password saved to {password_file}")
        return

    if not password_file.is_file():
        sys.exit(f"No password set. Run: python -m gui --set-password "
                 f"--data {args.data}")

    hub = Hub()
    bench = Bench(args.data / "captures", hub.publish,
                  Flasher([args.loader], args.firmware))
    app = App(bench, hub, password_file.read_text())
    server = make_server(app, args.host, args.port)

    # systemd stops a service with SIGTERM, which by default ends Python
    # without running a single finally block -- leaving the load drawing.
    def terminate(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, terminate)

    print(f"HESS GUI on http://{args.host}:{args.port}  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.closing.set()
        bench.close()
        server.server_close()


if __name__ == "__main__":
    main()
