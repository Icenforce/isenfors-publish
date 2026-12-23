#!/usr/bin/env python3
"""Runner-side uploader. Mirrors /workspace/kubuntu-publish/20261127/upload.py.
Usage: upload_bundle.py bundles/<id> results/<id>.json
Creds come from env (GitHub Actions secrets). Never prints the password.
Writes a result JSON in every case; exits non-zero on ANY problem (no silent PASS)."""
import sys, os, io, re, json, time, base64, hashlib, tarfile, posixpath, errno
from motun_page_guard import MODE as MOTUN_MODE, validate as validate_motun, upload as upload_motun

bdir, out = sys.argv[1], sys.argv[2]
res = {"status": "FAILED", "bundle": os.path.basename(bdir), "run_id": os.environ.get("GITHUB_RUN_ID"),
       "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "uploaded": [], "reason": None}
FORBIDDEN = re.compile(r"^(games/|p-[A-Za-z0-9_-]{8,}/|/)|(^|/)\.\.(/|$)")

def finish(code, reason=None):
    res["reason"] = reason; res["finished_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if code == 0: res["status"] = "UPLOADED" if not res.get("check_only") else "CHECK_OK"
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    json.dump(res, open(out, "w"), indent=1); print("RESULT", res["status"], reason or ""); sys.exit(code)

CHECK = os.environ.get("CHECK_ONLY", "").strip() == "true"
res["check_only"] = CHECK
want, data = {}, {}
if not CHECK:
  try:
      meta = json.load(open(os.path.join(bdir, "bundle.json")))
      blob = base64.b64decode("".join(open(os.path.join(bdir, c)).read() for c in meta["chunks"]))
      if hashlib.sha256(blob).hexdigest() != meta["tgz_sha256"]: finish(1, "bundle checksum mismatch")
      want = {f["path"]: f for f in meta["files"]}
      motun_mode = meta.get("mode") == MOTUN_MODE
      aif_mode = meta.get("mode") == "aif-scoped-v2"
      art_mode = meta.get("mode") == "aif-art-v1"
      method_mode = meta.get("mode") == "methods-docs-v1"
      method_review = meta.get("mode") == "methods-review-v1"
      if motun_mode: validate_motun(meta, want)
      elif aif_mode or art_mode or method_mode or method_review: pass # strict path preconditions checked before any write
      elif meta.get("mode") is not None: finish(1, "unsupported bundle mode")
      elif meta.get("expected_before") is not None: finish(1, "guarded bundle requires its own supported mode")
      bad = [p for p in want if FORBIDDEN.search(p) and not motun_mode]
      if bad: finish(1, "forbidden paths in bundle: %d" % len(bad))
      data = {}
      with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tf:
          for m in tf.getmembers():
              if not m.isfile(): continue
              if m.name not in want: finish(1, "unexpected file in tgz: " + m.name)
              data[m.name] = tf.extractfile(m).read()
      for p, f in want.items():
          if p not in data: finish(1, "missing from tgz: " + p)
          if hashlib.sha256(data[p]).hexdigest() != f["sha256"] or len(data[p]) != f["size"]: finish(1, "file checksum mismatch: " + p)
      print("bundle OK:", len(want), "files")
  except SystemExit: raise
  except Exception as e: finish(1, "bundle read error: %s" % type(e).__name__)

import paramiko, urllib.request
env = lambda k: os.environ.get(k, "").strip()
host, user, pw, root = env("ONECOM_SFTP_HOST"), env("ONECOM_SFTP_USER"), env("ONECOM_SFTP_PASSWORD"), env("ONECOM_SFTP_ROOT").rstrip("/")
missing = [k for k, v in (("ONECOM_SFTP_HOST", host), ("ONECOM_SFTP_USER", user), ("ONECOM_SFTP_PASSWORD", pw)) if not v]
res["root_secret_set"] = bool(root); print("secrets present: HOST=%s USER=%s PASSWORD=%s ROOT=%s" % tuple(bool(x) for x in (host, user, pw, root)))
if missing: finish(1, "missing secret(s): " + ",".join(missing))
def live_sha():
    with urllib.request.urlopen("https://isenfors.se/?nocache=%d" % time.time(), timeout=20) as r: return hashlib.sha256(r.read()).hexdigest()
def remote_sha(s, p):
    with s.open(p, "rb") as f: return hashlib.sha256(f.read()).hexdigest()
try:
    t = paramiko.Transport((host, 22)); t.banner_timeout = 20; t.start_client(timeout=20)
    k = t.get_remote_server_key(); fp = hashlib.sha256(k.asbytes()).hexdigest()
    pin = env("ONECOM_HOSTKEY_SHA256")
    if not pin: finish(1, "host key pin (repo variable ONECOM_HOSTKEY_SHA256) not set")
    if not fp.startswith(pin.lower()): finish(1, "HOST KEY MISMATCH")
    res["hostkey_pinned"] = True; print("host key matches pin")
    try: t.auth_password(user, pw)
    except paramiko.AuthenticationException: finish(1, "LOGIN FAILED (user/password rejected)")
    res["login_ok"] = True; print("login OK")
    s = paramiko.SFTPClient.from_transport(t)
    lsha = live_sha()
    def is_root(d):
        try: s.stat(d + "/ai-futures/index.html"); return remote_sha(s, d + "/index.html") == lsha
        except IOError: return False
    if root:
        if not is_root(root): finish(1, "ROOT secret set but its index.html does not match https://isenfors.se/")
    else:
        import stat as _st
        def subdirs(d):
            out = []
            try: entries = s.listdir_attr(d)
            except IOError: return out
            for e in entries:
                p = d.rstrip("/") + "/" + e.filename
                mode = e.st_mode
                if mode is not None and _st.S_ISLNK(mode):
                    try: mode = s.stat(p).st_mode          # follow symlinks
                    except IOError: continue
                if mode is not None and _st.S_ISDIR(mode): out.append(p)
            return out
        home = s.normalize("."); cands = [home]
        for c in subdirs(home): cands.append(c); cands += subdirs(c)
        print("root auto-detect: %d candidate folders (depth <= 2)" % len(cands))
        found = sorted({s.normalize(c) for c in cands if is_root(c)})
        if len(found) != 1: finish(1, "site root auto-detect found %d candidates" % len(found))
        root = found[0]; res["root_autodetected"] = True; print("site root auto-detected")
    res["root_confirmed"] = True; print("site root confirmed: index.html identical to live https://isenfors.se/")
    if CHECK: t.close(); finish(0)
    if motun_mode:
        def reconnect_motun():
            global t, s
            try: t.close()
            except Exception: pass
            nt = paramiko.Transport((host, 22)); nt.banner_timeout = 20
            nt.start_client(timeout=20)
            try:
                if not hashlib.sha256(nt.get_remote_server_key().asbytes()).hexdigest().startswith(pin.lower()):
                    raise RuntimeError("reconnect host pin mismatch")
                nt.auth_password(user, pw)
                ns = paramiko.SFTPClient.from_transport(nt)
                if remote_sha(ns, root + "/index.html") != lsha:
                    raise RuntimeError("reconnect root anchor mismatch")
            except Exception:
                nt.close(); raise
            t, s = nt, ns
            return ns
        upload_motun(s, root, meta, want, data, res, reconnect_motun)
        t.close(); finish(0)
    # Guarded AI Futures scope (six public paths only).
    expected = meta.get("expected_before")
    if aif_mode or art_mode or method_mode or method_review:
        if expected is None: finish(1, "missing scoped preconditions")
        if art_mode:
            slug = meta.get("art_slug")
            if not isinstance(slug, str) or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug):
                finish(1, "invalid art slug")
            article_path = "ai-futures/" + slug + "/index.html"
            art_path = "ai-futures/" + slug + "/bild-1.jpg"
            if set(want) != {article_path, art_path}:
                finish(1, "invalid art inventory")
            checked = {article_path}
        elif method_mode:
            checked = {"methods/index.html", "sitemap.xml"}
            method_new = {"methods/aaa/index.html", "methods/aaa-editorial/index.html", "methods/aaa-book-writing/index.html", "methods/pax/index.html", "methods/sight/index.html", "methods/build-1/index.html", "methods/lateral-osint/index.html"}
            if set(want) != checked | method_new:
                finish(1, "invalid methods inventory")
        elif method_review:
            checked = {"methods/aaa/index.html", "methods/aaa-editorial/index.html", "methods/aaa-book-writing/index.html", "methods/pax/index.html", "methods/sight/index.html", "methods/build-1/index.html", "methods/lateral-osint/index.html"}
            if set(want) != checked: finish(1, "invalid methods review inventory")
        else:
            checked = {"index.html", "ai-futures/index.html", "ai-futures/rss.xml",
                       "ai-futures/forecasts/index.html", "sitemap.xml"}
        new = set(want) - checked
        if set(expected) != set(want) or len(new) != (0 if method_review else 7 if method_mode else 1) or not checked.issubset(want):
            finish(1, "invalid scoped inventory")
        newpath = next(iter(new), None)
        if not art_mode and not method_mode and not method_review and not re.fullmatch(r"ai-futures/[a-z0-9]+(?:-[a-z0-9]+)*/index\.html", newpath):
            finish(1, "invalid new post path")
        if any(expected[p] is not None for p in new) or any(not isinstance(expected[p], str) or
                                               not re.fullmatch(r"[a-f0-9]{64}", expected[p]) for p in checked):
            finish(1, "invalid scoped preconditions")
        def current(path):
            try:
                with s.open(path, "rb") as f: return f.read()
            except IOError as err:
                if err.errno == errno.ENOENT: return None
                raise
        def state(b): return hashlib.sha256(b).hexdigest() if b is not None else None
        # A previous public article serves as an immutable root anchor on reconnect.
        anchor = meta.get("recovery_anchor", {})
        anchor_path, anchor_sha = anchor.get("path"), anchor.get("sha256")
        if (not isinstance(anchor_path, str) or not re.fullmatch(r"ai-futures/[a-z0-9]+(?:-[a-z0-9]+)*/index\.html", anchor_path)
                or anchor_path in want or not isinstance(anchor_sha, str)
                or not re.fullmatch(r"[a-f0-9]{64}", anchor_sha)):
            finish(1, "invalid recovery anchor")
        if state(current(root + "/" + anchor_path)) != anchor_sha:
            finish(1, "recovery anchor mismatch")
        originals = {}
        # Check the whole write set BEFORE making directories or staging anything.
        for rel in sorted(want):
            originals[rel] = current(root + "/" + rel)
            if state(originals[rel]) != expected[rel]:
                finish(1, "precondition mismatch: " + rel)
        res["preconditions_verified"] = True
        res["recovery_inventory"] = [{"path": p, "before": expected[p],
                                      "after": want[p]["sha256"]} for p in sorted(want)]
        # Reconnect only to the same pinned host and previously confirmed root.
        # The unchanged old article's hash is an independent root check.
        def reconnect():
            global t, s
            try: t.close()
            except Exception: pass
            nt = paramiko.Transport((host, 22)); nt.banner_timeout = 20
            nt.start_client(timeout=20)
            nk = nt.get_remote_server_key()
            if not hashlib.sha256(nk.asbytes()).hexdigest().startswith(pin.lower()):
                nt.close(); raise RuntimeError("reconnect host pin mismatch")
            try:
                nt.auth_password(user, pw)
                ns = paramiko.SFTPClient.from_transport(nt)
                with ns.open(root + "/" + anchor_path, "rb") as f:
                    if state(f.read()) != anchor_sha: raise RuntimeError("reconnect anchor mismatch")
            except Exception:
                nt.close(); raise
            t, s = nt, ns
            res["reconnected"] = True

        token = hashlib.sha256(meta["id"].encode()).hexdigest()[:16]
        stage = {p: root + "/" + p + ".tmp-up-" + token for p in want}
        made, staged, touched = set(), [], []
        probes = []
        # Never rely on remove+rename for existing files. Test the actual server
        # extension in uniquely named disposable staging paths before touching
        # a canonical path; no fallback to destructive rename.
        def check_atomic():
            probe_target = article_path if art_mode else ("methods/aaa/index.html" if method_review else "methods/index.html" if method_mode else "index.html")
            a = stage[probe_target] + ".probe-a"
            b = stage[probe_target] + ".probe-b"
            for p in (a, b):
                if current(p) is not None: raise RuntimeError("atomic probe name collision")
            probes.extend((a, b))
            s.putfo(io.BytesIO(b"new"), a)
            s.putfo(io.BytesIO(b"old"), b)
            try:
                s.rename(a, b)
            except IOError:
                if current(a) != b"new" or current(b) != b"old":
                    raise RuntimeError("no-clobber rename probe altered content")
            else:
                raise RuntimeError("no-clobber rename probe unexpectedly succeeded")
            res["no_clobber_rename_verified"] = True
            s.posix_rename(a, b)
            if current(a) is not None or current(b) != b"new":
                raise RuntimeError("atomic replace probe failed")
            s.remove(b)
            res["atomic_replace_verified"] = True

        def mkdir(d):
            if d in made or len(d) <= len(root): return
            mkdir(posixpath.dirname(d))
            try: s.stat(d)
            except IOError as err:
                if err.errno != errno.ENOENT: raise
                s.mkdir(d)
            made.add(d)
        def remove_if_exists(p):
            try: s.remove(p)
            except IOError as err:
                if err.errno != errno.ENOENT: raise
        def recheck(rel):
            if state(current(root + "/" + rel)) != expected[rel]:
                raise RuntimeError("precondition changed: " + rel)
        # New post first; indexes only after the linked article is present.
        order = [newpath, article_path] if art_mode else [newpath, "ai-futures/forecasts/index.html", "ai-futures/rss.xml",
                 "sitemap.xml", "ai-futures/index.html", "index.html"]
        if method_mode: order = ["methods/sight/index.html", "methods/aaa/index.html", "methods/aaa-editorial/index.html", "methods/aaa-book-writing/index.html", "methods/pax/index.html", "methods/lateral-osint/index.html", "methods/build-1/index.html", "sitemap.xml", "methods/index.html"]
        if method_review: order = sorted(want)
        try:
            check_atomic()
            # Staging and checks precede any public-path replacement.
            for rel in order:
                mkdir(posixpath.dirname(stage[rel]))
                if current(stage[rel]) is not None:
                    raise RuntimeError("temporary path already exists")
                staged.append(rel)
                s.putfo(io.BytesIO(data[rel]), stage[rel])
                if state(current(stage[rel])) != want[rel]["sha256"]:
                    raise RuntimeError("staging checksum mismatch")
            for rel in order: recheck(rel)
            for rel in order:
                recheck(rel)
                rem = root + "/" + rel
                # Record the attempted path first: a request can succeed on the server
                # even if the client loses its connection before receiving the reply.
                touched.append(rel)
                res["attempted"] = touched.copy()
                if originals[rel] is not None:
                    s.posix_rename(stage[rel], rem)
                else:
                    s.rename(stage[rel], rem)
                if state(current(rem)) != want[rel]["sha256"]:
                    raise RuntimeError("remote checksum mismatch")
                res["uploaded"].append({"path": rel, "sha256": want[rel]["sha256"]})
            t.close(); finish(0)
        except SystemExit: raise
        except Exception as err:
            # Check whether the session survived; if disconnected, reconnect once.
            # Refuse to restore any unknown external edit or a missing original.
            conflicts = []
            cleanup_failures = []
            try: current(root + "/" + anchor_path)
            except Exception:
                try: reconnect()
                except Exception:
                    res["rollback_verified"] = False
                    res["rollback_conflicts"] = touched.copy()
                    res["cleanup_pending"] = True
                    finish(1, "guarded upload failed; reconnection unavailable; restoration inventory recorded")
            for rel in reversed(touched):
                target = root + "/" + rel
                try:
                    cur = current(target); prev = originals[rel]
                    if state(cur) == expected[rel]: continue
                    if cur is None or state(cur) != want[rel]["sha256"]:
                        conflicts.append(rel); continue
                    if prev is None:
                        if cur is not None: s.remove(target)
                    else:
                        rb = stage[rel] + ".rollback"
                        if current(rb) is not None: conflicts.append(rel); continue
                        s.putfo(io.BytesIO(prev), rb)
                        if state(current(rb)) != expected[rel]: conflicts.append(rel); continue
                        s.posix_rename(rb, target)
                    if state(current(target)) != expected[rel]: conflicts.append(rel)
                except Exception: conflicts.append(rel)
            for path in [stage[rel] for rel in staged] + probes:
                try: remove_if_exists(path)
                except Exception: cleanup_failures.append(posixpath.basename(path))
            res["cleanup_pending"] = bool(cleanup_failures)
            res["rollback_verified"] = not conflicts
            res["rollback_conflicts"] = conflicts
            finish(1, "guarded upload failed; " + type(err).__name__ +
                   ("; rollback incomplete" if conflicts else "; rollback verified"))
    order = sorted(want, key=lambda p: p == ".htaccess")          # .htaccess last
    made = set()
    def mkd(d):
        if d in made or len(d) <= len(root): return
        mkd(posixpath.dirname(d))
        try: s.stat(d)
        except IOError: s.mkdir(d)
        made.add(d)
    for rel in order:
        rem = root + "/" + rel; mkd(posixpath.dirname(rem))
        s.putfo(io.BytesIO(data[rel]), rem + ".tmp-up")
        try: s.remove(rem)
        except IOError: pass
        s.rename(rem + ".tmp-up", rem)
        if s.stat(rem).st_size != want[rel]["size"]: finish(1, "remote size mismatch: " + rel)
        res["uploaded"].append({"path": rel, "sha256": want[rel]["sha256"]}); print("uploaded", rel)
    t.close()
except SystemExit: raise
except Exception as e: finish(1, "sftp error: %s" % type(e).__name__)
finish(0)

