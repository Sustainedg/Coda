"""在 Coda 仓库根目录用 backend/.venv/bin/python 调用。仅输出审查观测值。"""
import os
import sys
import shutil
import subprocess
import tempfile
from pathlib import Path

root = Path.cwd()
here = Path(__file__).resolve().parent
if not (root / 'backend/tests/test_mcp_rework.py').exists():
    sys.exit('请在本次复审对应的 Coda 仓库根目录运行')
with tempfile.TemporaryDirectory(prefix='coda-mcp-review-') as work:
    paths = [root/'backend', root/'backend/tests', root/'scripts']
    env = dict(PATH=os.environ['PATH'], HOME=work, CODEX_HOME=work,
               PYTHONPATH=os.pathsep.join(map(str,paths)), CODA_DATA_DIR=work+'/data',
               CODA_DATABASE_URL='sqlite+aiosqlite:///'+work+'/data/db.sqlite',
               CODA_WORKSPACE_DIR=work+'/workspaces', CODA_REVIEW_TMP=os.path.realpath(work),
               PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1')
    for filename in ['mountcheck.py', 'reproduce.py', 'edges.py', 'positive.py', 'check.py']:
        if filename == 'check.py':
            if '--codex' not in sys.argv or not shutil.which('codex'):
                print('跳过 Codex 真机枚举。需要本地已安装 CLI 和 --codex 选项。')
                continue
            subprocess.run(['codex','--version'],cwd=work,env=env,timeout=10,check=True)
        print('——',filename,flush=True)
        subprocess.run([sys.executable,str(here/filename)],cwd=work,env=env,timeout=50,check=True)
