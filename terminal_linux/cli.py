"""Command line for the Debian guest, terminal viewer and stdio MCP server."""

import argparse
import json
import math
import sys

from . import __version__, guest, runtime, viewer
from .common import TerminalLinuxError
from .desktop import BUTTONS, Desktop
from .mcp_server import Server
from .vm import DEFAULT_WAIT, VM


def bounded_int(low, high):
    def parse(value):
        try:
            number = int(value)
        except ValueError:
            number = None
        if number is None or not low <= number <= high:
            raise argparse.ArgumentTypeError(f"expected an integer from {low} to {high}")
        return number
    return parse


def frame_rate(value):
    try:
        fps = float(value)
    except ValueError:
        fps = 0
    if not math.isfinite(fps) or not 1 <= fps <= 20:
        raise argparse.ArgumentTypeError("expected a frame rate from 1 to 20")
    return fps


def parser():
    cli = argparse.ArgumentParser(prog="terminal-linux", description="A Debian/XFCE guest desktop for the terminal and local computer-use agents.")
    cli.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = cli.add_subparsers(dest="action")
    commands.add_parser("doctor", help="check KVM, the QEMU backend and terminal support")

    def vm_command(name, help):
        command = commands.add_parser(name, help=help)
        command.add_argument("name", nargs="?", default="default", help="VM name (default: default)")
        return command

    up = vm_command("up", "set up or start the VM and open the viewer when supported")
    up.add_argument("--no-view", action="store_true", help="return JSON when XFCE is ready")
    up.add_argument("--network", action="store_true", help="enable outbound networking after setup (default: off)")
    up.add_argument("--timeout", type=bounded_int(1, 3600), default=DEFAULT_WAIT,
                    help="maximum seconds to wait for XFCE provisioning (default: %(default)s)")
    view = vm_command("view", "attach a Kitty/Ghostty terminal viewer without starting the VM")
    view.add_argument("--fps", type=frame_rate, default=8, help="maximum frames per second (default: %(default)s)")
    vm_command("status", "report whether the VM is stopped, starting, provisioning, or ready")
    stop = vm_command("stop", "request a graceful guest shutdown")
    stop.add_argument("--force", action="store_true", help="cut VM power; unsaved work can be lost")
    vm_command("mcp", "serve guest desktop tools over stdio, without starting the VM")

    def desktop_command(name, help):
        command = commands.add_parser(name, help=help)
        command.add_argument("--vm", dest="name", default="default", help="VM name (default: default)")
        return command

    screenshot = desktop_command("screenshot", "write a guest screenshot as PNG")
    screenshot.add_argument("-o", "--output", default="-", metavar="FILE", help="new file, or - for stdout (the default)")
    point = bounded_int(0, 4095)
    click = desktop_command("click", "click at guest screenshot coordinates")
    click.add_argument("x", type=point)
    click.add_argument("y", type=point)
    click.add_argument("--button", choices=BUTTONS, default="left")
    click.add_argument("--count", type=bounded_int(1, 3), default=1)
    drag = desktop_command("drag", "drag the left button between two guest points")
    for axis in ("x1", "y1", "x2", "y2"):
        drag.add_argument(axis, type=point)
    scroll = desktop_command("scroll", "scroll at a guest point; negative steps go up")
    scroll.add_argument("x", type=point)
    scroll.add_argument("y", type=point)
    scroll.add_argument("steps", type=bounded_int(-20, 20))
    key = desktop_command("key", "send one key or chord, such as Ctrl+Shift+Tab")
    key.add_argument("chord")
    text = desktop_command("type", "paste UTF-8 text into the focused guest application")
    source = text.add_mutually_exclusive_group(required=True)
    source.add_argument("text", nargs="?")
    source.add_argument("--stdin", action="store_true", help="read up to 16 KiB of UTF-8 from stdin")
    text.add_argument("--paste", choices=("standard", "terminal"), default="standard",
                      help="guest shortcut: Ctrl+V (standard) or Ctrl+Shift+V (terminal)")
    return cli


def output(value):
    print(json.dumps(value, ensure_ascii=False))


def report(message):
    print(message, file=sys.stderr, flush=True)


def can_view():
    return sys.stdin.isatty() and sys.stdout.isatty() and viewer.supported_terminal()


def attach(desktop, fps=8):
    if not can_view():
        raise TerminalLinuxError("The live viewer needs an interactive Kitty or Ghostty terminal outside tmux/screen. Use screenshot for a PNG instead.")
    try:
        viewer.view(desktop, fps=fps)
    except RuntimeError as exc:
        raise TerminalLinuxError(str(exc)) from None


def run(args):
    action = args.action
    if action == "doctor":
        info = runtime.doctor()
        info["terminal_viewer"] = can_view()
        output(info)
        return 0 if info["backend"] else 1
    vm = VM(args.name, report=report)
    desktop = Desktop(vm)
    if action == "up":
        result = vm.up(network=args.network, timeout=args.timeout)
        if not args.no_view and can_view():
            attach(desktop)
        else:
            if not args.no_view:
                report("VM is ready; this terminal cannot display the live viewer. Use view in Kitty/Ghostty, screenshot, or mcp.")
            output(result)
    elif action == "view":
        attach(desktop, args.fps)
    elif action == "status":
        output(vm.status())
    elif action == "stop":
        changed = vm.stop(force=args.force)
        output({"name": vm.name, "state": "stopped", "changed": changed})
    elif action == "mcp":
        Server(vm, desktop).serve(sys.stdin.buffer, sys.stdout.buffer)
    elif action == "screenshot":
        if args.output == "-" and sys.stdout.isatty():
            raise TerminalLinuxError("Refusing to send PNG bytes to a terminal. Use screenshot -o FILE.")
        png = desktop.screenshot().png()
        if args.output == "-":
            sys.stdout.buffer.write(png)
        else:
            with open(args.output, "xb") as file:
                file.write(png)
    elif action == "click":
        desktop.click(args.x, args.y, button=args.button, count=args.count)
    elif action == "drag":
        desktop.drag(args.x1, args.y1, args.x2, args.y2)
    elif action == "scroll":
        desktop.scroll(args.x, args.y, args.steps)
    elif action == "key":
        desktop.key(args.chord)
    elif action == "type":
        text = args.text
        if args.stdin:
            data = sys.stdin.buffer.read(guest.MAX_TEXT_BYTES + 1)
            if len(data) > guest.MAX_TEXT_BYTES:
                raise TerminalLinuxError("Input exceeds 16 KiB.")
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                raise TerminalLinuxError("Input from stdin must be UTF-8.") from None
        desktop.type_text(text, paste=args.paste)
    return 0


def main(argv=None):
    cli = parser()
    args = cli.parse_args(argv)
    if args.action is None:
        cli.print_help()
        return 0
    try:
        return run(args)
    except (TerminalLinuxError, OSError) as exc:
        report(f"terminal-linux: {exc}")
        return 1
    except KeyboardInterrupt:
        report("terminal-linux: interrupted")
        return 130
