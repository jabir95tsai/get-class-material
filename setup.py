"""Choose the launchers per platform; everything else is in pyproject.toml.

On Windows pip turns entry points into unsigned exes, which Application Control blocks,
so Windows gets the .cmd files in bin/ instead.
"""
import os
import sysconfig

from setuptools import setup

COMMANDS = {
    "get-class-material": "ntu_cool_materials.startup:pick_main",
    "ntu-cool-gcm": "ntu_cool_materials.startup:pick_main",
    "ntu-cool-materials": "ntu_cool_materials.startup:main",
    "ntu-cool-session": "ntu_cool_materials.browser_session:main",
    "ntu-cool-video": "ntu_cool_materials.cool_video:main",
    "youtube-cookies": "ntu_cool_materials.youtube_cookies:main",
}

# publish.yml sets GCM_WINDOWS_WHEEL (e.g. win_amd64) to build the Windows wheels on Linux.
windows = os.environ.get("GCM_WINDOWS_WHEEL") or (sysconfig.get_platform() if os.name == "nt" else None)
if windows:
    setup(
        scripts=[f"bin/{name}{ext}" for name in COMMANDS for ext in ("", ".cmd")],
        options={"bdist_wheel": {"plat_name": windows}},
    )
else:
    setup(entry_points={"console_scripts": [f"{name} = {target}" for name, target in COMMANDS.items()]})
