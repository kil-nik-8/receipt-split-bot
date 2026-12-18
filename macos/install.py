"""Install the code, staged Python and weights in a private per-user directory."""
from pathlib import Path
import argparse
import json
import os
import plistlib
import re
import shutil
import stat
import subprocess

from receiptbot.models import WEIGHTS, checksum

ROOT = Path.home() / "Library/Application Support/ReceiptSplitBot"
LABEL = "io.github.kil-nik-8.receipt-split-bot"
PLIST = Path.home() / f"Library/LaunchAgents/{LABEL}.plist"


def stage(runtime, models, name):
    if not re.fullmatch(r"[a-zA-Z0-9_]{3,64}", name):
        raise SystemExit("Некорректное имя бота.")
    if runtime and not (runtime / "bin/python3").is_file():
        raise SystemExit("Отсутствует исполняемый Python.")
    for key, (_, _, digest) in WEIGHTS.items():
        if checksum(models / (key + ".onnx")) != digest:
            raise SystemExit("Ошибка контрольной суммы модели.")
    os.umask(0o077)
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    if ROOT.is_symlink() or ROOT.stat().st_uid != os.getuid():
        raise SystemExit("Небезопасный путь установки.")
    ROOT.chmod(0o700)
    config = ROOT / "config.json"
    if config.exists() and json.loads(config.read_text())["username"] != name:
        raise SystemExit("В этом каталоге уже настроен другой бот.")
    config.write_text(json.dumps({"username": name}))
    (ROOT / "data").mkdir(exist_ok=True)
    (ROOT / "models").mkdir(exist_ok=True)
    for key in WEIGHTS:
        filename = key + ".onnx"
        shutil.copyfile(models / filename, ROOT / "models" / filename)
    if not (ROOT / "runtime").exists():
        if runtime:
            shutil.copytree(runtime, ROOT / "runtime")
        else:
            import venv
            venv.EnvBuilder(with_pip=True).create(ROOT / "runtime")
            requirements = Path(__file__).resolve().parents[1] / "requirements.txt"
            subprocess.run([ROOT / "runtime/bin/python3", "-m", "pip", "install",
                            "-r", requirements], check=True)
    for package in ("macos", "receiptbot"):
        (ROOT / package).mkdir(exist_ok=True)
        for src in (Path(__file__).resolve().parents[1] / package).glob("*.py"):
            shutil.copyfile(src, ROOT / package / src.name)
    executable = ROOT / "runtime/bin/python3"
    subprocess.run([executable, "-sEB", "-c",
                    "from macos.service import LocalBot; from receiptbot.ocr import Scanner; Scanner()"],
                   check=True, cwd=ROOT, env={"PATH": "/usr/bin:/bin", "HOME": str(Path.home())})
    print("Комплект бота и модели проверены.")


def register():
    if not (ROOT / "config.json").exists():
        raise SystemExit("Сначала установите файлы.")
    target = f"gui/{os.getuid()}"
    if PLIST.exists():
        spec = plistlib.loads(PLIST.read_bytes())
        if spec.get("WorkingDirectory") != str(ROOT):
            raise SystemExit("Имя службы занято.")
    spec = {
        "Label": LABEL, "WorkingDirectory": str(ROOT),
        "ProgramArguments": [str(ROOT / "runtime/bin/python3"), "-sEB", "-m", "macos.service"],
        "RunAtLoad": True, "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 30, "ProcessType": "Background",
        "StandardOutPath": "/dev/null", "StandardErrorPath": "/dev/null",
    }
    PLIST.parent.mkdir(exist_ok=True)
    PLIST.write_bytes(plistlib.dumps(spec))
    PLIST.chmod(stat.S_IRUSR | stat.S_IWUSR)
    subprocess.run(["/usr/bin/plutil", "-lint", str(PLIST)], check=True)
    if subprocess.run(["/bin/launchctl", "print", f"{target}/{LABEL}"], capture_output=True).returncode == 0:
        subprocess.run(["/bin/launchctl", "bootout", f"{target}/{LABEL}"], check=True)
    subprocess.run(["/bin/launchctl", "bootstrap", target, str(PLIST)], check=True)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--register", action="store_true")
    cli.add_argument("--runtime", type=Path)
    cli.add_argument("--models", type=Path)
    cli.add_argument("--username")
    args = cli.parse_args()
    if args.register:
        register()
    elif args.username and args.models:
        stage(args.runtime, args.models, args.username)
    else:
        cli.error("Use --register or --username NAME --models DIRECTORY [--runtime DIRECTORY]")
