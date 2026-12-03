/*
 * uita_sim_bridge.m — Fast, clean-room iOS Simulator accessibility snapshot bridge.
 *
 * Uses XCTAutomationSupport / AXRuntime inside the iOS Simulator runtime via
 * `xcrun simctl spawn <udid> <binary> <socket_path>`.
 *
 * The XCTAccessibilityFramework / userTestingSnapshotForElement:options:error:
 * binding pattern follows the MIT-licensed Meta Platforms, Inc. idb v1.5.2
 * SimulatorFrameworkBridge design.
 */

#import <CoreGraphics/CoreGraphics.h>
#import <Foundation/Foundation.h>
#import <objc/message.h>
#import <objc/runtime.h>

#import <arpa/inet.h>
#import <dlfcn.h>
#import <errno.h>
#import <math.h>
#import <poll.h>
#import <signal.h>
#import <sys/socket.h>
#import <sys/stat.h>
#import <sys/sysctl.h>
#import <sys/un.h>
#import <unistd.h>

static const uint32_t kMaxFrameBytes = 16 * 1024 * 1024;
static const NSUInteger kDefaultMaxDepth = 48;
static const NSUInteger kDefaultMaxNodes = 2500;
static const int kIdleTimeoutSeconds = 300;

static NSString *const kAttrElementType = @"XC_kAXXCAttributeElementType";
static NSString *const kAttrElementBaseType = @"XC_kAXXCAttributeElementBaseType";
static NSString *const kAttrLabel = @"XC_kAXXCAttributeLabel";
static NSString *const kAttrValue = @"XC_kAXXCAttributeValue";
static NSString *const kAttrPlaceholder = @"XC_kAXXCAttributePlaceholderValue";
static NSString *const kAttrIdentifier = @"XC_kAXXCAttributeIdentifier";
static NSString *const kAttrFrame = @"XC_kAXXCAttributeFrame";
static NSString *const kAttrAutomationType = @"XC_kAXXCAttributeAutomationType";
static NSString *const kAttrTraits = @"XC_kAXXCAttributeTraits";
static NSString *const kAttrChildren = @"XC_kAXXCAttributeChildren";
static NSString *const kAttrEnabled = @"XC_kAXXCAttributeIsEnabled";

static NSString *const kSnapAttrs = @"UIAccessibilitySnapshotKeyAttributes";
static NSString *const kSnapChildren = @"UIAccessibilitySnapshotKeyChildren";

typedef NSDictionary<NSString *, id> *_Nullable (*DefaultSnapParamsFn)(void);
typedef NSArray<NSNumber *> *_Nullable (*AttrNumbersForNamesFn)(NSArray<NSString *> *names);
typedef uint32_t (*AXValueGetTypeFn)(const void *value);
typedef Boolean (*AXValueGetValueFn)(const void *value, uint32_t type, void *out);
typedef bool (*AutomationEnabledFn)(void);

@interface UitaXCTFramework : NSObject
- (instancetype)initForRemoteAccess;
- (nullable id)userTestingSnapshotForElement:(id)element
                                     options:(NSDictionary<NSString *, id> *)options
                                       error:(NSError **)error;
@end

@protocol UitaAXElementClass <NSObject>
+ (nullable id)primaryApp;
+ (nullable id)systemApplication;
@end

@protocol UitaXCAccessibilityElementClass <NSObject>
+ (nullable id)elementWithProcessIdentifier:(pid_t)pid;
@end

static BOOL readFully(int fd, void *buf, size_t len) {
    size_t off = 0;
    while (off < len) {
        ssize_t n = recv(fd, (char *)buf + off, len - off, 0);
        if (n > 0) {
            off += (size_t)n;
            continue;
        }
        if (n < 0 && errno == EINTR) continue;
        return NO;
    }
    return YES;
}

static BOOL writeFully(int fd, const void *buf, size_t len) {
    size_t off = 0;
    while (off < len) {
        ssize_t n = send(fd, (const char *)buf + off, len - off, 0);
        if (n > 0) {
            off += (size_t)n;
            continue;
        }
        if (n < 0 && errno == EINTR) continue;
        return NO;
    }
    return YES;
}

static NSString *automationTypeToRole(NSInteger atype, NSString *fallbackClass) {
    switch (atype) {
        case 2: return @"AXApplication";
        case 3: return @"AXGroup";
        case 4: return @"AXWindow";
        case 5: return @"AXSheet";
        case 6: return @"AXDrawer";
        case 7: return @"AXAlert";
        case 8: return @"AXDialog";
        case 9: return @"AXButton";
        case 10: return @"AXRadioButton";
        case 11: return @"AXRadioGroup";
        case 12: return @"AXCheckBox";
        case 14: return @"AXPopUpButton";
        case 15: return @"AXComboBox";
        case 16: return @"AXMenuButton";
        case 17: return @"AXToolbarButton";
        case 18: return @"AXPopover";
        case 19: return @"AXKeyboard";
        case 20: return @"AXKey";
        case 21: return @"AXNavigationBar";
        case 22: return @"AXTabBar";
        case 23: return @"AXTabGroup";
        case 24: return @"AXToolbar";
        case 25: return @"AXStatusBar";
        case 26: return @"AXTable";
        case 27: return @"AXTableRow";
        case 28: return @"AXTableColumn";
        case 32: return @"AXCollectionView";
        case 33: return @"AXSlider";
        case 34: return @"AXPageIndicator";
        case 35: return @"AXProgressIndicator";
        case 36: return @"AXActivityIndicator";
        case 37: return @"AXSegmentedControl";
        case 38: return @"AXPicker";
        case 39: return @"AXPickerWheel";
        case 40: return @"AXSwitch";
        case 41: return @"AXToggle";
        case 42: return @"AXLink";
        case 43: return @"AXImage";
        case 44: return @"AXIcon";
        case 45: return @"AXSearchField";
        case 46: return @"AXScrollView";
        case 48: return @"AXStaticText";
        case 49: return @"AXTextField";
        case 50: return @"AXSecureTextField";
        case 51: return @"AXDatePicker";
        case 52: return @"AXTextView";
        case 53: return @"AXMenu";
        case 54: return @"AXMenuItem";
        case 56: return @"AXMenuBar";
        case 75: return @"AXCell";
        case 80: return @"AXWebArea";
        case 81: return @"AXTab";
        default: break;
    }
    if (fallbackClass.length > 0) {
        if ([fallbackClass containsString:@"Button"]) return @"AXButton";
        if ([fallbackClass containsString:@"TextField"]) return @"AXTextField";
        if ([fallbackClass containsString:@"TextView"]) return @"AXTextView";
        if ([fallbackClass containsString:@"Switch"]) return @"AXSwitch";
        if ([fallbackClass containsString:@"Slider"]) return @"AXSlider";
        if ([fallbackClass containsString:@"ScrollView"] || [fallbackClass containsString:@"TableView"] || [fallbackClass containsString:@"CollectionView"]) return @"AXScrollView";
        if ([fallbackClass containsString:@"Label"] || [fallbackClass containsString:@"Text"]) return @"AXStaticText";
    }
    return @"AXGroup";
}

static NSArray<NSString *> *decodeTraitNames(uint64_t traits) {
    NSMutableArray<NSString *> *out = [NSMutableArray array];
    if (traits & (1ULL << 0)) [out addObject:@"button"];
    if (traits & (1ULL << 1)) [out addObject:@"link"];
    if (traits & (1ULL << 2)) [out addObject:@"image"];
    if (traits & (1ULL << 3)) [out addObject:@"selected"];
    if (traits & (1ULL << 6)) [out addObject:@"staticText"];
    if (traits & (1ULL << 8)) [out addObject:@"notEnabled"];
    if (traits & (1ULL << 10)) [out addObject:@"searchField"];
    if (traits & (1ULL << 12)) [out addObject:@"adjustable"];
    if (traits & (1ULL << 16)) [out addObject:@"header"];
    if (traits & (1ULL << 18)) [out addObject:@"textArea"];
    if (traits & (1ULL << 24)) [out addObject:@"secure"];
    if (traits & (1ULL << 28)) [out addObject:@"tabButton"];
    return out;
}

@interface UitaBridgeRuntime : NSObject {
    id _framework;
    Class _elementClass;
    Class _axElementClass;
    DefaultSnapParamsFn _defaultParams;
    AttrNumbersForNamesFn _attrNumbers;
    AXValueGetTypeFn _valueGetType;
    AXValueGetValueFn _valueGetValue;
    AutomationEnabledFn _automationEnabled;
    NSArray<NSString *> *_wantedNames;
    NSArray<NSNumber *> *_wantedNumbers;
    NSDictionary<NSNumber *, NSString *> *_numberToName;
}
- (nullable instancetype)initWithError:(NSString **)error;
- (NSDictionary *)captureSnapshot:(NSDictionary *)req;
@end

@implementation UitaBridgeRuntime

- (nullable instancetype)initWithError:(NSString **)error {
    self = [super init];
    if (!self) return nil;

    dlopen("/System/Library/PrivateFrameworks/AXRuntime.framework/AXRuntime", RTLD_NOW);
    dlopen("/Developer/Library/PrivateFrameworks/XCTAutomationSupport.framework/XCTAutomationSupport", RTLD_NOW);

    Class fwClass = objc_lookUpClass("XCTAccessibilityFramework");
    _elementClass = objc_lookUpClass("XCAccessibilityElement");
    _axElementClass = objc_lookUpClass("AXElement");
    if (!fwClass || !_elementClass || !_axElementClass) {
        if (error) *error = @"XCTAutomationSupport or AXRuntime classes unavailable";
        return nil;
    }

    _framework = [[fwClass alloc] initForRemoteAccess];
    if (!_framework || ![_framework respondsToSelector:@selector(userTestingSnapshotForElement:options:error:)]) {
        if (error) *error = @"userTestingSnapshotForElement API unavailable";
        return nil;
    }

    _defaultParams = (DefaultSnapParamsFn)dlsym(RTLD_DEFAULT, "XCTDefaultSnapshotParameters");
    _attrNumbers = (AttrNumbersForNamesFn)dlsym(RTLD_DEFAULT, "XCAXAccessibilityAttributesForStringAttributes");
    _valueGetType = (AXValueGetTypeFn)dlsym(RTLD_DEFAULT, "AXValueGetType");
    _valueGetValue = (AXValueGetValueFn)dlsym(RTLD_DEFAULT, "AXValueGetValue");
    _automationEnabled = (AutomationEnabledFn)dlsym(RTLD_DEFAULT, "_AXSAutomationEnabled");
    if (!_defaultParams || !_attrNumbers || !_valueGetType || !_valueGetValue) {
        if (error) *error = @"AX snapshot helper symbols unavailable";
        return nil;
    }

    // Enable automation mode if not already active.
    Class settingsClass = NSClassFromString(@"AXSettings");
    SEL sharedSel = NSSelectorFromString(@"sharedInstance");
    SEL setAutoSel = NSSelectorFromString(@"setAutomationEnabled:");
    if (settingsClass && [settingsClass respondsToSelector:sharedSel]) {
        id settings = ((id (*)(id, SEL))objc_msgSend)(settingsClass, sharedSel);
        if (settings && [settings respondsToSelector:setAutoSel]) {
            ((void (*)(id, SEL, BOOL))objc_msgSend)(settings, setAutoSel, YES);
        }
    }

    _wantedNames = @[
        kAttrElementType, kAttrElementBaseType, kAttrLabel, kAttrValue,
        kAttrPlaceholder, kAttrIdentifier, kAttrFrame, kAttrAutomationType,
        kAttrTraits, kAttrEnabled, kAttrChildren
    ];
    _wantedNumbers = _attrNumbers(_wantedNames) ?: @[];
    NSMutableDictionary<NSNumber *, NSString *> *map = [NSMutableDictionary dictionary];
    NSUInteger pairCount = MIN(_wantedNames.count, _wantedNumbers.count);
    for (NSUInteger i = 0; i < pairCount; i++) {
        map[_wantedNumbers[i]] = _wantedNames[i];
    }
    _numberToName = [map copy];
    return self;
}

- (nullable NSDictionary *)convertNode:(id)snapshot
                                   pid:(pid_t)pid
                                 depth:(NSUInteger)depth
                              maxDepth:(NSUInteger)maxDepth
                              maxNodes:(NSUInteger)maxNodes
                                 count:(NSUInteger *)count
                             truncated:(BOOL *)truncated
                             hasRemote:(BOOL *)hasRemote {
    if (![snapshot isKindOfClass:NSDictionary.class]) return nil;
    if (*count >= maxNodes) {
        *truncated = YES;
        return nil;
    }
    (*count)++;

    NSDictionary *attrs = ((NSDictionary *)snapshot)[kSnapAttrs];
    if (![attrs isKindOfClass:NSDictionary.class]) return nil;

    NSString *elType = nil;
    NSString *label = nil;
    id valueObj = nil;
    NSString *placeholder = nil;
    NSString *identifier = nil;
    NSDictionary *frameDict = nil;
    NSInteger autoType = 0;
    uint64_t traits = 0;
    BOOL enabled = YES;

    for (NSNumber *num in attrs) {
        NSString *name = _numberToName[num];
        if (!name || [name isEqualToString:kAttrChildren]) continue;
        id val = attrs[num];
        if (!val || val == [NSNull null]) continue;

        if ([name isEqualToString:kAttrElementType] && [val isKindOfClass:NSString.class]) {
            elType = val;
        } else if ([name isEqualToString:kAttrLabel] && [val isKindOfClass:NSString.class]) {
            label = val;
        } else if ([name isEqualToString:kAttrValue]) {
            if ([val isKindOfClass:NSString.class] || [val isKindOfClass:NSNumber.class]) {
                valueObj = val;
            }
        } else if ([name isEqualToString:kAttrPlaceholder] && [val isKindOfClass:NSString.class]) {
            placeholder = val;
        } else if ([name isEqualToString:kAttrIdentifier] && [val isKindOfClass:NSString.class]) {
            identifier = val;
        } else if ([name isEqualToString:kAttrAutomationType] && [val isKindOfClass:NSNumber.class]) {
            autoType = [(NSNumber *)val integerValue];
        } else if ([name isEqualToString:kAttrTraits] && [val isKindOfClass:NSNumber.class]) {
            traits = [(NSNumber *)val unsignedLongLongValue];
        } else if ([name isEqualToString:kAttrEnabled] && [val isKindOfClass:NSNumber.class]) {
            enabled = [(NSNumber *)val boolValue];
        } else if ([name isEqualToString:kAttrFrame]) {
            const void *raw = (__bridge const void *)val;
            if (_valueGetType(raw) == 3) {
                CGRect r = CGRectZero;
                if (_valueGetValue(raw, 3, &r) && isfinite(r.origin.x) && isfinite(r.origin.y)
                    && isfinite(r.size.width) && isfinite(r.size.height)) {
                    frameDict = @{
                        @"x": @(r.origin.x),
                        @"y": @(r.origin.y),
                        @"width": @(r.size.width),
                        @"height": @(r.size.height),
                    };
                }
            }
        }
    }

    if (elType && ([elType containsString:@"AXRemoteElement"] || [elType containsString:@"_UIRemoteView"]
                   || [elType containsString:@"UIDocumentPicker"] || [elType containsString:@"PHPicker"]
                   || [elType containsString:@"RemoteViewController"])) {
        *hasRemote = YES;
    }

    NSString *role = automationTypeToRole(autoType, elType);
    BOOL secure = (traits & (1ULL << 24)) != 0 || [role isEqualToString:@"AXSecureTextField"]
        || [elType localizedCaseInsensitiveContainsString:@"secure"]
        || [elType localizedCaseInsensitiveContainsString:@"password"];
    if (secure) {
        role = @"AXSecureTextField";
    } else if ((traits & (1ULL << 18)) != 0 && [role isEqualToString:@"AXGroup"]) {
        role = (traits & (1ULL << 10)) != 0 ? @"AXSearchField" : @"AXTextField";
    } else if ((traits & (1ULL << 28)) != 0) {
        role = @"AXButton";
    }

    NSMutableDictionary *node = [NSMutableDictionary dictionary];
    node[@"role"] = role;
    node[@"pid"] = @(pid);
    if (elType.length > 0) node[@"type"] = elType;
    if (!secure) {
        if (label.length > 0) node[@"AXLabel"] = label;
        if (valueObj != nil) node[@"AXValue"] = valueObj;
        if (placeholder.length > 0) node[@"placeholder"] = placeholder;
        if (identifier.length > 0) node[@"AXUniqueId"] = identifier;
    }
    if (frameDict != nil) node[@"frame"] = frameDict;
    node[@"enabled"] = @(enabled && (traits & (1ULL << 8)) == 0);
    NSArray<NSString *> *traitNames = decodeTraitNames(traits);
    if (traitNames.count > 0) node[@"traits"] = traitNames;

    if (secure) return node;

    NSArray *rawChildren = ((NSDictionary *)snapshot)[kSnapChildren];
    NSMutableArray *childrenOut = [NSMutableArray array];
    if ([rawChildren isKindOfClass:NSArray.class]) {
        if (depth >= maxDepth) {
            if (rawChildren.count > 0) *truncated = YES;
        } else {
            for (id child in rawChildren) {
                NSDictionary *converted = [self convertNode:child
                                                        pid:pid
                                                      depth:depth + 1
                                                   maxDepth:maxDepth
                                                   maxNodes:maxNodes
                                                      count:count
                                                  truncated:truncated
                                                  hasRemote:hasRemote];
                if (converted) [childrenOut addObject:converted];
                if (*truncated) break;
            }
        }
    }
    if (childrenOut.count > 0) {
        node[@"children"] = childrenOut;
    }
    return node;
}

- (NSDictionary *)captureSnapshot:(NSDictionary *)req {
    NSNumber *reqDepth = req[@"maxDepth"];
    NSNumber *reqNodes = req[@"maxNodes"];
    NSUInteger maxDepth = [reqDepth isKindOfClass:NSNumber.class] ? MAX(1UL, MIN(reqDepth.unsignedIntegerValue, 60UL)) : kDefaultMaxDepth;
    NSUInteger maxNodes = [reqNodes isKindOfClass:NSNumber.class] ? MAX(1UL, MIN(reqNodes.unsignedIntegerValue, 4000UL)) : kDefaultMaxNodes;

    id primary = nil;
    if ([_axElementClass respondsToSelector:@selector(primaryApp)]) {
        primary = ((id (*)(id, SEL))objc_msgSend)(_axElementClass, @selector(primaryApp));
    }
    if (!primary || ![primary respondsToSelector:@selector(pid)]) {
        return @{@"ok": @NO, @"code": @"no_primary_app", @"error": @"No primary foreground app"};
    }
    pid_t pid = ((pid_t (*)(id, SEL))objc_msgSend)(primary, @selector(pid));
    if (pid <= 0) {
        return @{@"ok": @NO, @"code": @"invalid_pid", @"error": @"Invalid foreground app pid"};
    }

    // Refuse non-fullscreen iPad windowed apps so XCTest handles screen-space placement accurately.
    if ([_axElementClass respondsToSelector:@selector(systemApplication)]
        && [primary respondsToSelector:@selector(frame)]) {
        id sysApp = ((id (*)(id, SEL))objc_msgSend)(_axElementClass, @selector(systemApplication));
        if (sysApp && [sysApp respondsToSelector:@selector(frame)]) {
            CGRect appFrame = ((CGRect (*)(id, SEL))objc_msgSend)(primary, @selector(frame));
            CGRect sysFrame = ((CGRect (*)(id, SEL))objc_msgSend)(sysApp, @selector(frame));
            if (!CGRectIsEmpty(appFrame) && !CGRectIsEmpty(sysFrame)
                && isfinite(appFrame.size.width) && isfinite(sysFrame.size.width)) {
                if (fabs(appFrame.size.width - sysFrame.size.width) > 1.0
                    || fabs(appFrame.size.height - sysFrame.size.height) > 1.0) {
                    return @{@"ok": @NO, @"code": @"window_not_fullscreen", @"pid": @(pid)};
                }
            }
        }
    }

    id element = ((id (*)(id, SEL, pid_t))objc_msgSend)(_elementClass, @selector(elementWithProcessIdentifier:), pid);
    if (!element) {
        return @{@"ok": @NO, @"code": @"element_create_failed", @"pid": @(pid)};
    }

    NSMutableDictionary *options = [(_defaultParams() ?: @{}) mutableCopy];
    options[@"maxDepth"] = @(maxDepth);
    options[@"attributes"] = _wantedNumbers;

    NSError *err = nil;
    id rawTree = nil;
    @try {
        rawTree = [_framework userTestingSnapshotForElement:element options:options error:&err];
    } @catch (NSException *ex) {
        return @{@"ok": @NO, @"code": @"snapshot_exception", @"error": ex.reason ?: @"exception"};
    }
    if (!rawTree) {
        // Retry once at shallower depth if AX server rejected deep tree
        options[@"maxDepth"] = @(MIN(maxDepth, 24UL));
        err = nil;
        @try {
            rawTree = [_framework userTestingSnapshotForElement:element options:options error:&err];
        } @catch (NSException *ex) {
            return @{@"ok": @NO, @"code": @"snapshot_exception", @"error": ex.reason ?: @"exception"};
        }
    }
    if (!rawTree) {
        return @{
            @"ok": @NO,
            @"code": @"snapshot_failed",
            @"error": err.localizedDescription ?: @"empty snapshot",
            @"pid": @(pid),
        };
    }

    NSUInteger count = 0;
    BOOL truncated = NO;
    BOOL hasRemote = NO;
    NSDictionary *rootNode = [self convertNode:rawTree
                                           pid:pid
                                         depth:0
                                      maxDepth:maxDepth
                                      maxNodes:maxNodes
                                         count:&count
                                     truncated:&truncated
                                     hasRemote:&hasRemote];
    if (!rootNode) {
        return @{@"ok": @NO, @"code": @"malformed_tree", @"pid": @(pid)};
    }
    return @{
        @"ok": @YES,
        @"pid": @(pid),
        @"nodeCount": @(count),
        @"truncated": @(truncated),
        @"hasRemote": @(hasRemote),
        @"roots": @[rootNode],
    };
}

@end

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        if (argc < 2) {
            fprintf(stderr, "Usage: %s <unix_socket_path>\n", argv[0]);
            return 2;
        }
        signal(SIGPIPE, SIG_IGN);
        NSString *socketPath = [NSString stringWithUTF8String:argv[1]];
        if (!socketPath || socketPath.length == 0 || socketPath.length >= sizeof(((struct sockaddr_un *)0)->sun_path)) {
            fprintf(stderr, "Invalid socket path\n");
            return 2;
        }

        NSString *initErr = nil;
        UitaBridgeRuntime *runtime = [[UitaBridgeRuntime alloc] initWithError:&initErr];
        if (!runtime) {
            fprintf(stderr, "UITA_BRIDGE_INIT_ERROR: %s\n", initErr.UTF8String ?: "unknown");
            fflush(stderr);
            return 1;
        }

        int serverFd = socket(AF_UNIX, SOCK_STREAM, 0);
        if (serverFd < 0) return 1;

        struct sockaddr_un addr;
        memset(&addr, 0, sizeof(addr));
        addr.sun_family = AF_UNIX;
        strlcpy(addr.sun_path, socketPath.fileSystemRepresentation, sizeof(addr.sun_path));
        unlink(addr.sun_path);
        if (bind(serverFd, (struct sockaddr *)&addr, sizeof(addr)) != 0 || listen(serverFd, 4) != 0) {
            close(serverFd);
            return 1;
        }
        chmod(addr.sun_path, S_IRUSR | S_IWUSR);
        fprintf(stdout, "UITA_SIM_BRIDGE_READY %s\n", addr.sun_path);
        fflush(stdout);

        BOOL running = YES;
        while (running) {
            struct pollfd pfd = {.fd = serverFd, .events = POLLIN, .revents = 0};
            int ready = poll(&pfd, 1, kIdleTimeoutSeconds * 1000);
            if (ready == 0) break;
            if (ready < 0) {
                if (errno == EINTR) continue;
                break;
            }
            int clientFd = accept(serverFd, NULL, NULL);
            if (clientFd < 0) continue;
            struct timeval tv = {.tv_sec = 30, .tv_usec = 0};
            setsockopt(clientFd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
            setsockopt(clientFd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

            while (running) {
                @autoreleasepool {
                    uint32_t netLen = 0;
                    if (!readFully(clientFd, &netLen, sizeof(netLen))) break;
                    uint32_t len = ntohl(netLen);
                    if (len == 0 || len > kMaxFrameBytes) break;
                    NSMutableData *buf = [NSMutableData dataWithLength:len];
                    if (!readFully(clientFd, buf.mutableBytes, len)) break;
                    id parsed = [NSJSONSerialization JSONObjectWithData:buf options:0 error:NULL];
                    NSDictionary *reply = nil;
                    if (![parsed isKindOfClass:NSDictionary.class]) {
                        reply = @{@"ok": @NO, @"code": @"bad_request"};
                    } else {
                        NSString *cmd = parsed[@"cmd"];
                        if ([cmd isEqualToString:@"ping"]) {
                            reply = @{@"ok": @YES, @"pong": @YES};
                        } else if ([cmd isEqualToString:@"quit"]) {
                            reply = @{@"ok": @YES, @"closing": @YES};
                            running = NO;
                        } else if ([cmd isEqualToString:@"snapshot"]) {
                            reply = [runtime captureSnapshot:parsed];
                        } else {
                            reply = @{@"ok": @NO, @"code": @"unknown_command"};
                        }
                    }
                    NSData *encoded = [NSJSONSerialization dataWithJSONObject:reply options:0 error:NULL];
                    if (!encoded || encoded.length > kMaxFrameBytes) break;
                    uint32_t outLen = htonl((uint32_t)encoded.length);
                    if (!writeFully(clientFd, &outLen, sizeof(outLen)) || !writeFully(clientFd, encoded.bytes, encoded.length)) {
                        break;
                    }
                }
            }
            close(clientFd);
        }
        close(serverFd);
        unlink(addr.sun_path);
        return 0;
    }
}
