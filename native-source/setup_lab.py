"""Create "Shapr3D Native Lab": a separate, isolated copy of your installed Shapr3D with the bridge.

The installed app is only read. Run once:  .venv/bin/python native-source/setup_lab.py
Options: --app PATH (default /Applications/Shapr3D.app), --black-sections (solid black section cuts).
"""
from pathlib import Path
import argparse, json, platform, plistlib, re, subprocess, sys

from lab_paths import LAB_ROOT, BUNDLE_ID, APP, EXECUTABLE
from embed_probe import embed

SOURCE = Path(__file__).resolve().parent
VERSION, BUILD = '26.180.0', '11926'
DEFAULT_ROOT = Path.home() / 'Library/Caches' / BUNDLE_ID


def run(*command):
    subprocess.run([str(c) for c in command], check=True)


def sign(target, *extra):
    run('codesign', '--force', '--sign', '-', '--timestamp=none', *extra, target)


def clang(output, source, *arguments):
    run('xcrun', 'clang', '-dynamiclib', '-fobjc-arc', '-Wall', '-Wextra', '-Werror',
        *arguments, SOURCE / source, '-o', output)


def check(original):
    if sys.platform != 'darwin' or platform.machine() != 'arm64':
        raise SystemExit('This needs a Mac with Apple silicon (and a Python built for it).')
    if subprocess.run(['xcrun', '--find', 'clang'], capture_output=True).returncode:
        raise SystemExit('Install the Command Line Tools first: xcode-select --install')
    if not (original / 'Contents/Info.plist').is_file():
        raise SystemExit(f'No Shapr3D at {original}; install it from the App Store or pass --app')
    info = plistlib.loads((original / 'Contents/Info.plist').read_bytes())
    found = info.get('CFBundleShortVersionString'), info.get('CFBundleVersion')
    if found != (VERSION, BUILD):
        raise SystemExit(f'The bridge only works with Shapr3D {VERSION} ({BUILD}); {original} is {found[0]} ({found[1]}).')
    if LAB_ROOT.name != BUNDLE_ID:
        raise SystemExit(f'SHAPR_LAB_ROOT must end in /{BUNDLE_ID}')
    if APP.exists():
        raise SystemExit(f'{APP} already exists. Quit Native Lab and move it away to set it up again.')


def isolation_profile(home, root):
    """Sandbox rules: nothing in the home folder except the lab, and nothing of the regular app."""
    def quoted(path):
        return '"' + str(path).replace('\\', '\\\\').replace('"', '\\"') + '"'
    blocked = ['Library/Containers/com.shapr3d.shapr', 'Library/Group Containers/group.shap',
               'Library/Application Scripts/com.shapr3d.shapr', 'Library/Application Scripts/group.shap']
    files = ['Library/Preferences/com.shapr3d.shapr.plist', 'Library/Preferences/group.shap.plist']
    other = ['Library/Application Support/Shapr3D', 'Library/Caches/com.shapr3d.shapr']
    lines = ['(version 1)', '(allow default)', '; Networking stays enabled for the normal sign-in.',
             '(deny file-read-data file-read-xattr file-write*', '  (require-all',
             f'    (subpath {quoted(home)})', f'    (require-not (subpath {quoted(root)}))))']
    lines += [f'(deny file-read* file-write* (subpath {quoted(home / p)}))' for p in blocked + files + other]
    lines += ['(deny file-read* file-write* (subpath "/Applications/Shapr3D.app"))']
    return '\n'.join(lines) + '\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--app', type=Path, default=Path('/Applications/Shapr3D.app'))
    parser.add_argument('--black-sections', action='store_true')
    args = parser.parse_args()
    check(args.app)
    LAB_ROOT.mkdir(parents=True, mode=0o700, exist_ok=True)
    root = LAB_ROOT.resolve()

    print('Copying Shapr3D (about 1.6 GB)...', flush=True)
    run('ditto', args.app, APP)
    run('chmod', '-R', 'u+w', APP)

    info_path = APP / 'Contents/Info.plist'
    info = plistlib.loads(info_path.read_bytes())
    info.update(CFBundleIdentifier=BUNDLE_ID, CFBundleDisplayName='Shapr3D Native Lab', CFBundleExecutable='Shapr3D')
    # Do not claim the original app's file types; keep only the sign-in link.
    for key in ['CFBundleURLTypes', 'CFBundleDocumentTypes', 'UTImportedTypeDeclarations',
                'UTExportedTypeDeclarations', 'LSApplicationQueriesSchemes']:
        info.pop(key, None)
    info['CFBundleURLTypes'] = [{'CFBundleURLName': 'Shapr3D Native Lab login', 'CFBundleTypeRole': 'Viewer',
                                 'CFBundleURLSchemes': ['shapr3d']}]
    info_path.write_bytes(plistlib.dumps(info, fmt=plistlib.FMT_BINARY))
    (root / 'isolation.sb').write_text(isolation_profile(Path.home().resolve(), root))

    print('Building the bridge...', flush=True)
    probe = APP / 'Contents/Frameworks/libNativeProbe.dylib'
    clang(probe, 'native_probe.m', '-arch', 'arm64', '-arch', 'x86_64', '-framework', 'Foundation', '-lsandbox')
    sign(probe)
    embed(EXECUTABLE)

    entitlements = root / 'lab.entitlements.plist'
    entitlements.write_bytes(plistlib.dumps({'com.apple.security.get-task-allow': True,
                                             'com.apple.security.cs.allow-dyld-environment-variables': True,
                                             'com.apple.security.cs.disable-library-validation': True}))
    for attribute in ['com.apple.FinderInfo', 'com.apple.ResourceFork', 'com.apple.quarantine']:
        subprocess.run(['xattr', '-dr', attribute, str(APP)], capture_output=True)
    sign(APP, '--options', 'runtime', '--entitlements', entitlements)
    run('codesign', '--verify', '--deep', '--strict', APP)

    version = int(re.search(r'^MODULE_VERSION = (\d+)', (SOURCE.parent / 'native_mcp.py').read_text(), re.M).group(1))
    if not (root / f'modules/NativeModeling-v{version:03d}.dylib').exists():
        run(sys.executable, SOURCE / 'build_module.py', version)
    if args.black_sections:
        black = root / 'section-black.dylib'
        clang(black, 'section_black.m', '-arch', 'arm64', '-framework', 'Foundation', '-framework', 'Metal')
        sign(black)

    # Tell macOS about the copy so the sign-in link can be routed to it.
    if root == DEFAULT_ROOT.resolve():
        run('/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister', '-f', APP)
    print(json.dumps({'app': str(APP), 'module': version}, indent=2))
    print('Done. Start it with:  .venv/bin/python native-source/launch_lab.py')


if __name__ == '__main__':
    main()
