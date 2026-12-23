#!/usr/bin/env python3
"""GitHub Actions runner 2.337.0 専用。Linux x64 / ARM64、標準の systemd サービス向け。
runner の設置先に移動し、サービスと同じ一般ユーザーで実行する。Python 3.9+、curl、GNU tar が必要。

  python3 -I ~/runner-upgrade.py check
  python3 -I ~/runner-upgrade.py prepare 2.339.1
  # 対象 Org のダウンロード画面が 2.338.2 なら、以下も含めて 2.338.2 に変更。
  # 新規ジョブを控え、対象が Idle で更新中でもないことを確認してから停止する。
  sudo ./svc.sh stop
  python3 -I ~/runner-upgrade.py apply 2.339.1
  # 成功を確認後
  sudo ./svc.sh start
  sudo ./svc.sh status
  # 対象のジョブで Runner name と Current runner version を確認する。

手動で元のファイルに戻す場合のみ、ジョブがない状態で以下を実施する。
  sudo ./svc.sh stop
  python3 -I ~/runner-upgrade.py rollback
  sudo ./svc.sh start
旧版が期限切れの場合は戻してもジョブは再開できない。更新後に自動更新された場合も戻さない。
サービスの操作・登録・設定変更は行わない。認証ファイル、.env、_diag、_work は入れ替えない。
対象は標準配布物。独自に変更したファイルや追加ツールがある場合は差分を別途確認する。
check は Runner.Listener --version を呼ぶため通常の診断ログが増えることがある。
prepare は公式アーカイブを .runner-upgrade/ に保存。外部通信が制限される場合は
同ディレクトリ (所有者本人、権限 700) に同名の公式 tar.gz を事前に置いてもよい。
apply は保存済みアーカイブを再検証。元のファイルは .runner-upgrade/previous に退避する。
確認が終わるまで退避先と既存の bin.旧版 / externals.旧版 を保存する。
"""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import pwd
import re
import shutil
import subprocess
import sys
import tempfile

# 公式の SHA-256 掲載元 https://github.com/actions/runner/releases/tag/v<VERSION>
HASHES = {
    "2.339.1": {
        "x64":   "54f810059f43463d2caf9d57fec2fc04fab8f57fd207c6d77be57ff7f07ba11f",
        "arm64": "e281e58381a03c67a5f4387b0323ac57c879e24872a46e14570b1ef0690f49d0",
    },
    "2.338.2": {
        "x64":   "baebf204307bac6193480852732f0aba2ae97b6c5597c244f4d5558390147c40",
        "arm64": "670adb2f268fe21dcbb58b3db0e0aa9d5b3bddfe2c651481336e561ff86de945",
    },
}
ROOT = Path.cwd()
CACHE = ROOT / ".runner-upgrade"
OLD = CACHE / "previous"
ORIGIN = "2.337.0"
ARCH = {"x86_64": "x64", "aarch64": "arm64"}.get(platform.machine())
CORE = {"bin", "externals", "runsvc.sh"}
SCRIPT = re.compile(r"[a-zA-Z0-9_-]+\.sh(?:\.template)?")

def require(condition, message):
    if not condition:
        raise RuntimeError(message)

def output(*args, cwd=ROOT):
    return subprocess.check_output(args, cwd=cwd, text=True, timeout=45).strip()

def version(folder):
    result = output("./bin/Runner.Listener", "--version", cwd=folder)
    require(re.fullmatch(r"\d+\.\d+\.\d+", result), "バージョンを判定できません。")
    return result

def service():
    name = Path(".service").read_text().strip()
    require(re.fullmatch(r"actions\.runner\.[A-Za-z0-9_.@:\\-]+\.service", name),
            "標準の actions.runner.*.service を確認できません。")
    result = output("systemctl", "show", name, "--no-pager",
                    "--property=LoadState,ActiveState,User,WorkingDirectory,ExecStart,MainPID")
    info = dict(line.split("=", 1) for line in result.splitlines() if "=" in line)
    require(info.get("LoadState") == "loaded", "対象サービスを読み込めません。")
    require(info.get("WorkingDirectory") and Path(info["WorkingDirectory"]).resolve() == ROOT,
            "systemd の WorkingDirectory と現在地が違います。")
    require("path=" + str(ROOT / "runsvc.sh") + " " in info.get("ExecStart", ""),
            "標準の runsvc.sh が ExecStart に指定されていません。")
    require(info.get("User") in (pwd.getpwuid(os.getuid()).pw_name, str(os.getuid())),
            "サービスの実行ユーザーに切り替えてください。")
    return name, info

def settings():
    paths = [p for p in (Path(".runner"), Path(".runner_migrated")) if p.is_file()]
    require(paths, "runner の設置ディレクトリで実行してください。")
    for path in paths:
        obj = json.loads(path.read_text(encoding="utf-8-sig"))
        flags = {k.lower(): v for k, v in obj.items()}
        disabled = flags.get("disableupdate", False)
        require(isinstance(disabled, bool), "disableUpdate の値を確認してください。")
        flag = str(disabled).lower() if "disableupdate" in flags else "省略 (既定値 false)"
        print(f"{path}  disableUpdate={flag}")
        require(not flags.get("ephemeral"), "一時 runner は生成元のイメージを更新してください。")

def diagnostics():
    logs = sorted(Path("_diag").glob("Runner_*.log*"))
    if logs:
        print(f"Runner ログ {len(logs)} 件  {logs[0].name} ～ {logs[-1].name}")
    else:
        print("Runner ログなし。設置先とログの保管期間を確認してください。")
    last = {}
    patterns = {"更新通知": "refresh message received", "更新処理": "selfupdater",
                "適用処理": "update script start running", "移行設定での接続": "successfully created session with migrated settings"}
    for path in logs:
        if not path.is_file() or path.is_symlink() or path.suffix != ".log":
            continue
        with path.open(errors="replace") as log:
            for n, line in enumerate(log, 1):
                low = line.lower()
                for label, key in patterns.items():
                    if key in low:
                        last[label] = f"{path.name} 行 {n}"
    for label in patterns:
        print(f"{label}  {last.get(label, '保存済みの非圧縮ログには記録なし')}")
    updates = sorted(Path("_diag").glob("SelfUpdate*"))
    print("SelfUpdate ファイル  " + (updates[-1].name if updates else "なし"))
    print("空き容量 %.1f GiB" % (shutil.disk_usage(ROOT).free / 2**30))

def stopped():
    _, info = service()
    require(info.get("ActiveState") == "inactive" and info.get("MainPID") == "0",
            "対象サービスが停止していません。Idle を確認後に停止してください。")
    bins = (ROOT / "bin").resolve()
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            exe = Path(os.readlink(proc / "exe"))
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        if exe.name.startswith(("Runner.Listener", "Runner.Worker")):
            require(exe.parent != bins, "対象の runner プロセスが残っています。")

def verify(archive, target):
    require(not archive.is_symlink() and archive.is_file(), "先に prepare を実行してください。")
    h = hashlib.sha256()
    with archive.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    require(h.hexdigest() == HASHES[target][ARCH],
            "SHA-256 不一致。使用せず、取得元と保存ファイルを確認してください。")
    print(f"SHA-256 照合成功  {target} / {ARCH}")

def extract(target, temp, download):
    file = f"actions-runner-linux-{ARCH}-{target}.tar.gz"
    archive = CACHE / file
    if download and not os.path.lexists(archive):
        url = f"https://github.com/actions/runner/releases/download/v{target}/{file}"
        print(f"取得中  {url}", flush=True)
        part = temp / "package.part"
        subprocess.run(["curl", "-q", "--fail", "--location", "--show-error", "--silent",
                        "--proto", "=https", "--proto-redir", "=https", "--retry", "2",
                        "--connect-timeout", "15", "--max-time", "600", "-o", str(part), url], check=True)
        verify(part, target)
        part.rename(archive)
    else:
        verify(archive, target)
    stage = temp / "new"
    stage.mkdir()
    subprocess.run(["tar", "--no-same-owner", "-xzf", str(archive), "-C", str(stage)],
                   check=True, env={k: v for k, v in os.environ.items() if k != "TAR_OPTIONS"})
    for f in ("bin/Runner.Listener", "bin/runsvc.sh", "externals/node24/bin/node", "run.sh", "config.sh"):
        require((stage / f).is_file(), f"展開先に {f} がありません。")
    new_service = stage / "bin/runsvc.sh"
    current = ROOT / "runsvc.sh"
    require(not current.is_symlink() and current.is_file(), "標準の runsvc.sh を確認してください。")
    normalized = current.read_bytes().replace(b'nodever="node20"', b'nodever="node24"')
    require(normalized == new_service.read_bytes(), "独自の runsvc.sh の可能性があります。差分を確認してください。")
    shutil.copyfile(new_service, stage / "runsvc.sh")
    (stage / "runsvc.sh").chmod(0o755)
    require(version(stage) == target, "展開先のバージョンが不正です。")
    require(output("./externals/node24/bin/node", "--version", cwd=stage).startswith("v24."),
            "同梱の Node.js 24 が起動できません。")
    return stage

def is_payload(name):
    return name in CORE or (SCRIPT.fullmatch(name) and name != "svc.sh")

def switch(source, dest, names, expected):
    # 同一ファイルシステム内でリンク自体を移動する。失敗したら完了済みの移動を逆順に戻す。
    stopped()
    dest.mkdir(mode=0o700)
    undo = []
    try:
        for name in names:
            require(is_payload(name), "想定外のファイル名です。")
            live = ROOT / name
            if os.path.lexists(live):
                live.rename(dest / name)
                undo.append((dest / name, live))
            if os.path.lexists(source / name):
                (source / name).rename(live)
                undo.append((live, source / name))
        require(version(ROOT) == expected, "切り替え後のバージョンが不正です。")
    except BaseException:
        print("切り替えを中断しました。移動済みのファイルを元に戻します。", file=sys.stderr)
        for here, there in reversed(undo):
            here.rename(there)
        dest.rmdir()
        raise

def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", nargs="?", default="check", choices=["check","prepare","apply","rollback"])
    parser.add_argument("target", nargs="?", choices=sorted(HASHES))
    args = parser.parse_args()
    require(bool(args.target) == (args.action in ("prepare", "apply")), "prepare / apply のみ更新先の指定が必要です。")
    require(os.geteuid() != 0, "sudo を付けずにサービス実行ユーザーで実行してください。")
    require(sys.platform == "linux" and ARCH, "Linux x64 / ARM64 専用です。")
    settings()
    if args.action == "check":
        diagnostics()
    name, info = service()
    print(f"{name}  {info['ActiveState']}  {ROOT}")
    if args.action == "check":
        print("現在のファイルのバージョン  " + version(ROOT))
        return
    CACHE.mkdir(mode=0o700, exist_ok=True)
    st = CACHE.lstat()
    require(not CACHE.is_symlink() and CACHE.is_dir() and st.st_uid == os.getuid() and not st.st_mode & 0o077,
            ".runner-upgrade は本人だけがアクセスできる実ディレクトリにしてください。")
    with (CACHE / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.action == "rollback":
            stopped()
            require(OLD.is_dir() and not OLD.is_symlink(), "復旧用の保存データがありません。")
            meta = json.loads((CACHE / "manifest.json").read_text())
            names = meta["names"]
            require(CORE <= set(names) and all(is_payload(n) for n in names), "退避記録が不正です。")
            require(all(os.path.lexists(OLD / n) for n in CORE), "旧版のファイルが不足しています。")
            require((ROOT / "bin/Runner.Listener").stat().st_ino == meta["inode"] and
                    not (ROOT / "bin").is_symlink(), "更新後に別の変更があります。手動で確認してください。")
            switch(OLD, CACHE / "reverted", names, ORIGIN)
            print("元のファイルを復元しました。期限切れ後の旧版はジョブを受けられません。")
            return
        require(not os.path.lexists(OLD), "退避済みのデータがあります。上書きしません。")
        if args.action == "apply":
            stopped()
        require(version(ROOT) == ORIGIN, f"{ORIGIN} からの更新専用です。現在の版を再確認してください。")
        with tempfile.TemporaryDirectory(dir=CACHE) as tmp:
            stage = extract(args.target, Path(tmp), args.action == "prepare")
            names = sorted(p.name for p in stage.iterdir() if is_payload(p.name))
            if args.action == "prepare":
                print("事前確認成功。サービスは操作していません。Idle を確認して停止後、apply を実行できます。")
                return
            require(version(ROOT) == ORIGIN, "準備中にバージョンが変わりました。")
            meta = {"names": names, "inode": (stage / "bin/Runner.Listener").stat().st_ino, "version": args.target}
            manifest = Path(tmp) / "manifest"
            manifest.write_text(json.dumps(meta))
            manifest.replace(CACHE / "manifest.json")
            switch(stage, OLD, names, args.target)
            print(f"{args.target} へ切り替えました。退避先 {OLD}")
            print("sudo ./svc.sh start で起動し、対象 runner のジョブで動作確認してください。")

if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyError) as error:
        sys.exit(f"処理中断  {error}")
