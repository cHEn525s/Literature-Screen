"""Create the shared Windows venv with the worker PID preserved."""
import os
import shutil
import sys
import venv
from pathlib import Path


class DesktopEnv(venv.EnvBuilder):
    def setup_python(self, context):
        super().setup_python(context)
        # The standard Windows venv redirector starts a child interpreter. The
        # existing workbench binds a worker receipt to the PID returned by Popen.
        # Run the base CPython binary directly; pyvenv.cfg still isolates packages.
        base = Path(context.python_dir)
        scripts = Path(context.bin_path)
        for pattern in ("python*.dll", "vcruntime*.dll", "python.exe", "pythonw.exe"):
            for file in base.glob(pattern):
                shutil.copy2(file, scripts / file.name)


if __name__ == "__main__":
    if os.name != "nt" or sys.prefix != sys.base_prefix:
        raise SystemExit("请在 Windows 使用基础 Python 解释器创建桌面环境。")
    DesktopEnv(with_pip=True).create(Path(__file__).resolve().parents[1] / ".venv")
