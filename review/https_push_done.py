"""Run from the root of a checkout: python3 -B review/https_push_done.py
A deletion push whose HTTPS POST fails is recorded as success (branches-deleted) and never retried.
Real path: `go --sweep --detached` -> git -> https -> git http-backend. Only the open-PR listing is stubbed."""
import base64, http.server, os, ssl, subprocess, sys, threading, unittest
from unittest import mock

sys.path[:0] = [os.getcwd(), os.path.join(os.getcwd(), "src")]
from tests import test_go_scan
from workro import entry, ship
from workro.ledger import Ledger

REPO, AUTH = test_go_scan.REPO, "Basic " + base64.b64encode(b"u:p").decode()
GENV = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="x", GIT_AUTHOR_EMAIL="x",
            GIT_COMMITTER_NAME="x", GIT_COMMITTER_EMAIL="x")
FAULT = [None]


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        path, _, query = self.path.partition("?")
        body = b""
        if self.headers.get("Transfer-Encoding") == "chunked":
            while size := int(self.rfile.readline(), 16):
                body += self.rfile.read(size)
                self.rfile.readline()
        else:
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.headers.get("Authorization") != AUTH:
            self.send_response(401)
            self.send_header("WWW-Authenticate", "Basic realm=x")
            self.send_header("Content-Length", "0")
            return self.end_headers()
        if FAULT[0] and self.command == "POST" and path.endswith("git-receive-pack"):
            if FAULT[0] != "cut":
                self.send_response(FAULT[0])
                self.send_header("Content-Length", "0")
                self.end_headers()
            return
        env = dict(GENV, GIT_PROJECT_ROOT=self.server.root, GIT_HTTP_EXPORT_ALL="1", PATH_INFO=path, QUERY_STRING=query,
                   REQUEST_METHOD=self.command, CONTENT_TYPE=self.headers.get("Content-Type", ""), REMOTE_USER="u",
                   CONTENT_LENGTH=str(len(body)), GIT_PROTOCOL=self.headers.get("Git-Protocol", ""),
                   HTTP_CONTENT_ENCODING=self.headers.get("Content-Encoding", ""))
        out = subprocess.run(["git", "http-backend"], input=body, env=env, stdout=subprocess.PIPE).stdout
        head, _, data = out.partition(b"\r\n\r\n")
        rows = dict(line.split(": ", 1) for line in head.decode().split("\r\n"))
        self.send_response(int(rows.pop("Status", "200").split()[0]))
        for row in rows.items():
            self.send_header(*row)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    do_POST = do_GET


class Case(test_go_scan.ScanFixture):
    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.remote), *args], env=GENV, check=True, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, text=True).stdout.strip()

    def runTest(self):
        self.launch.side_effect = self.case.popen
        root = self.case.root
        self.remote = root / "srv" / "r.git"
        self.remote.mkdir(parents=True)
        self.git("init", "-q", "--bare")
        for key in ("uploadpack.allowFilter", "http.receivepack"):
            self.git("config", key, "true")
        tree = self.git("hash-object", "-w", "-t", "tree", os.devnull)
        tip = self.git("commit-tree", tree, "-m", "work")
        verdict = self.git("commit-tree", tree, "-m", "verdict", "-p", tip)
        self.git("update-ref", "refs/pull/7/head", tip)
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", root / "k", "-out", root / "c", "-days", "2",
                        "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost"], check=True, stderr=subprocess.DEVNULL)
        server = http.server.ThreadingHTTPServer(("localhost", 0), Handler)
        server.root, context = str(root / "srv"), ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(root / "c", root / "k")
        server.socket = context.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        host = f"localhost:{server.server_address[1]}"
        # The wrapper only makes git trust the test certificate and avoid a proxy.
        for name, text in (("git-ca", f'exec git -c http.sslCAInfo={root}/c -c http.proxy= "$@"'),
                           ("helper", '[ "$1" = get ] && echo username=u && echo password=p; exit 0')):
            (root / name).write_text(f"#!/bin/sh\nunset https_proxy HTTPS_PROXY all_proxy ALL_PROXY\n{text}\n")
            (root / name).chmod(0o755)
        (root / "repo").mkdir()
        entry._write_json(self.cfg / "local-exec.json", dict(
            entries=dict(git_cmd=str(root / "git-ca")), repos={REPO: str(root / "repo")}, repo_push_urls={REPO: f"https://{host}/r.git"},
            push_credential=dict(host=host, helper=str(root / "helper"))))
        rows = {"workro/a": tip, "workro/rev-a": verdict}
        ledger = Ledger(str(self.case.engine))
        for branch, commit in rows.items():
            ledger.append(dict(type="receipt", node="task", attempt=1, fence=1, status="completed", state="completed",
                               branch=branch, commit=commit))
        self.case.doc.update(status="done", reason="ok", auto_resume=False, merges={"7": "a" * 40}, children=[dict(pr=7)])
        self.case.save()
        marker = self.directory / "branches-deleted"

        def scan(fault):
            FAULT[0] = fault
            with mock.patch.object(ship.Hosted, "pages", return_value=[]):
                rc, _, err = self.command("go", "--sweep", "--detached")
            left = len(self.git("for-each-ref", "refs/heads").splitlines())
            return f"rc={rc} stderr={err!r} marked_deleted={marker.exists()} branches_left={left}/2"
        for fault in ("cut", 500, 503, 403, None):
            marker.unlink(missing_ok=True)
            for branch, commit in rows.items():
                self.git("update-ref", f"refs/heads/{branch}", commit)
            print(f"push fault {fault}: {scan(fault)}; next healthy scan: {scan(None)}")


unittest.TextTestRunner(verbosity=0).run(Case())
