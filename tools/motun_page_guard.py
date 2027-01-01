"""Only the public Mótun landing page may be updated, plus NEW pictures in its own folder.
Pictures are named <name>-build<N>[-<width>].webp|jpg and never overwrite a file that is already there."""
import errno, hashlib, re, secrets, stat

PATH = "games/motun/index.html"
MODE = "motun-page-update-v1"
PICTURE = re.compile(r"games/motun/[a-z0-9]+(?:-[a-z0-9]+)*-build[0-9]+(?:-[0-9]+)?\.(?:webp|jpg)")
MAX_PICTURES, MAX_PICTURE_BYTES = 12, 2_000_000

def sha(b):
    return hashlib.sha256(b).hexdigest()

def validate(meta, want):
    expected = meta.get("expected_before")
    if meta.get("mode") != MODE or PATH not in want or not isinstance(expected, dict) or set(expected) != set(want):
        raise ValueError("invalid Mótun page inventory")
    pictures = set(want) - {PATH}
    if len(pictures) > MAX_PICTURES or not all(PICTURE.fullmatch(p) for p in pictures):
        raise ValueError("invalid Mótun picture path")
    if any(expected[p] is not None or want[p]["size"] > MAX_PICTURE_BYTES for p in pictures):
        raise ValueError("pictures must be new and small")
    if not isinstance(expected[PATH], str) or not re.fullmatch(r"[a-f0-9]{64}", expected[PATH]):
        raise ValueError("invalid baseline hash")
    if len(meta["files"]) != len(want):
        raise ValueError("duplicate paths")

def is_picture(path, b):
    if path.endswith(".webp"):
        return b[:4] == b"RIFF" and b[8:12] == b"WEBP"
    return b[:3] == b"\xff\xd8\xff"

def upload(s, root, meta, want, data, res, reconnect):
    """Add the new pictures first, then replace the page that shows them. A picture already there is never touched."""
    validate(meta, want)
    pictures = sorted(set(want) - {PATH})
    if not all(is_picture(p, data[p]) for p in pictures):
        raise ValueError("not a picture")
    def state(path):
        try:
            with s.open(path, "rb") as f:
                return sha(f.read())
        except IOError as e:
            if e.errno == errno.ENOENT:
                return None
            raise
    # Check everything before anything is written. An identical picture may be left from an earlier attempt.
    if state(root + "/" + PATH) != meta["expected_before"][PATH]:
        raise RuntimeError("landing page differs from frozen baseline")
    before = {p: state(root + "/" + p) for p in pictures}
    if any(b not in (None, want[p]["sha256"]) for p, b in before.items()):
        raise RuntimeError("a different picture already has that name")
    added = []
    for p in pictures:
        if before[p] is None:
            with s.open(root + "/" + p, "x+b") as f:   # exclusive: fails if the file appeared meanwhile
                f.write(data[p])
        if state(root + "/" + p) != want[p]["sha256"]:
            raise RuntimeError("picture checksum mismatch")
        added.append({"path": p, "sha256": want[p]["sha256"]})
    res["pictures"] = added
    upload_page(s, root, meta, want, data, res, reconnect)

def upload_page(s, root, meta, want, data, res, reconnect):
    """No delete-then-rename. Probe server atomics, recheck exact baseline, atomically replace one page."""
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
