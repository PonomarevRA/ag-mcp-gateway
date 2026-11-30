#import "ReleasePolicy.h"
#include <unistd.h>

/// Provision an isolated test keychain and give this exact helper access to its fixture.
static OSStatus Seed(NSString *path) {
    NSData *password = [[NSUUID UUID].UUIDString dataUsingEncoding:NSUTF8StringEncoding];
    SecKeychainRef keychain = NULL;
    OSStatus status = SecKeychainCreate(path.fileSystemRepresentation, (UInt32)password.length,
                                       password.bytes, false, NULL, &keychain);
    if (status != errSecSuccess) {
        return status;
    }
    status = SecKeychainUnlock(keychain, (UInt32)password.length, password.bytes, true);
    SecTrustedApplicationRef helper = NULL;
    SecAccessRef access = NULL;
    if (status == errSecSuccess) {
        status = SecTrustedApplicationCreateFromPath(NULL, &helper);
    }
    if (status == errSecSuccess) {
        NSArray *trusted = @[(__bridge id)helper];
        status = SecAccessCreate(CFSTR("Gateway Keychain Pilot"), (__bridge CFArrayRef)trusted, &access);
    }
    if (status == errSecSuccess) {
        NSDictionary *item = @{
            (__bridge id)kSecClass: (__bridge id)kSecClassGenericPassword,
            (__bridge id)kSecAttrService: FixtureService,
            (__bridge id)kSecAttrAccount: FixtureAccount,
            (__bridge id)kSecUseKeychain: (__bridge id)keychain,
            (__bridge id)kSecAttrAccess: (__bridge id)access,
            (__bridge id)kSecValueData: [FixtureValue dataUsingEncoding:NSUTF8StringEncoding],
        };
        status = SecItemAdd((__bridge CFDictionaryRef)item, NULL);
    }
    if (access != NULL) {
        CFRelease(access);
    }
    if (helper != NULL) {
        CFRelease(helper);
    }
    if (status != errSecSuccess) {
        SecKeychainDelete(keychain);
    }
    CFRelease(keychain);
    return status;
}

@interface KeychainHelper : NSObject <GatewayKeychainPilot, NSXPCListenerDelegate>
@property (nonatomic, copy) NSString *keychainPath;
@property (nonatomic, copy) NSString *policyPath;
@property (nonatomic, strong) id releaseAuthority;
@end

@implementation KeychainHelper
/// Enforce both the user boundary and the kernel-backed code requirement before serving requests.
- (BOOL)listener:(NSXPCListener *)listener shouldAcceptNewConnection:(NSXPCConnection *)connection {
    (void)listener;
    if (connection.effectiveUserIdentifier != geteuid()) {
        return NO;
    }
    NSString *requirement = SignedClientRequirement(self.policyPath, (__bridge SecKeyRef)self.releaseAuthority);
    if (requirement == nil) {
        return NO;
    }
    [connection setCodeSigningRequirement:requirement];
    connection.exportedInterface = [NSXPCInterface interfaceWithProtocol:@protocol(GatewayKeychainPilot)];
    connection.exportedObject = self;
    [connection resume];
    return YES;
}

/// Read through Security.framework without opening or unlocking the default keychain.
- (void)readFixtureWithReply:(void (^)(NSData *, int32_t, int32_t))reply {
    NSData *value = nil;
    OSStatus status = ReadFixture(self.keychainPath, &value);
    reply(value, status, getpid());
}
@end

/// Start the Mach service with an embedded release authority and an updateable signed policy.
static int Serve(NSString *path, NSString *service, NSString *policyPath) {
    if (![service hasPrefix:FixtureService] || !policyPath.isAbsolutePath) {
        return 64;
    }
    NSData *publicKey = [[NSData alloc] initWithBase64EncodedString:@PILOT_PUBLIC_KEY options:0];
    NSDictionary *attributes = @{
        (__bridge id)kSecAttrKeyType: (__bridge id)kSecAttrKeyTypeECSECPrimeRandom,
        (__bridge id)kSecAttrKeyClass: (__bridge id)kSecAttrKeyClassPublic,
        (__bridge id)kSecAttrKeySizeInBits: @256,
    };
    SecKeyRef authority = SecKeyCreateWithData((__bridge CFDataRef)publicKey,
                                               (__bridge CFDictionaryRef)attributes, NULL);
    if (authority == NULL) {
        return 65;
    }
    __attribute__((objc_precise_lifetime)) KeychainHelper *helper = [KeychainHelper new];
    helper.keychainPath = path;
    helper.policyPath = policyPath;
    helper.releaseAuthority = CFBridgingRelease(authority);
    NSXPCListener *listener = [[NSXPCListener alloc] initWithMachServiceName:service];
    listener.delegate = helper;
    [listener resume];
    [[NSRunLoop currentRunLoop] run];
    return 1;
}

/// Dispatch only local fixture setup and the restricted service.
int main(int argc, const char *argv[]) {
    @autoreleasepool {
        if (argc < 3) {
            return 64;
        }
        NSString *action = @(argv[1]);
        NSString *path = @(argv[2]);
        if (!path.isAbsolutePath || ![path.lastPathComponent isEqualToString:FixtureName]) {
            return 64;
        }
        // A successful service read proves macOS granted access without any password prompt.
        OSStatus status = SecKeychainSetUserInteractionAllowed(false);
        if (status == errSecSuccess) {
            if ([action isEqualToString:@"serve"] && argc == 5) {
                return Serve(path, @(argv[3]), @(argv[4]));
            }
            if (argc != 3) {
                return 64;
            }
            if ([action isEqualToString:@"seed"]) {
                status = Seed(path);
            } else {
                return 64;
            }
        }
        if (status != errSecSuccess) {
            fprintf(stderr, "Keychain fixture operation failed (OSStatus %d)\n", (int)status);
            return 1;
        }
        return 0;
    }
}
