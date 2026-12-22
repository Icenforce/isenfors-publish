"""Only the explicitly selected public Mótun landing page may be updated."""
import errno, hashlib, re, secrets, stat

PATH = "games/motun/index.html"
MODE = "motun-page-update-v1"

def sha(b):
    return hashlib.sha256(b).hexdigest()

def validate(meta, want):
    expected = meta.get("expected_before")
    if meta.get("mode") != MODE or set(want) != {PATH} or not isinstance(expected, dict) or set(expected) != {PATH}:
        raise ValueError("invalid Mótun page inventory")
    if not isinstance(expected[PATH], str) or not re.fullmatch(r"[a-f0-9]{64}", expected[PATH]):
        raise ValueError("invalid baseline hash")
    if len(meta["files"]) != 1:
        raise ValueError("duplicate paths")

def upload(s, root, meta, want, data, res, reconnect):
    """No delete-then-rename. Probe server atomics, recheck exact baseline, atomically replace one page."""
    validate(meta, want)
    target = root + "/" + PATH
    before, after = meta["expected_before"][PATH], want[PATH]["sha256"]
    res["recovery_inventory"] = [{"path": PATH, "before": before, "after": after}]
    token = secrets.token_hex(16)
    prefix = target + ".tmp-up-" + token
    probe_a, probe_b, staged = prefix+".probe-a", prefix+".probe-b", prefix
    created = []
    attempted = False
    def read(path):
        with s.open(path, "rb") as f:
            return f.read()
    def exists(path):
        try:
            s.lstat(path)
            return True
        except IOError as e:
            if e.errno == errno.ENOENT:
                return False
            raise
    def exclusive_write(path, content):
        # Record only files whose exclusive open succeeded.
        with s.open(path, "x+b") as f:
            created.append(path)
            f.write(content)
        if read(path) != content:
            raise RuntimeError("staging readback mismatch")
    def baseline():
        if not stat.S_ISREG(s.lstat(target).st_mode) or sha(read(target)) != before:
            raise RuntimeError("landing page differs from frozen baseline")
    def clean():
        failures = []
        for p in created:
            try:
                if exists(p):
                    s.remove(p)
            except Exception:
                failures.append(p.rsplit("/", 1)[-1])
        res["cleanup_pending"] = bool(failures)
    try:
        # Validate canonical path before even writing staging files.
        baseline()
        res["preconditions_verified"] = True
        exclusive_write(probe_a, b"new")
        exclusive_write(probe_b, b"old")
        s.posix_rename(probe_a, probe_b)
        if exists(probe_a) or read(probe_b) != b"new":
            raise RuntimeError("atomic replace probe failed")
        s.remove(probe_b)
        res["atomic_replace_verified"] = True
        exclusive_write(staged, data[PATH])
        baseline()
        attempted = True
        res["attempted"] = [PATH]
        s.posix_rename(staged, target)
        if sha(read(target)) != after:
            raise RuntimeError("published page checksum mismatch")
    except Exception as e:
        res["error_type"] = type(e).__name__
        try:
            current = sha(read(target))
        except Exception:
            try:
                s = reconnect()
                res["reconnected"] = True
                current = sha(read(target))
            except Exception:
                res["cleanup_pending"] = bool(created)
                res["outcome_uncertain"] = attempted
                raise RuntimeError("page outcome not independently resolved") from None
        clean()
        if attempted and current == after:
            res["uploaded"] = [{"path": PATH, "sha256": after}]
            return
        res["original_preserved"] = current == before
        # Never overwrite an unknown concurrent or conflicting version.
        raise RuntimeError("guarded page upload refused or incomplete") from None
    clean()
    res["uploaded"] = [{"path": PATH, "sha256": after}]
