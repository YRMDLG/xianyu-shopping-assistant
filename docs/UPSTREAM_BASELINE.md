# goofish-cli 固定版本原始基线

> 记录时间：2026-07-11 04:33:00 +08:00  
> 仓库：https://github.com/fancyboi999/goofish-cli.git  
> 固定提交：dd65adff42b31aaa6271069445d9d798dd3f61bd  
> Python：3.12.10  
> 工作目录：系统临时目录（不属于本项目源码）

## 执行命令

- 安装：python -m pip install -e ".[dev]" build
- pytest：python -m pytest -q
- ruff：python -m ruff check src tests
- build：python -m build

## 结果摘要

- 安装退出码：0
- pytest 退出码：1
- ruff 退出码：0
- build 退出码：0

上游命令失败时仍按真实结果保留。本报告只建立参考基线，不把上游失败解释为本项目通过或失败。

### install

- 退出码：0

```text
Obtaining file:///C:/Users/YRMDLG/AppData/Local/Temp/xianyu-shopping-assistant-upstream/goofish-cli
  Installing build dependencies: started
  Installing build dependencies: finished with status 'done'
  Checking if build backend supports build_editable: started
  Checking if build backend supports build_editable: finished with status 'done'
  Getting requirements to build editable: started
  Getting requirements to build editable: finished with status 'done'
  Installing backend dependencies: started
  Installing backend dependencies: finished with status 'done'
  Preparing editable metadata (pyproject.toml): started
  Preparing editable metadata (pyproject.toml): finished with status 'done'
Requirement already satisfied: build in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (1.5.1)
Requirement already satisfied: packaging>=24.0 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from build) (26.2)
Requirement already satisfied: pyproject_hooks in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from build) (1.2.0)
Requirement already satisfied: colorama in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from build) (0.4.6)
Requirement already satisfied: browser-cookie3>=0.20 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from goofish-cli==0.3.0) (0.20.1)
Requirement already satisfied: cryptography>=41.0 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from goofish-cli==0.3.0) (49.0.0)
Requirement already satisfied: loguru>=0.7 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from goofish-cli==0.3.0) (0.7.3)
Requirement already satisfied: mcp>=1.2 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from goofish-cli==0.3.0) (1.28.1)
Requirement already satisfied: playwright>=1.58.0 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from goofish-cli==0.3.0) (1.61.0)
Requirement already satisfied: pydantic>=2.6 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from goofish-cli==0.3.0) (2.13.4)
Requirement already satisfied: pyexecjs>=1.5 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from goofish-cli==0.3.0) (1.5.1)
Requirement already satisfied: pyyaml>=6.0 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from goofish-cli==0.3.0) (6.0.3)
Requirement already satisfied: requests>=2.31 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from goofish-cli==0.3.0) (2.34.2)
Requirement already satisfied: rich>=13.7 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from goofish-cli==0.3.0) (15.0.0)
Requirement already satisfied: tenacity>=8.2 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from goofish-cli==0.3.0) (9.1.4)
Requirement already satisfied: typer>=0.12 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from goofish-cli==0.3.0) (0.26.8)
Requirement already satisfied: websockets>=13 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from goofish-cli==0.3.0) (16.1)
Requirement already satisfied: mypy>=1.10 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from goofish-cli==0.3.0) (2.2.0)
Requirement already satisfied: pytest-asyncio>=0.23 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from goofish-cli==0.3.0) (1.4.0)
Requirement already satisfied: pytest>=8.0 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from goofish-cli==0.3.0) (9.1.1)
Requirement already satisfied: ruff>=0.4 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from goofish-cli==0.3.0) (0.15.21)
Requirement already satisfied: lz4 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from browser-cookie3>=0.20->goofish-cli==0.3.0) (4.4.5)
Requirement already satisfied: pycryptodomex in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from browser-cookie3>=0.20->goofish-cli==0.3.0) (3.23.0)
Requirement already satisfied: shadowcopy in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from browser-cookie3>=0.20->goofish-cli==0.3.0) (0.0.4)
Requirement already satisfied: cffi>=2.0.0 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from cryptography>=41.0->goofish-cli==0.3.0) (2.1.0)
Requirement already satisfied: win32-setctime>=1.0.0 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from loguru>=0.7->goofish-cli==0.3.0) (1.2.0)
Requirement already satisfied: anyio>=4.5 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from mcp>=1.2->goofish-cli==0.3.0) (4.14.1)
Requirement already satisfied: httpx-sse>=0.4 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from mcp>=1.2->goofish-cli==0.3.0) (0.4.3)
Requirement already satisfied: httpx<1.0.0,>=0.27.1 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from mcp>=1.2->goofish-cli==0.3.0) (0.28.1)
Requirement already satisfied: jsonschema>=4.20.0 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from mcp>=1.2->goofish-cli==0.3.0) (4.26.0)
Requirement already satisfied: pydantic-settings>=2.5.2 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from mcp>=1.2->goofish-cli==0.3.0) (2.14.2)
Requirement already satisfied: pyjwt>=2.10.1 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from pyjwt[crypto]>=2.10.1->mcp>=1.2->goofish-cli==0.3.0) (2.13.0)
Requirement already satisfied: python-multipart>=0.0.9 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from mcp>=1.2->goofish-cli==0.3.0) (0.0.32)
Requirement already satisfied: pywin32>=310 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from mcp>=1.2->goofish-cli==0.3.0) (312)
Requirement already satisfied: sse-starlette>=1.6.1 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from mcp>=1.2->goofish-cli==0.3.0) (3.4.5)
Requirement already satisfied: starlette>=0.27 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from mcp>=1.2->goofish-cli==0.3.0) (1.3.1)
Requirement already satisfied: typing-extensions>=4.9.0 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from mcp>=1.2->goofish-cli==0.3.0) (4.16.0)
Requirement already satisfied: typing-inspection>=0.4.1 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from mcp>=1.2->goofish-cli==0.3.0) (0.4.2)
Requirement already satisfied: uvicorn>=0.31.1 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from mcp>=1.2->goofish-cli==0.3.0) (0.51.0)
Requirement already satisfied: mypy_extensions>=1.0.0 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from mypy>=1.10->goofish-cli==0.3.0) (1.1.0)
Requirement already satisfied: pathspec>=1.0.0 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from mypy>=1.10->goofish-cli==0.3.0) (1.1.1)
Requirement already satisfied: librt>=0.12.0 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from mypy>=1.10->goofish-cli==0.3.0) (0.13.0)
Requirement already satisfied: ast-serialize<1.0.0,>=0.6.0 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from mypy>=1.10->goofish-cli==0.3.0) (0.6.0)
Requirement already satisfied: pyee<14,>=13 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from playwright>=1.58.0->goofish-cli==0.3.0) (13.0.1)
Requirement already satisfied: greenlet<4.0.0,>=3.1.1 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from playwright>=1.58.0->goofish-cli==0.3.0) (3.5.3)
Requirement already satisfied: annotated-types>=0.6.0 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from pydantic>=2.6->goofish-cli==0.3.0) (0.7.0)
Requirement already satisfied: pydantic-core==2.46.4 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from pydantic>=2.6->goofish-cli==0.3.0) (2.46.4)
Requirement already satisfied: six>=1.10.0 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from pyexecjs>=1.5->goofish-cli==0.3.0) (1.17.0)
Requirement already satisfied: iniconfig>=1.0.1 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from pytest>=8.0->goofish-cli==0.3.0) (2.3.0)
Requirement already satisfied: pluggy<2,>=1.5 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from pytest>=8.0->goofish-cli==0.3.0) (1.6.0)
Requirement already satisfied: pygments>=2.7.2 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from pytest>=8.0->goofish-cli==0.3.0) (2.20.0)
Requirement already satisfied: charset_normalizer<4,>=2 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from requests>=2.31->goofish-cli==0.3.0) (3.4.9)
Requirement already satisfied: idna<4,>=2.5 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from requests>=2.31->goofish-cli==0.3.0) (3.18)
Requirement already satisfied: urllib3<3,>=1.26 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from requests>=2.31->goofish-cli==0.3.0) (2.7.0)
Requirement already satisfied: certifi>=2023.5.7 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from requests>=2.31->goofish-cli==0.3.0) (2026.6.17)
Requirement already satisfied: markdown-it-py>=2.2.0 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from rich>=13.7->goofish-cli==0.3.0) (4.2.0)
Requirement already satisfied: shellingham>=1.3.0 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from typer>=0.12->goofish-cli==0.3.0) (1.5.4)
Requirement already satisfied: annotated-doc>=0.0.2 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from typer>=0.12->goofish-cli==0.3.0) (0.0.4)
Requirement already satisfied: pycparser in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from cffi>=2.0.0->cryptography>=41.0->goofish-cli==0.3.0) (3.0)
Requirement already satisfied: httpcore==1.* in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from httpx<1.0.0,>=0.27.1->mcp>=1.2->goofish-cli==0.3.0) (1.0.9)
Requirement already satisfied: h11>=0.16 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from httpcore==1.*->httpx<1.0.0,>=0.27.1->mcp>=1.2->goofish-cli==0.3.0) (0.16.0)
Requirement already satisfied: attrs>=22.2.0 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from jsonschema>=4.20.0->mcp>=1.2->goofish-cli==0.3.0) (26.1.0)
Requirement already satisfied: jsonschema-specifications>=2023.03.6 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from jsonschema>=4.20.0->mcp>=1.2->goofish-cli==0.3.0) (2025.9.1)
Requirement already satisfied: referencing>=0.28.4 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from jsonschema>=4.20.0->mcp>=1.2->goofish-cli==0.3.0) (0.37.0)
Requirement already satisfied: rpds-py>=0.25.0 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from jsonschema>=4.20.0->mcp>=1.2->goofish-cli==0.3.0) (2026.6.3)
Requirement already satisfied: mdurl~=0.1 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from markdown-it-py>=2.2.0->rich>=13.7->goofish-cli==0.3.0) (0.1.2)
Requirement already satisfied: python-dotenv>=0.21.0 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from pydantic-settings>=2.5.2->mcp>=1.2->goofish-cli==0.3.0) (1.2.2)
Requirement already satisfied: click>=7.0 in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from uvicorn>=0.31.1->mcp>=1.2->goofish-cli==0.3.0) (8.4.2)
Requirement already satisfied: wmi in c:\users\yrmdlg\appdata\local\temp\xianyu-shopping-assistant-upstream\goofish-cli\.venv\lib\site-packages (from shadowcopy->browser-cookie3>=0.20->goofish-cli==0.3.0) (1.5.1)
Building wheels for collected packages: goofish-cli
  Building editable for goofish-cli (pyproject.toml): started
  Building editable for goofish-cli (pyproject.toml): finished with status 'done'
  Created wheel for goofish-cli: filename=goofish_cli-0.3.0-py3-none-any.whl size=68659 sha256=07a2ea688b11afb2a9351c9acb85b3b7017c129dd790af055e489d540e079826
  Stored in directory: C:\Users\YRMDLG\AppData\Local\Temp\pip-ephem-wheel-cache-4vju5vi5\wheels\42\3e\9b\5faf9a0f3c050204282617628596e211a5a13aa611528adb40
Successfully built goofish-cli
Installing collected packages: goofish-cli
  Attempting uninstall: goofish-cli
    Found existing installation: goofish-cli 0.3.0
    Uninstalling goofish-cli-0.3.0:
      Successfully uninstalled goofish-cli-0.3.0
Successfully installed goofish-cli-0.3.0
```
### pytest

- 退出码：1

```text
........................................................................ [ 60%]
...................F....F......................                          [100%]
================================== FAILURES ===================================
______________________ test_load_bootstraps_when_missing ______________________

fake_cookies_path = WindowsPath('C:/Users/YRMDLG/AppData/Local/Temp/pytest-of-YRMDLG/pytest-1/test_load_bootstraps_when_miss0/cookies.json')
monkeypatch = <_pytest.monkeypatch.MonkeyPatch object at 0x0000000005450F80>

    def test_load_bootstraps_when_missing(fake_cookies_path, monkeypatch):
        """cookies.json 不存在 → 自动从浏览器抓 → 写盘，下次直接读。"""
        fake = {"unb": "U2", "_m_h5_tk": "T_99_1", "tracknick": "nick2"}
        called = {"n": 0}
    
        def fake_bootstrap():
            called["n"] += 1
            return "edge", fake
        monkeypatch.setattr(session_mod, "_bootstrap_from_browser", fake_bootstrap)
    
        s = session_mod.Session.load()
        assert s.unb == "U2"
        assert called["n"] == 1
        # 写盘了（加密格式）
        assert fake_cookies_path.exists()
        data = decrypt_cookies(fake_cookies_path.read_bytes())
        assert data["unb"] == "U2"
        # 文件权限 0o600
>       assert (fake_cookies_path.stat().st_mode & 0o777) == 0o600
E       AssertionError: assert (33206 & 511) == 384
E        +  where 33206 = os.stat_result(st_mode=33206, st_ino=9570149208940732, st_dev=4924374662829612612, st_nlink=1, st_uid=0, st_gid=0, st_size=164, st_atime=1783715567, st_mtime=1783715567, st_ctime=1783715567).st_mode
E        +    where os.stat_result(st_mode=33206, st_ino=9570149208940732, st_dev=4924374662829612612, st_nlink=1, st_uid=0, st_gid=0, st_size=164, st_atime=1783715567, st_mtime=1783715567, st_ctime=1783715567) = stat()
E        +      where stat = WindowsPath('C:/Users/YRMDLG/AppData/Local/Temp/pytest-of-YRMDLG/pytest-1/test_load_bootstraps_when_miss0/cookies.json').stat

tests\test_session_bootstrap.py:67: AssertionError
---------------------------- Captured stderr call -----------------------------
2026-07-11 04:32:47.360 | INFO     | goofish_cli.core.session:_load_or_bootstrap_cookies:113 - 已从 edge 自动导入登录态 → C:\Users\YRMDLG\AppData\Local\Temp\pytest-of-YRMDLG\pytest-1\test_load_bootstraps_when_miss0\cookies.json
_______________________ test_write_cookies_json_format ________________________

tmp_path = WindowsPath('C:/Users/YRMDLG/AppData/Local/Temp/pytest-of-YRMDLG/pytest-1/test_write_cookies_json_format0')

    def test_write_cookies_json_format(tmp_path):
        """write_cookies_json 应写加密格式，解密后内容正确。"""
        target = tmp_path / "out.json"
        session_mod.write_cookies_json(target, {"a": "1", "b": "2"})
        raw = target.read_bytes()
        # 加密文件不应是明文 JSON
        with pytest.raises((json.JSONDecodeError, UnicodeDecodeError)):
            json.loads(raw)
        # 解密后内容正确
        data = decrypt_cookies(raw)
        assert data == {"a": "1", "b": "2"}
>       assert (target.stat().st_mode & 0o777) == 0o600
E       AssertionError: assert (33206 & 511) == 384
E        +  where 33206 = os.stat_result(st_mode=33206, st_ino=9570149208943071, st_dev=4924374662829612612, st_nlink=1, st_uid=0, st_gid=0, st_size=120, st_atime=1783715568, st_mtime=1783715568, st_ctime=1783715568).st_mode
E        +    where os.stat_result(st_mode=33206, st_ino=9570149208943071, st_dev=4924374662829612612, st_nlink=1, st_uid=0, st_gid=0, st_size=120, st_atime=1783715568, st_mtime=1783715568, st_ctime=1783715568) = stat()
E        +      where stat = WindowsPath('C:/Users/YRMDLG/AppData/Local/Temp/pytest-of-YRMDLG/pytest-1/test_write_cookies_json_format0/out.json').stat

tests\test_session_bootstrap.py:143: AssertionError
=========================== short test summary info ===========================
FAILED tests/test_session_bootstrap.py::test_load_bootstraps_when_missing - A...
FAILED tests/test_session_bootstrap.py::test_write_cookies_json_format - Asse...
2 failed, 117 passed in 12.68s
```
### ruff

- 退出码：0

```text
All checks passed!
```
### build

- 退出码：0

```text
Successfully built goofish_cli-0.3.0.tar.gz and goofish_cli-0.3.0-py3-none-any.whl
* Creating isolated environment: venv+pip...
* Installing packages in isolated environment:
  - hatchling
* Getting build dependencies for sdist...
* Installed build dependency versions:
  - hatchling==1.31.0
* Building sdist...
* Building wheel from sdist
* Creating isolated environment: venv+pip...
* Installing packages in isolated environment:
  - hatchling
* Getting build dependencies for wheel...
* Installed build dependency versions:
  - hatchling==1.31.0
* Building wheel...
```