"""Check an approved animation program and retain one private preview per revision.

Only the reviewed package and a clean Python environment enter the render process.
No social network client, production queue or publishing credentials are used.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess as sp
import sys
import tempfile
import time

HEAD = "refs/heads/preview/"
MAX_BYTES = 20_000_000


def fingerprint(folder):
    if folder.is_symlink() or not folder.is_dir() or not (folder / "episode.py").is_file():
        raise ValueError("missing package")
    h = hashlib.sha256()
    for p in sorted(folder.iterdir()):
        if p.is_symlink() or not p.is_file() or not re.fullmatch(r"[a-z][a-z0-9_]*\.py", p.name):
            raise ValueError("invalid package member")
        h.update(p.name.encode() + b"\0" + hashlib.sha256(p.read_bytes()).digest())
    return h.hexdigest()


def choose(root, completed):
    if root.is_symlink() or (root / "queue.json").is_symlink():
        raise ValueError("invalid manifest path")
    for row in json.loads((root / "queue.json").read_text()):
        if row.get("approved") is not True:
            continue
        if (not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,55}", row["id"])
                or type(row["seconds"]) is not int or not 1 <= row["seconds"] <= 120
                or not re.fullmatch(r"[0-9a-f]{64}", row["digest"])):
            raise ValueError("invalid package description")
        if row["digest"] in completed:
            continue
        if fingerprint(root / row["id"]) != row["digest"]:
            raise ValueError("changed program requires review")
        return row
    return None


def environment(work):
    return {"HOME": str(work), "TMPDIR": str(work), "LANG": "C.UTF-8",
            "PATH": "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin",
            "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1", "PYTHONDONTWRITEBYTECODE": "1"}


def validate(p, seconds):
    if p.is_symlink() or not p.is_file() or not 0 < p.stat().st_size <= MAX_BYTES:
        raise ValueError("no valid preview")
    probe = sp.check_output(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(p)],
                            timeout=30, stderr=sp.DEVNULL)
    v, a = json.loads(probe)["streams"]
    if (v["codec_name"] != "h264" or v["pix_fmt"] != "yuv420p" or v["width"] != 720
            or v["height"] != 1280 or v["r_frame_rate"] != "24/1" or int(v["nb_frames"]) != 24 * seconds
            or a["channels"] != 2 or a["codec_name"] != "aac"
            or any(abs(float(s["duration"]) - seconds) > .06 for s in (v, a))):
        raise ValueError("media checks failed")
    sp.run(["ffmpeg", "-v", "error", "-nostdin", "-xerror", "-i", str(p), "-f", "null", "-"],
           check=True, timeout=180, capture_output=True)
    return {"bytes": p.stat().st_size, "frames": int(v["nb_frames"]), "seconds": seconds,
            "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}


def render(source, work):
    # Copy individual approved sources. Never copy the checkout or Git configuration.
    for file in source.iterdir():
        shutil.copyfile(file, work / file.name)
        (work / file.name).chmod(0o644)
    if sys.platform == "darwin":
        args = ["/usr/bin/sandbox-exec", "-p", "(version 1) (allow default) (deny network*)", sys.executable]
    elif sys.platform.startswith("linux"):
        # The build process has a private network namespace and an unprivileged UID.
        work.chmod(0o755)
        output = work / "output"
        output.mkdir()
        sp.run(["sudo", "-n", "chgrp", "nogroup", str(output)], check=True, capture_output=True)
        # Keep the runner as owner so it can clean up after the isolated child.
        output.chmod(0o770)
        args = ["sudo", "-n", "unshare", "--net", "--", "setpriv", "--reuid=nobody", "--regid=nogroup",
                "--clear-groups", "--no-new-privs", "/usr/bin/env", "-i",
                *[k+"="+v for k,v in environment(output).items()], "/usr/bin/python3"]
    else:
        raise ValueError("offline sandbox unavailable")
    output = work / "output"
    output.mkdir(exist_ok=True)
    movie = output / "preview.mp4"
    sp.run(args + ["-s", "-B", str(work / "episode.py"), "--output", str(movie)],
           cwd=output, env=environment(output), check=True, timeout=900,
           stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=sp.DEVNULL)
    return movie


def git(repo, *args, data=None):
    return sp.run(["git", *args], cwd=repo, input=data, check=True, capture_output=True,
                  timeout=120).stdout.decode().strip()


def completed(repo):
    records = git(repo, "ls-remote", "--heads", "origin", HEAD + "*")
    return {row.split()[1][len(HEAD):] for row in records.splitlines()}


def save(repo, movie, report):
    # Each revision has an independent branch. Never pull finished videos onto
    # the runner or a user's normal main-only state checkout. No force pushes.
    entries = []
    for name, data in [("preview.mp4", movie.read_bytes()),
                       ("report.json", (json.dumps(report, indent=2) + "\n").encode())]:
        oid = git(repo, "hash-object", "-w", "--stdin", data=data)
        entries.append(f"100644 blob {oid}\t{name}\n")
    tree = git(repo, "mktree", data="".join(entries).encode())
    commit = git(repo, "-c", "user.name=Preview check", "-c", "user.email=actions@users.noreply.github.com",
                 "commit-tree", tree, "-m", "Validated preview\n\nCo-Authored-By: Codex (Astra 6.3) <noreply@openai.com>")
    ref = HEAD + report["digest"]
    git(repo, "push", "-q", "origin", commit + ":" + ref)
    if git(repo, "ls-remote", "--heads", "origin", ref).split()[0] != commit:
        raise ValueError("could not confirm delivery")


def can_save(event, ref, dry):
    return event in {"schedule", "workflow_dispatch"} and ref == "refs/heads/main" and dry == "false"


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--fingerprint", type=Path)
    ap.add_argument("--check-pending", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--state", type=Path, default=Path("state"))
    ap.add_argument("--local", type=Path, help="offline test only, destination must be new")
    args = ap.parse_args()
    if args.fingerprint:
        print(fingerprint(args.fingerprint))
        return
    repo = args.state.resolve()
    root = repo / "animation"
    row = choose(root, set() if args.local else completed(repo))
    if args.check_pending:
        print("yes" if row else "no")
        return
    if not row:
        print("No pending revisions.")
        return
    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="art-build-", dir="/tmp") as folder:
        movie = render(root / row["id"], Path(folder))
        report = dict(validate(movie, row["seconds"]), digest=row["digest"], id=row["id"],
                      build_seconds=round(time.monotonic()-start, 2))
        if args.local:
            with args.local.open("xb") as dst, movie.open("rb") as src:
                shutil.copyfileobj(src, dst)
            print(json.dumps(report))
        elif not args.dry_run and can_save(os.getenv("GITHUB_EVENT_NAME"), os.getenv("GITHUB_REF"), os.getenv("DRY_RUN")):
            save(repo, movie, report)
            print("Private preview verified.")
        else:
            print("Dry run passed. No remote output.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Public workflow logs must never include scene text, private URLs or program output.
        print("Preview check failed:", type(exc).__name__, file=sys.stderr)
        if "--local" in sys.argv:
            raise
        sys.exit(1)
