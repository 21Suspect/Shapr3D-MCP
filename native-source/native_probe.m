#import <Foundation/Foundation.h>
#import <objc/message.h>
#import <objc/runtime.h>
#import <dispatch/dispatch.h>
#include <unistd.h>
#include <errno.h>
#include <stdio.h>
#include <fcntl.h>
#include <sandbox.h>
#include <mach-o/dyld.h>
#include <limits.h>
#include <stdlib.h>
#include <string.h>
#include <math.h>
#include <dlfcn.h>
#include <pwd.h>
#include "command_ids.h"

// Both are worked out at launch, so nothing here depends on one user or Mac.
static NSString *labRoot,*realHome;
static dispatch_source_t requestTimer;
static BOOL hooksInstalled=NO, ownsTestProject=NO;
static NSTimeInterval requestedProjectUntil=0;
static unsigned workspaceGeneration=0;
static IMP originalCreate,originalOpen,originalLeave,originalClose;
typedef NSDictionary *(*NativeModuleHandler)(NSDictionary *,NSDictionary *);
static NativeModuleHandler modelingModule=NULL;
static unsigned moduleVersion=0;
static BOOL nativeFaulted=NO;

static BOOL contentsBlocked(const char *path) {
    int fd=open(path,O_RDONLY|O_CLOEXEC);
    if (fd>=0) { close(fd); return NO; }
    return errno==EPERM || errno==EACCES;
}

// A folder that does not exist has nothing to protect (a Mac where it was never created).
static BOOL blockedOrAbsent(NSString *path) {
    return contentsBlocked(path.fileSystemRepresentation) || errno==ENOENT;
}
static NSString *inHome(NSString *relative) { return [realHome stringByAppendingPathComponent:relative]; }

static id getObject(id object, const char *name) {
    SEL selector = sel_registerName(name);
    if (!object || ![object respondsToSelector:selector]) return nil;
    return ((id (*)(id, SEL))objc_msgSend)(object, selector);
}
static long long getInteger(id object, const char *name) {
    SEL selector = sel_registerName(name);
    if (!object || ![object respondsToSelector:selector]) return -1;
    return ((long long (*)(id, SEL))objc_msgSend)(object, selector);
}
static BOOL getBool(id object,const char *name) {
    SEL selector=sel_registerName(name);
    return object && [object respondsToSelector:selector] && ((BOOL(*)(id,SEL))objc_msgSend)(object,selector);
}
static double getDouble(id object,const char *name) {
    SEL selector=sel_registerName(name);
    return object && [object respondsToSelector:selector] ? ((double(*)(id,SEL))objc_msgSend)(object,selector) : NAN;
}
static void requireMethod(id object,const char *name,const char *types) {
    Method method=class_getInstanceMethod(object_getClass(object),sel_registerName(name));
    if (!method || strcmp(method_getTypeEncoding(method),types))
        [NSException raise:@"UnsupportedNativeMethod" format:@"Unexpected signature for %s",name];
}
static id nativeApp(void) { return getObject(objc_getClass("MTShaprApp"),"sharedInstance"); }
static id nativeModel(void) { return getObject(getObject(nativeApp(),"editorController"),"modelEditor"); }
static id nativeUI(void) { return getObject(nativeModel(),"kernelToModelspaceUI"); }
static BOOL commandAllowed(long command) {
    id store=getObject(nativeApp(),"commandStore");
    requireMethod(store,"canPerformCommand:commandContext:","B32@0:8q16@24");
    requireMethod(store,"isCommandBlocked:","B24@0:8q16");
    return ((BOOL(*)(id,SEL,long,id))objc_msgSend)(store,sel_registerName("canPerformCommand:commandContext:"),command,nil) &&
        !((BOOL(*)(id,SEL,long))objc_msgSend)(store,sel_registerName("isCommandBlocked:"),command);
}
static void dispatchCommand(long command) {
    if (!commandAllowed(command)) [NSException raise:@"CommandUnavailable" format:@"Native command %ld is unavailable",command];
    id store=getObject(nativeApp(),"commandStore");
    requireMethod(store,"performActionOfCommand:commandContext:","v32@0:8q16@24");
    ((void(*)(id,SEL,long,id))objc_msgSend)(store,sel_registerName("performActionOfCommand:commandContext:"),command,nil);
}
static void createdProject(id object,SEL selector,id token,long mode,id completion) {
    ownsTestProject=token && [NSDate timeIntervalSinceReferenceDate]<requestedProjectUntil;
    requestedProjectUntil=0; workspaceGeneration++;
    ((void(*)(id,SEL,id,long,id))originalCreate)(object,selector,token,mode,completion);
}
static void openedProject(id object,SEL selector,id token,long mode,id version,id progress) {
    ownsTestProject=NO; workspaceGeneration++;
    ((void(*)(id,SEL,id,long,id,id))originalOpen)(object,selector,token,mode,version,progress);
}
static void leftProject(id object,SEL selector,id completion) {
    ownsTestProject=NO; workspaceGeneration++;
    ((void(*)(id,SEL,id))originalLeave)(object,selector,completion);
}
static void closedProject(id object,SEL selector,id completion) {
    ownsTestProject=NO; workspaceGeneration++;
    ((void(*)(id,SEL,id))originalClose)(object,selector,completion);
}
static void installProjectObservers(void) {
    if (hooksInstalled) return;
    id controller=getObject(nativeApp(),"importController");
    if (!controller) return;
    const char *selectors[]={"createProjectWithAccessToken:projectMode:completionCallback:","openProjectWithAccessToken:projectMode:projectSyncVersion:onProgress:","leaveProject:","closeProject:"};
    const char *types[]={"v40@0:8@16q24@?32","v48@0:8@16q24@32@?40","v24@0:8@?16","v24@0:8@?16"};
    for(unsigned i=0;i<4;i++) requireMethod(controller,selectors[i],types[i]);
    Class cls=object_getClass(controller);
    originalCreate=method_setImplementation(class_getInstanceMethod(cls,sel_registerName(selectors[0])),(IMP)createdProject);
    originalOpen=method_setImplementation(class_getInstanceMethod(cls,sel_registerName(selectors[1])),(IMP)openedProject);
    originalLeave=method_setImplementation(class_getInstanceMethod(cls,sel_registerName(selectors[2])),(IMP)leftProject);
    originalClose=method_setImplementation(class_getInstanceMethod(cls,sel_registerName(selectors[3])),(IMP)closedProject);
    hooksInstalled=YES;
}
static void requireOwnedWorkspace(void) {
    if (!ownsTestProject || getInteger(getObject(nativeApp(),"editorController"),"activeEditor")!=1)
        [NSException raise:@"TestProjectRequired" format:@"Only the new project created in this bridge session may be edited"];
}
static id jsonScalar(id value) {
    return [value isKindOfClass:NSString.class] || [value isKindOfClass:NSNumber.class] ? value : NSNull.null;
}
static NSDictionary *geometryState(void) {
    id ui=nativeUI();
    NSMutableDictionary *result=[@{@"empty":@(getBool(ui,"isEmpty")),@"has_bodies":@(getBool(ui,"hasBodies")),@"has_selection":@(getBool(ui,"hasSelection")),@"unit":@(getInteger(getObject(ui,"unitHandler"),"unit")),@"owns_test_project":@(ownsTestProject),@"workspace_generation":@(workspaceGeneration)} mutableCopy];
    id history=getObject(objc_getClass("MTDesignHistoryStepsListUI"),"sharedDesignHistoryStepsListUI");
    NSArray *containers=getObject(history,"stepContainers");
    NSMutableArray *steps=[NSMutableArray array];
    if ([containers isKindOfClass:NSArray.class]) for (id container in containers) {
        if (steps.count>=128) break;
        id step=getObject(container,"step");
        NSMutableArray *parameters=[NSMutableArray array];
        NSArray *params=getObject(step,"parameters");
        if ([params isKindOfClass:NSArray.class]) for (id parameter in params) {
            id definition=getObject(parameter,"definition");
            long type=getInteger(getObject(definition,"valueInfo"),"type");
            NSMutableDictionary *row=[@{@"label":jsonScalar(getObject(definition,"label")),@"value_type":@(type),@"has_value":@(getBool(parameter,"hasValue"))} mutableCopy];
            if (type==1 && getBool(parameter,"hasValue")) {
                double value=getDouble(parameter,"numericValue");
                if (isfinite(value)) row[@"numeric_value"]=@(value);
                row[@"is_expression"]=@(getBool(parameter,"isExpression"));
            }
            [parameters addObject:row];
        }
        [steps addObject:@{@"name":jsonScalar(getObject(step,"name")),@"parameters":parameters}];
    }
    result[@"history"]=steps;
    id annotations=getObject(ui,"annotations");
    id active=getObject(annotations,"activeActionableAnnotation");
    result[@"active_annotation_class"]=active ? NSStringFromClass([active class]) : @"";
    result[@"focused_element"]=jsonScalar(getObject(active,"focusedElement"));
    result[@"not_in_modal_tool"]=@(getBool(getObject(nativeModel(),"toolsController"),"notInModalTool"));
    return result;
}
static void emit(NSDictionary *result) {
    NSData *json = [NSJSONSerialization dataWithJSONObject:result options:0 error:NULL];
    if (json) {
        fprintf(stderr, "SHAPR_NATIVE_PROBE %.*s\n", (int)json.length, (const char *)json.bytes);
        fflush(stderr);
    }
}
static void inspect(unsigned attempt) {
    @autoreleasepool {
        NSMutableDictionary *result = [@{@"attempt":@(attempt), @"pid":@(getpid()), @"main_thread":@([NSThread isMainThread]), @"operation":@"read_only_inspect"} mutableCopy];
        @try {
            NSBundle *bundle = [NSBundle mainBundle];
            NSString *bundleID = bundle.bundleIdentifier ?: @"";
            result[@"bundle_id"] = bundleID;
            result[@"version"] = [bundle objectForInfoDictionaryKey:@"CFBundleShortVersionString"] ?: @"";
            result[@"build"] = [bundle objectForInfoDictionaryKey:@"CFBundleVersion"] ?: @"";
            if (![bundleID isEqualToString:@"local.codex.shapr3d-native-lab"]) {
                result[@"error"] = @"Refusing a non-lab bundle"; emit(result); return;
            }
            result[@"home_directory"] = NSHomeDirectory();
            result[@"original_container_accessible"] = @(access(inHome(@"Library/Containers/com.shapr3d.shapr").fileSystemRepresentation, R_OK) == 0);
            result[@"original_group_accessible"] = @(access(inHome(@"Library/Group Containers/group.shap").fileSystemRepresentation, R_OK) == 0);
            if ([result[@"original_container_accessible"] boolValue] || [result[@"original_group_accessible"] boolValue]) {
                result[@"error"] = @"Isolation check failed; refusing native inspection"; emit(result); return;
            }
            Class appClass = objc_getClass("MTShaprApp");
            result[@"app_class_present"] = @(appClass != Nil);
            id app = getObject(appClass, "sharedInstance");
            result[@"app_initialized"] = @(app != nil);
            if (app) {
                installProjectObservers();
                id store = getObject(app, "commandStore");
                id editor = getObject(app, "editorController");
                id model = getObject(editor, "modelEditor");
                result[@"command_store_class"] = store ? NSStringFromClass([store class]) : @"";
                result[@"active_editor"] = @(getInteger(editor,"activeEditor"));
                result[@"model_editor_class"] = model ? NSStringFromClass([model class]) : @"";
                result[@"native_dispatch_selector_present"] = @([store respondsToSelector:sel_registerName("performActionOfCommand:commandContext:")]);
                if (attempt==1 && [result[@"build"] isEqual:@"11926"] && [result[@"version"] isEqual:@"26.180.0"]) {
                    NSMutableArray *catalog=[NSMutableArray array];
                    for (unsigned i=0; i<sizeof(kKnownCommands)/sizeof(kKnownCommands[0]); i++) {
                        long command=kKnownCommands[i];
                        id name=((id(*)(id,SEL,long))objc_msgSend)(store,sel_registerName("enumNameOf:"),command);
                        if ([name isKindOfClass:NSString.class]) [catalog addObject:@{@"id":@(command),@"name":name}];
                    }
                    NSData *data=[NSJSONSerialization dataWithJSONObject:catalog options:NSJSONWritingPrettyPrinted error:NULL];
                    [data writeToFile:[labRoot stringByAppendingPathComponent:@"command-catalog.json"] atomically:YES];
                    result[@"command_count"]=@(catalog.count);
                }
                // Inspect only already-initialized shared history; no project or tool commands.
                id history = getObject(objc_getClass("MTDesignHistoryStepsListUI"), "sharedDesignHistoryStepsListUI");
                id containers = getObject(history,"stepContainers");
                if ([containers isKindOfClass:[NSArray class]]) {
                    result[@"history_container_count"] = @([containers count]);
                    NSMutableArray *rows = [NSMutableArray array];
                    for (id container in containers) {
                        if (rows.count >= 128) break;
                        id step = getObject(container,"step");
                        id name = getObject(step,"name");
                        if ([name isKindOfClass:[NSString class]]) [rows addObject:name];
                    }
                    result[@"history_step_names"] = rows;
                }
            }
        } @catch (NSException *e) {
            result[@"error"] = e.name;
            result[@"reason"] = e.reason ?: @"";
        }
        NSData *snapshot=[NSJSONSerialization dataWithJSONObject:result options:NSJSONWritingPrettyPrinted error:NULL];
        [snapshot writeToFile:[labRoot stringByAppendingPathComponent:@"latest-state.json"] atomically:YES];
        emit(result);
    }
}
static NSDictionary *handleReadRequest(NSDictionary *request) {
    NSString *operation=request[@"operation"];
    if(nativeFaulted) return @{@"error":@"Native bridge stopped after an exception; restart the isolated test copy before continuing"};
    if([operation hasPrefix:@"test_"]) return @{@"error":@"Legacy experimental mutation commands are disabled"};
    if ([operation isEqual:@"dev_load_module"]) {
        NSNumber *version=request[@"version"];
        if (![version isKindOfClass:NSNumber.class] || version.unsignedIntValue<=moduleVersion || version.unsignedIntValue>100 || version.doubleValue!=version.unsignedIntValue)
            return @{@"error":@"A new module version between 1 and 100 is required"};
        NSString *path=[labRoot stringByAppendingPathComponent:[NSString stringWithFormat:@"modules/NativeModeling-v%03u.dylib",version.unsignedIntValue]];
        NSDictionary *attributes=[NSFileManager.defaultManager attributesOfItemAtPath:path error:NULL];
        if (![attributes[NSFileType] isEqual:NSFileTypeRegular] || [attributes[NSFileSize] unsignedLongLongValue]>4*1024*1024)
            return @{@"error":@"Expected a regular development module in the dedicated lab directory"};
        void *handle=dlopen(path.fileSystemRepresentation,RTLD_NOW|RTLD_LOCAL);
        if (!handle) return @{@"error":@"Development module could not be loaded",@"detail":@(dlerror())};
        NativeModuleHandler handler=(NativeModuleHandler)dlsym(handle,"ShaprNativeModelingRequest");
        if (!handler) return @{@"error":@"Module entry point missing"};
        // Keep all loaded handles alive: asynchronous native callbacks may retain their code.
        modelingModule=handler; moduleVersion=version.unsignedIntValue;
        return @{@"loaded":@YES,@"version":@(moduleVersion)};
    }
    if ([operation hasPrefix:@"module_"] && modelingModule) {
        BOOL (^canMutate)(void)=^BOOL{
            return ownsTestProject && getInteger(getObject(nativeApp(),"editorController"),"activeEditor")==1;
        };
        return modelingModule(request,@{@"can_mutate":canMutate,@"workspace_generation":@(workspaceGeneration),@"lab_root":labRoot});
    }
    if ([operation isEqual:@"geometry"]) return geometryState();
    if ([operation isEqual:@"test_new_project"]) {
        installProjectObservers();
        if (!hooksInstalled || ownsTestProject || requestedProjectUntil>[NSDate timeIntervalSinceReferenceDate])
            return @{@"error":@"A new test project has already been requested or observers are unavailable"};
        requestedProjectUntil=[NSDate timeIntervalSinceReferenceDate]+15;
        @try { dispatchCommand(100); }
        @catch (NSException *exception) { requestedProjectUntil=0; @throw exception; }
        return @{@"submitted":@YES,@"operation":@"native_new_project",@"workspace_generation":@(workspaceGeneration)};
    }
    if ([operation isEqual:@"test_rectangle"]) {
        requireOwnedWorkspace();
        if (!getBool(nativeUI(),"isEmpty") || !commandAllowed(84)) return @{@"error":@"An empty editable test workspace is required"};
        NSNumber *width=request[@"width_mm"],*height=request[@"height_mm"];
        if (![width isKindOfClass:NSNumber.class] || ![height isKindOfClass:NSNumber.class] ||
            !isfinite(width.doubleValue) || !isfinite(height.doubleValue) || width.doubleValue<=0 || height.doubleValue<=0 || width.doubleValue>100 || height.doubleValue>100)
            return @{@"error":@"Rectangle dimensions must be greater than zero and at most 100 mm"};
        NSString *path=[labRoot stringByAppendingPathComponent:@"native-test-rectangle.dxf"];
        NSMutableString *dxf=[@"0\nSECTION\n2\nHEADER\n9\n$ACADVER\n1\nAC1009\n9\n$INSUNITS\n70\n4\n0\nENDSEC\n0\nSECTION\n2\nENTITIES\n" mutableCopy];
        double w=width.doubleValue/2,h=height.doubleValue/2;
        double corners[5][2]={{-w,-h},{w,-h},{w,h},{-w,h},{-w,-h}};
        for(unsigned i=0;i<4;i++) [dxf appendFormat:@"0\nLINE\n8\nNativeTest\n10\n%.9f\n20\n%.9f\n30\n0\n11\n%.9f\n21\n%.9f\n31\n0\n",corners[i][0],corners[i][1],corners[i+1][0],corners[i+1][1]];
        [dxf appendString:@"0\nENDSEC\n0\nEOF\n"];
        NSError *error=nil;
        if (![dxf writeToFile:path atomically:YES encoding:NSUTF8StringEncoding error:&error]) return @{@"error":error.localizedDescription};
        id controller=getObject(nativeApp(),"importController");
        requireMethod(controller,"importFileIntoCurrentProjectAtPath:originalFileName:options:onProgress:","v48@0:8@16@24@32@?40");
        // The first parameter is an NSURL: the native wrapper calls its path getter.
        // Nil options preserve the normal importer defaults; no replacement flag is set.
        ((void(*)(id,SEL,id,id,id,id))objc_msgSend)(controller,sel_registerName("importFileIntoCurrentProjectAtPath:originalFileName:options:onProgress:"),[NSURL fileURLWithPath:path],@"Native Test Rectangle.dxf",nil,nil);
        return @{@"submitted":@YES,@"input":@"four DXF sketch lines",@"width_mm":width,@"height_mm":height};
    }
    if ([operation isEqual:@"test_command"]) {
        requireOwnedWorkspace();
        NSNumber *number=request[@"command_id"];
        if (![number isKindOfClass:NSNumber.class] || (number.longValue!=220 && number.longValue!=277 && number.longValue!=119))
            return @{@"error":@"Only Extrude, Undo and Redo are enabled in the test project"};
        dispatchCommand(number.longValue);
        return @{@"submitted":@YES,@"command_id":number};
    }
    if ([operation isEqual:@"test_finish"]) {
        requireOwnedWorkspace();
        id controller=getObject(nativeModel(),"toolsController");
        requireMethod(controller,"finishTool","v16@0:8");
        if (getBool(controller,"notInModalTool")) return @{@"error":@"No active modal tool"};
        ((void(*)(id,SEL))objc_msgSend)(controller,sel_registerName("finishTool"));
        return @{@"submitted":@YES};
    }
    if ([operation isEqual:@"test_distance"]) {
        requireOwnedWorkspace();
        NSNumber *number=request[@"distance_mm"];
        if (![number isKindOfClass:NSNumber.class] || !isfinite(number.doubleValue) || fabs(number.doubleValue)>100 || number.doubleValue==0)
            return @{@"error":@"Expected a nonzero distance of at most 100 mm"};
        id annotations=getObject(nativeUI(),"annotations");
        id active=getObject(annotations,"activeActionableAnnotation");
        id index=getObject(active,"focusedElement");
        if (!active || ![index isKindOfClass:NSNumber.class]) return @{@"error":@"No focused native modeling parameter"};
        id identifier=getObject(active,"annotationID");
        id element=((id(*)(id,SEL,id,unsigned))objc_msgSend)([objc_getClass("MTAnnotationElement") alloc],sel_registerName("initWithAnnotationID:elementIndex:"),identifier,[index unsignedIntValue]);
        requireMethod(annotations,"updateActionableAnnotationElementWithExpression:expression:workspaceUnit:callback:","v48@0:8@16@24q32@?40");
        NSString *expression=[NSString stringWithFormat:@"%.9f mm",number.doubleValue];
        long unit=getInteger(getObject(nativeUI(),"unitHandler"),"unit");
        ((void(*)(id,SEL,id,id,long,id))objc_msgSend)(annotations,sel_registerName("updateActionableAnnotationElementWithExpression:expression:workspaceUnit:callback:"),element,expression,unit,nil);
        return @{@"submitted":@YES,@"expression":expression};
    }
    if ([operation isEqual:@"inspect"]) {
        inspect(0);
        NSData *data=[NSData dataWithContentsOfFile:[labRoot stringByAppendingPathComponent:@"latest-state.json"]];
        return data ? [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL] : @{@"error":@"Snapshot unavailable"};
    }
    if ([operation isEqual:@"list_commands"]) {
        NSData *data=[NSData dataWithContentsOfFile:[labRoot stringByAppendingPathComponent:@"command-catalog.json"]];
        id rows=data ? [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL] : nil;
        return @{@"commands":rows ?: @[],@"pid":@(getpid()),@"main_thread":@([NSThread isMainThread])};
    }
    if ([operation isEqual:@"check_command"]) {
        NSNumber *number=request[@"command_id"];
        if (![number isKindOfClass:NSNumber.class] || number.longValue<0 || number.longValue>=294 || number.doubleValue!=number.longValue)
            return @{@"error":@"Invalid command ID for this build"};
        id app=getObject(objc_getClass("MTShaprApp"),"sharedInstance");
        id store=getObject(app,"commandStore");
        if (!store) return @{@"error":@"Command store is not ready"};
        long command=number.longValue;
        id name=((id(*)(id,SEL,long))objc_msgSend)(store,sel_registerName("enumNameOf:"),command);
        BOOL canPerform=((BOOL(*)(id,SEL,long,id))objc_msgSend)(store,sel_registerName("canPerformCommand:commandContext:"),command,nil);
        BOOL blocked=((BOOL(*)(id,SEL,long))objc_msgSend)(store,sel_registerName("isCommandBlocked:"),command);
        return @{@"id":number,@"name":name ?: @"",@"can_perform":@(canPerform),@"blocked":@(blocked),@"pid":@(getpid()),@"main_thread":@([NSThread isMainThread])};
    }
    return @{@"error":@"Operation is not enabled in this read-only prototype"};
}
static void processReadRequests(void) {
    @autoreleasepool {
        NSString *requests=[labRoot stringByAppendingPathComponent:@"requests"];
        NSArray *files=[NSFileManager.defaultManager contentsOfDirectoryAtPath:requests error:NULL];
        unsigned count=0;
        for (NSString *filename in files) {
            if (count++>=8) break;
            if (![filename.pathExtension isEqual:@"json"] || ![[NSUUID alloc] initWithUUIDString:filename.stringByDeletingPathExtension]) continue;
            NSString *path=[requests stringByAppendingPathComponent:filename];
            NSDictionary *attributes=[NSFileManager.defaultManager attributesOfItemAtPath:path error:NULL];
            if (![attributes[NSFileType] isEqual:NSFileTypeRegular] || [attributes[NSFileSize] unsignedLongLongValue]>65536) continue;
            NSData *data=[NSData dataWithContentsOfFile:path];
            NSDictionary *request=data ? [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL] : nil;
            NSDictionary *response;
            @try {
                if (![request isKindOfClass:NSDictionary.class]) response=@{@"error":@"Invalid request"};
                else {
                    emit(@{@"request_operation":request[@"operation"] ?: @"",@"phase":@"begin",@"time":@([NSDate timeIntervalSinceReferenceDate])});
                    response=handleReadRequest(request);
                    emit(@{@"request_operation":request[@"operation"] ?: @"",@"phase":@"returned",@"time":@([NSDate timeIntervalSinceReferenceDate])});
                }
            } @catch(NSException *exception) {
                nativeFaulted=YES;
                response=@{@"error":exception.name,@"reason":exception.reason ?: @""};
                emit(@{@"request_operation":request[@"operation"] ?: @"",@"phase":@"faulted",@"error":exception.name});
            }
            NSData *out=[NSJSONSerialization dataWithJSONObject:response options:NSJSONWritingPrettyPrinted error:NULL];
            NSString *result=[[labRoot stringByAppendingPathComponent:@"responses"] stringByAppendingPathComponent:filename];
            if ([out writeToFile:result atomically:YES]) [NSFileManager.defaultManager removeItemAtPath:path error:NULL];
        }
    }
}
// Stable entry point for our own hot-loaded request-notification adapter.
// The same queue, request validation and exception latch are retained.
__attribute__((visibility("default"))) void ShaprNativeProcessRequests(void) {
    if([NSThread isMainThread]) processReadRequests();
}
__attribute__((constructor)) static void startProbe(void) {
    // Apply process-local isolation before touching Shapr3D state or Foundation paths.
    char executable[PATH_MAX],resolved[PATH_MAX];
    uint32_t n=sizeof(executable);
    if (_NSGetExecutablePath(executable,&n) || !realpath(executable,resolved)) _exit(70);
    // The lab folder is where this copy lives: <root>/Shapr3D Native Lab.app/Contents/MacOS/Shapr3D
    static const char suffix[]="/Shapr3D Native Lab.app/Contents/MacOS/Shapr3D";
    static const char folder[]="/local.codex.shapr3d-native-lab";
    size_t length=strlen(resolved),tail=sizeof(suffix)-1;
    if (length<=tail || strcmp(resolved+length-tail,suffix)) _exit(70);
    char root[PATH_MAX],data[PATH_MAX],profilePath[PATH_MAX],home[PATH_MAX];
    memcpy(root,resolved,length-tail); root[length-tail]=0;
    size_t rootLength=strlen(root),folderLength=sizeof(folder)-1;
    if (rootLength<=folderLength || strcmp(root+rootLength-folderLength,folder)) _exit(70);
    struct passwd *account=getpwuid(getuid());
    if (!account || !account->pw_dir || !realpath(account->pw_dir,home)) _exit(70);
    if ((size_t)snprintf(data,sizeof(data),"%s/data",root)>=sizeof(data) ||
        (size_t)snprintf(profilePath,sizeof(profilePath),"%s/isolation.sb",root)>=sizeof(profilePath)) _exit(70);
    setenv("CFFIXED_USER_HOME",data,1);
    char profile[16384]={0};
    int profileFD=open(profilePath,O_RDONLY|O_CLOEXEC);
    if (profileFD<0) _exit(71);
    ssize_t size=read(profileFD,profile,sizeof(profile)-1); close(profileFD);
    if (size<=0 || size==(ssize_t)sizeof(profile)-1) _exit(71);
    char *error=NULL;
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wdeprecated-declarations"
    int sandboxResult=sandbox_init(profile,0,&error);
#pragma clang diagnostic pop
    if (sandboxResult) { fprintf(stderr,"SHAPR_NATIVE_PROBE isolation failed: %s\n",error ?: "unknown"); _exit(72); }
    fprintf(stderr,"SHAPR_NATIVE_PROBE loaded pid=%d\n",getpid()); fflush(stderr);
    @autoreleasepool {
        NSString *identity=[NSBundle mainBundle].bundleIdentifier ?: @"";
        labRoot=@(root); realHome=@(home);
        NSString *labHome=@(data);
        // Documents always exists, so it shows that the sandbox is really in force.
        BOOL isolated=contentsBlocked(inHome(@"Documents").fileSystemRepresentation) &&
            blockedOrAbsent(inHome(@"Library/Containers/com.shapr3d.shapr")) &&
            blockedOrAbsent(inHome(@"Library/Group Containers/group.shap"));
        BOOL correct=[identity isEqualToString:@"local.codex.shapr3d-native-lab"] &&
            // macOS may spell the same folder differently (/private/tmp and /tmp).
            [[NSHomeDirectory() stringByResolvingSymlinksInPath] isEqualToString:[labHome stringByResolvingSymlinksInPath]] &&
            [[[NSBundle mainBundle] objectForInfoDictionaryKey:@"CFBundleShortVersionString"] isEqual:@"26.180.0"] &&
            [[[NSBundle mainBundle] objectForInfoDictionaryKey:@"CFBundleVersion"] isEqual:@"11926"];
        emit(@{@"operation":@"startup_isolation_check",@"bundle_id":identity,
               @"home_directory":NSHomeDirectory(),@"isolated":@(isolated),@"correct_identity":@(correct)});
        if (!isolated || !correct) _exit(73);
        NSDictionary *attrs=@{NSFilePosixPermissions:@0700};
        for (NSString *folder in @[@"requests",@"responses"])
            [NSFileManager.defaultManager createDirectoryAtPath:[labRoot stringByAppendingPathComponent:folder] withIntermediateDirectories:YES attributes:attrs error:NULL];
    }
    for (unsigned i=1; i<=5; i++) {
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW,(int64_t)i*3*NSEC_PER_SEC),dispatch_get_main_queue(),^{inspect(i);});
    }
    requestTimer=dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER,0,0,dispatch_get_main_queue());
    dispatch_source_set_timer(requestTimer,dispatch_time(DISPATCH_TIME_NOW,5*NSEC_PER_SEC),250*NSEC_PER_MSEC,25*NSEC_PER_MSEC);
    dispatch_source_set_event_handler(requestTimer,^{processReadRequests();});
    dispatch_resume(requestTimer);
}
