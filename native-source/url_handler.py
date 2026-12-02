"""Temporarily route normal Shapr3D login callbacks to the isolated app."""
from pathlib import Path
import ctypes as C, json, sys
from lab_paths import LAB_ROOT, BUNDLE_ID
CF=C.CDLL('/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation')
LS=C.CDLL('/System/Library/Frameworks/CoreServices.framework/CoreServices')
CF.CFStringCreateWithCString.argtypes=[C.c_void_p,C.c_char_p,C.c_uint32];CF.CFStringCreateWithCString.restype=C.c_void_p
CF.CFStringGetCString.argtypes=[C.c_void_p,C.c_char_p,C.c_long,C.c_uint32];CF.CFStringGetCString.restype=C.c_bool
CF.CFRelease.argtypes=[C.c_void_p]
LS.LSCopyDefaultHandlerForURLScheme.argtypes=[C.c_void_p];LS.LSCopyDefaultHandlerForURLScheme.restype=C.c_void_p
LS.LSSetDefaultHandlerForURLScheme.argtypes=[C.c_void_p,C.c_void_p];LS.LSSetDefaultHandlerForURLScheme.restype=C.c_int32
def string(value):return CF.CFStringCreateWithCString(None,value.encode(),0x08000100)
def current():
 scheme=string('shapr3d');obj=LS.LSCopyDefaultHandlerForURLScheme(scheme);CF.CFRelease(scheme)
 if not obj:raise RuntimeError('No original handler; refusing to replace without a restoration target')
 buffer=C.create_string_buffer(1024)
 ok=CF.CFStringGetCString(obj,buffer,len(buffer),0x08000100);CF.CFRelease(obj)
 if not ok:raise RuntimeError('Could not read handler')
 return buffer.value.decode()
def set_handler(identifier):
 scheme=string('shapr3d');target=string(identifier)
 status=LS.LSSetDefaultHandlerForURLScheme(scheme,target)
 CF.CFRelease(scheme);CF.CFRelease(target)
 if status:raise RuntimeError(f'URL handler update failed: {status}')
 if current()!=identifier:raise RuntimeError('URL handler verification failed')
path=LAB_ROOT/'url-handler-backup.json'
mode=sys.argv[1]
if mode=='get':print(current())
elif mode=='set-lab':
 original=current()
 if original!=BUNDLE_ID:path.write_text(json.dumps({'scheme':'shapr3d','original':original},indent=2)+'\n')
 assert path.exists()
 set_handler(BUNDLE_ID);print('Login links now route to the isolated copy')
elif mode=='restore':
 record=json.loads(path.read_text()) if path.is_file() else {'original':'com.shapr3d.shapr'};set_handler(record['original']);print('Restored login handler:',record['original'])
else:raise ValueError(mode)
