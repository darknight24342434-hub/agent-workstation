"""Minimal command line entry point for llmt."""
import argparse
from . import gateway, paths, serve, trainq


def main(argv=None):
    parser = argparse.ArgumentParser(prog="llmt")
    parser.add_argument("--config", help="TOML configuration file")
    commands = parser.add_subparsers(dest="command", required=True)
    gateway.add_parser(commands)

    serve_cmd = commands.add_parser("serve", help="Start or inspect the local model server")
    serve_actions = serve_cmd.add_subparsers(dest="action", required=True)
    start = serve_actions.add_parser("start")
    start.add_argument("--base")
    start.add_argument("--all", action="store_true")
    start.add_argument("--really-all", action="store_true")
    start.add_argument("--loras")
    start.add_argument("--port", type=int)
    start.add_argument("--dry-run", action="store_true")
    def start_serve(args):
        cfg = paths.load(args.config)
        names = [x for x in (args.loras or "").split(",") if x.strip()]
        req = serve.make_request(cfg, args.base, args.all, names, args.port, args.really_all)
        cmd, entries = serve.prepare(cfg, req, write=not args.dry_run)
        if args.dry_run:
            print("DRY RUN:", cmd)
            return 0
        return serve.run_foreground(cfg, req)
    start.set_defaults(fn=start_serve)

    queue = commands.add_parser("queue", help="Manage a local training queue")
    actions = queue.add_subparsers(dest="action", required=True)
    run = actions.add_parser("run")
    run.add_argument("file")
    run.set_defaults(fn=lambda a: 1 if trainq.run_queue(paths.load(a.config), a.file).startswith("stopped") else 0)
    status = actions.add_parser("status")
    status.set_defaults(fn=lambda a: trainq.show(paths.load(a.config)))
    pause = actions.add_parser("pause")
    pause.set_defaults(fn=lambda a: trainq.pause(paths.load(a.config)))
    resume = actions.add_parser("resume")
    resume.set_defaults(fn=lambda a: trainq.resume(paths.load(a.config)))
    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
