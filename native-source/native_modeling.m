#import <Foundation/Foundation.h>
#import <objc/message.h>
#import <objc/runtime.h>
#import <dispatch/dispatch.h>
#include <math.h>
#include <string.h>
#include <libproc.h>
#include <sys/proc_info.h>
#include <fcntl.h>
#include <unistd.h>
#include <sqlite3.h>
#include <mach/mach.h>
#include <mach/mach_vm.h>
#include <mach-o/dyld.h>
#include <dlfcn.h>

#define SHAPR_MODULE_VERSION 77
typedef struct { double x,y,z; } SPPoint3d;
typedef struct { SPPoint3d nearPoint,farPoint; double nearRadius,farRadius; } PickingConeData;
typedef struct { int present; PickingConeData value; } OptionalPickingCone;
typedef struct { int present; float minimum[3],maximum[3]; } OptionalBoundingBox;
typedef struct { int present; long value; } OptionalUnit;
// Build 11926 arm64 adapter at 0x100755684 copies exactly 40 bytes, then
// passes that aggregate indirectly to the block. Keep its fields opaque.
typedef struct { uint64_t storage[5]; } NativeImportProgress;
typedef struct { SPPoint3d origin,normal,xAxis; } SPPlane;
typedef struct { int present; SPPoint3d value; } OptionalVector;
_Static_assert(sizeof(NativeImportProgress)==40,"Import callback ABI changed");
static NSDictionary *lastPick;
static id selectedCandidate;
static PickingConeData candidateCone;
static unsigned candidateGeneration;
static IMP observedCreate,observedOpen,observedClose,observedLeave;
static NSArray *pickedCandidates;
static const void *stateKey(void) { return sel_registerName("codex_nativeLabModelingSession"); }

static id obj(id object,const char *name) {
    SEL s=sel_registerName(name);
    return object && [object respondsToSelector:s] ? ((id(*)(id,SEL))objc_msgSend)(object,s) : nil;
}
static long integer(id object,const char *name) { return ((long(*)(id,SEL))objc_msgSend)(object,sel_registerName(name)); }
static BOOL boolean(id object,const char *name) { return ((BOOL(*)(id,SEL))objc_msgSend)(object,sel_registerName(name)); }
static void require(id object,const char *name,const char *types) {
    Method m=class_getInstanceMethod(object_getClass(object),sel_registerName(name));
    if(!m || strcmp(method_getTypeEncoding(m),types)) [NSException raise:@"UnsupportedNativeMethod" format:@"Unexpected signature for %s",name];
}
static id app(void) { return obj(objc_getClass("MTShaprApp"),"sharedInstance"); }
static id model(void) { return obj(obj(app(),"editorController"),"modelEditor"); }
static id ui(void) { return obj(model(),"kernelToModelspaceUI"); }
static id scalar(id value) { return [value isKindOfClass:NSString.class] || [value isKindOfClass:NSNumber.class] ? value : NSNull.null; }
static NSMutableDictionary *session(void) { return objc_getAssociatedObject(obj(app(),"importController"),stateKey()); }
static NSMutableArray *selectionOwners(void) {
    id owner=obj(app(),"importController");
    const void *key=sel_registerName("codex_nativeSelectionOwners");
    NSMutableArray *owners=objc_getAssociatedObject(owner,key);
    if(!owners) { owners=[NSMutableArray array];objc_setAssociatedObject(owner,key,owners,OBJC_ASSOCIATION_RETAIN_NONATOMIC); }
    return owners;
}
static BOOL retainSelectionOwner(void) {
    id selection=obj(obj(objc_getClass("MTKernel"),"sharedKernel"),"selection");
    if(![selection isKindOfClass:objc_getClass("MTSelectionInterface")]) return NO;
    NSMutableArray *owners=selectionOwners();
    if([owners containsObject:selection]) return YES;
    if(owners.count>=2048) return NO;
    // Import refreshes MTKernel.mtSelectionInterface (0x10075b9f8). Native tools
    // can still reference the facade inside the previous SKSelectionInterface.
    // Keep its ObjC shared_ptr owner alive for this lab process, across modules.
    // Watchpoint proof: releasing this object freed the active delegate's facade.
    [owners addObject:selection];
    return YES;
}
static void event(NSString *kind,BOOL tokenPresent) {
    NSMutableDictionary *s=session();
    NSMutableArray *events=s[@"events"];
    [events addObject:@{@"kind":kind,@"token_present":@(tokenPresent),@"time":@([NSDate timeIntervalSinceReferenceDate])}];
    if(events.count>40) [events removeObjectAtIndex:0];
}
static void watchCreate(id object,SEL selector,id token,long mode,id completion) {
    NSMutableDictionary *s=session();
    BOOL requested=[s[@"create_until"] doubleValue]>[NSDate timeIntervalSinceReferenceDate];
    s[@"owned"]=@(requested);s[@"create_until"]=@0;
    s[@"generation"]=@([s[@"generation"] unsignedIntValue]+1);
    event(@"create",token!=nil);
    ((void(*)(id,SEL,id,long,id))observedCreate)(object,selector,token,mode,completion);
}
static void watchOpen(id object,SEL selector,id token,long mode,id version,id completion) {
    session()[@"owned"]=@NO;event(@"open",token!=nil);
    ((void(*)(id,SEL,id,long,id,id))observedOpen)(object,selector,token,mode,version,completion);
}
static void watchClose(id object,SEL selector,id completion) {
    session()[@"owned"]=@NO;event(@"close",NO);
    ((void(*)(id,SEL,id))observedClose)(object,selector,completion);
}
static void watchLeave(id object,SEL selector,id completion) {
    session()[@"owned"]=@NO;event(@"leave",NO);
    ((void(*)(id,SEL,id))observedLeave)(object,selector,completion);
}
static void observe(void) {
    id controller=obj(app(),"importController");
    if(session()) return;
    const char *selectors[]={"createProjectWithAccessToken:projectMode:completionCallback:","openProjectWithAccessToken:projectMode:projectSyncVersion:onProgress:","closeProject:","leaveProject:"};
    const char *types[]={"v40@0:8@16q24@?32","v48@0:8@16q24@32@?40","v24@0:8@?16","v24@0:8@?16"};
    for(unsigned i=0;i<4;i++) require(controller,selectors[i],types[i]);
    objc_setAssociatedObject(controller,stateKey(),[@{@"owned":@NO,@"create_until":@0,@"generation":@0,@"events":[NSMutableArray array]} mutableCopy],OBJC_ASSOCIATION_RETAIN_NONATOMIC);
    Class cls=object_getClass(controller);
    observedCreate=method_setImplementation(class_getInstanceMethod(cls,sel_registerName(selectors[0])),(IMP)watchCreate);
    observedOpen=method_setImplementation(class_getInstanceMethod(cls,sel_registerName(selectors[1])),(IMP)watchOpen);
    observedClose=method_setImplementation(class_getInstanceMethod(cls,sel_registerName(selectors[2])),(IMP)watchClose);
    observedLeave=method_setImplementation(class_getInstanceMethod(cls,sel_registerName(selectors[3])),(IMP)watchLeave);
}
static BOOL mayMutate(NSDictionary *context) {
    BOOL(^guard)(void)=context[@"can_mutate"];
    return (guard && guard()) || ([session()[@"owned"] boolValue] && integer(obj(app(),"editorController"),"activeEditor")==1);
}
static BOOL command(long number) {
    id store=obj(app(),"commandStore");
    id commandContext=((id(*)(id,SEL,long))objc_msgSend)([objc_getClass("MTCommandContext") alloc],sel_registerName("initWith:"),0);
    if(!commandContext || boolean(commandContext,"shouldBypassPaywall")) [NSException raise:@"InvalidCommandContext" format:@"Normal command context required"];
    require(store,"canPerformCommand:commandContext:","B32@0:8q16@24");
    require(store,"isCommandBlocked:","B24@0:8q16");
    require(store,"performActionOfCommand:commandContext:","v32@0:8q16@24");
    if(!((BOOL(*)(id,SEL,long,id))objc_msgSend)(store,sel_registerName("canPerformCommand:commandContext:"),number,commandContext) || ((BOOL(*)(id,SEL,long))objc_msgSend)(store,sel_registerName("isCommandBlocked:"),number))
        return NO;
    ((void(*)(id,SEL,long,id))objc_msgSend)(store,sel_registerName("performActionOfCommand:commandContext:"),number,commandContext);
    return YES;
}
static id allItemFilter(void) {
    id allocated=[objc_getClass("MTItemFilter") alloc];
    require(allocated,"initWithTypeFilter:visibilityFilter:","@32@0:8q16q24");
    return ((id(*)(id,SEL,long,long))objc_msgSend)(allocated,sel_registerName("initWithTypeFilter:visibilityFilter:"),0,0);
}
static NSArray *nativeItems(void) {
    id interface=ui();
    require(interface,"itemsInFolder:filter:includeFolders:recursive:","@40@0:8@16@24B32B36");
    id items=((id(*)(id,SEL,id,id,BOOL,BOOL))objc_msgSend)(interface,sel_registerName("itemsInFolder:filter:includeFolders:recursive:"),obj(interface,"rootFolderID"),allItemFilter(),YES,YES);
    return [items isKindOfClass:NSArray.class] && [items count]<10000 ? items : @[];
}
static NSString *itemKey(id item) {
    id index=obj(item,"itemIndex"),folder=obj(index,"folderID");
    if(!index||!folder) return @"";
    require(folder,"folderID","Q16@0:8");
    unsigned long value=((unsigned long(*)(id,SEL))objc_msgSend)(folder,sel_registerName("folderID"));
    return [NSString stringWithFormat:@"%lu:%ld",value,integer(index,"indexInFolder")];
}
static id nativeItemBodies(id item) {
    require(ui(),"bodiesInItem:filter:","@32@0:8@16@24");
    // Native adapter calls item.itemIndex and then index.itemIndex. Passing the
    // index itself would interpret its scalar FolderItemIndex as an object.
    id bodies=((id(*)(id,SEL,id,id))objc_msgSend)(ui(),sel_registerName("bodiesInItem:filter:"),item,allItemFilter());
    return [bodies isKindOfClass:objc_getClass("MTBodies")] ? bodies : nil;
}
static NSArray *itemBodies(id item) {
    id bodies=nativeItemBodies(item);
    require(bodies,"generateMTBodyIDSet","@16@0:8");
    id identifiers=obj(bodies,"generateMTBodyIDSet");
    return [identifiers isKindOfClass:NSSet.class] ? [identifiers allObjects] : @[];
}
static BOOL readWord(uintptr_t address,uintptr_t *value) {
    mach_vm_size_t size=0;
    return address && mach_vm_read_overwrite(mach_task_self(),address,8,(mach_vm_address_t)value,&size)==KERN_SUCCESS && size==8;
}

static BOOL enableRequestNotifications(NSString *root) {
    id owner=obj(app(),"importController");
    const void *key=sel_registerName("codex_nativeRequestNotifications");
    if(objc_getAssociatedObject(owner,key)) return YES;
    void (*processor)(void)=dlsym(RTLD_DEFAULT,"ShaprNativeProcessRequests");
    if(!processor) {
        // Compatibility with our already-loaded foundation bridge. This UUID
        // and local function offset refer to our own code, never Shapr3D code.
        const unsigned char expected[16]={0xe8,0x5d,0x9c,0x85,0x82,0x1f,0x3a,0x9f,0x8a,0x56,0x80,0x79,0x5f,0xe0,0x3a,0x42};
        NSString *path=[root stringByAppendingPathComponent:@"Shapr3D Native Lab.app/Contents/Frameworks/libNativeProbe.dylib"];
        for(uint32_t i=0;i<_dyld_image_count();i++) {
            if(![path isEqualToString:@(_dyld_get_image_name(i))]) continue;
            const struct mach_header_64 *header=(const struct mach_header_64 *)_dyld_get_image_header(i);
            if(header->magic!=MH_MAGIC_64) continue;
            const struct load_command *cmd=(const struct load_command *)(header+1);
            for(uint32_t j=0;j<header->ncmds;j++) {
                if(cmd->cmd==LC_UUID && !memcmp(((const struct uuid_command *)cmd)->uuid,expected,16))
                    processor=(void(*)(void))(_dyld_get_image_vmaddr_slide(i)+0x2d18);
                cmd=(const struct load_command *)((const char *)cmd+cmd->cmdsize);
            }
        }
    }
    if(!processor) return NO;
    int fd=open([[root stringByAppendingPathComponent:@"requests"] fileSystemRepresentation],O_EVTONLY|O_CLOEXEC);
    if(fd<0) return NO;
    dispatch_source_t source=dispatch_source_create(DISPATCH_SOURCE_TYPE_VNODE,(uintptr_t)fd,DISPATCH_VNODE_WRITE,dispatch_get_main_queue());
    if(!source) { close(fd);return NO; }
    dispatch_source_set_event_handler(source,^{processor();});
    dispatch_source_set_cancel_handler(source,^{close(fd);});
    objc_setAssociatedObject(owner,key,source,OBJC_ASSOCIATION_RETAIN_NONATOMIC);
    dispatch_resume(source);
    return YES;
}

// The open project is identified by the one tessellation cache the app holds open.
static NSString *activeProjectID(NSString *root) {
    NSString *prefix=[root stringByAppendingPathComponent:@"data/Library/Caches/Tessellation"];
    int bytes=proc_pidinfo(getpid(),PROC_PIDLISTFDS,0,NULL,0);
    if(bytes<=0||bytes>1024*1024) return nil;
    struct proc_fdinfo *fds=malloc((size_t)bytes);
    int actual=proc_pidinfo(getpid(),PROC_PIDLISTFDS,0,fds,bytes);
    NSMutableSet *ids=[NSMutableSet set];
    for(int i=0;i<actual/(int)sizeof(*fds);i++) {
        char path[4096]={0};
        if(fcntl(fds[i].proc_fd,F_GETPATH,path)!=0) continue;
        NSString *file=@(path);
        if(![file.stringByDeletingLastPathComponent isEqual:prefix]||![file.pathExtension isEqual:@"db"]) continue;
        NSString *name=file.lastPathComponent.stringByDeletingPathExtension;
        if([[NSUUID alloc] initWithUUIDString:name]) [ids addObject:name];
    }
    free(fds);
    return ids.count==1 ? ids.anyObject : nil;
}
static NSString *projectTitle(NSString *root,NSString *project) {
    NSString *database=[root stringByAppendingPathComponent:@"data/Library/Application Support/local.codex.shapr3d-native-lab/storage/projectStorage.db"];
    sqlite3 *db=NULL;sqlite3_stmt *statement=NULL;NSString *title=@"";
    if(sqlite3_open_v2(database.fileSystemRepresentation,&db,SQLITE_OPEN_READONLY,NULL)==SQLITE_OK &&
       sqlite3_prepare_v2(db,"SELECT title FROM Projects WHERE projectID=? AND isDeleted=0",-1,&statement,NULL)==SQLITE_OK) {
        sqlite3_bind_text(statement,1,project.UTF8String,-1,SQLITE_TRANSIENT);
        if(sqlite3_step(statement)==SQLITE_ROW) {
            const unsigned char *text=sqlite3_column_text(statement,0);
            if(text) title=@((const char *)text) ?: @"";
        }
    }
    if(statement) sqlite3_finalize(statement);
    if(db) sqlite3_close(db);
    return title;
}
// Parts found by the last topology scan, with the ray that found each one.
static NSMutableDictionary *topologyParts;
static NSMutableDictionary *topologyCones;
static unsigned topologyGeneration;
static NSArray *point3(SPPoint3d p) { return @[@(p.x*1000),@(p.y*1000),@(p.z*1000)]; }

static NSArray *appWindows(void) {
    id application=obj(objc_getClass("UIApplication"),"sharedApplication");
    id windows=obj(application,"windows");
    return [windows isKindOfClass:NSArray.class] ? windows : @[];
}
// The green "Tippen" cards are UserIntentHintBubbleView instances. They are hidden,
// not removed, so the app's own bookkeeping keeps working. The state lives on the
// application object so that later modules reuse the same hooks and switch.
static NSMutableDictionary *tipState(void) {
    id application=obj(objc_getClass("UIApplication"),"sharedApplication");
    const void *key=sel_registerName("codex_nativeTipBlocker");
    NSMutableDictionary *state=objc_getAssociatedObject(application,key);
    if(!state && application) {
        state=[@{@"block":@YES,@"hidden_count":@0,@"installed":@NO} mutableCopy];
        objc_setAssociatedObject(application,key,state,OBJC_ASSOCIATION_RETAIN_NONATOMIC);
    }
    return state;
}
static void hideTip(id view) {
    NSMutableDictionary *state=tipState();
    if(![state[@"block"] boolValue]||boolean(view,"isHidden")) return;
    ((void(*)(id,SEL,BOOL))objc_msgSend)(view,sel_registerName("setHidden:"),YES);
    state[@"hidden_count"]=@([state[@"hidden_count"] unsignedIntValue]+1);
}
static BOOL installTipBlocker(void) {
    NSMutableDictionary *state=tipState();
    if([state[@"installed"] boolValue]) return YES;
    Class cls=objc_getClass("_TtC11ShaprEditor24UserIntentHintBubbleView");
    if(!cls||!state) return NO;
    for(NSString *name in @[@"didMoveToWindow",@"layoutSubviews"]) {
        SEL selector=NSSelectorFromString(name);
        Method method=class_getInstanceMethod(cls,selector);
        if(!method) return NO;
        IMP original=method_getImplementation(method);
        IMP replacement=imp_implementationWithBlock(^(id view){ ((void(*)(id,SEL))original)(view,selector);hideTip(view); });
        // Adds an override on the tip class only; UIView itself is not changed.
        class_replaceMethod(cls,selector,replacement,method_getTypeEncoding(method));
    }
    state[@"installed"]=@YES;
    return YES;
}
static void applyToTips(id view,BOOL block,int depth,unsigned *found) {
    if(depth>40) return;
    Class cls=objc_getClass("_TtC11ShaprEditor24UserIntentHintBubbleView");
    if(cls&&[view isKindOfClass:cls]) {
        (*found)++;
        if(block) hideTip(view);
        else ((void(*)(id,SEL,BOOL))objc_msgSend)(view,sel_registerName("setHidden:"),NO);
    }
    for(id child in obj(view,"subviews")) applyToTips(child,block,depth+1,found);
}
// Export goes through the app's own menu handler, including its plan checks.
static void collectControllers(id controller,NSMutableArray *found,int depth) {
    if(!controller||depth>20||found.count>200) return;
    [found addObject:controller];
    for(id child in obj(controller,"childViewControllers")) collectControllers(child,found,depth+1);
    id presented=obj(controller,"presentedViewController");
    if(presented && obj(presented,"presentingViewController")==controller) collectControllers(presented,found,depth+1);
}
static NSArray *allControllers(void) {
    NSMutableArray *found=[NSMutableArray array];
    for(id window in appWindows()) collectControllers(obj(window,"rootViewController"),found,0);
    return found;
}
static NSMutableArray *exportLog(void) {
    id application=obj(objc_getClass("UIApplication"),"sharedApplication");
    const void *key=sel_registerName("codex_nativeExportLog");
    NSMutableArray *log=objc_getAssociatedObject(application,key);
    if(!log && application) {
        Class cls=objc_getClass("_TtC7Shapr3D21ProjectViewController");
        SEL selector=sel_registerName("exportFormat:");
        Method method=cls ? class_getInstanceMethod(cls,selector) : NULL;
        if(!method) return nil;
        log=[NSMutableArray array];
        objc_setAssociatedObject(application,key,log,OBJC_ASSOCIATION_RETAIN_NONATOMIC);
        IMP original=method_getImplementation(method);
        method_setImplementation(method,imp_implementationWithBlock(^(id target,id sender){
            id list=[sender respondsToSelector:sel_registerName("propertyList")] ? obj(sender,"propertyList") : nil;
            [log addObject:@{@"sender":NSStringFromClass([sender class]) ?: @"nil",@"property_list":list ? [list description] : @"",@"property_class":list ? NSStringFromClass([list class]) : @""}];
            if(log.count>40) [log removeObjectAtIndex:0];
            ((void(*)(id,SEL,id))original)(target,selector,sender);
        }));
    }
    return log;
}
// For a server export only: take the finished file instead of showing the save panel.
// The state lives on the application object so later modules share the same hooks.
static NSMutableDictionary *exportState(void) {
    id application=obj(objc_getClass("UIApplication"),"sharedApplication");
    const void *key=sel_registerName("codex_nativeExportState");
    NSMutableDictionary *state=objc_getAssociatedObject(application,key);
    if(!state && application) {
        state=[NSMutableDictionary dictionary];
        objc_setAssociatedObject(application,key,state,OBJC_ASSOCIATION_RETAIN_NONATOMIC);
    }
    return state;
}
// Mac Catalyst shows an AppKit save panel. While armed, answer it with Cancel
// before it appears; the app has already written the file at that point.
static BOOL armed(void) { return [exportState()[@"armed_until"] doubleValue]>[NSDate timeIntervalSinceReferenceDate]; }
static void caught(NSString *how) { NSMutableDictionary *state=exportState();state[@"armed_until"]=@0;state[@"intercepted"]=how; }
static BOOL installExportHooks(void) {
    NSMutableDictionary *state=exportState();
    if([state[@"installed_appkit"] boolValue]) return YES;
    Class panel=objc_getClass("NSSavePanel");
    if(!panel) return NO;
    unsigned hooked=0;
    for(NSString *name in @[@"beginSheetModalForWindow:completionHandler:",@"beginWithCompletionHandler:",@"runModal"]) {
        SEL selector=NSSelectorFromString(name);
        Method method=class_getInstanceMethod(panel,selector);
        if(!method) continue;
        IMP original=method_getImplementation(method),replacement=NULL;
        if([name isEqual:@"runModal"]) replacement=imp_implementationWithBlock(^long(id target){
            if(armed()) { caught(name);return 0; }
            return ((long(*)(id,SEL))original)(target,selector);
        });
        else if([name isEqual:@"beginWithCompletionHandler:"]) replacement=imp_implementationWithBlock(^(id target,void(^handler)(long)){
            if(armed()) { caught(name);if(handler) dispatch_async(dispatch_get_main_queue(),^{handler(0);});return; }
            ((void(*)(id,SEL,id))original)(target,selector,handler);
        });
        else replacement=imp_implementationWithBlock(^(id target,id window,void(^handler)(long)){
            if(armed()) { caught(name);if(handler) dispatch_async(dispatch_get_main_queue(),^{handler(0);});return; }
            ((void(*)(id,SEL,id,id))original)(target,selector,window,handler);
        });
        class_replaceMethod(panel,selector,replacement,method_getTypeEncoding(method));
        hooked++;
    }
    state[@"installed_appkit"]=@(hooked>0);
    return hooked>0;
}
static void dumpViews(id view,int depth,NSMutableArray *rows) {
    if(rows.count>=1500||depth>40) return;
    NSString *text=@"";
    for(NSString *selector in @[@"text",@"accessibilityLabel",@"accessibilityIdentifier",@"currentTitle"]) {
        id value=[view respondsToSelector:NSSelectorFromString(selector)] ? obj(view,selector.UTF8String) : nil;
        if([value isKindOfClass:NSString.class]&&[value length]) { text=[text stringByAppendingFormat:@"%@=%@;",selector,value]; }
    }
    id layer=obj(view,"layer");
    [rows addObject:@{@"depth":@(depth),@"class":NSStringFromClass([view class]),@"hidden":@([view respondsToSelector:sel_registerName("isHidden")] && boolean(view,"isHidden")),@"text":text,@"controller":NSStringFromClass([obj(view,"_viewControllerForAncestor") class]) ?: @"",@"address":[NSString stringWithFormat:@"%p",view],@"layer":NSStringFromClass([layer class]) ?: @""}];
    for(id child in obj(view,"subviews")) dumpViews(child,depth+1,rows);
}

__attribute__((visibility("default"))) NSDictionary *ShaprNativeModelingRequest(NSDictionary *request,NSDictionary *context) {
    NSString *operation=request[@"operation"];
    if (![NSThread isMainThread]) return @{@"error":@"Main thread required"};
    observe();
    if([operation isEqual:@"module_tips"]) {
        BOOL installed=installTipBlocker();
        NSNumber *block=request[@"block"];
        if([block isKindOfClass:NSNumber.class]) tipState()[@"block"]=@(block.boolValue);
        unsigned found=0;
        for(id window in appWindows()) applyToTips(window,[tipState()[@"block"] boolValue],0,&found);
        return @{@"installed":@(installed),@"blocking":tipState()[@"block"] ?: @NO,@"on_screen":@(found),@"hidden_so_far":tipState()[@"hidden_count"] ?: @0};
    }
    if([operation isEqual:@"module_tool_elements"] || [operation isEqual:@"module_tool_value"]) {
        if(!mayMutate(context)||!session()[@"active_tool"]) return @{@"error":@"A bridge-started tool is required"};
        id annotations=obj(ui(),"annotations"),active=obj(annotations,"activeActionableAnnotation");
        if(!active && [request[@"activate"] boolValue]) {
            require(annotations,"cycleActiveAnnotation","q16@0:8");
            ((long(*)(id,SEL))objc_msgSend)(annotations,sel_registerName("cycleActiveAnnotation"));
            active=obj(annotations,"activeActionableAnnotation");
        }
        if(!active) return @{@"ready":@NO};
        require(active,"getFocusableElementFor:","@20@0:8I16");
        require(active,"valueTypeForElement:","@20@0:8I16");
        // Only ever touch indices the annotation itself names as focusable.
        NSMutableOrderedSet *indices=[NSMutableOrderedSet orderedSet];
        id focused=obj(active,"focusedElement");
        if([focused isKindOfClass:NSNumber.class]) [indices addObject:focused];
        for(unsigned n=0;n<8;n++) {
            id index=((id(*)(id,SEL,unsigned))objc_msgSend)(active,sel_registerName("getFocusableElementFor:"),n);
            if([index isKindOfClass:NSNumber.class]) [indices addObject:index];
        }
        if([operation isEqual:@"module_tool_elements"]) {
            NSMutableArray *rows=[NSMutableArray array];
            for(NSNumber *index in indices) {
                unsigned i=index.unsignedIntValue;
                id valueType=((id(*)(id,SEL,unsigned))objc_msgSend)(active,sel_registerName("valueTypeForElement:"),i);
                require(valueType,"numericType","{optional_MTHistoryVariableType=iq}16@0:8");
                OptionalUnit kind=((OptionalUnit(*)(id,SEL))objc_msgSend)(valueType,sel_registerName("numericType"));
                [rows addObject:@{@"index":index,@"numeric_type":kind.present==1 ? @(kind.value) : NSNull.null,@"value":scalar(((id(*)(id,SEL,unsigned))objc_msgSend)(active,sel_registerName("valueForElement:"),i)),@"expression":scalar(((id(*)(id,SEL,unsigned))objc_msgSend)(active,sel_registerName("expressionForElement:"),i)),@"focused":@([index isEqual:focused])}];
            }
            return @{@"ready":@(rows.count>0),@"elements":rows,@"annotation_id":scalar(obj(obj(active,"annotationID"),"description"))};
        }
        NSNumber *index=request[@"element"];NSString *expression=request[@"expression"];
        if(![index isKindOfClass:NSNumber.class]||![indices containsObject:index]||![expression isKindOfClass:NSString.class]||expression.length<1||expression.length>100) return @{@"error":@"Expected a listed element and a short expression"};
        id identifier=obj(active,"annotationID");
        id allocation=[objc_getClass("MTAnnotationElement") alloc];
        require(allocation,"initWithAnnotationID:elementIndex:","@28@0:8@16I24");
        id element=((id(*)(id,SEL,id,unsigned))objc_msgSend)(allocation,sel_registerName("initWithAnnotationID:elementIndex:"),identifier,index.unsignedIntValue);
        require(annotations,"updateActionableAnnotationElementWithExpression:expression:workspaceUnit:callback:","v48@0:8@16@24q32@?40");
        session()[@"distance_status"]=@{@"pending":@YES,@"expression":expression};
        void(^completion)(BOOL)=^(BOOL result){dispatch_async(dispatch_get_main_queue(),^{session()[@"distance_status"]=@{@"pending":@NO,@"callback_result":@(result),@"expression":expression};});};
        ((void(*)(id,SEL,id,id,long,id))objc_msgSend)(annotations,sel_registerName("updateActionableAnnotationElementWithExpression:expression:workspaceUnit:callback:"),element,expression,integer(obj(ui(),"unitHandler"),"unit"),completion);
        return @{@"submitted":@YES};
    }
    if([operation isEqual:@"module_import_file"]) {
        if(!mayMutate(context)) return @{@"error":@"An approved project must be open"};
        if(!retainSelectionOwner()) return @{@"error":@"Selection owner unavailable or session retention limit reached"};
        // The app cannot read the user's folders; the server stages a copy here.
        NSString *path=request[@"path"],*exchange=[context[@"lab_root"] stringByAppendingPathComponent:@"exchange/"];
        if(![path isKindOfClass:NSString.class]||![path.stringByStandardizingPath hasPrefix:[exchange stringByAppendingString:@"/"]]||![NSFileManager.defaultManager fileExistsAtPath:path]) return @{@"error":@"Expected a staged file in the exchange folder"};
        id controller=obj(app(),"importController");
        require(controller,"importFileIntoCurrentProjectAtPath:originalFileName:options:onProgress:","v48@0:8@16@24@32@?40");
        id options=[objc_getClass("MTFileImportOptions") new];
        require(options,"setUnit:","v32@0:8{optional_MTUnit=iq}16");
        // Millimetres for formats without their own units; otherwise the file decides.
        OptionalUnit unit={[request[@"unit_mm"] boolValue] ? 1 : 0,0};
        ((void(*)(id,SEL,OptionalUnit))objc_msgSend)(options,sel_registerName("setUnit:"),unit);
        ((void(*)(id,SEL,BOOL))objc_msgSend)(options,sel_registerName("setShouldReplaceProject:"),NO);
        session()[@"import_status"]=@{@"submitted":@YES,@"callback_count":@0,@"name":path.lastPathComponent};
        void(^progress)(NativeImportProgress)=^(NativeImportProgress payload){
            (void)payload;
            dispatch_async(dispatch_get_main_queue(),^{
                NSMutableDictionary *s=[session()[@"import_status"] mutableCopy];
                s[@"callback_count"]=@([s[@"callback_count"] unsignedIntValue]+1);
                s[@"last_callback_time"]=@([NSDate timeIntervalSinceReferenceDate]);
                session()[@"import_status"]=s;
            });
        };
        ((void(*)(id,SEL,id,id,id,id))objc_msgSend)(controller,sel_registerName("importFileIntoCurrentProjectAtPath:originalFileName:options:onProgress:"),[NSURL fileURLWithPath:path],path.lastPathComponent,options,progress);
        return @{@"submitted":@YES};
    }
    if([operation isEqual:@"module_formats"]) {
        Class info=objc_getClass("MTExportFormatInfo");
        NSMutableArray *exports=[NSMutableArray array];
        id all=obj(info,"allExportFormats");
        if([all isKindOfClass:NSArray.class]) for(id format in all) {
            if(![format isKindOfClass:info]) { [exports addObject:@{@"other_class":NSStringFromClass([format class])}]; continue; }
            [exports addObject:@{@"format":@(integer(format,"format")),@"name":scalar(obj(format,"formatName")),@"extension":scalar(obj(format,"extension")),@"groups":@(integer(format,"groups")),@"recommended":@(boolean(format,"isRecommended"))}];
        }
        id store=obj(app(),"commandStore");
        require(store,"isCommandBlocked:","B24@0:8q16");
        BOOL blocked=((BOOL(*)(id,SEL,long))objc_msgSend)(store,sel_registerName("isCommandBlocked:"),78);
        return @{@"exports":exports,@"export_command_blocked":@(blocked)};
    }
    if([operation isEqual:@"module_export"]) {
        if(!mayMutate(context)) return @{@"error":@"An approved project must be open"};
        NSNumber *format=request[@"format"];
        id table=obj(objc_getClass("MTExportFormatInfo"),"allExportFormats");
        BOOL known=NO;
        for(id row in table) if([row isKindOfClass:objc_getClass("MTExportFormatInfo")] && integer(row,"format")==format.longValue) known=YES;
        if(![format isKindOfClass:NSNumber.class]||!known) return @{@"error":@"Unknown export format"};
        id store=obj(app(),"commandStore");
        require(store,"isCommandBlocked:","B24@0:8q16");
        if(((BOOL(*)(id,SEL,long))objc_msgSend)(store,sel_registerName("isCommandBlocked:"),78)) return @{@"error":@"Shapr3D blocks Export for this account or state"};
        id project=nil;
        Class cls=objc_getClass("_TtC7Shapr3D21ProjectViewController");
        for(id controller in allControllers()) if(cls&&[controller isKindOfClass:cls]) project=controller;
        if(!project||!installExportHooks()) return @{@"error":@"The project screen is not available for export"};
        id command=((id(*)(id,SEL,id,id,SEL,id))objc_msgSend)(objc_getClass("UICommand"),sel_registerName("commandWithTitle:image:action:propertyList:"),@"",nil,sel_registerName("exportFormat:"),format);
        NSMutableDictionary *state=exportState();
        [state removeObjectForKey:@"intercepted"];
        state[@"armed_until"]=@([NSDate timeIntervalSinceReferenceDate]+150);
        // Reply first: the handler may present sheets of its own.
        dispatch_async(dispatch_get_main_queue(),^{((void(*)(id,SEL,id))objc_msgSend)(project,sel_registerName("exportFormat:"),command);});
        return @{@"submitted":@YES};
    }
    if([operation isEqual:@"module_export_status"]) {
        NSMutableDictionary *state=exportState();
        NSString *intercepted=state[@"intercepted"] ?: @"";
        if([request[@"finish"] boolValue]) {
            state[@"armed_until"]=@0;[state removeObjectForKey:@"intercepted"];
            // Close error messages left behind by a failed export.
            for(id controller in [allControllers() reverseObjectEnumerator]) if(obj(controller,"presentingViewController") && [controller isKindOfClass:objc_getClass("UIAlertController")])
                ((void(*)(id,SEL,BOOL,id))objc_msgSend)(controller,sel_registerName("dismissViewControllerAnimated:completion:"),NO,nil);
            // Only ever close the subscription screen; never accept anything on it.
            for(id controller in allControllers()) if(obj(controller,"presentingViewController") && [NSStringFromClass([controller class]) containsString:@"Paywall"]) {
                ((void(*)(id,SEL,BOOL,id))objc_msgSend)(obj(controller,"presentingViewController"),sel_registerName("dismissViewControllerAnimated:completion:"),NO,nil);
                break;
            }
        }
        NSMutableArray *presented=[NSMutableArray array];
        for(id controller in allControllers()) if(obj(controller,"presentingViewController")) [presented addObject:NSStringFromClass([controller class])];
        NSMutableArray *messages=[NSMutableArray array];
        for(id controller in allControllers()) if(obj(controller,"presentingViewController") && [controller isKindOfClass:objc_getClass("UIAlertController")])
            [messages addObject:[NSString stringWithFormat:@"%@ %@",scalar(obj(controller,"title")),scalar(obj(controller,"message"))]];
        return @{@"intercepted":intercepted,@"presented":presented,@"messages":messages};
    }
    if([operation isEqual:@"module_export_log"]) {
        NSMutableArray *names=[NSMutableArray array];
        for(id controller in allControllers()) [names addObject:NSStringFromClass([controller class])];
        return @{@"log":exportLog() ?: @[],@"controllers":names};
    }
    if([operation isEqual:@"module_view_dump"]) {
        NSMutableArray *rows=[NSMutableArray array];
        for(id window in appWindows()) dumpViews(window,0,rows);
        return @{@"views":rows};
    }
    if([operation isEqual:@"module_tool_parameter"]) {
        if(!mayMutate(context)||!session()[@"active_tool"]) return @{@"error":@"A bridge-started tool is required"};
        id annotations=obj(ui(),"annotations"),active=obj(annotations,"activeActionableAnnotation");
        if(!active && [request[@"activate"] boolValue]) {
            // Some tools (Chamfer) wait with an unfocused handle, like the transform gizmo.
            require(annotations,"cycleActiveAnnotation","q16@0:8");
            ((long(*)(id,SEL))objc_msgSend)(annotations,sel_registerName("cycleActiveAnnotation"));
            active=obj(annotations,"activeActionableAnnotation");
        }
        if(!active) return @{@"ready":@NO};
        id index=obj(active,"focusedElement");
        if(!index) {
            require(active,"getFocusableElementFor:","@20@0:8I16");
            index=((id(*)(id,SEL,unsigned))objc_msgSend)(active,sel_registerName("getFocusableElementFor:"),0);
        }
        if(![index isKindOfClass:NSNumber.class]) return @{@"ready":@NO};
        require(active,"valueTypeForElement:","@20@0:8I16");
        id valueType=((id(*)(id,SEL,unsigned))objc_msgSend)(active,sel_registerName("valueTypeForElement:"),[index unsignedIntValue]);
        require(valueType,"numericType","{optional_MTHistoryVariableType=iq}16@0:8");
        OptionalUnit kind=((OptionalUnit(*)(id,SEL))objc_msgSend)(valueType,sel_registerName("numericType"));
        id recent=obj(model(),"recentToolModeHandler");
        require(recent,"recentFilletChamferSubtype","q16@0:8");
        id value=((id(*)(id,SEL,unsigned))objc_msgSend)(active,sel_registerName("valueForElement:"),[index unsignedIntValue]);
        return @{@"ready":@YES,@"index":index,@"numeric_type":kind.present==1 ? @(kind.value) : NSNull.null,@"value":scalar(value),@"value_class":value ? NSStringFromClass([value class]) : @"nil",@"expression":scalar(((id(*)(id,SEL,unsigned))objc_msgSend)(active,sel_registerName("expressionForElement:"),[index unsignedIntValue])),@"fillet_chamfer_mode":@(integer(recent,"recentFilletChamferSubtype"))};
    }
    if([operation isEqual:@"module_measurements"]) {
        if(!mayMutate(context)) return @{@"error":@"An approved project is required"};
        id results=obj(ui(),"getLatestMeasurementResults");
        id entries=obj(results,"selectionBasedMeasurements");
        NSMutableArray *rows=[NSMutableArray array];
        if([entries isKindOfClass:NSArray.class]) for(id entry in entries) {
            [rows addObject:@{@"class":NSStringFromClass([entry class]),@"type":@(integer(entry,"type")),@"label":scalar(obj(entry,"typeString")),@"value":scalar(obj(entry,"valueString"))}];
        }
        return @{@"measurements":rows,@"collection_class":entries ? NSStringFromClass([entries class]) : @"nil"};
    }
    if([operation isEqual:@"module_preflight"]) {
        NSBundle *bundle=NSBundle.mainBundle;
        if(![bundle.bundleIdentifier isEqual:@"local.codex.shapr3d-native-lab"] ||
           ![[bundle objectForInfoDictionaryKey:@"CFBundleShortVersionString"] isEqual:@"26.180.0"] ||
           ![[bundle objectForInfoDictionaryKey:@"CFBundleVersion"] isEqual:@"11926"])
            return @{@"error":@"Unsupported native application build"};
        BOOL notifications=enableRequestNotifications(context[@"lab_root"]);
        installTipBlocker();
        if([request[@"mutate"] boolValue]) {
            NSDictionary *resume=ShaprNativeModelingRequest(@{@"operation":@"module_resume_project"},context);
            if(resume[@"error"]) { session()[@"owned"]=@NO; return resume; }
            NSDictionary *health=ShaprNativeModelingRequest(@{@"operation":@"module_debug_pointers"},context);
            id valid=health[@"active_selection_weak_readable"];
            if(health[@"error"]) return health;
            if((valid && ![valid boolValue]) || (!valid && ![request[@"allow_missing_selection"] boolValue]))
                return @{@"error":@"Native selection context is unavailable or invalid"};
        }
        // A history filter (e.g. "Variables") hides steps from us as well as from the user.
        NSNumber *clearedFilter=nil;
        if([request[@"mutate"] boolValue]) {
            id historyUI=obj(objc_getClass("MTDesignHistoryStepsListUI"),"sharedDesignHistoryStepsListUI");
            id filters=obj(historyUI,"filters");
            if([filters respondsToSelector:@selector(count)] && [filters count]) {
                require(historyUI,"removeAllFilters","v16@0:8");
                ((void(*)(id,SEL))objc_msgSend)(historyUI,sel_registerName("removeAllFilters"));
                clearedFilter=@YES;
            }
        }
        NSMutableDictionary *state=[ShaprNativeModelingRequest(@{@"operation":@"module_inspect"},context) mutableCopy];
        state[@"request_notifications"]=@(notifications);
        if(clearedFilter) state[@"cleared_history_filter"]=clearedFilter;
        return state;
    }
    if([operation isEqual:@"module_variables"] || [operation isEqual:@"module_create_variable"]) {
        if(!mayMutate(context)) return @{@"error":@"An approved project is required"};
        id manager=obj(objc_getClass("MTDesignHistoryManager"),"sharedDesignHistoryManager");
        require(manager,"getVariablesOfType:","@24@0:8q16");
        if([operation isEqual:@"module_variables"]) {
            NSMutableArray *rows=[NSMutableArray array];
            for(long type=0;type<3;type++) {
                id variables=((id(*)(id,SEL,long))objc_msgSend)(manager,sel_registerName("getVariablesOfType:"),type);
                if(![variables isKindOfClass:NSArray.class]) return @{@"error":@"Unexpected native variables collection",@"class":NSStringFromClass([variables class]) ?: @"nil"};
                for(id variable in variables) {
                    if(![variable isKindOfClass:objc_getClass("MTVariableStepInfo")]) return @{@"error":@"Unexpected native variable object",@"class":NSStringFromClass([variable class])};
                    require(variable,"value","@16@0:8");
                    [rows addObject:@{@"name":scalar(obj(variable,"name")),@"type":@(type),@"expression":scalar(obj(variable,"expression")),@"value":scalar(obj(variable,"value"))}];
                }
            }
            return @{@"variables":rows};
        }
        NSString *name=request[@"name"],*expression=request[@"expression"];NSNumber *type=request[@"variable_type"];
        NSRegularExpression *pattern=[NSRegularExpression regularExpressionWithPattern:@"^[A-Za-z_][A-Za-z0-9_]{0,99}$" options:0 error:NULL];
        if(![name isKindOfClass:NSString.class]||[name hasPrefix:@"__"]||[pattern numberOfMatchesInString:name options:0 range:NSMakeRange(0,name.length)]!=1||![expression isKindOfClass:NSString.class]||expression.length<1||expression.length>256||![type isKindOfClass:NSNumber.class]||type.longValue<0||type.longValue>2) return @{@"error":@"Invalid native variable name, expression or type"};
        require(manager,"createVariableAssignment:variableExpression:variableType:workspaceUnit:callback:","v56@0:8@16@24q32q40@?48");
        session()[@"variable_status"]=@{@"pending":@YES,@"name":name};
        // Build 11926 std::function adapter 0x100715e00 sign-extends int status.
        void(^completion)(long)=^(long status) { dispatch_async(dispatch_get_main_queue(),^{session()[@"variable_status"]=@{@"pending":@NO,@"name":name,@"callback_status":@(status)};}); };
        ((void(*)(id,SEL,id,id,long,long,id))objc_msgSend)(manager,sel_registerName("createVariableAssignment:variableExpression:variableType:workspaceUnit:callback:"),name,expression,type.longValue,integer(obj(ui(),"unitHandler"),"unit"),completion);
        return @{@"submitted":@YES};
    }
    if([operation isEqual:@"module_items"]) {
        if(!mayMutate(context)) return @{@"error":@"An approved project is required"};
        NSMutableArray *rows=[NSMutableArray array];
        for(id item in nativeItems()) {
            NSMutableDictionary *row=[@{@"item_ref":itemKey(item),@"name":scalar(obj(item,"name")),@"class":NSStringFromClass([item class]),@"hidden":@(boolean(item,"isHidden")),@"has_faults":@(boolean(item,"hasFaults")),@"selection_type":@(integer(item,"selectionType"))} mutableCopy];
            NSMutableArray *ids=[NSMutableArray array];
            if([item isKindOfClass:objc_getClass("MTBodyItem")]) {
                for(id body in itemBodies(item)) [ids addObject:scalar(obj(body,"debugDescription"))];
                require(ui(),"boundingBoxForBodies:","{optional_BoundingBox=i{?=[3f][3f]}}24@0:8@16");
                OptionalBoundingBox bounds=((OptionalBoundingBox(*)(id,SEL,id))objc_msgSend)(ui(),sel_registerName("boundingBoxForBodies:"),nativeItemBodies(item));
                if(bounds.present==1) row[@"bounding_box_m"]=@{@"minimum":@[@(bounds.minimum[0]),@(bounds.minimum[1]),@(bounds.minimum[2])],@"maximum":@[@(bounds.maximum[0]),@(bounds.maximum[1]),@(bounds.maximum[2])]};
            }
            row[@"body_ids"]=ids;
            if([item isKindOfClass:objc_getClass("MTSketchPlaneItem")]) {
                require(item,"plane","{SPPlane={SPPoint3d=ddd}{SPVector3d=ddd}{SPVector3d=ddd}}16@0:8");
                SPPlane plane=((SPPlane(*)(id,SEL))objc_msgSend)(item,sel_registerName("plane"));
                row[@"plane_origin_m"]=@[@(plane.origin.x),@(plane.origin.y),@(plane.origin.z)];
                row[@"plane_x_axis"]=@[@(plane.xAxis.x),@(plane.xAxis.y),@(plane.xAxis.z)];
                row[@"plane_normal"]=@[@(plane.normal.x),@(plane.normal.y),@(plane.normal.z)];
                row[@"plane_y_axis"]=@[@(plane.normal.y*plane.xAxis.z-plane.normal.z*plane.xAxis.y),@(plane.normal.z*plane.xAxis.x-plane.normal.x*plane.xAxis.z),@(plane.normal.x*plane.xAxis.y-plane.normal.y*plane.xAxis.x)];
                row[@"sketch_count"]=@(integer(item,"sketchCount"));
            }
            [rows addObject:row];
        }
        return @{@"items":rows};
    }
    if([operation isEqual:@"module_move_items"]) {
        // Move items into the folder that already holds sibling_ref.
        if(!mayMutate(context)) return @{@"error":@"An approved project is required"};
        NSArray *refs=request[@"item_refs"];
        NSString *sibling=request[@"sibling_ref"];
        if(![refs isKindOfClass:NSArray.class]||refs.count<1||refs.count>1000||![sibling isKindOfClass:NSString.class]) return @{@"error":@"Expected item references and a sibling reference"};
        NSMutableArray *indices=[NSMutableArray array];
        id folder=nil;
        for(id item in nativeItems()) {
            if([itemKey(item) isEqual:sibling]) folder=obj(obj(item,"itemIndex"),"folderID");
            if(![refs containsObject:itemKey(item)]) continue;
            id index=obj(item,"itemIndex");
            Method position=class_getInstanceMethod(object_getClass(index),sel_registerName("itemIndex"));
            if(!position||strcmp(method_getTypeEncoding(position),"{FolderItemIndex=Qi}16@0:8")) return @{@"error":@"Unexpected item index type"};
            [indices addObject:index];
        }
        if(indices.count!=refs.count||!folder||![folder respondsToSelector:sel_registerName("folderID")]) return @{@"error":@"Item references are stale or ambiguous; list items again"};
        id groups=obj(obj(objc_getClass("MTKernel"),"sharedKernel"),"makeGroupsTool");
        SEL move=sel_registerName("moveItemsAtIndices:toFolder:atPosition:callback:");
        Method method=class_getInstanceMethod(object_getClass(groups),move);
        if(!method||strcmp(method_getTypeEncoding(method),"v48@0:8@16@24q32@?40")) return @{@"error":@"Moving items is unavailable in this build"};
        ((void(*)(id,SEL,id,id,long,id))objc_msgSend)(groups,move,indices,folder,0,nil);
        return @{@"submitted":@YES,@"count":@(indices.count)};
    }
    if([operation isEqual:@"module_group_items"]) {
        // The app's own "new folder from selection". A wrong argument type would
        // latch the bridge, so every signature is checked without raising.
        if(!mayMutate(context)) return @{@"error":@"An approved project is required"};
        NSArray *refs=request[@"item_refs"];
        if(![refs isKindOfClass:NSArray.class]||refs.count<1||refs.count>1000) return @{@"error":@"Expected current item references"};
        NSMutableArray *indices=[NSMutableArray array];
        for(id item in nativeItems()) if([refs containsObject:itemKey(item)]) {
            id index=obj(item,"itemIndex");
            Method position=class_getInstanceMethod(object_getClass(index),sel_registerName("itemIndex"));
            if(!position||strcmp(method_getTypeEncoding(position),"{FolderItemIndex=Qi}16@0:8")) return @{@"error":@"Unexpected item index type"};
            [indices addObject:index];
        }
        if(indices.count!=refs.count) return @{@"error":@"Item references are stale or ambiguous; list items again"};
        id kernel=obj(objc_getClass("MTKernel"),"sharedKernel"),groups=obj(kernel,"makeGroupsTool"),root=obj(ui(),"rootFolderID");
        SEL create=sel_registerName("createFolderFromItemsAtIndices:inFolder:atPosition:select:itemFilter:callback:");
        Method method=class_getInstanceMethod(object_getClass(groups),create);
        if(!method||!root||![root respondsToSelector:sel_registerName("folderID")]) return @{@"error":@"Folder creation is unavailable in this build"};
        const char *types=method_getTypeEncoding(method);
        if(strcmp(types,"v60@0:8@16@24q32B40@44@?52")) return @{@"error":[NSString stringWithFormat:@"Unexpected folder method signature %s",types]};
        ((void(*)(id,SEL,id,id,long,BOOL,id,id))objc_msgSend)(groups,create,indices,root,0,NO,allItemFilter(),nil);
        return @{@"submitted":@YES,@"count":@(indices.count)};
    }
    if([operation isEqual:@"module_rename_item"] || [operation isEqual:@"module_select_items"]) {
        if(!mayMutate(context)) return @{@"error":@"An approved project is required"};
        NSArray *refs=[operation isEqual:@"module_select_items"] ? request[@"item_refs"] : (request[@"item_ref"] ? @[request[@"item_ref"]] : request[@"item_refs"]);
        if(![refs isKindOfClass:NSArray.class]||refs.count<1||refs.count>1000) return @{@"error":@"Expected current item references"};
        NSMutableArray *matches=[NSMutableArray array];
        for(id item in nativeItems()) if([refs containsObject:itemKey(item)]) [matches addObject:item];
        if(matches.count!=refs.count) return @{@"error":@"Item references are stale or ambiguous; list items again"};
        if([operation isEqual:@"module_rename_item"]) {
            NSString *name=request[@"name"];
            if(![name isKindOfClass:NSString.class]||name.length<1||name.length>100) return @{@"error":@"Invalid item name"};
            id kernel=obj(objc_getClass("MTKernel"),"sharedKernel"),groups=obj(kernel,"makeGroupsTool");
            require(groups,"setName:ofItemAtIndex:","v32@0:8@16@24");
            for(id match in matches) ((void(*)(id,SEL,id,id))objc_msgSend)(groups,sel_registerName("setName:ofItemAtIndex:"),name,obj(match,"itemIndex"));
            return @{@"submitted":@YES};
        }
        NSMutableArray *bodies=[NSMutableArray array];
        for(id item in matches) {
            if(![item isKindOfClass:objc_getClass("MTBodyItem")]) return @{@"error":@"This operation currently selects solid bodies only"};
            for(id body in itemBodies(item)) {
                if(![body isKindOfClass:objc_getClass("MTBodyID")]) return @{@"error":@"Unexpected body identity"};
                [bodies addObject:body];
            }
        }
        id selection=obj(obj(objc_getClass("MTKernel"),"sharedKernel"),"selection");
        id info=obj(obj(model(),"partSelectionController"),"getCurrentSelectionInfo");
        require(selection,"updateSelectionWithFolders:bodies:itemFilter:shouldSelect:selectionInfo:","v52@0:8@16@24@32B40@44");
        if(!bodies.count) return @{@"error":@"The selected items contain no native bodies"};
        NSSet *bodySet=[NSSet setWithArray:bodies];
        if(![bodySet respondsToSelector:sel_registerName("bodySet")]) return @{@"error":@"Expected a native body-ID set"};
        ((void(*)(id,SEL,id,id,id,BOOL,id))objc_msgSend)(selection,sel_registerName("updateSelectionWithFolders:bodies:itemFilter:shouldSelect:selectionInfo:"),@[],bodySet,allItemFilter(),YES,info);
        return @{@"submitted":@YES,@"body_count":@(bodies.count)};
    }
    if ([operation isEqual:@"module_gizmo"] || [operation isEqual:@"module_transform_value"]) {
        if(!mayMutate(context) || ![session()[@"active_tool"] isEqual:@"transform"]) return @{@"error":@"A bridge-started transform is required"};
        id annotations=obj(ui(),"annotations"),active=obj(annotations,"activeActionableAnnotation");
        if(!active) {
            require(annotations,"cycleActiveAnnotation","q16@0:8");
            ((long(*)(id,SEL))objc_msgSend)(annotations,sel_registerName("cycleActiveAnnotation"));
            active=obj(annotations,"activeActionableAnnotation");
        }
        if(!active || !boolean(active,"isTransformGizmo")) return @{@"error":@"Expected a native transform gizmo"};
        require(active,"valueTypeForElement:","@20@0:8I16");
        NSMutableArray *elements=[NSMutableArray array];
        for(unsigned i=0;i<6;i++) {
            id type=((id(*)(id,SEL,unsigned))objc_msgSend)(active,sel_registerName("valueTypeForElement:"),i);
            require(type,"numericType","{optional_MTHistoryVariableType=iq}16@0:8");
            OptionalUnit numeric=((OptionalUnit(*)(id,SEL))objc_msgSend)(type,sel_registerName("numericType"));
            if(numeric.present!=1 || numeric.value!=(i<3?1:2)) return @{@"error":@"Native transform element types changed"};
            [elements addObject:@{@"index":@(i),@"kind":i<3?@"length":@"angle",@"value":scalar(((id(*)(id,SEL,unsigned))objc_msgSend)(active,sel_registerName("valueForElement:"),i))}];
        }
        if([operation isEqual:@"module_gizmo"]) {
            uintptr_t native=0,delegate=0,data=0;
            double frame[9]={0};mach_vm_size_t size=0;
            if(!readWord((uintptr_t)(__bridge void *)active+8,&native)||!readWord(native+0x10,&delegate)||!readWord(delegate+8,&data)||mach_vm_read_overwrite(mach_task_self(),data+0x18,sizeof(frame),(mach_vm_address_t)frame,&size)!=KERN_SUCCESS||size!=sizeof(frame)) return @{@"error":@"Gizmo frame unreadable"};
            for(unsigned i=0;i<9;i++) if(!isfinite(frame[i])) return @{@"error":@"Invalid native transform frame"};
            // Like SPPlane, the native gizmo stores origin, normal, x axis.
            // The first rotation probe exposed the earlier incorrect x/y
            // interpretation. Native Y is normal cross X; Z is the normal.
            return @{@"elements":elements,@"origin_m":@[@(frame[0]),@(frame[1]),@(frame[2])],@"x_axis":@[@(frame[6]),@(frame[7]),@(frame[8])],@"y_axis":@[@(frame[4]*frame[8]-frame[5]*frame[7]),@(frame[5]*frame[6]-frame[3]*frame[8]),@(frame[3]*frame[7]-frame[4]*frame[6])],@"z_axis":@[@(frame[3]),@(frame[4]),@(frame[5])]};
        }
        NSNumber *index=request[@"element_index"],*value=request[@"value"];
        if(![index isKindOfClass:NSNumber.class]||index.doubleValue!=index.intValue||index.intValue<0||index.intValue>=6||![value isKindOfClass:NSNumber.class]||!isfinite(value.doubleValue)||fabs(value.doubleValue)>(index.intValue<3?200000:360)) return @{@"error":@"Expected element 0-5 and bounded mm or degree value"};
        id allocation=[objc_getClass("MTAnnotationElement") alloc];
        require(allocation,"initWithAnnotationID:elementIndex:","@28@0:8@16I24");
        id element=((id(*)(id,SEL,id,unsigned))objc_msgSend)(allocation,sel_registerName("initWithAnnotationID:elementIndex:"),obj(active,"annotationID"),index.unsignedIntValue);
        require(annotations,"updateActionableAnnotationElementWithExpression:expression:workspaceUnit:callback:","v48@0:8@16@24q32@?40");
        NSString *expression=[NSString stringWithFormat:@"%.9f %@",value.doubleValue,index.intValue<3?@"mm":@"deg"];
        session()[@"transform_status"]=@{@"pending":@YES,@"element":index,@"expression":expression};
        void(^completion)(BOOL)=^(BOOL result){dispatch_async(dispatch_get_main_queue(),^{session()[@"transform_status"]=@{@"pending":@NO,@"callback_result":@(result),@"element":index,@"expression":expression};});};
        ((void(*)(id,SEL,id,id,long,id))objc_msgSend)(annotations,sel_registerName("updateActionableAnnotationElementWithExpression:expression:workspaceUnit:callback:"),element,expression,integer(obj(ui(),"unitHandler"),"unit"),completion);
        return @{@"submitted":@YES,@"expression":expression};
    }
    if ([operation isEqual:@"module_annotation_probe"]) {
        if(!mayMutate(context)) return @{@"error":@"Verified test project required"};
        id annotations=obj(ui(),"annotations");
        id active=obj(annotations,"activeActionableAnnotation");
        if(!active && [request[@"activate"] boolValue] && [session()[@"active_tool"] isEqual:@"transform"]) {
            require(annotations,"cycleActiveAnnotation","q16@0:8");
            ((long(*)(id,SEL))objc_msgSend)(annotations,sel_registerName("cycleActiveAnnotation"));
            active=obj(annotations,"activeActionableAnnotation");
        }
        if(!active) return @{@"error":@"No active native annotation"};
        uintptr_t native=0,delegate=0,vtable=0;
        if(!readWord((uintptr_t)(__bridge void *)active+8,&native)||!readWord(native+0x10,&delegate)||!readWord(delegate,&vtable)) return @{@"error":@"Annotation delegate not readable"};
        NSMutableDictionary *methods=[NSMutableDictionary dictionary];
        for(NSNumber *offset in @[@0x30,@0x48,@0x60,@0x68,@0x70,@0x78,@0x90,@0x98]) {
            uintptr_t target=0;
            if(readWord(vtable+offset.unsignedIntegerValue,&target)) methods[offset.stringValue]=[NSString stringWithFormat:@"0x%lx",target-_dyld_get_image_vmaddr_slide(0)];
        }
        return @{@"class":NSStringFromClass([active class]),@"is_gizmo":@(boolean(active,"isTransformGizmo")),@"focused_element":scalar(obj(active,"focusedElement")),@"methods_unslid":methods};
    }
    if ([operation isEqual:@"module_debug_pointers"]) {
        if(!mayMutate(context)) return @{@"error":@"Verified test project required for debug inspection"};
        id controller=obj(model(),"partSelectionController");
        if(![controller isKindOfClass:objc_getClass("MTPartSelectionController")]) return @{@"error":@"Unexpected controller type"};
        uintptr_t object=(uintptr_t)(__bridge void *)controller,cpp=0,facade=0,weak=0;
        mach_vm_size_t n=0;
        if(mach_vm_read_overwrite(mach_task_self(),object+8,8,(mach_vm_address_t)&cpp,&n)!=KERN_SUCCESS||n!=8) return @{@"error":@"Controller pointer unreadable"};
        if(mach_vm_read_overwrite(mach_task_self(),cpp+8,8,(mach_vm_address_t)&facade,&n)!=KERN_SUCCESS||n!=8) return @{@"error":@"Facade pointer unreadable"};
        if(mach_vm_read_overwrite(mach_task_self(),facade+8,8,(mach_vm_address_t)&weak,&n)!=KERN_SUCCESS||n!=8) return @{@"error":@"Weak reference unreadable"};
        NSMutableDictionary *result=[@{@"controller":[NSString stringWithFormat:@"0x%lx",object],@"cpp_controller":[NSString stringWithFormat:@"0x%lx",cpp],@"kernel_facade":[NSString stringWithFormat:@"0x%lx",facade],@"weak_control_block":[NSString stringWithFormat:@"0x%lx",weak]} mutableCopy];
        uintptr_t delegate=0,delegateFacade=0,delegateWeak=0,vtable=0;
        if(readWord(cpp+0x2d8,&delegate) && delegate && readWord(delegate+8,&delegateFacade)) {
            result[@"active_selection_delegate"]=[NSString stringWithFormat:@"0x%lx",delegate];
            result[@"active_selection_facade"]=[NSString stringWithFormat:@"0x%lx",delegateFacade];
            BOOL readable=readWord(delegateFacade+8,&delegateWeak) && readWord(delegateWeak,&vtable);
            result[@"active_selection_weak"]=[NSString stringWithFormat:@"0x%lx",delegateWeak];
            result[@"active_selection_weak_readable"]=@(readable);
            result[@"same_facade_as_controller"]=@(delegateFacade==facade);
        }
        return result;
    }
    if ([operation isEqual:@"module_arm_test_creation"]) {
        session()[@"create_until"]=@([NSDate timeIntervalSinceReferenceDate]+600);
        return @{@"armed":@YES};
    }
    if ([operation isEqual:@"module_active_project"]) {
        NSString *project=activeProjectID(context[@"lab_root"]);
        long editor=integer(obj(app(),"editorController"),"activeEditor");
        if(!project) return @{@"open":@NO,@"active_editor":@(editor)};
        return @{@"open":@YES,@"project_id":project,@"title":projectTitle(context[@"lab_root"],project),@"active_editor":@(editor)};
    }
    if ([operation isEqual:@"module_resume_project"]) {
        NSString *root=context[@"lab_root"],*project=activeProjectID(root);
        if(!project||integer(obj(app(),"editorController"),"activeEditor")!=1)
            return @{@"error":@"Open one project in Modeling in Shapr3D Native Lab first"};
        NSDictionary *approved=[NSDictionary dictionaryWithContentsOfFile:[root stringByAppendingPathComponent:@"approved-projects.plist"]];
        if(![approved isKindOfClass:NSDictionary.class]||!approved[project])
            return @{@"error":@"This project has not been approved for editing. Call native_approve_project so the user can allow it.",@"project_id":project};
        if(!retainSelectionOwner()) return @{@"error":@"Selection owner unavailable or session retention limit reached"};
        if(![session()[@"project_id"] isEqual:project]) [session() removeObjectForKey:@"active_tool"];
        session()[@"owned"]=@YES;session()[@"project_id"]=project;
        return @{@"approved":@YES,@"project_id":project};
    }
    if ([operation isEqual:@"module_topology"]) {
        if(!mayMutate(context)) return @{@"error":@"An approved project is required"};
        NSArray *grids=request[@"grids"];
        double radius=[request[@"radius_mm"] doubleValue]/1000;
        NSString *wanted=request[@"body_id"];
        if(![grids isKindOfClass:NSArray.class]||grids.count<1||grids.count>40||!isfinite(radius)||radius<.000001||radius>.002) return @{@"error":@"Expected 1-40 ray grids and a 0.001-2 mm radius"};
        long total=0;
        for(NSDictionary *g in grids) {
            long nu=[g[@"nu"] longValue],nv=[g[@"nv"] longValue];
            if(nu<1||nv<1||nu>400||nv>400) return @{@"error":@"Grid too large"};
            total+=nu*nv;
        }
        if(total>200000) return @{@"error":@"Too many rays"};
        id controller=obj(model(),"partSelectionController");
        require(controller,"pickPartsWithCurrentToolsPickingSettings:","@80@0:8{PickingConeData={SPPoint3d=ddd}{SPPoint3d=ddd}dd}16");
        // "keep" adds to the previous scan, so parts of several bodies can be selected together.
        if(![request[@"keep"] boolValue]||!topologyParts||topologyGeneration!=[context[@"workspace_generation"] unsignedIntValue]) {
            topologyParts=[NSMutableDictionary dictionary];topologyCones=[NSMutableDictionary dictionary];
        }
        topologyGeneration=[context[@"workspace_generation"] unsignedIntValue];
        NSMutableDictionary *rows=[NSMutableDictionary dictionary];
        for(NSDictionary *g in grids) {
            double o[3],u[3],v[3],d[3];
            for(int k=0;k<3;k++) { o[k]=[g[@"origin_mm"][k] doubleValue]/1000;u[k]=[g[@"u_mm"][k] doubleValue]/1000;v[k]=[g[@"v_mm"][k] doubleValue]/1000;d[k]=[g[@"direction"][k] doubleValue]; }
            double length=sqrt(d[0]*d[0]+d[1]*d[1]+d[2]*d[2]);
            if(!isfinite(length)||length<1e-9) return @{@"error":@"Invalid ray direction"};
            for(int k=0;k<3;k++) d[k]/=length;
            long nu=[g[@"nu"] longValue],nv=[g[@"nv"] longValue];
            for(long i=0;i<nu;i++) for(long j=0;j<nv;j++) @autoreleasepool {
                double fu=nu>1 ? (double)i/(nu-1) : .5,fv=nv>1 ? (double)j/(nv-1) : .5,c[3];
                for(int k=0;k<3;k++) c[k]=o[k]+u[k]*fu+v[k]*fv;
                PickingConeData cone={{c[0]+d[0]*.5,c[1]+d[1]*.5,c[2]+d[2]*.5},{c[0]-d[0]*.5,c[1]-d[1]*.5,c[2]-d[2]*.5},radius,radius};
                NSArray *results=((id(*)(id,SEL,PickingConeData))objc_msgSend)(controller,sel_registerName("pickPartsWithCurrentToolsPickingSettings:"),cone);
                if(![results isKindOfClass:NSArray.class]) continue;
                for(id result in results) {
                    id part=obj(result,"primaryPickedShapePart"),body=obj(result,"pickedBody");
                    if(![part isKindOfClass:objc_getClass("MTBodyPartID")]) continue;
                    NSString *bodyRef=body ? scalar(obj(body,"debugDescription")) : (id)NSNull.null;
                    if(wanted && ![wanted isEqual:bodyRef]) continue;
                    NSString *ref=obj(part,"debugDescription");
                    if(![ref isKindOfClass:NSString.class]) continue;
                    require(result,"pickedPoint","{SPPoint3d=ddd}16@0:8");
                    SPPoint3d point=((SPPoint3d(*)(id,SEL))objc_msgSend)(result,sel_registerName("pickedPoint"));
                    require(result,"pickedNormal","{optional_SPVector3d=i{SPVector3d=ddd}}16@0:8");
                    OptionalVector normal=((OptionalVector(*)(id,SEL))objc_msgSend)(result,sel_registerName("pickedNormal"));
                    NSMutableDictionary *row=rows[ref];
                    if(!row) {
                        if(rows.count>=2000) continue;
                        row=[@{@"part_ref":ref,@"entity_type":@(integer(result,"pickedEntityType")),@"body_id":bodyRef,@"hits":@0,@"samples":[NSMutableArray array],@"normals":[NSMutableArray array]} mutableCopy];
                        rows[ref]=row;topologyParts[ref]=part;
                        [topologyCones setObject:[NSValue valueWithBytes:&cone objCType:@encode(PickingConeData)] forKey:ref];
                    }
                    long hits=[row[@"hits"] longValue]+1;row[@"hits"]=@(hits);
                    NSMutableArray *samples=row[@"samples"],*normals=row[@"normals"];
                    // Keep at most 64 samples spread over the whole scan.
                    NSDictionary *sample=@{@"p":point3(point),@"ray":@[@(c[0]*1000),@(c[1]*1000),@(c[2]*1000)],@"dir":@[@(d[0]),@(d[1]),@(d[2])]};
                    id n=normal.present==1 ? @[@(normal.value.x),@(normal.value.y),@(normal.value.z)] : NSNull.null;
                    if(samples.count<64) { [samples addObject:sample];[normals addObject:n]; }
                    else { unsigned slot=arc4random_uniform((uint32_t)hits); if(slot<64) { samples[slot]=sample;normals[slot]=n; } }
                }
            }
        }
        require(ui(),"boundingBoxForPart:","{optional_BoundingBox=i{?=[3f][3f]}}24@0:8@16");
        for(NSString *ref in rows.allKeys) {
            OptionalBoundingBox box=((OptionalBoundingBox(*)(id,SEL,id))objc_msgSend)(ui(),sel_registerName("boundingBoxForPart:"),topologyParts[ref]);
            if(box.present==1) rows[ref][@"box_m"]=@[@[@(box.minimum[0]),@(box.minimum[1]),@(box.minimum[2])],@[@(box.maximum[0]),@(box.maximum[1]),@(box.maximum[2])]];
        }
        return @{@"parts":rows.allValues,@"rays":@(total)};
    }
    if ([operation isEqual:@"module_select_part"]) {
        if(!mayMutate(context)||topologyGeneration!=[context[@"workspace_generation"] unsignedIntValue]) return @{@"error":@"Scan the topology of the approved project first"};
        NSString *ref=request[@"part_ref"];
        id part=[ref isKindOfClass:NSString.class] ? topologyParts[ref] : nil;
        NSValue *stored=part ? topologyCones[ref] : nil;
        if(!part||!stored) return @{@"error":@"Part is not in the latest topology scan"};
        PickingConeData data;[stored getValue:&data size:sizeof(data)];
        // The caller may choose where on the part to "tap": tool handles appear there.
        NSArray *through=request[@"ray_mm"],*along=request[@"direction"];
        if([through isKindOfClass:NSArray.class]&&through.count==3&&[along isKindOfClass:NSArray.class]&&along.count==3) {
            double c[3],d[3];
            for(int k=0;k<3;k++) { c[k]=[through[k] doubleValue]/1000;d[k]=[along[k] doubleValue]; }
            double length=sqrt(d[0]*d[0]+d[1]*d[1]+d[2]*d[2]);
            if(!isfinite(length)||length<1e-9||!isfinite(c[0]+c[1]+c[2])) return @{@"error":@"Invalid tap ray"};
            data.nearPoint=(SPPoint3d){c[0]+d[0]/length*.5,c[1]+d[1]/length*.5,c[2]+d[2]/length*.5};
            data.farPoint=(SPPoint3d){c[0]-d[0]/length*.5,c[1]-d[1]/length*.5,c[2]-d[2]/length*.5};
        }
        require(ui(),"isBodyPartSelected:","B24@0:8@16");
        if(((BOOL(*)(id,SEL,id))objc_msgSend)(ui(),sel_registerName("isBodyPartSelected:"),part)) return @{@"selected":@YES,@"already":@YES};
        id selection=obj(obj(objc_getClass("MTKernel"),"sharedKernel"),"selection");
        id info=obj(obj(model(),"partSelectionController"),"getCurrentSelectionInfo");
        long method=integer(info,"method"),modes=integer(info,"modes");
        NSNumber *wantedModes=request[@"modes"];
        if([wantedModes isKindOfClass:NSNumber.class]) {
            if(wantedModes.longValue<0||wantedModes.longValue>7) return @{@"error":@"Selection modes must be 0 to 7"};
            id allocated=[objc_getClass("MTSelectionInfo") alloc];
            require(allocated,"initWithMethod:modes:","@32@0:8q16q24");
            info=((id(*)(id,SEL,long,long))objc_msgSend)(allocated,sel_registerName("initWithMethod:modes:"),method,wantedModes.longValue);
        }
        require(selection,"updateSelectionWithCone:pickedPart:selectionInfo:","v104@0:8{optional_PickingCone=i{PickingConeData={SPPoint3d=ddd}{SPPoint3d=ddd}dd}}16@88@96");
        OptionalPickingCone cone={1,data};
        ((void(*)(id,SEL,OptionalPickingCone,id,id))objc_msgSend)(selection,sel_registerName("updateSelectionWithCone:pickedPart:selectionInfo:"),cone,part,info);
        return @{@"submitted":@YES,@"method":@(method),@"default_modes":@(modes)};
    }
    if ([operation isEqual:@"module_part_selected"]) {
        id part=[request[@"part_ref"] isKindOfClass:NSString.class] ? topologyParts[request[@"part_ref"]] : nil;
        if(!mayMutate(context)||!part) return @{@"error":@"Part is not in the latest topology scan"};
        require(ui(),"isBodyPartSelected:","B24@0:8@16");
        return @{@"selected":@(((BOOL(*)(id,SEL,id))objc_msgSend)(ui(),sel_registerName("isBodyPartSelected:"),part))};
    }
    if ([operation isEqual:@"module_rectangle"]) {
        if(!mayMutate(context)||!boolean(ui(),"isEmpty")) return @{@"error":@"An empty owned test workspace is required"};
        if(!retainSelectionOwner()) return @{@"error":@"Selection owner unavailable or session retention limit reached"};
        NSNumber *width=request[@"width_mm"],*height=request[@"height_mm"];
        if(![width isKindOfClass:NSNumber.class]||![height isKindOfClass:NSNumber.class]||!isfinite(width.doubleValue)||!isfinite(height.doubleValue)||width.doubleValue<=0||height.doubleValue<=0||width.doubleValue>100||height.doubleValue>100)
            return @{@"error":@"Expected rectangle dimensions between zero and 100 mm"};
        NSString *path=[context[@"lab_root"] stringByAppendingPathComponent:@"native-test-rectangle.dxf"];
        NSMutableString *dxf=[@"0\nSECTION\n2\nHEADER\n9\n$ACADVER\n1\nAC1009\n9\n$INSUNITS\n70\n4\n0\nENDSEC\n0\nSECTION\n2\nENTITIES\n" mutableCopy];
        double w=width.doubleValue/2,h=height.doubleValue/2,points[5][2]={{-w,-h},{w,-h},{w,h},{-w,h},{-w,-h}};
        for(unsigned i=0;i<4;i++) [dxf appendFormat:@"0\nLINE\n8\nNativeTest\n10\n%.9f\n20\n%.9f\n30\n0\n11\n%.9f\n21\n%.9f\n31\n0\n",points[i][0],points[i][1],points[i+1][0],points[i+1][1]];
        [dxf appendString:@"0\nENDSEC\n0\nEOF\n"];
        NSError *error=nil;if(![dxf writeToFile:path atomically:YES encoding:NSUTF8StringEncoding error:&error]) return @{@"error":error.localizedDescription};
        id controller=obj(app(),"importController");
        require(controller,"importFileIntoCurrentProjectAtPath:originalFileName:options:onProgress:","v48@0:8@16@24@32@?40");
        double oneMillimeter=((double(*)(id,SEL,double,long))objc_msgSend)(objc_getClass("MTUnitConverter"),sel_registerName("convertToMeter:fromUnit:"),1.0,0);
        if(fabs(oneMillimeter-.001)>1e-12) return @{@"error":@"Millimeter enum verification failed"};
        id options=[objc_getClass("MTFileImportOptions") new];
        require(options,"setUnit:","v32@0:8{optional_MTUnit=iq}16");
        OptionalUnit unit={1,0};
        ((void(*)(id,SEL,OptionalUnit))objc_msgSend)(options,sel_registerName("setUnit:"),unit);
        ((void(*)(id,SEL,BOOL))objc_msgSend)(options,sel_registerName("setShouldReplaceProject:"),NO);
        session()[@"import_status"]=@{@"submitted":@YES,@"callback_count":@0,@"width_mm":width,@"height_mm":height};
        // A nil block becomes an empty std::function. The native progress
        // dispatcher calls it unconditionally and throws bad_function_call.
        void(^progress)(NativeImportProgress)=^(NativeImportProgress payload){
            (void)payload;
            dispatch_async(dispatch_get_main_queue(),^{
                NSMutableDictionary *state=[session()[@"import_status"] mutableCopy];
                state[@"callback_count"]=@([state[@"callback_count"] unsignedIntValue]+1);
                state[@"last_callback_time"]=@([NSDate timeIntervalSinceReferenceDate]);
                session()[@"import_status"]=state;
            });
        };
        ((void(*)(id,SEL,id,id,id,id))objc_msgSend)(controller,sel_registerName("importFileIntoCurrentProjectAtPath:originalFileName:options:onProgress:"),[NSURL fileURLWithPath:path],@"Native Test Rectangle.dxf",options,progress);
        return @{@"submitted":@YES,@"input":@"four DXF sketch lines"};
    }
    if ([operation isEqual:@"module_profile"]) {
        if(!mayMutate(context)) return @{@"error":@"An approved project must be open"};
        if(!retainSelectionOwner()) return @{@"error":@"Selection owner unavailable or session retention limit reached"};
        NSArray *entities=request[@"entities"];
        NSString *name=request[@"name"];
        double z=[request[@"z_mm"] doubleValue];
        if(![entities isKindOfClass:NSArray.class] || entities.count<1 || entities.count>1000 || ![name isKindOfClass:NSString.class] || name.length<1 || name.length>80 || [name rangeOfCharacterFromSet:NSCharacterSet.newlineCharacterSet].location!=NSNotFound || !isfinite(z) || fabs(z)>200000) return @{@"error":@"Invalid bounded sketch profile"};
        NSMutableString *dxf=[@"0\nSECTION\n2\nHEADER\n9\n$ACADVER\n1\nAC1009\n9\n$INSUNITS\n70\n4\n0\nENDSEC\n0\nSECTION\n2\nENTITIES\n" mutableCopy];
        for(NSDictionary *e in entities) {
            if(![e isKindOfClass:NSDictionary.class]) return @{@"error":@"Expected entity objects"};
            NSString *kind=e[@"kind"];
            NSArray *keys=[kind isEqual:@"line"] ? @[@"x1",@"y1",@"x2",@"y2"] : ([kind isEqual:@"circle"] ? @[@"x",@"y",@"radius"] : ([kind isEqual:@"arc"] ? @[@"x",@"y",@"radius",@"start_deg",@"end_deg"] : nil));
            if(!keys) return @{@"error":@"Only lines, circles and arcs are supported"};
            for(NSString *key in keys) if(![e[key] isKindOfClass:NSNumber.class] || !isfinite([e[key] doubleValue]) || fabs([e[key] doubleValue])>([key hasSuffix:@"_deg"]?360:200000)) return @{@"error":@"Invalid profile coordinate"};
            if([kind isEqual:@"line"]) [dxf appendFormat:@"0\nLINE\n8\n%@\n10\n%.9f\n20\n%.9f\n30\n%.9f\n11\n%.9f\n21\n%.9f\n31\n%.9f\n",name,[e[@"x1"] doubleValue],[e[@"y1"] doubleValue],z,[e[@"x2"] doubleValue],[e[@"y2"] doubleValue],z];
            else {
                double radius=[e[@"radius"] doubleValue];
                if(radius<=0 || radius>200000) return @{@"error":@"Radius must be between zero and 200 m"};
                [dxf appendFormat:@"0\n%@\n8\n%@\n10\n%.9f\n20\n%.9f\n30\n%.9f\n40\n%.9f\n",[kind uppercaseString],name,[e[@"x"] doubleValue],[e[@"y"] doubleValue],z,radius];
                if([kind isEqual:@"arc"]) [dxf appendFormat:@"50\n%.9f\n51\n%.9f\n",[e[@"start_deg"] doubleValue],[e[@"end_deg"] doubleValue]];
            }
        }
        [dxf appendString:@"0\nENDSEC\n0\nEOF\n"];
        NSString *path=[context[@"lab_root"] stringByAppendingPathComponent:[NSString stringWithFormat:@"profile-%@.dxf",NSUUID.UUID.UUIDString]];
        NSError *error=nil;if(![dxf writeToFile:path atomically:YES encoding:NSUTF8StringEncoding error:&error]) return @{@"error":error.localizedDescription};
        id controller=obj(app(),"importController");
        require(controller,"importFileIntoCurrentProjectAtPath:originalFileName:options:onProgress:","v48@0:8@16@24@32@?40");
        id options=[objc_getClass("MTFileImportOptions") new];
        require(options,"setUnit:","v32@0:8{optional_MTUnit=iq}16");
        ((void(*)(id,SEL,OptionalUnit))objc_msgSend)(options,sel_registerName("setUnit:"),(OptionalUnit){1,0});
        ((void(*)(id,SEL,BOOL))objc_msgSend)(options,sel_registerName("setShouldReplaceProject:"),NO);
        session()[@"import_status"]=@{@"submitted":@YES,@"callback_count":@0,@"name":name,@"z_mm":@(z)};
        void(^progress)(NativeImportProgress)=^(NativeImportProgress payload){
            (void)payload;
            dispatch_async(dispatch_get_main_queue(),^{
                NSMutableDictionary *s=[session()[@"import_status"] mutableCopy];
                s[@"callback_count"]=@([s[@"callback_count"] unsignedIntValue]+1);
                s[@"last_callback_time"]=@([NSDate timeIntervalSinceReferenceDate]);
                session()[@"import_status"]=s;
            });
        };
        ((void(*)(id,SEL,id,id,id,id))objc_msgSend)(controller,sel_registerName("importFileIntoCurrentProjectAtPath:originalFileName:options:onProgress:"),[NSURL fileURLWithPath:path],[name stringByAppendingString:@".dxf"],options,progress);
        return @{@"submitted":@YES,@"input":@"2D DXF curves; solids are created by native tools"};
    }
    if ([operation isEqual:@"module_command"]) {
        NSNumber *number=request[@"command_id"];
        NSArray *allowed=@[@6,@7,@8,@9,@10,@11,@12,@13,@14,@15,@16,@17,@18,@77,@174,@264,@204,@261,@31,@278,@279,@280,@281,@283,@284,@97,@248,@249,@220,@277,@119,@292,@43,@141,@32,@89,@90,@228,@222,@223,@205,@274,@94,@236,@243,@266,@227,@269,@263,@258,@270,@233,@224,@229,@91,@76,@293,@280,@281,@283,@284,@110,@112,@114,@115,@117,@118,@73,@195];
        if(!mayMutate(context)||![number isKindOfClass:NSNumber.class]||number.doubleValue!=number.longValue||![allowed containsObject:number]) return @{@"error":@"Command is not in the scoped native allowlist"};
        if(number.longValue==43 && !boolean(ui(),"hasSelection")) return @{@"already_clear":@YES};
        if(number.longValue==94 && !session()[@"active_tool"]) return @{@"error":@"No bridge-started tool to cancel"};
        if(!command(number.longValue)) return @{@"error":@"Native command is currently unavailable",@"command_id":number};
        if(number.longValue==220) session()[@"active_tool"]=@"extrude";
        if(number.longValue==228) session()[@"active_tool"]=@"loft";
        if(number.longValue==274) session()[@"active_tool"]=@"union";
        if(number.longValue==236) session()[@"active_tool"]=@"transform";
        NSDictionary *newTools=@{@264:@"scale",@204:@"align",@261:@"scale",@248:@"pattern_circular",@249:@"pattern_linear",@243:@"offset_face",@266:@"shell",@227:@"intersect",@269:@"subtract",@263:@"scale",@258:@"revolve",@270:@"sweep",@233:@"mirror"};
        if(newTools[number]) session()[@"active_tool"]=newTools[number];
        if(number.longValue==229) session()[@"active_tool"]=@"measure";
        if(number.longValue==94) [session() removeObjectForKey:@"active_tool"];
        if(number.longValue==222||number.longValue==223||number.longValue==205) session()[@"active_tool"]=@"fillet";
        return @{@"submitted":@YES};
    }
    if ([operation isEqual:@"module_distance"]) {
        if(!mayMutate(context)||![@[@"extrude",@"fillet",@"offset_face",@"shell"] containsObject:session()[@"active_tool"] ?: @""]) return @{@"error":@"Start a supported native distance tool in the owned test project first"};
        NSNumber *number=request[@"distance_mm"];
        if(![number isKindOfClass:NSNumber.class]||!isfinite(number.doubleValue)||number.doubleValue==0||fabs(number.doubleValue)>200000)
            return @{@"error":@"Expected a nonzero distance of at most 200 m"};
        id annotations=obj(ui(),"annotations"),active=obj(annotations,"activeActionableAnnotation");
        id index=obj(active,"focusedElement"),identifier=obj(active,"annotationID");
        if(active && !index && !boolean(active,"isTransformGizmo")) {
            require(active,"getFocusableElementFor:","@20@0:8I16");
            index=((id(*)(id,SEL,unsigned))objc_msgSend)(active,sel_registerName("getFocusableElementFor:"),0);
        }
        if(!identifier||![index isKindOfClass:NSNumber.class]) return @{@"error":@"No focused native extrusion parameter"};
        require(active,"valueTypeForElement:","@20@0:8I16");
        id valueType=((id(*)(id,SEL,unsigned))objc_msgSend)(active,sel_registerName("valueTypeForElement:"),[index unsignedIntValue]);
        require(valueType,"numericType","{optional_MTHistoryVariableType=iq}16@0:8");
        OptionalUnit kind=((OptionalUnit(*)(id,SEL))objc_msgSend)(valueType,sel_registerName("numericType"));
        if(kind.present!=1||kind.value!=1) return @{@"error":@"Expected a native length parameter"};
        id allocation=[objc_getClass("MTAnnotationElement") alloc];
        require(allocation,"initWithAnnotationID:elementIndex:","@28@0:8@16I24");
        id element=((id(*)(id,SEL,id,unsigned))objc_msgSend)(allocation,sel_registerName("initWithAnnotationID:elementIndex:"),identifier,[index unsignedIntValue]);
        require(annotations,"updateActionableAnnotationElementWithExpression:expression:workspaceUnit:callback:","v48@0:8@16@24q32@?40");
        NSString *expression=[NSString stringWithFormat:@"%.9f mm",number.doubleValue];
        long unit=integer(obj(ui(),"unitHandler"),"unit");
        session()[@"distance_status"]=@{@"pending":@YES,@"expression":expression};
        // Verified block adapter 0x100703be8 forwards a single byte (BOOL).
        void(^completion)(BOOL)=^(BOOL result){
            dispatch_async(dispatch_get_main_queue(),^{
                session()[@"distance_status"]=@{@"pending":@NO,@"callback_result":@(result),@"expression":expression};
            });
        };
        ((void(*)(id,SEL,id,id,long,id))objc_msgSend)(annotations,sel_registerName("updateActionableAnnotationElementWithExpression:expression:workspaceUnit:callback:"),element,expression,unit,completion);
        return @{@"submitted":@YES,@"expression":expression};
    }
    if ([operation isEqual:@"module_restore_default"]) {
        if(!mayMutate(context)||session()[@"active_tool"]) return @{@"error":@"A verified idle test workspace is required"};
        require(model(),"changeToDefaultTool","v16@0:8");
        ((void(*)(id,SEL))objc_msgSend)(model(),sel_registerName("changeToDefaultTool"));
        return @{@"submitted":@YES};
    }
    if ([operation isEqual:@"module_cancel"]) {
        if(!mayMutate(context)||!session()[@"active_tool"]) return @{@"error":@"No bridge-started tool to cancel"};
        id controller=obj(model(),"toolsController");
        require(controller,"cancelTools:","v24@0:8@?16");
        session()[@"cancel_status"]=@{@"pending":@YES};
        // Build 11926 block adapter 0x1007380d8 invokes a void(void) block.
        require(model(),"changeToDefaultTool","v16@0:8");
        void(^completion)(void)=^{dispatch_async(dispatch_get_main_queue(),^{((void(*)(id,SEL))objc_msgSend)(model(),sel_registerName("changeToDefaultTool"));[session() removeObjectForKey:@"active_tool"];session()[@"cancel_status"]=@{@"pending":@NO};});};
        ((void(*)(id,SEL,id))objc_msgSend)(controller,sel_registerName("cancelTools:"),completion);
        return @{@"submitted":@YES};
    }
    if ([operation isEqual:@"module_finish"]) {
        if(!mayMutate(context)||!session()[@"active_tool"]) return @{@"error":@"No bridge-started tool to finish"};
        id controller=obj(model(),"toolsController");
        require(controller,"finishTool","v16@0:8");
        // One-sided extrusion may be a quick tool; notInModalTool is true
        // even while its active distance annotation is being edited.
        if(!obj(obj(ui(),"annotations"),"activeActionableAnnotation")&&[session()[@"active_tool"] isEqual:@"extrude"]) {
            if(boolean(ui(),"hasBodies") && boolean(controller,"notInModalTool")) {
                [session() removeObjectForKey:@"active_tool"];
                return @{@"already_finished":@YES};
            }
            return @{@"error":@"No active bridge-started extrusion annotation"};
        }
        ((void(*)(id,SEL))objc_msgSend)(controller,sel_registerName("finishTool"));
        if([@[@"transform",@"offset_face",@"shell",@"fillet",@"scale",@"pattern_linear",@"pattern_circular",@"revolve",@"sweep",@"align"] containsObject:session()[@"active_tool"]]) {
            require(model(),"changeToDefaultTool","v16@0:8");
            ((void(*)(id,SEL))objc_msgSend)(model(),sel_registerName("changeToDefaultTool"));
        }
        [session() removeObjectForKey:@"active_tool"];
        return @{@"submitted":@YES};
    }
    if ([operation isEqual:@"module_history_value"] || [operation isEqual:@"module_history_choice"]) {
        BOOL choiceEdit=[operation isEqual:@"module_history_choice"];
        NSNumber *choice=request[@"choice"];
        NSNumber *number=request[@"distance_mm"];
        if(choiceEdit && (![choice isKindOfClass:NSNumber.class] || choice.doubleValue!=choice.longValue)) return @{@"error":@"Expected an integer native choice key"};
        NSString *requestedExpression=choiceEdit ? choice.stringValue : request[@"expression"];
        BOOL validExpression=[requestedExpression isKindOfClass:NSString.class] && requestedExpression.length>0 && requestedExpression.length<=256 && [requestedExpression rangeOfCharacterFromSet:NSCharacterSet.controlCharacterSet].location==NSNotFound;
        if(!mayMutate(context)||(!validExpression && (![number isKindOfClass:NSNumber.class]||!isfinite(number.doubleValue)||fabs(number.doubleValue)>250)))
            return @{@"error":@"Expected a bounded dimension in the owned test project"};
        id history=obj(objc_getClass("MTDesignHistoryStepsListUI"),"sharedDesignHistoryStepsListUI");
        NSArray *containers=obj(history,"stepContainers");
        NSInteger stepIndex=request[@"step_index"] ? [request[@"step_index"] integerValue] : 1;
        if(![containers isKindOfClass:NSArray.class]||stepIndex<0||stepIndex>=(NSInteger)containers.count||(!request[@"step_index"]&&containers.count!=2)||!boolean(ui(),"hasBodies")) return @{@"error":@"Expected an existing solid-producing history step"};
        id step=obj(containers[(NSUInteger)stepIndex],"step");
        if(request[@"expected_step_name"] && ![request[@"expected_step_name"] isEqual:obj(step,"name")]) return @{@"error":@"History changed; inspect steps again"};
        NSString *requestedLabel=request[@"label"];
        if(requestedLabel && ![requestedLabel isKindOfClass:NSString.class]) return @{@"error":@"Expected a parameter label"};
        NSMutableArray *matches=[NSMutableArray array];
        for(id parameter in obj(step,"parameters")) {
            id definition=obj(parameter,"definition");
            NSString *label=obj(definition,"label");
            if((requestedLabel ? [label isEqual:requestedLabel] : ([label isEqual:@"Abstand"] || [label isEqual:@"Distance"])) && integer(obj(definition,"valueInfo"),"type")== (choiceEdit ? 2 : 1)) [matches addObject:parameter];
        }
        NSNumber *occurrence=request[@"occurrence"];
        if([occurrence isKindOfClass:NSNumber.class]&&occurrence.integerValue>=0&&occurrence.integerValue<(NSInteger)matches.count) matches=[@[matches[occurrence.unsignedIntegerValue]] mutableCopy];
        if(matches.count!=1) return @{@"error":@"Could not identify a unique history value parameter"};
        if(choiceEdit) {
            id choices=obj(obj(obj(obj(matches[0],"definition"),"valueInfo"),"choiceValueInfo"),"keyToOption");
            if(![choices isKindOfClass:NSDictionary.class] || !choices[choice]) return @{@"error":@"Requested choice is not offered by the native parameter"};
        }
        id parameterID=obj(matches[0],"backingID");
        if(![parameterID isKindOfClass:objc_getClass("MTDesignHistoryParameterID")]) return @{@"error":@"Unexpected native history parameter identifier"};
        require(parameterID,"value","{DesignHistoryParameterID=I}16@0:8");
        require(history,"setStepValueParameter:valueToParse:workspaceUnit:callback:","v48@0:8@16@24q32@?40");
        NSString *expression=validExpression ? requestedExpression : [NSString stringWithFormat:@"%.9f mm",number.doubleValue];
        session()[@"history_edit_status"]=@{@"pending":@YES,@"expression":expression};
        // Adapter at 0x100746b1c sign-extends the native status to long.
        void(^completion)(long)=^(long result){
            dispatch_async(dispatch_get_main_queue(),^{session()[@"history_edit_status"]=@{@"pending":@NO,@"callback_status":@(result),@"expression":expression};});
        };
        ((void(*)(id,SEL,id,id,long,id))objc_msgSend)(history,sel_registerName("setStepValueParameter:valueToParse:workspaceUnit:callback:"),parameterID,expression,integer(obj(ui(),"unitHandler"),"unit"),completion);
        return @{@"submitted":@YES,@"expression":expression};
    }
    if ([operation isEqual:@"module_close_empty_workspace"]) {
        if(!boolean(ui(),"isEmpty")) return @{@"error":@"Only an empty workspace may be closed by this experiment"};
        return command(3) ? @{@"submitted":@YES} : @{@"error":@"Close is unavailable"};
    }
    if ([operation isEqual:@"module_create_project"]) {
        if ([session()[@"owned"] boolValue]) return @{@"error":@"This session already owns a test project"};
        session()[@"create_until"]=@([NSDate timeIntervalSinceReferenceDate]+15);
        return command(100) ? @{@"submitted":@YES} : @{@"error":@"New project is unavailable"};
    }
    if ([operation isEqual:@"module_inspect"]) {
        NSMutableDictionary *r=[@{@"module":@SHAPR_MODULE_VERSION,@"can_mutate":@(mayMutate(context)),@"last_pick":lastPick ?: NSNull.null,@"retained_selection_owners":@(selectionOwners().count)} mutableCopy];
        if(selectedCandidate && mayMutate(context) && candidateGeneration==[context[@"workspace_generation"] unsignedIntValue]) {
            require(ui(),"isBodyPartSelected:","B24@0:8@16");
            r[@"candidate_selection"]=@{@"part_ref":scalar(obj(selectedCandidate,"debugDescription")),@"selected":@(((BOOL(*)(id,SEL,id))objc_msgSend)(ui(),sel_registerName("isBodyPartSelected:"),selectedCandidate))};
        }
        r[@"project_session"]=[session() copy];
        r[@"import_status"]=session()[@"import_status"] ?: NSNull.null;
        NSMutableArray *historyRows=[NSMutableArray array];
        id history=obj(objc_getClass("MTDesignHistoryStepsListUI"),"sharedDesignHistoryStepsListUI");
        for(id container in obj(history,"stepContainers")) {
            id step=obj(container,"step");
            NSMutableArray *parameters=[NSMutableArray array],*allParameters=[NSMutableArray array];
            for(id parameter in obj(step,"parameters")) {
                id definition=obj(parameter,"definition");
                long type=integer(obj(definition,"valueInfo"),"type");
                NSMutableDictionary *summary=[@{@"label":scalar(obj(definition,"label")),@"type":@(type),@"has_value":@(boolean(parameter,"hasValue"))} mutableCopy];
                if(type==2 && boolean(parameter,"hasValue")) {
                    summary[@"choice"]=@(integer(parameter,"choiceValue"));
                    id info=obj(obj(definition,"valueInfo"),"choiceValueInfo");
                    NSDictionary *choices=obj(info,"keyToOption");
                    NSMutableArray *options=[NSMutableArray array];
                    if([choices isKindOfClass:NSDictionary.class]) for(id key in choices) {
                        id option=choices[key];
                        [options addObject:@{@"key":scalar(key),@"class":NSStringFromClass([option class]),@"name":scalar(obj(option,"name")),@"label":scalar(obj(option,"label"))}];
                    }
                    summary[@"options"]=options;
                }
                [allParameters addObject:summary];
                if(!boolean(parameter,"hasValue")||type!=1) continue;
                NSMutableDictionary *p=[@{@"label":scalar(obj(definition,"label")),@"is_expression":@(boolean(parameter,"isExpression"))} mutableCopy];
                if(boolean(parameter,"isExpression")) {
                    id expression=obj(parameter,"expressionValue");
                    p[@"expression_class"]=expression ? NSStringFromClass([expression class]) : @"";
                    if([expression isKindOfClass:objc_getClass("MTExpression")]) {
                        p[@"expression"]=scalar(obj(expression,"expression"));
                        p[@"evaluated_value"]=scalar(obj(expression,"value"));
                    }
                } else {
                    require(parameter,"numericValue","d16@0:8");
                    double value=((double(*)(id,SEL))objc_msgSend)(parameter,sel_registerName("numericValue"));
                    if(isfinite(value)) p[@"evaluated_value"]=@(value);
                }
                [parameters addObject:p];
            }
            [historyRows addObject:@{@"name":scalar(obj(step,"name")),@"numeric_parameters":parameters,@"parameters":allParameters}];
        }
        r[@"history"]=historyRows;
        id manager=obj(objc_getClass("MTDesignHistoryManager"),"sharedDesignHistoryManager");
        if([manager respondsToSelector:sel_registerName("hasStepWithError")]) r[@"history_has_error"]=@(boolean(manager,"hasStepWithError"));
        id interface=ui();
        r[@"empty"]=@(boolean(interface,"isEmpty"));
        require(interface,"boundingBoxForScope:","{optional_BoundingBox=i{?=[3f][3f]}}24@0:8q16");
        OptionalBoundingBox box=((OptionalBoundingBox(*)(id,SEL,long))objc_msgSend)(interface,sel_registerName("boundingBoxForScope:"),0);
        if(box.present==1) r[@"bounding_box_m"]=@{@"minimum":@[@(box.minimum[0]),@(box.minimum[1]),@(box.minimum[2])],@"maximum":@[@(box.maximum[0]),@(box.maximum[1]),@(box.maximum[2])]};
        id annotations=obj(interface,"annotations"),active=obj(annotations,"activeActionableAnnotation");
        id focused=obj(active,"focusedElement");
        r[@"active_annotation_class"]=active ? NSStringFromClass([active class]) : @"";
        r[@"active_annotation_id"]=scalar(obj(obj(active,"annotationID"),"description"));
        r[@"focused_element"]=scalar(focused);
        if (active && [focused isKindOfClass:NSNumber.class]) {
            unsigned index=[focused unsignedIntValue];
            r[@"active_value"]=scalar(((id(*)(id,SEL,unsigned))objc_msgSend)(active,sel_registerName("valueForElement:"),index));
            r[@"active_expression"]=scalar(((id(*)(id,SEL,unsigned))objc_msgSend)(active,sel_registerName("expressionForElement:"),index));
        }
        return r;
    }
    if ([operation isEqual:@"module_pick"]) {
        if (!mayMutate(context)) return @{@"error":@"An owned test workspace is required"};
        double x=[request[@"x_mm"] doubleValue],y=[request[@"y_mm"] doubleValue],z=[request[@"z_mm"] doubleValue];
        if (!isfinite(x)||!isfinite(y)||!isfinite(z)||fabs(x)>200000||fabs(y)>200000||fabs(z)>200000) return @{@"error":@"Expected bounded coordinates in mm"};
        double depth=request[@"z_mm"] ? .0001 : .3;
        double radius=request[@"radius_mm"] ? [request[@"radius_mm"] doubleValue]/1000 : .000001;
        if(!isfinite(radius)||radius<.000001||radius>.001) return @{@"error":@"Pick radius must be 0.001 to 1 mm"};
        PickingConeData cone={{x/1000,y/1000,z/1000+depth},{x/1000,y/1000,z/1000-depth},radius,radius};
        if(request[@"direction"]) {
            NSArray *v=request[@"direction"];
            if(![v isKindOfClass:NSArray.class]||v.count!=3) return @{@"error":@"Pick direction requires three finite coordinates"};
            double dx=[v[0] doubleValue],dy=[v[1] doubleValue],dz=[v[2] doubleValue],length=sqrt(dx*dx+dy*dy+dz*dz);
            if(!isfinite(length)||length<1e-9) return @{@"error":@"Pick direction must be finite and nonzero"};
            dx/=length;dy/=length;dz/=length;
            cone=(PickingConeData){{x/1000+dx*depth,y/1000+dy*depth,z/1000+dz*depth},{x/1000-dx*depth,y/1000-dy*depth,z/1000-dz*depth},radius,radius};
        }
        id controller=obj(model(),"partSelectionController");
        require(controller,"pickPartsWithCurrentToolsPickingSettings:","@80@0:8{PickingConeData={SPPoint3d=ddd}{SPPoint3d=ddd}dd}16");
        NSArray *results=((id(*)(id,SEL,PickingConeData))objc_msgSend)(controller,sel_registerName("pickPartsWithCurrentToolsPickingSettings:"),cone);
        if (![results isKindOfClass:NSArray.class]||results.count>100) return @{@"error":@"Unexpected native pick results"};
        NSMutableArray *raw=[NSMutableArray array];
        NSMutableOrderedSet *nativeParts=[NSMutableOrderedSet orderedSet];
        for(id result in results) {
            require(result,"primaryPickedShapePart","@16@0:8");
            id part=obj(result,"primaryPickedShapePart");
            long kind=integer(result,"pickedEntityType");
            id body=obj(result,"pickedBody");
            BOOL matchKind=!request[@"entity_type"] || [request[@"entity_type"] longValue]==kind;
            BOOL matchBody=!request[@"body_id"] || [request[@"body_id"] isEqual:obj(body,"debugDescription")];
            require(result,"pickedPoint","{SPPoint3d=ddd}16@0:8");
            SPPoint3d point=((SPPoint3d(*)(id,SEL))objc_msgSend)(result,sel_registerName("pickedPoint"));
            double hitDistance=hypot(hypot(point.x-x/1000,point.y-y/1000),point.z-z/1000);
            // The native API uses the cone as an infinite ray. Enforce the
            // requested world-space neighborhood ourselves, including depth.
            BOOL matchDistance=!request[@"z_mm"] || hitDistance<=radius+1e-7;
            if(part && matchKind && matchBody && matchDistance && (![request[@"profiles_only"] boolValue] || kind==3)) {
                if(![part isKindOfClass:objc_getClass("MTBodyPartID")]) return @{@"error":@"Unexpected native part identifier type"};
                require(part,"bodyPartID","{BodyPartID={TopolID=iI}I}16@0:8");
                [nativeParts addObject:part];
            }
            require(result,"pickedNormal","{optional_SPVector3d=i{SPVector3d=ddd}}16@0:8");
            OptionalVector normal=((OptionalVector(*)(id,SEL))objc_msgSend)(result,sel_registerName("pickedNormal"));
            NSMutableDictionary *row=[@{@"entity_type":@(kind),@"matches_filter":@(matchKind&&matchBody&&matchDistance),@"hit_distance_mm":@(hitDistance*1000),@"result_type":@(integer(result,"resultType")),@"class":NSStringFromClass([result class]),@"primary_part":part ? scalar(obj(part,"debugDescription")) : NSNull.null,@"body_id":body ? scalar(obj(body,"debugDescription")) : NSNull.null,@"point_m":@[@(point.x),@(point.y),@(point.z)]} mutableCopy];
            if(normal.present==1) row[@"normal"]=@[@(normal.value.x),@(normal.value.y),@(normal.value.z)];
            [raw addObject:row];
        }
        selectedCandidate=nil;
        pickedCandidates=nil;
        if(nativeParts.count==0) {
            lastPick=@{@"pending":@NO,@"raw_results":raw,@"selectable_candidate":@NO};
            return lastPick;
        }
        lastPick=@{@"pending":@YES,@"raw_results":raw};
        unsigned generation=[context[@"workspace_generation"] unsignedIntValue];
        id kernel=obj(objc_getClass("MTKernel"),"sharedKernel");
        require(kernel,"filterAndEnrichPickingResults:pickingCone:shouldIncludeBodyNames:shouldFilterOutNonOverlappingParts:completion:","v104@0:8@16{PickingConeData={SPPoint3d=ddd}{SPPoint3d=ddd}dd}24B88B92@?96");
        void(^completion)(NSArray *)=^(NSArray *bodies){
            dispatch_async(dispatch_get_main_queue(),^{
                NSMutableArray *rows=[NSMutableArray array],*parts=[NSMutableArray array];
                if ([bodies isKindOfClass:NSArray.class]) for(id body in bodies) {
                    NSArray *picked=obj(body,"pickedParts");
                    if ([picked isKindOfClass:NSArray.class]) for(id part in picked) {
                        id partID=obj(part,"bodyPartID");
                        if(partID) [parts addObject:partID];
                        [rows addObject:@{@"description":scalar(obj(part,"bodyPartDescription")),@"id_class":partID ? NSStringFromClass([partID class]) : @"",@"part_ref":partID ? scalar(obj(partID,"debugDescription")) : NSNull.null}];
                    }
                }
                if(parts.count>0 && mayMutate(context)) { pickedCandidates=[parts copy];candidateCone=cone;candidateGeneration=generation; }
                if(parts.count==1 && mayMutate(context)) selectedCandidate=parts[0];
                lastPick=@{@"pending":@NO,@"raw_results":raw,@"parts":rows,@"selectable_candidate":@(selectedCandidate!=nil)};
            });
        };
        // This API takes MTBodyPartID values, not MTRayPickingResult wrappers.
        ((void(*)(id,SEL,id,PickingConeData,BOOL,BOOL,id))objc_msgSend)(kernel,sel_registerName("filterAndEnrichPickingResults:pickingCone:shouldIncludeBodyNames:shouldFilterOutNonOverlappingParts:completion:"),nativeParts.array,cone,NO,YES,completion);
        return lastPick;
    }
    if ([operation isEqual:@"module_select"]) {
        if(request[@"candidate_index"]) {
            NSInteger index=[request[@"candidate_index"] integerValue];
            if(index<0 || index>=(NSInteger)pickedCandidates.count) return @{@"error":@"Candidate index is not in the most recent native pick"};
            selectedCandidate=pickedCandidates[(NSUInteger)index];
        }
        if (!mayMutate(context)||!selectedCandidate||candidateGeneration!=[context[@"workspace_generation"] unsignedIntValue]) return @{@"error":@"No unique picked region in the owned test workspace"};
        id kernel=obj(objc_getClass("MTKernel"),"sharedKernel");
        id selection=obj(kernel,"selection");
        id info=obj(obj(model(),"partSelectionController"),"getCurrentSelectionInfo");
        NSNumber *wanted=request[@"modes"];
        if([wanted isKindOfClass:NSNumber.class]) {
            if(wanted.longValue<0||wanted.longValue>7) return @{@"error":@"Selection modes must be 0 to 7"};
            id allocated=[objc_getClass("MTSelectionInfo") alloc];
            require(allocated,"initWithMethod:modes:","@32@0:8q16q24");
            info=((id(*)(id,SEL,long,long))objc_msgSend)(allocated,sel_registerName("initWithMethod:modes:"),integer(info,"method"),wanted.longValue);
        }
        require(selection,"updateSelectionWithCone:pickedPart:selectionInfo:","v104@0:8{optional_PickingCone=i{PickingConeData={SPPoint3d=ddd}{SPPoint3d=ddd}dd}}16@88@96");
        OptionalPickingCone cone={1,candidateCone};
        ((void(*)(id,SEL,OptionalPickingCone,id,id))objc_msgSend)(selection,sel_registerName("updateSelectionWithCone:pickedPart:selectionInfo:"),cone,selectedCandidate,info);
        require(ui(),"isBodyPartSelected:","B24@0:8@16");
        BOOL isSelected=((BOOL(*)(id,SEL,id))objc_msgSend)(ui(),sel_registerName("isBodyPartSelected:"),selectedCandidate);
        return @{@"submitted":@YES,@"selected":@(isSelected),@"part_ref":scalar(obj(selectedCandidate,"debugDescription")),@"selection_info_class":info ? NSStringFromClass([info class]) : @"",@"selection_method":@(integer(info,"method")),@"selection_modes":@(integer(info,"modes"))};
    }
    return @{@"error":@"Unknown modeling module operation"};
}
