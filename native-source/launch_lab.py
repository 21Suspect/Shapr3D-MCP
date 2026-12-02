"""Launch only the separately identified copy under the tested data/network isolation profile."""
from pathlib import Path
import json, os, plistlib, subprocess, sys, datetime
from lab_paths import LAB_ROOT, BUNDLE_ID, APP
runtime=LAB_ROOT.resolve()
app=runtime/APP.name
assert app.is_dir(), 'Run native-source/setup_lab.py first'
info=plistlib.loads((app/'Contents/Info.plist').read_bytes())
assert info['CFBundleIdentifier']==BUNDLE_ID
subprocess.run(['codesign','--verify','--deep','--strict',str(app)],check=True)
exe=app/'Contents/MacOS'/info['CFBundleExecutable']
assert exe.resolve().is_relative_to(runtime)
taken=[int(p.stem[7:]) for p in runtime.glob('launch-*.log') if p.stem[7:].isdigit()]
name=sys.argv[1] if len(sys.argv)>1 else f'launch-{max(taken,default=0)+1:02d}'
assert name.replace('-','').isalnum()
log=runtime/(name+'.log')
assert not log.exists(), 'Use a fresh run name'
env={k:os.environ[k] for k in ['USER','LOGNAME','LANG','TMPDIR','__CF_USER_TEXT_ENCODING'] if k in os.environ}
env['PATH']='/usr/bin:/bin:/usr/sbin:/sbin'
lab_home=runtime/'data'
lab_home.mkdir(mode=0o700,exist_ok=True)
env['CFFIXED_USER_HOME']=str(lab_home)
if os.environ.get('SHAPR_LAB_ALLOCATIONS')=='1':
 allocation_logs=runtime/'allocations'
 allocation_logs.mkdir(mode=0o700,exist_ok=True)
 env['MallocStackLogging']='1'
 env['MallocStackLoggingNoCompact']='1'
 env['MallocStackLoggingDirectory']=str(allocation_logs)
# Solid black section cuts (native-source/section_black.m). Delete the library to turn it off.
black=runtime/'section-black.dylib'
if black.is_file():
 env['DYLD_INSERT_LIBRARIES']=str(black)
 env['SHAPR_SECTION_STATUS']=str(runtime/'section-black.json')
 env['SHAPR_SECTION_METALLIB']=str(app/'Contents/Resources/default.metallib')
assert exe.name=='Shapr3D'
assert b'libNativeProbe.dylib' in exe.read_bytes(), 'Embedded isolation probe required'
log.touch(mode=0o600)
args=[str(exe)]
with log.open('ab') as f:
 p=subprocess.Popen(args,cwd=runtime,env=env,stdout=f,stderr=subprocess.STDOUT,start_new_session=True)
row={'pid':p.pid,'started_at':datetime.datetime.now(datetime.timezone.utc).isoformat(),'executable':str(exe),'log':str(log),'network':'enabled_for_normal_sign_in','profile':str(runtime/'isolation.sb')}
(runtime/(name+'.json')).write_text(json.dumps(row,indent=2)+'\n')
print(json.dumps(row,indent=2))
