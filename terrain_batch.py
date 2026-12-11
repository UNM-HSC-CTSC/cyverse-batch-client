#!/usr/bin/env python3
"""Minimal Terrain client for submitting and monitoring DE batch analyses (stdlib only).

Follows the flow in https://github.com/cyverse/terrain-notebook, adapted to the
swcacti deployment (zone swcactiZone, de.swcacti1.salud.unm.edu).

Credentials: TERRAIN_USER / TERRAIN_PASSWORD env vars, else prompted.
--server / --zone default to TERRAIN_SERVER / TERRAIN_ZONE, else the swcacti values.

  terrain_batch.py ping
  terrain_batch.py apps "DE Word Count"
  terrain_batch.py describe <app>
  terrain_batch.py submit <app> --name NAME -p <key>=<value> [-p ...]
                   [--cpus N] [--memory GIB] [--disk GIB] [--gpus N] [--notify] [--wait]
      <app> is an app name (e.g. fastqc) or id; batch apps only (interactive/VICE apps
      are refused). <key> is the parameter key shown by
      `describe` (its argument option, e.g. threads, else its label, e.g.
      input-fastq-files) or its full id. Unspecified parameters get their defaultValue;
      JSON values allowed for selections; a single path is accepted for multi-file inputs.
      Resources apply to every step: --cpus defaults to 4; --memory (whole GiB) to 16;
      --gpus to 1 if the app's tool allows GPUs, else none are requested; --disk (whole
      GiB) to the tool's setting. The apps service clamps
      requests to the tool's limits (or the deployment defaults) instead of rejecting them.
      --notify emails you as the analysis changes status (e.g. completes or fails).
  terrain_batch.py status <analysis-id> [--wait]
  terrain_batch.py logs <analysis-id> [--step N] [-n LINES]
      Tail of each step's stdout/stderr log, from the result folder (copied there when the
      analysis finishes).
  terrain_batch.py ls <irods-dir>
  terrain_batch.py wordcount-demo          # smoke test: submit Word Count, wait, list outputs

Moving data in and out of the data store is out of scope: use gocmd (or the DE UI).
"""
import argparse
import base64
import getpass
import ipaddress
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_SERVER = os.environ.get("TERRAIN_SERVER", "https://de.swcacti1.salud.unm.edu")
DEFAULT_ZONE = os.environ.get("TERRAIN_ZONE", "swcactiZone")
TERMINAL = {"Completed", "Failed", "Canceled"}


def check_server(server):
    """Require https, except plain http to this machine (for testing against a local server)."""
    u = urllib.parse.urlsplit(server)
    if u.scheme == "https" and u.hostname:
        return
    if u.scheme == "http" and u.hostname:
        try:
            if u.hostname == "localhost" or ipaddress.ip_address(u.hostname).is_loopback:
                return
        except ValueError:
            pass
    sys.exit(f"--server must be an https:// URL (plain http is allowed only for localhost): "
             f"{server!r}")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects. urllib would otherwise resend the Authorization header (password
    or token) to wherever the redirect points, even another host or a plain-http URL.
    Terrain's API doesn't redirect, so one means a misconfigured or hostile server."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, f"refusing redirect to {newurl}",
                                     headers, fp)


class Terrain:
    def __init__(self, server, user, password):
        check_server(server)
        self.base = server.rstrip("/") + "/terrain"
        self.user, self.password = user, password
        # Verifies the certificate and hostname; no TLS older than 1.2.
        ctx = ssl.create_default_context()
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=ctx), NoRedirect())
        self.token = None

    def _raw(self, method, path, params=None, body=None, headers=None, text_only=False):
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
        if data is not None:
            req.add_header("Content-Type", "application/json")
        with self.opener.open(req, timeout=60) as r:
            text = r.read().decode(errors="replace")
            if not text.strip():
                return {}
            # Most endpoints return JSON; GET /terrain/ returns plain text.
            if not text_only and "json" in r.headers.get("Content-Type", ""):
                return json.loads(text)
            return text

    def login(self):
        cred = base64.b64encode(f"{self.user}:{self.password}".encode()).decode()
        self.token = self._raw("GET", "/token/keycloak",
                               headers={"Authorization": "Basic " + cred})["access_token"]

    def call(self, method, path, params=None, body=None, text_only=False, missing_ok=False):
        """Authenticated request. With missing_ok, a path that doesn't exist returns None."""
        if self.token is None:
            self.login()
        for attempt in (1, 2):
            try:
                return self._raw(method, path, params, body,
                                 {"Authorization": "Bearer " + self.token}, text_only)
            except urllib.error.HTTPError as e:
                detail = e.read().decode(errors="replace")
                # Access tokens are short-lived; re-login once when one expires during
                # long waits. Terrain reports this as 401, or 403 "Token is expired".
                expired = e.code == 401 or (e.code == 403 and "expired" in detail.lower())
                if expired and attempt == 1:
                    self.login()
                    continue
                if missing_ok and (e.code == 404 or "ERR_DOES_NOT_EXIST" in detail):
                    return None
                sys.exit(f"HTTP {e.code} on {method} {path}: {detail}")

    # --- API wrappers -----------------------------------------------------
    def search_apps(self, query):
        return self.call("GET", "/apps", {"search": query})["apps"]

    def app(self, app_id, system_id="de"):
        return self.call("GET", f"/apps/{system_id}/{app_id}")

    def submit(self, app_id, name, config, output_dir, requirements=None, system_id="de",
               notify=False):
        body = {
            "app_id": app_id, "system_id": system_id, "name": name,
            "config": config, "output_dir": output_dir,
            "debug": False, "notify": notify,
        }
        if requirements:
            body["requirements"] = requirements
        return self.call("POST", "/analyses", body=body)

    def analysis(self, analysis_id):
        f = json.dumps([{"field": "id", "value": analysis_id}])
        res = self.call("GET", "/analyses", {"filter": f})["analyses"]
        return res[0] if res else None

    def wait(self, analysis_id, interval=10, timeout=3600):
        deadline, last = time.time() + timeout, None
        while time.time() < deadline:
            a = self.analysis(analysis_id)
            status = a["status"] if a else "unknown"
            if status != last:
                print(f"  {time.strftime('%H:%M:%S')} {status}", flush=True)
                last = status
            if status in TERMINAL:
                return a
            time.sleep(interval)
        sys.exit(f"timed out waiting for {analysis_id}")

    def save(self, dest, content):
        # Only used by wordcount-demo to create its tiny input file.
        return self.call("POST", "/secured/fileio/saveas", body={"dest": dest, "content": content})

    def ls(self, path, missing_ok=False):
        r = self.call("GET", "/secured/filesystem/paged-directory",
                      {"path": path, "limit": 500}, missing_ok=missing_ok)
        return None if r is None else r["files"]

    def read(self, path):
        return self.call("GET", "/secured/fileio/download", {"path": path}, text_only=True)


def home(zone, user):
    return f"/{zone}/home/{user}"


def params_of(app):
    for g in app.get("groups", []):
        for p in g.get("parameters", []):
            yield g.get("label", ""), p


UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def resolve_app_id(t, ref):
    """Accept an app id as-is, otherwise look the name up (exact, case-insensitive)."""
    if UUID_RE.match(ref):
        return ref
    apps = [a for a in t.search_apps(ref) if a.get("system_id", "de") == "de"]
    exact = [a for a in apps if a["name"].lower() == ref.lower()]
    if len(exact) == 1:
        return exact[0]["id"]
    candidates = exact or apps
    if not candidates:
        sys.exit(f"no DE app matching {ref!r}")
    lines = "\n".join(f"  {a['id']}  {a['name']}  (v{a.get('version', '?')})" for a in candidates)
    sys.exit(f"{ref!r} is ambiguous; pass one of these ids instead:\n{lines}")


def norm(s):
    """'--threads' -> 'threads', 'Input FASTQ Files' -> 'input-fastq-files'."""
    return re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")


def param_key(p):
    return norm(p.get("name")) or norm(p.get("label")) or p["id"]


def resolve_overrides(app, raw):
    """Map user keys (id, argument option or label) to parameter ids."""
    params = [p for _, p in params_of(app)]
    out = {}
    for key, value in raw.items():
        hits = [p for p in params if key == p["id"]] or \
               [p for p in params if norm(key) in {norm(p.get("name")), norm(p.get("label"))}]
        if len(hits) != 1:
            keys = ", ".join(param_key(p) for p in params)
            why = "matches several parameters" if hits else "matches no parameter"
            sys.exit(f"{key!r} {why}; valid keys: {keys}")
        p = hits[0]
        if p["type"] == "MultiFileSelector" and isinstance(value, str):
            value = [value]
        out[p["id"]] = value
    return out


def build_config(app, overrides):
    """Start from every parameter's defaultValue, like the DE UI does, then apply overrides.

    The apps service only falls back to defaults stored in its own DB, which can be blank
    (e.g. this deployment's Word Count output file), so send the defaults explicitly.
    """
    config = {}
    for _, p in params_of(app):
        default = p.get("defaultValue")
        if default not in (None, ""):
            config[p["id"]] = default
    config.update(overrides)
    missing = [p.get("label") or p["id"] for _, p in params_of(app)
               if p.get("required") and config.get(p["id"]) in (None, "")]
    if missing:
        sys.exit(f"required parameters without a value: {', '.join(missing)}")
    return config


GIB = 1024 ** 3


def gib(n):
    """Bytes (as the API reports them) -> GiB for display."""
    return "-" if n is None else f"{n / GIB:g}G"


def step_reqs(app):
    """Per-step requirements from the app description: the tool's container settings
    (min/max cpu, memory, gpus, disk), plus step_number."""
    return app.get("requirements") or []


def is_interactive(app):
    # VICE apps; set by the apps service from the app's tools (`overall_job_type`).
    return app.get("overall_job_type") == "interactive"


def gpu_capable(app):
    # Same test as the DE UI: a tool with no or zero max_gpus can't use GPUs.
    return any((r.get("max_gpus") or 0) > 0 for r in step_reqs(app))


def build_requirements(app, cpus, memory, disk, gpus):
    """The submission's `requirements` list, one entry per step.

    Like the DE UI, min == max for CPUs and GPUs. The apps service raises a request
    below the tool's minimum and caps one above the tool's maximum (or the deployment
    default when the tool sets none), so warn here rather than be surprised later.
    """
    steps = step_reqs(app)
    if not steps:
        sys.exit("the app description has no step requirements; can't request resources")
    if gpus is None:
        gpus = 1 if gpu_capable(app) else None
    elif gpus > 0 and not gpu_capable(app):
        sys.exit(f"--gpus {gpus}: this app's tool does not allow GPUs (max_gpus is unset or 0)")

    def warn(what, asked, lo, hi, fmt=str):
        if lo is not None and asked < lo:
            print(f"warning: {what} {fmt(asked)} is below the tool minimum {fmt(lo)}; "
                  f"the minimum will be used", file=sys.stderr)
        if hi is not None and asked > hi:
            print(f"warning: {what} {fmt(asked)} is above the tool maximum {fmt(hi)}; "
                  f"it will be capped", file=sys.stderr)

    out = []
    for r in steps:
        req = {"step_number": r["step_number"],
               "min_cpu_cores": cpus, "max_cpu_cores": cpus}
        warn("--cpus", cpus, r.get("min_cpu_cores"), r.get("max_cpu_cores"))
        # The API takes bytes; the flags are whole GiB.
        if memory is not None:
            req["min_memory_limit"] = memory * GIB
            warn("--memory", memory * GIB, r.get("min_memory_limit"), r.get("memory_limit"), gib)
        if disk is not None:
            req["min_disk_space"] = disk * GIB
            warn("--disk", disk * GIB, r.get("min_disk_space"), None, gib)
        if gpus is not None:
            req["min_gpus"] = req["max_gpus"] = gpus
            warn("--gpus", gpus, r.get("min_gpus"), r.get("max_gpus"))
        out.append(req)
    return out


def parse_param(kv):
    k, v = kv.split("=", 1)
    # Selection parameters take an object; allow JSON for those.
    if v[:1] in "{[":
        v = json.loads(v)
    return k, v


STEP_LOG_RE = re.compile(r"^step-(\d+)\.std(out|err)\.log$")


def show_logs(t, analysis_id, step=None, lines=40):
    """Print the tail of each step's logs/step-N.std{out,err}.log from the result folder."""
    a = t.analysis(analysis_id)
    if not a:
        sys.exit(f"no analysis {analysis_id}")
    if a["status"] not in TERMINAL:
        sys.exit(f"analysis is {a['status']}: its logs are copied to the result folder when "
                 f"it finishes. Check back then, or use `status {analysis_id} --wait`.")
    folder = a.get("resultfolderid")
    files = t.ls(f"{folder}/logs", missing_ok=True) if folder else None
    if files is None:
        sys.exit(f"no logs folder under {folder} (status {a['status']}). The analysis probably "
                 f"failed before its outputs were uploaded; contact support with the analysis id.")
    logs = []
    for f in files:
        name = f["path"].rsplit("/", 1)[-1]
        m = STEP_LOG_RE.match(name)
        if m and (step is None or int(m.group(1)) == step):
            logs.append((int(m.group(1)), m.group(2), f["path"]))
    if not logs:
        sys.exit(f"no step logs in {folder}/logs")
    print(f"analysis {analysis_id}: {a['status']}")
    for n, stream, path in sorted(logs):
        text = t.read(path) or ""
        if isinstance(text, dict):  # an empty file comes back as {}
            text = ""
        body = text.splitlines()
        shown = body if lines <= 0 else body[-lines:]
        what = "all" if len(shown) == len(body) else f"last {len(shown)} of {len(body)}"
        print(f"\n==> logs/step-{n}.std{stream}.log ({what} lines) <==")
        print("\n".join(shown) if shown else "(empty)")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--server", default=DEFAULT_SERVER,
                    help="DE base URL; https only, except http for localhost (default: %(default)s)")
    ap.add_argument("--zone", default=DEFAULT_ZONE,
                    help="iRODS zone, for default home/analyses paths (default: %(default)s)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("ping")
    sub.add_parser("apps").add_argument("query")
    sub.add_parser("describe").add_argument("app", help="app name or id")
    s = sub.add_parser("submit")
    s.add_argument("app", help="app name or id"); s.add_argument("--name", required=True)
    s.add_argument("-p", "--param", action="append", default=[], metavar="KEY=VALUE")
    s.add_argument("--output-dir"); s.add_argument("--wait", action="store_true")
    s.add_argument("--cpus", type=int, default=4, help="CPU cores per step (default 4)")
    # Always send memory: with none, app-exposer falls back to its 8Gi default limit
    # (the DE UI always sends its preset's memory, so UI runs get more).
    s.add_argument("--memory", type=int, default=16, metavar="GIB", help="memory per step in "
                   "GiB (hard limit: exceeding it OOM-kills the job); default 16")
    s.add_argument("--disk", type=int, metavar="GIB", help="working-volume size in GiB "
                   "(min 5); default: the tool's setting")
    s.add_argument("--gpus", type=int, help="GPUs per step; default 1 if the app's tool "
                   "allows GPUs, otherwise none")
    s.add_argument("--notify", action="store_true",
                   help="email status updates (e.g. when the analysis completes or fails)")
    s = sub.add_parser("status"); s.add_argument("analysis_id"); s.add_argument("--wait", action="store_true")
    s = sub.add_parser("logs", help="show the tail of each step's stdout/stderr log")
    s.add_argument("analysis_id")
    s.add_argument("--step", type=int, help="only this step (default: all steps)")
    s.add_argument("-n", "--lines", type=int, default=40, help="lines per log, 0 = all (default 40)")
    sub.add_parser("ls").add_argument("path")
    sub.add_parser("wordcount-demo")
    args = ap.parse_args()

    if args.cmd == "ping":
        # Unauthenticated; just proves network + TLS reachability.
        t = Terrain(args.server, "", "")
        print(t._raw("GET", "/"))
        return

    user = os.environ.get("TERRAIN_USER") or input("Username: ")
    password = os.environ.get("TERRAIN_PASSWORD") or getpass.getpass("Password: ")
    t = Terrain(args.server, user, password)

    if args.cmd == "apps":
        for a in t.search_apps(args.query):
            print(f"{a['id']}  {a.get('system_id', 'de')}  {a['name']}  (v{a.get('version', '?')})")

    elif args.cmd == "describe":
        app_id = resolve_app_id(t, args.app)
        app = t.app(app_id)
        print(f"{app['name']} ({app_id}): {app.get('description', '')}")
        print(f"  type: {'interactive (VICE), not submittable here' if is_interactive(app) else 'batch'}")
        for group, p in params_of(app):
            req = "required" if p.get("required") else "optional"
            print(f"  [{group}] {param_key(p)}  {p['type']}  {req}  label={p.get('label')!r}"
                  f"  default={p.get('defaultValue')!r}\n      id={p['id']}")
        print("Resources (tool settings; '-' = unset, deployment default applies):")
        for r in step_reqs(app):
            print(f"  step {r['step_number']}: cpus {r.get('min_cpu_cores', '-')}"
                  f"..{r.get('max_cpu_cores', '-')}"
                  f"  memory {gib(r.get('min_memory_limit'))}"
                  f"..{gib(r.get('memory_limit'))}"
                  f"  disk {gib(r.get('min_disk_space'))}"
                  f"  gpus {r.get('min_gpus', '-')}..{r.get('max_gpus', '-')}"
                  + (f"  models {','.join(r['gpu_models'])}" if r.get("gpu_models") else ""))
        print(f"  GPU-capable: {'yes' if gpu_capable(app) else 'no'}")

    elif args.cmd == "submit":
        app_id = resolve_app_id(t, args.app)
        app = t.app(app_id)
        if is_interactive(app):
            sys.exit(f"{app['name']} is an interactive (VICE) app; this script only submits batch "
                     f"apps. Launch it from the DE web interface: {args.server.rstrip('/')}/apps")
        config = build_config(app, resolve_overrides(app, dict(map(parse_param, args.param))))
        reqs = build_requirements(app, args.cpus, args.memory, args.disk, args.gpus)
        print("requirements:", json.dumps(reqs))
        r = t.submit(app_id, args.name, config, args.output_dir or home(args.zone, user) + "/analyses",
                     reqs, notify=args.notify)
        print(f"Analysis {r['id']} has been submitted!\n"
              f"To check the status of your analysis, run:\n"
              f"  {sys.argv[0]} status {r['id']}\n"
              f"or, view the Analyses tab from the DE web interface: "
              f"{args.server.rstrip('/')}/analyses")
        if args.wait:
            print(json.dumps(t.wait(r["id"]), indent=2))

    elif args.cmd == "status":
        a = t.wait(args.analysis_id) if args.wait else t.analysis(args.analysis_id)
        print(json.dumps(a, indent=2))

    elif args.cmd == "logs":
        show_logs(t, args.analysis_id, args.step, args.lines)

    elif args.cmd == "ls":
        for f in t.ls(args.path):
            print(f"{f.get('file-size', '-'):>10}  {f['path']}")

    elif args.cmd == "wordcount-demo":
        apps = [a for a in t.search_apps("DE Word Count") if a.get("system_id", "de") == "de"]
        if not apps:
            sys.exit("no DE Word Count app visible to this user")
        app_id = apps[0]["id"]
        app = t.app(app_id)
        file_params = [p for _, p in params_of(app) if p["type"] in ("FileInput", "MultiFileSelector")]
        if not file_params:
            sys.exit("could not find a file-input parameter on the Word Count app")
        stamp = time.strftime("%Y%m%d-%H%M%S")
        src = f"{home(args.zone, user)}/terrain-demo-{stamp}.txt"
        t.save(src, "the quick brown fox jumps over the lazy dog\n" * 3)
        print(f"created {src}\nsubmitting app {app_id} ...")
        overrides = {file_params[0]["id"]: src}
        for _, p in params_of(app):
            if p["type"] == "FileOutput" and p.get("defaultValue") in (None, ""):
                overrides[p["id"]] = "wc.out"
        config = build_config(app, overrides)
        print("config:", json.dumps(config, indent=2))
        r = t.submit(app_id, f"terrain-wc-{stamp}", config, home(args.zone, user) + "/analyses")
        print(f"analysis id: {r['id']}")
        a = t.wait(r["id"])
        print(f"result folder: {a.get('resultfolderid')}")
        if a.get("resultfolderid"):
            for f in t.ls(a["resultfolderid"]):
                print(f"  {f['path']}")


if __name__ == "__main__":
    main()
