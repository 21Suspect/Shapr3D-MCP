"""Build an immutable local development module without replacing running app code."""
from pathlib import Path
import hashlib,json,subprocess,sys
from lab_paths import LAB_ROOT
root=Path(__file__).resolve().parent
runtime=LAB_ROOT
version=int(sys.argv[1])
assert 1<=version<=100
directory=runtime/'modules'
directory.mkdir(mode=0o700,exist_ok=True)
target=directory/f'NativeModeling-v{version:03d}.dylib'
assert not target.exists(),'Never overwrite mapped modules; use a new version'
subprocess.run(['xcrun','clang','-dynamiclib','-fobjc-arc','-Wall','-Wextra','-Werror','-arch','arm64','-framework','Foundation','-lsqlite3',str(root/'native_modeling.m'),'-o',str(target)],check=True)
subprocess.run(['codesign','--force','--sign','-','--timestamp=none',str(target)],check=True)
subprocess.run(['codesign','--verify','--strict',str(target)],check=True)
print(json.dumps({'module':str(target),'version':version,'sha256':hashlib.sha256(target.read_bytes()).hexdigest()}))
