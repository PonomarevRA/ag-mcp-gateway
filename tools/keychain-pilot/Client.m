#import "Fixture.h"
#include <sysexits.h>

#ifndef PILOT_BUILD
#error PILOT_BUILD must identify the synthetic Gateway build
#endif

/// Report whether macOS denies this executable direct access to the seeded fixture.
static int ProbeDirectAccess(NSString *path) {
    if (SecKeychainSetUserInteractionAllowed(false) != errSecSuccess) {
        return EX_UNAVAILABLE;
    }
    NSData *value = nil;
    OSStatus status = ReadFixture(path, &value);
    if (status != errSecInteractionNotAllowed && status != errSecAuthFailed) {
        fprintf(stderr, "Unexpected direct Keychain status: %d\n", (int)status);
        return EX_SOFTWARE;
    }
    printf("direct_keychain_denied=%d\n", (int)status);
    return EX_NOPERM;
}

/// Authenticate the helper and verify its synthetic response without printing credentials.
static int ProbeXPC(NSString *service, NSString *helperHash) {
    NSString *requirement = RequirementForHash(helperHash);
    if (requirement == nil || ![service hasPrefix:FixtureService]) {
        return EX_USAGE;
    }
    NSXPCConnection *connection = [[NSXPCConnection alloc] initWithMachServiceName:service options:0];
    [connection setCodeSigningRequirement:requirement];
    connection.remoteObjectInterface = [NSXPCInterface interfaceWithProtocol:@protocol(GatewayKeychainPilot)];
    [connection resume];

    dispatch_semaphore_t finished = dispatch_semaphore_create(0);
    __block int result = EX_SOFTWARE;
    id<GatewayKeychainPilot> proxy = [connection remoteObjectProxyWithErrorHandler:^(NSError *error) {
        printf("xpc_error=%ld\n", (long)error.code);
        if ([error.domain isEqualToString:NSCocoaErrorDomain]
            && error.code == NSXPCConnectionCodeSigningRequirementFailure) {
            result = EX_NOPERM;
        } else {
            // macOS can report the listener's rejection as an interrupted connection.
            result = EX_UNAVAILABLE;
        }
        dispatch_semaphore_signal(finished);
    }];
    [proxy readFixtureWithReply:^(NSData *value, int32_t status, int32_t helperPID) {
        NSData *expected = [FixtureValue dataUsingEncoding:NSUTF8StringEncoding];
        if (status == errSecSuccess && [value isEqualToData:expected] && helperPID > 0) {
            printf("build=%d helper_pid=%d keychain_status=0\n", PILOT_BUILD, helperPID);
            result = EX_OK;
        } else {
            fprintf(stderr, "Unexpected helper reply: OSStatus %d\n", status);
        }
        dispatch_semaphore_signal(finished);
    }];
    long timedOut = dispatch_semaphore_wait(finished, dispatch_time(DISPATCH_TIME_NOW, 5 * NSEC_PER_SEC));
    [connection invalidate];
    return timedOut ? EX_TEMPFAIL : result;
}

/// Run either the direct negative control or a normal authenticated XPC request.
int main(int argc, const char *argv[]) {
    @autoreleasepool {
        if (argc == 3 && strcmp(argv[1], "--direct") == 0) {
            NSString *path = @(argv[2]);
            if (path.isAbsolutePath && [path.lastPathComponent isEqualToString:FixtureName]) {
                return ProbeDirectAccess(path);
            }
        } else if (argc == 3) {
            return ProbeXPC(@(argv[1]), @(argv[2]));
        }
        return EX_USAGE;
    }
}
