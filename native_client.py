"""Local command transport to the isolated Shapr3D process; no UI automation."""
from pathlib import Path
import json, os, select, time, uuid

# SHAPR_LAB_ROOT moves the lab folder (its last part must keep this name).
LAB_ROOT=Path(os.environ.get('SHAPR_LAB_ROOT') or Path.home()/'Library/Caches/local.codex.shapr3d-native-lab')
OPERATIONS={'inspect','list_commands','check_command','geometry','test_new_project','test_rectangle','test_command','test_distance','test_finish','dev_load_module','module_inspect','module_pick','module_select','module_distance','module_history_value','module_finish'}
OPERATIONS.update({'module_create_project','module_close_empty_workspace','module_rectangle','module_command'})
OPERATIONS.add('module_arm_test_creation')
OPERATIONS.add('module_debug_pointers')
OPERATIONS.add('module_profile')
OPERATIONS.add('module_history_choice')
OPERATIONS.add('module_annotation_probe')
OPERATIONS.update({'module_gizmo','module_transform_value','module_cancel','module_restore_default'})
OPERATIONS.update({'module_variables','module_create_variable'})
OPERATIONS.update({'module_items','module_group_items','module_move_items','module_rename_item','module_select_items'})
OPERATIONS.update({'module_preflight','module_measurements','module_tool_parameter'})
OPERATIONS.update({'module_active_project','module_resume_project','module_topology','module_select_part','module_part_selected','module_view_dump','module_tips','module_tool_elements','module_tool_value','module_formats','module_import_file','module_export_log','module_export','module_export_status'})

def request(operation: str, timeout: float=10, **parameters):
    if operation not in OPERATIONS:
        raise ValueError('Unknown native bridge operation')
    inbox=LAB_ROOT/'requests'
    outbox=LAB_ROOT/'responses'
    if not inbox.is_dir() or not outbox.is_dir():
        raise RuntimeError('Launch the isolated Shapr3D test copy first')
    identifier=str(uuid.uuid4())
    temporary=inbox/(identifier+'.tmp')
    target=inbox/(identifier+'.json')
    response=outbox/target.name
    content=json.dumps({'operation':operation,**parameters}).encode()
    fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,'wb') as stream:stream.write(content)
    # Register before submitting, so an immediate response cannot be missed.
    event_fd=os.open(outbox,os.O_RDONLY|os.O_CLOEXEC)
    events=select.kqueue()
    events.control([select.kevent(event_fd,filter=select.KQ_FILTER_VNODE,
        flags=select.KQ_EV_ADD|select.KQ_EV_CLEAR,fflags=select.KQ_NOTE_WRITE)],0,0)
    temporary.replace(target)
    deadline=time.monotonic()+timeout
    try:
        while time.monotonic()<deadline:
            if response.is_file():
                result=json.loads(response.read_text())
                if not isinstance(result,dict):raise RuntimeError('Invalid bridge response')
                return result
            events.control(None,1,min(1,max(0,deadline-time.monotonic())))
        raise TimeoutError('The isolated Shapr3D instance did not respond')
    finally:
        target.unlink(missing_ok=True)
        response.unlink(missing_ok=True)
        events.close()
        os.close(event_fd)

if __name__=='__main__':
    import argparse
    parser=argparse.ArgumentParser()
    parser.add_argument('operation',choices=sorted(OPERATIONS))
    parser.add_argument('--command-id',type=int)
    parser.add_argument('--width-mm',type=float)
    parser.add_argument('--height-mm',type=float)
    parser.add_argument('--distance-mm',type=float)
    parser.add_argument('--version',type=int)
    parser.add_argument('--project-id')
    args=parser.parse_args()
    params={key:value for key,value in vars(args).items() if key!='operation' and value is not None}
    print(json.dumps(request(args.operation,**params),indent=2))
