// Draws Shapr3D's hatched faces (section cuts) solid black in Native Lab.
//
// Loaded at launch with DYLD_INSERT_LIBRARIES. The face shader variant with
// HATCHING_ENABLED only draws hatched faces, so pipelines using that variant get
// blend factors that write black whatever the shader computes. Everything else,
// including the shader itself, is left alone.
#import <Foundation/Foundation.h>
#import <Metal/Metal.h>
#import <objc/runtime.h>

static char valuesKey, hatchKey;
static NSUInteger hatchedFunctions, patchedPipelines, transparentPipelines;
static NSString *statusPath;

static void report(void) {
    if(!statusPath) return;
    NSDictionary *status=@{@"hatched_functions":@(hatchedFunctions),@"black_pipelines":@(patchedPipelines),@"transparent_pass_pipelines":@(transparentPipelines)};
    [[NSJSONSerialization dataWithJSONObject:status options:0 error:nil] writeToFile:statusPath atomically:YES];
}
static NSMutableDictionary *values(id object) {
    NSMutableDictionary *d=objc_getAssociatedObject(object,&valuesKey);
    if(!d) { d=[NSMutableDictionary dictionary];objc_setAssociatedObject(object,&valuesKey,d,OBJC_ASSOCIATION_RETAIN); }
    return d;
}
static BOOL replace(Class cls,SEL sel,id (^make)(IMP original)) {
    Method m=class_getInstanceMethod(cls,sel);
    if(!m) return NO;
    IMP original=method_getImplementation(m);
    IMP mine=imp_implementationWithBlock(make(original));
    // Add on the class itself first, so a superclass shared with others stays untouched.
    if(!class_addMethod(cls,sel,mine,method_getTypeEncoding(m))) method_setImplementation(m,mine);
    return YES;
}

static CFTypeRef (*originalCopy)(CFTypeRef,SEL,NSZone *);
static CFTypeRef copyKeepingValues(CFTypeRef self,SEL sel,NSZone *zone) {
    CFTypeRef copy=originalCopy(self,sel,zone);
    NSMutableDictionary *d=objc_getAssociatedObject((__bridge id)self,&valuesKey);
    if(copy&&d) objc_setAssociatedObject((__bridge id)copy,&valuesKey,[d mutableCopy],OBJC_ASSOCIATION_RETAIN);
    return copy;
}

static void hookConstants(void) {
    Class cls=[[MTLFunctionConstantValues new] class];
    replace(cls,@selector(setConstantValue:type:atIndex:),^id(IMP o){ return ^(id self,const void *v,MTLDataType t,NSUInteger i){
        if(t==MTLDataTypeBool&&v) values(self)[@(i)]=@(*(const bool *)v);
        ((void(*)(id,SEL,const void *,MTLDataType,NSUInteger))o)(self,@selector(setConstantValue:type:atIndex:),v,t,i); }; });
    replace(cls,@selector(setConstantValue:type:withName:),^id(IMP o){ return ^(id self,const void *v,MTLDataType t,NSString *n){
        if(t==MTLDataTypeBool&&v&&n) values(self)[n]=@(*(const bool *)v);
        ((void(*)(id,SEL,const void *,MTLDataType,id))o)(self,@selector(setConstantValue:type:withName:),v,t,n); }; });
    replace(cls,@selector(setConstantValues:type:withRange:),^id(IMP o){ return ^(id self,const void *v,MTLDataType t,NSRange r){
        if(t==MTLDataTypeBool&&v) for(NSUInteger k=0;k<r.length;k++) values(self)[@(r.location+k)]=@(((const bool *)v)[k]);
        ((void(*)(id,SEL,const void *,MTLDataType,NSRange))o)(self,@selector(setConstantValues:type:withRange:),v,t,r); }; });
    SEL copying=@selector(copyWithZone:);
    Method m=class_getInstanceMethod(cls,copying);
    if(m) {
        originalCopy=(void *)method_getImplementation(m);
        method_setImplementation(m,(IMP)(void *)copyKeepingValues);
    }
}

// The face shader declares HATCHING_ENABLED as function constant 1.
static BOOL isHatched(NSString *name,MTLFunctionConstantValues *constants) {
    if(![name isEqualToString:@"FaceUberShader_FragmentMain"]||!constants) return NO;
    NSDictionary *d=objc_getAssociatedObject(constants,&valuesKey);
    NSNumber *flag=d[@"HATCHING_ENABLED"] ?: d[@1];
    return flag.boolValue;
}
// Function constant 4 (OIT_ENABLED) selects the order-independent transparency outputs.
static BOOL isTransparent(MTLFunctionConstantValues *constants) {
    NSDictionary *d=objc_getAssociatedObject(constants,&valuesKey);
    NSNumber *flag=d[@"OIT_ENABLED"] ?: d[@4];
    return flag.boolValue;
}
static void mark(id function,BOOL transparent) {
    if(!function) return;
    objc_setAssociatedObject(function,&hatchKey,@(transparent),OBJC_ASSOCIATION_RETAIN);
    hatchedFunctions++;report();
}

static void hookLibrary(Class cls) {
    static NSMutableSet *done;
    if(!done) done=[NSMutableSet set];
    if(!cls||[done containsObject:cls]) return;
    [done addObject:cls];
    SEL sync=@selector(newFunctionWithName:constantValues:error:);
    replace(cls,sync,^id(IMP o){ return ^id(id self,NSString *n,MTLFunctionConstantValues *c,NSError **e){
        BOOL hatched=isHatched(n,c),transparent=hatched&&isTransparent(c);
        id f=((id(*)(id,SEL,id,id,NSError **))o)(self,sync,n,c,e);
        if(hatched) mark(f,transparent);
        return f; }; });
    SEL async=@selector(newFunctionWithName:constantValues:completionHandler:);
    replace(cls,async,^id(IMP o){ return ^(id self,NSString *n,MTLFunctionConstantValues *c,void (^h)(id<MTLFunction>,NSError *)){
        BOOL hatched=isHatched(n,c),transparent=hatched&&isTransparent(c);
        void (^wrapped)(id<MTLFunction>,NSError *)=^(id<MTLFunction> f,NSError *e){ if(hatched) mark(f,transparent);h(f,e); };
        ((void(*)(id,SEL,id,id,id))o)(self,async,n,c,wrapped); }; });
}

static MTLRenderPipelineDescriptor *adjusted(MTLRenderPipelineDescriptor *descriptor) {
    id fragment=descriptor.fragmentFunction;
    NSNumber *transparent=fragment ? objc_getAssociatedObject(fragment,&hatchKey) : nil;
    if(!transparent) return descriptor;
    MTLRenderPipelineDescriptor *copy=[descriptor copy];
    MTLRenderPipelineColorAttachmentDescriptor *c=copy.colorAttachments[0];
    if(c.pixelFormat!=MTLPixelFormatInvalid) {
        c.blendingEnabled=YES;
        c.rgbBlendOperation=MTLBlendOperationAdd;c.alphaBlendOperation=MTLBlendOperationAdd;
        c.sourceRGBBlendFactor=MTLBlendFactorZero;c.destinationRGBBlendFactor=MTLBlendFactorZero;  // black
        c.sourceAlphaBlendFactor=MTLBlendFactorZero;c.destinationAlphaBlendFactor=MTLBlendFactorOne;  // keep alpha
    }
    // Transparent pass: attachment 1 holds summed colour (rgb) and how much of the
    // background still shows through (alpha). Zero both: black and fully opaque.
    MTLRenderPipelineColorAttachmentDescriptor *sum=copy.colorAttachments[1];
    if(transparent.boolValue&&sum.pixelFormat!=MTLPixelFormatInvalid) {
        sum.blendingEnabled=YES;
        sum.rgbBlendOperation=MTLBlendOperationAdd;sum.alphaBlendOperation=MTLBlendOperationAdd;
        sum.sourceRGBBlendFactor=MTLBlendFactorZero;sum.destinationRGBBlendFactor=MTLBlendFactorZero;
        sum.sourceAlphaBlendFactor=MTLBlendFactorZero;sum.destinationAlphaBlendFactor=MTLBlendFactorZero;
        transparentPipelines++;
    }
    patchedPipelines++;report();
    return copy;
}

static void hookDevice(Class cls) {
    SEL a=@selector(newRenderPipelineStateWithDescriptor:error:);
    replace(cls,a,^id(IMP o){ return ^id(id self,MTLRenderPipelineDescriptor *d,NSError **e){
        return ((id(*)(id,SEL,id,NSError **))o)(self,a,adjusted(d),e); }; });
    SEL b=@selector(newRenderPipelineStateWithDescriptor:options:reflection:error:);
    replace(cls,b,^id(IMP o){ return ^id(id self,MTLRenderPipelineDescriptor *d,MTLPipelineOption p,MTLAutoreleasedRenderPipelineReflection *r,NSError **e){
        return ((id(*)(id,SEL,id,MTLPipelineOption,MTLAutoreleasedRenderPipelineReflection *,NSError **))o)(self,b,adjusted(d),p,r,e); }; });
    SEL c=@selector(newRenderPipelineStateWithDescriptor:completionHandler:);
    replace(cls,c,^id(IMP o){ return ^(id self,MTLRenderPipelineDescriptor *d,id h){
        ((void(*)(id,SEL,id,id))o)(self,c,adjusted(d),h); }; });
    SEL e=@selector(newRenderPipelineStateWithDescriptor:options:completionHandler:);
    replace(cls,e,^id(IMP o){ return ^(id self,MTLRenderPipelineDescriptor *d,MTLPipelineOption p,id h){
        ((void(*)(id,SEL,id,MTLPipelineOption,id))o)(self,e,adjusted(d),p,h); }; });
}

__attribute__((constructor)) static void install(void) {
    @autoreleasepool {
        const char *status=getenv("SHAPR_SECTION_STATUS");
        if(status) statusPath=@(status);
        unsetenv("DYLD_INSERT_LIBRARIES");  // helpers the app starts must not inherit it
        id<MTLDevice> device=MTLCreateSystemDefaultDevice();
        if(!device) return;
        hookConstants();
        hookDevice([(id)device class]);
        id<MTLLibrary> probe=[device newLibraryWithSource:@"kernel void probe(){}" options:nil error:nil];
        if(probe) hookLibrary([(id)probe class]);
        const char *shaders=getenv("SHAPR_SECTION_METALLIB");
        if(shaders) {
            id<MTLLibrary> shipped=[device newLibraryWithURL:[NSURL fileURLWithPath:@(shaders)] error:nil];
            if(shipped) hookLibrary([(id)shipped class]);
        }
        report();
    }
}
